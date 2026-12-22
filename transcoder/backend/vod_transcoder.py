"""VOD transcoding: clip → encode → merge → package → subtitles → manifest → ads →
validate → publish. Mechanism matches AI-Transcoder (branch claude/sdk-v23-features),
except that the encoders are libx264 / libx265 (and AV1) instead of wz264 / wz265.

Stages and their share of the progress bar (AI-Transcoder's job_context weights):

    QUEUED 0 · FETCHING_INPUT 0-5 · PROBING 5-8 · ANALYZING_AUDIO 8-12 · TRANSCODING 12-60
    MERGING 60-68 · PACKAGING_HLS 68-80 · SUBTITLES 80-84 · MANIFEST 84-86 · AD_MARKERS 86-88
    THUMBNAILS 88-89 · VALIDATING_OUTPUT 89-90 · UPLOADING 90-99 · CLEANUP 99-100

Jobs wait in a queue (status PENDING) until one of MAX_VOD_JOBS workers is free; inside a
job, clip encodes run in parallel under the machine-wide CPU budget (cpu_budget.py). Each
job writes ``job.log``, ``error.log`` and ``ffmpeg.log`` under ``LOG_DIR/vod/<job_id>/``.
"""
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import ffmpeg_runner
import media
import time_utils
from av1_utils import av1_codecs_string, av1_video_args, is_av1
from config import get_settings
from esam_processor import (esam_force_times, parse_esam_scc_xml, parse_variant_segments,
                            prepare_esam_events, process_esam_on_output,
                            remap_esam_events_for_merged_clips)
from ffmpeg_runner import Cancelled, FFmpegError
from s3_uploader import (S3UploadError, build_s3_client, download_s3_object,
                         effective_s3_location, publish_vod_package, s3_object_size,
                         s3_playback_url)
from subtitle_processor import (build_merged_timeline_cues, convert_subtitle_to_vtt,
                                language_name, merge_contiguous_cues, parse_vtt_cues,
                                segment_vtt_for_hls)

# ----------------------------------------------------------------------------
# Stages
# ----------------------------------------------------------------------------
STAGES = {
    "QUEUED": (0, 0), "FETCHING_INPUT": (0, 5), "PROBING": (5, 3), "ANALYZING_AUDIO": (8, 4),
    "TRANSCODING": (12, 48), "MERGING": (60, 8), "PACKAGING_HLS": (68, 12),
    "SUBTITLES": (80, 4), "MANIFEST": (84, 2), "AD_MARKERS": (86, 2), "THUMBNAILS": (88, 1),
    "VALIDATING_OUTPUT": (89, 1), "UPLOADING": (90, 9), "CLEANUP": (99, 1),
}
TERMINAL = ("COMPLETED", "FAILED", "CANCELLED", "STOPPED")

# Cores reserved by non-encode steps (AI-Transcoder: hls_generator.py).
LOUDNORM_CORES = 1
PACKAGING_CORES = 1
THUMBNAIL_CORES = 2
AUDIO_CORES = 1


class JobFailed(RuntimeError):
    def __init__(self, message: str, stage: Optional[str] = None):
        super().__init__(message)
        self.stage = stage


# ----------------------------------------------------------------------------
# Registry
# ----------------------------------------------------------------------------
_jobs: Dict[str, "VodJob"] = {}
_jobs_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=max(1, get_settings().max_vod_jobs),
                               thread_name_prefix="vod")
_legacy_log_paths: Dict[str, str] = {}


def job_log_dir(job_id: str) -> Path:
    safe = re.sub(r"[^\w\-]", "_", job_id)[:64]
    return Path(get_settings().log_dir) / "vod" / safe


class VodJob:
    """In-memory state of one queued or running job."""

    def __init__(self, job_id: str, config: dict, update: Optional[Callable] = None):
        self.job_id = job_id
        self.config = config
        self.name = config.get("name") or job_id
        self._update = update
        self.status = "PENDING"
        self.stage = "QUEUED"
        self.progress = 0.0
        self.cancel_event = threading.Event()
        self.abort_event = threading.Event()        # a sibling task failed
        self.created_at = datetime.utcnow().isoformat()
        self.started_at: Optional[str] = None
        self.log_dir = job_log_dir(job_id)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.job_log = str(self.log_dir / "job.log")
        self.error_log = str(self.log_dir / "error.log")
        self.ffmpeg_log = str(self.log_dir / "ffmpeg.log")
        self.current_pids: set = set()
        self._progress_lock = threading.Lock()
        self._last_sync = 0.0

    # -- logging -----------------------------------------------------------
    def log(self, msg: str, level: str = "INFO") -> None:
        getattr(logging, level.lower(), logging.info)(f"[VOD:{self.name}] {msg}")
        line = f"{datetime.utcnow().isoformat(timespec='milliseconds')} [{level}] {msg}\n"
        for path in ((self.job_log, self.error_log) if level in ("WARNING", "ERROR")
                     else (self.job_log,)):
            try:
                with open(path, "a", errors="replace") as f:
                    f.write(line)
            except OSError:
                pass

    # -- state -------------------------------------------------------------
    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def should_stop(self) -> bool:
        return self.cancel_event.is_set() or self.abort_event.is_set()

    def set_stage(self, stage: str) -> None:
        self.stage = stage
        base, _span = STAGES[stage]
        with self._progress_lock:
            self.progress = max(self.progress, float(base))
        self.log(f"Stage: {stage}")
        self.persist(stage=stage, progress_pct=int(self.progress))

    def advance(self, fraction: float) -> None:
        base, span = STAGES.get(self.stage, (0, 0))
        value = min(99.0, base + span * max(0.0, min(1.0, fraction)))
        with self._progress_lock:
            if value > self.progress:
                self.progress = value
        import time
        now = time.monotonic()
        if now - self._last_sync >= 5:
            self._last_sync = now
            self.persist(progress_pct=int(self.progress))

    def persist(self, **fields) -> None:
        if self._update:
            try:
                self._update(self.job_id, **fields)
            except Exception as e:     # the DB must never break an encode
                logging.warning(f"[VOD:{self.name}] state update failed: {e}")

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise Cancelled("cancelled")

    def run_ffmpeg(self, cmd: List[str], label: str, expected_seconds: float = 0.0,
                   on_progress=None, cwd: Optional[str] = None, check: bool = True) -> str:
        started_pid = {}

        def started(proc):
            started_pid["pid"] = proc.pid
            with self._progress_lock:
                self.current_pids.add(proc.pid)
        try:
            return ffmpeg_runner.run(cmd, label=label, ffmpeg_log=self.ffmpeg_log,
                                     should_cancel=self.should_stop, on_progress=on_progress,
                                     expected_seconds=expected_seconds, cwd=cwd,
                                     on_start=started, check=check)
        finally:
            with self._progress_lock:
                self.current_pids.discard(started_pid.get("pid"))


# ----------------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------------
def queued_count() -> int:
    with _jobs_lock:
        return sum(1 for j in _jobs.values() if j.status == "PENDING")


def running_count() -> int:
    with _jobs_lock:
        return sum(1 for j in _jobs.values() if j.status == "RUNNING")


def submit_vod_job(job_config: dict, update: Optional[Callable] = None) -> dict:
    """Queue a job. `update(job_id, **fields)` persists status/stage/progress/... changes.

    The caller saves the job row (status PENDING) BEFORE calling this, so no state update
    can arrive for a row that does not exist yet."""
    job_id = job_config.get("job_id") or str(uuid.uuid4())
    job_config["job_id"] = job_id
    job = VodJob(job_id, job_config, update)
    with _jobs_lock:
        _jobs[job_id] = job
    job.log(f"Queued VOD job {job.name} ({job_id})")
    _executor.submit(_run_job, job)
    return {"success": True, "job_id": job_id, "status": "PENDING",
            "playback_url": build_playback_url(job_config)}


# Backwards-compatible name used by older callers/tests.
def start_vod_job(job_config: dict, db_update_callback=None) -> dict:
    def update(job_id, **fields):
        if db_update_callback and "status" in fields:
            db_update_callback(job_id, fields["status"], None, fields.get("error_message"))
    return submit_vod_job(job_config, update)


def stop_vod_job(job_id: str, db_update_callback=None) -> dict:
    job = _jobs.get(job_id)
    if not job:
        return {"success": False, "error": "Job not found or already finished"}
    job.cancel_event.set()
    job.log("Cancel requested")
    if job.status == "PENDING":
        # The worker that picks it up exits at once; report it now.
        job.status = "CANCELLED"
        job.persist(status="CANCELLED", completed_at=datetime.utcnow())
    return {"success": True, "message": "Cancel requested"}


def get_vod_job_status(job_id: str) -> dict:
    job = _jobs.get(job_id)
    if not job:
        return {"job_id": job_id, "status": "NOT_FOUND"}
    return {"job_id": job_id, "status": job.status, "stage": job.stage,
            "started_at": job.started_at, "pid": next(iter(list(job.current_pids)), None),
            "progress_pct": 100 if job.status == "COMPLETED" else int(job.progress)}


def list_active_vod_jobs() -> list:
    with _jobs_lock:
        return [{"job_id": j.job_id, "status": j.status, "stage": j.stage, "name": j.name,
                 "started_at": j.started_at} for j in _jobs.values()]


LOG_TYPES = ("job", "error", "ffmpeg")


def get_vod_job_logs(job_id: str, tail: int = 100, log_type: str = "job",
                     max_bytes: int = 1024 * 1024) -> str:
    """The last `tail` lines of one of a job's logs. Only the end of the file is read, and
    credentials or query strings in URLs are masked."""
    log_type = log_type if log_type in LOG_TYPES else "job"
    path = job_log_dir(job_id) / f"{log_type}.log"
    if not path.exists():
        legacy = _legacy_log_paths.get(job_id)
        if log_type == "job" and legacy and os.path.exists(legacy):
            path = Path(legacy)
        else:
            return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", errors="replace")
        lines = data.splitlines(keepends=True)
        if size > max_bytes and lines:
            lines = lines[1:]
        return scrub_secrets("".join(lines[-tail:]))
    except OSError:
        return ""


def build_playback_url(job_config: dict) -> str:
    dest = (job_config.get("output_destination") or "LOCAL").upper()
    master = job_config.get("master_filename", "master")
    ext = "mp4" if (job_config.get("output_type") or "HLS").upper() == "MP4" else "m3u8"
    if dest == "S3":
        url = s3_playback_url(job_config, master, job_config.get("name", ""))
        return url[: -len(".m3u8")] + ".mp4" if ext == "mp4" else url
    local = job_config.get("local_path") or "/tmp/output"
    return f"file://{local}/{master}.{ext}"


_build_playback_url = build_playback_url


# ----------------------------------------------------------------------------
# Worker
# ----------------------------------------------------------------------------
_shutting_down = threading.Event()
INTERRUPTED_MSG = "Interrupted: the transcoder service restarted while this job was running."


def shutdown(wait_s: float = 20.0) -> None:
    """The process is stopping (deploy, restart). As AI-Transcoder does: running jobs are
    stopped and recorded as FAILED / INTERRUPTED, queued jobs are left PENDING (the next
    process queues them again). Called from gunicorn's worker_exit hook."""
    _shutting_down.set()
    with _jobs_lock:
        running = [j for j in _jobs.values() if j.status == "RUNNING"]
    for j in running:
        j.cancel_event.set()                # stops FFmpeg; the worker records the interruption
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        with _jobs_lock:
            if not any(j.status == "RUNNING" for j in _jobs.values()):
                break
        time.sleep(0.2)


def _run_job(job: VodJob) -> None:
    s = get_settings()
    if _shutting_down.is_set():
        return              # stays PENDING in the database; the next process re-queues it
    if job.cancelled:
        job.status = "CANCELLED"
        job.persist(status="CANCELLED", completed_at=datetime.utcnow())
        _forget(job)
        return
    job.status = "RUNNING"
    job.started_at = datetime.utcnow().isoformat()
    job.persist(status="RUNNING", started_at=datetime.utcnow(), stage="FETCHING_INPUT")
    job.log(f"Started (worker {threading.current_thread().name})")

    status, error, error_stage, retained = "FAILED", "", None, None
    # The reservation is kept in ctx as soon as it is taken, so it is released whatever
    # happens afterwards (it used to leak on every failed or cancelled job).
    ctx = {"tmp_dir": None, "output_dir": None, "reservation": None}
    try:
        s.work_dir.mkdir(parents=True, exist_ok=True)
        ctx["tmp_dir"] = tempfile.mkdtemp(prefix=f"vod_{job.job_id[:8]}_", dir=str(s.work_dir))
        ctx["output_dir"] = os.path.join(ctx["tmp_dir"], "output")
        os.makedirs(ctx["output_dir"], exist_ok=True)
        _pipeline(job, ctx)
        status = "COMPLETED"
    except Cancelled:
        status = "CANCELLED"
    except S3UploadError as e:
        if job.cancelled:
            status = "CANCELLED"        # cancelled during the upload: nothing to keep
        else:
            error, error_stage = str(e), "UPLOADING"
            retained = _retain_package(job, ctx)
            if retained:
                error += ("\nThe finished package was kept on the server so the upload can be "
                          "retried without transcoding again (Jobs → Retry upload).")
    except (JobFailed, FFmpegError, media.ResolveError, ValueError) as e:
        if job.cancelled:
            status = "CANCELLED"
        else:
            error, error_stage = str(e), getattr(e, "stage", None) or job.stage
    except Exception as e:
        if job.cancelled:
            status = "CANCELLED"
        else:
            error, error_stage = f"{type(e).__name__}: {e}", job.stage
            job.log(traceback.format_exc(), "ERROR")
    finally:
        if ctx.get("reservation") is not None:
            ctx["reservation"].release()
        if ctx.get("tmp_dir"):
            shutil.rmtree(ctx["tmp_dir"], ignore_errors=True)

    if _shutting_down.is_set() and status != "COMPLETED":
        status, error, error_stage, retained = "FAILED", INTERRUPTED_MSG, "INTERRUPTED", None
    if status == "FAILED":
        error = scrub_secrets(error)[-8000:]
        job.log(f"FAILED at {error_stage}: {error}", "ERROR")
    job.log(f"--- Transcoder: Status {status} ---")
    job.status = status
    fields = {"status": status, "completed_at": datetime.utcnow(),
              "progress_pct": 100 if status == "COMPLETED" else int(job.progress)}
    if status == "COMPLETED":
        # A job re-queued after a restart may carry an earlier attempt's error: clear it.
        fields.update(stage="DONE", error_message=None, error_stage=None)
    if status == "FAILED":
        fields.update(error_message=error, error_stage=error_stage, retained_path=retained)
    job.persist(**fields)
    if status == "FAILED":
        _send_failure_webhook(job, error, error_stage)
    _forget(job)


_URL_CREDENTIALS = re.compile(r"(://[^/\s:@]+):[^/\s@]*@")
_URL_QUERY = re.compile(r"(https?://[^\s?'\"]+)\?[^\s'\"]*")


def scrub_secrets(text: str) -> str:
    """Mask credentials in URLs (user:pass@) and drop query strings (presigned URLs, tokens)
    from text that is stored, shown or sent out (errors, webhook)."""
    if not text:
        return text
    return _URL_QUERY.sub(r"\1?…", _URL_CREDENTIALS.sub(r"\1:***@", text))


def _forget(job: VodJob) -> None:
    with _jobs_lock:
        _jobs.pop(job.job_id, None)


def _retain_package(job: VodJob, ctx: dict) -> Optional[str]:
    """Move a finished package whose upload failed out of the work directory, so the upload
    can be retried without transcoding again."""
    src = ctx.get("output_dir")
    if not src or not os.path.isdir(src) or not os.listdir(src):
        return None
    dest = Path(get_settings().retained_dir) / job.job_id
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(dest, ignore_errors=True)
        shutil.move(src, str(dest))
        job.log(f"Package kept for a retry at {dest}")
        return str(dest)
    except OSError as e:
        job.log(f"Could not keep the package for a retry: {e}", "WARNING")
        return None


def _send_failure_webhook(job: VodJob, error: str, stage: Optional[str]) -> None:
    url = get_settings().alert_webhook_url
    if not url:
        return

    def post():
        try:
            import requests
            requests.post(url, json={
                "event": "vod_job_failed", "job_id": job.job_id, "name": job.name,
                "status": "FAILED", "error_stage": stage, "error": error[-2000:],
                "environment": get_settings().env,
                "finished_at": datetime.utcnow().isoformat() + "Z"}, timeout=10)
        except Exception as e:
            logging.warning(f"Failure webhook could not be delivered: {e}")
    threading.Thread(target=post, daemon=True).start()


# ----------------------------------------------------------------------------
# The pipeline
# ----------------------------------------------------------------------------
def _overlay_summary(o: dict) -> str:
    import overlays
    when = "all the time" if o.get("all_time") else f"{overlays.hms(o['start'])} to {overlays.hms(o['end'])}"
    return f"{overlays.TYPES[o['type']]['label']} {when}"


def advanced_options_resolve(opts: dict) -> dict:
    import advanced_options
    return advanced_options.resolve(opts.get("advanced"), "vod")


def _job_options(cfg: dict) -> dict:
    o = dict(cfg.get("options") or {})
    # Top-level keys win (the API accepts both shapes).
    for k in ("deinterlace", "aspect_mode", "output_aspect", "color", "audio_sample_rate",
              "audio_channels", "loudnorm_enabled", "loudnorm_i", "loudnorm_lra", "loudnorm_tp",
              "thumbnails_enabled", "scte35_pid_in_pmt", "scte35_pid", "advanced", "overlays"):
        if k in cfg:
            o[k] = cfg[k]
    return o


def _pipeline(job: VodJob, ctx: dict):
    s = get_settings()
    cfg = job.config
    opts = _job_options(cfg)
    tmp_dir, output_dir = ctx["tmp_dir"], ctx["output_dir"]
    output_type = (cfg.get("output_type") or "HLS").upper()
    dest = (cfg.get("output_destination") or "LOCAL").upper()
    segment_length = float(cfg.get("segment_length") or 6)
    master_name = cfg.get("master_filename") or "master"
    variants_in = list(cfg.get("variants") or [])
    if not variants_in:
        raise JobFailed("No output variants specified", "VALIDATION")

    # 1. FETCHING_INPUT --------------------------------------------------------
    job.set_stage("FETCHING_INPUT")
    input_url = cfg["input_url"].strip()
    sub_url = (cfg.get("subtitle_url") or "").strip() or None
    reservation = None
    if input_url.lower().startswith("s3://"):
        try:
            size = s3_object_size(input_url)
        except Exception as e:
            raise JobFailed(f"Cannot read the S3 input {input_url}: {e}", "FETCHING_INPUT")
        reservation = ctx["reservation"] = _reserve_disk(job, tmp_dir, size)
        local = os.path.join(tmp_dir, "input", os.path.basename(input_url.split("?")[0]) or "input")
        try:
            download_s3_object(input_url, local, should_cancel=job.should_stop, log=job.log)
        except Exception as e:
            job.raise_if_cancelled()
            raise JobFailed(f"Download of {input_url} failed: {e}", "FETCHING_INPUT")
        input_url = local
    if sub_url and sub_url.lower().startswith("s3://"):
        local_sub = os.path.join(tmp_dir, "input", "sub_" + os.path.basename(sub_url))
        try:
            download_s3_object(sub_url, local_sub, should_cancel=job.should_stop, log=job.log)
        except Exception as e:
            job.raise_if_cancelled()
            raise JobFailed(f"Download of the subtitle {sub_url} failed: {e}", "FETCHING_INPUT")
        sub_url = local_sub
    job.raise_if_cancelled()

    # 2. PROBING ----------------------------------------------------------------
    job.set_stage("PROBING")
    try:
        probe = media.probe_media(input_url)
    except media.ResolveError as e:
        raise JobFailed(f"Could not probe the input: {e}", "PROBING")
    if not probe.get("has_video"):
        raise JobFailed("The input has no video stream.", "PROBING")
    if not probe.get("fps"):
        raise JobFailed("The input's frame rate could not be read.", "PROBING")
    if (probe.get("duration") or 0) <= 0:
        raise JobFailed("The input's duration could not be read (ffprobe reported none).",
                        "PROBING")
    src_fps: Fraction = probe["fps"]
    job.log(f"Source: {media.describe_source(probe)}; duration {probe['duration']:.3f}s; "
            f"fps {probe.get('fps_raw')} -> {media.fps_str(src_fps)}")
    if reservation is None:
        est = probe.get("size_bytes") or int((probe.get("bit_rate") or 0) / 8
                                             * (probe.get("duration") or 0))
        reservation = ctx["reservation"] = _reserve_disk(job, tmp_dir, est)

    try:
        rungs = media.resolve_variants(variants_in, opts, probe, segment_length)
    except media.ResolveError as e:
        raise JobFailed(str(e), "PROBING")
    # Highest resolution first: the top rung is the reference for subtitles and ad markers.
    rungs.sort(key=lambda r: (int(r["height"]), int(r.get("video_bitrate") or 0)), reverse=True)
    import advanced_options
    adv = advanced_options.resolve(opts.get("advanced"), "vod")
    for r in rungs:
        r["advanced"] = adv
    audio = media.resolve_audio(opts, probe, variants_in)
    audio["advanced"] = advanced_options_resolve(opts)
    has_audio = bool(probe.get("has_audio"))
    deint = media.should_deinterlace(opts.get("deinterlace", "auto"), probe)
    aspect_mode = opts.get("aspect_mode") or "pad"
    resolved = {
        "source": {k: (str(v) if isinstance(v, Fraction) else v) for k, v in probe.items()},
        "deinterlace": deint, "aspect_mode": aspect_mode, "audio": audio,
        "rungs": [_rung_summary(r) for r in rungs],
    }
    job.log("Resolved parameters: " + json.dumps(resolved["rungs"]))
    job.log(f"Deinterlace: {'yes' if deint else 'no'} (mode {opts.get('deinterlace', 'auto')}, "
            f"source {'interlaced' if probe.get('is_interlaced') else 'progressive' if probe.get('is_interlaced') is False else 'unknown'})")
    job.persist(resolved_json=json.dumps(resolved))

    # Clips (source timeline, exact) --------------------------------------------
    clips = _clips_from_config(cfg.get("clips") or [], src_fps, probe["duration"])
    whole_file = clips is None
    if whole_file:
        clips = [(Fraction(0), Fraction(probe["duration"]).limit_denominator(1000000))]
    clip_durs = [ce - cs for cs, ce in clips]
    total_duration = float(sum(clip_durs))
    joins, acc = [], Fraction(0)
    for d in clip_durs[:-1]:
        acc += d
        joins.append(float(acc))

    # Overlays: times are on the output timeline, so they can only be checked now -------
    burn = None
    if opts.get("overlays"):
        import overlay_assets
        import overlay_graph
        import overlays
        err = overlays.problem(opts["overlays"], "vod", total_duration) or overlay_assets.missing(opts["overlays"])
        if err:
            raise JobFailed(err, "VALIDATION")
        burn = overlay_graph.VodOverlays(overlays.clean(opts["overlays"]), rungs, probe, tmp_dir, total_duration,
                                         full_range=rungs[0].get("color_range") == "pc")
        job.log(f"Overlays: {', '.join(_overlay_summary(o) for o in opts['overlays'])}")

    # ESAM (needed now: cue points force keyframes in the encode) ---------------
    esam_events: list = []
    force_times: list = []
    if cfg.get("esam_enabled") and cfg.get("esam_scc_xml"):
        raw_events = parse_esam_scc_xml(cfg["esam_scc_xml"])
        if raw_events:
            prepared = prepare_esam_events(raw_events, [(float(a), float(b)) for a, b in clips],
                                           src_fps)
            esam_events = (prepared if whole_file else
                           remap_esam_events_for_merged_clips(
                               prepared, [(float(a), float(b)) for a, b in clips]))
            force_times = esam_force_times(esam_events, [], src_fps, total_duration)
            job.log(f"ESAM: {len(esam_events)} event(s); forced cuts at "
                    f"{', '.join(f'{t:.3f}' for t in force_times) or 'none'}")
        else:
            job.log("ESAM enabled but the SCC XML has no usable ResponseSignal", "WARNING")

    # 3. ANALYZING_AUDIO ---------------------------------------------------------
    loudnorm = None
    if has_audio and _truthy(opts.get("loudnorm_enabled")):
        job.set_stage("ANALYZING_AUDIO")
        loudnorm = _loudnorm_analysis(job, input_url, clips, whole_file, opts)

    # 4. TRANSCODING -------------------------------------------------------------
    job.set_stage("TRANSCODING")
    clip_dir = os.path.join(tmp_dir, "clips")
    os.makedirs(clip_dir, exist_ok=True)
    audio_bitrates = sorted({int(r.get("audio_bitrate") or 128000) for r in rungs}, reverse=True) \
        if has_audio else []
    audio_codec = (rungs[0].get("audio_codec") or "aac") if has_audio else None
    per_rung_clips, per_audio_clips = _transcode_clips(
        job, input_url, clips, whole_file, rungs, cfg, deint, aspect_mode, audio,
        audio_bitrates, audio_codec, loudnorm, force_times, clip_dir, src_fps, burn)

    # 5. MERGING -----------------------------------------------------------------
    job.set_stage("MERGING")
    merged_video, merged_audio = _merge(job, per_rung_clips, per_audio_clips, clip_dir,
                                        [float(d) for d in clip_durs])

    def audio_for(r):
        return merged_audio.get(int(r.get("audio_bitrate") or 128000)) if has_audio else None

    if output_type == "MP4":
        _package_mp4(job, rungs, merged_video, audio_for, output_dir, master_name)
        job.set_stage("VALIDATING_OUTPUT")
        _validate_mp4(job, output_dir, master_name, rungs, total_duration)
        _finish_destination(job, cfg, dest, output_dir)
        return reservation

    # 6. PACKAGING_HLS -------------------------------------------------------------
    job.set_stage("PACKAGING_HLS")
    seg_times = _segment_times(clips, rungs[0], segment_length, force_times, whole_file,
                               total_duration)
    job.log(f"{len(seg_times)} segment cut time(s) computed")
    budget = _cpu_budget()
    for i, r in enumerate(rungs):
        job.raise_if_cancelled()
        with budget.acquire(PACKAGING_CORES, should_abort=job.should_stop):
            if is_av1(r.get("video_codec", "")):
                cmd = _fmp4_segment_cmd(merged_video[r["name"]], audio_for(r), r, segment_length,
                                        run_tag=job.job_id[:8])
                job.run_ffmpeg(cmd, f"Package {r['name']} (fMP4)", cwd=output_dir)
            else:
                cmd = _ts_segment_cmd(merged_video[r["name"]], audio_for(r), r["name"],
                                      output_dir, seg_times, run_tag=job.job_id[:8])
                job.run_ffmpeg(cmd, f"Package {r['name']}")
                if _normalize_variant_playlist(os.path.join(output_dir, f"variant_{r['name']}.m3u8"),
                                               fix_first=True) is None:
                    raise JobFailed(f"Packaging produced no segments for {r['name']}", "PACKAGING_HLS")
        job.advance((i + 1) / len(rungs))

    scte_pid = None
    if _truthy(opts.get("scte35_pid_in_pmt", True)):
        from ts_pmt import declare_in_segments, parse_pid
        try:
            scte_pid = parse_pid(opts.get("scte35_pid"))
        except ValueError as e:
            raise JobFailed(str(e), "PACKAGING_HLS")
        ts_files = sorted(Path(output_dir).glob("segment_*.ts"))
        if ts_files:
            counts = declare_in_segments(ts_files, scte_pid, log=logging.getLogger("ts_pmt"))
            job.log(f"SCTE-35 PID {scte_pid:#x} declared in the PMT: {counts}")
        else:
            scte_pid = None

    top = rungs[0]
    top_playlist = Path(output_dir) / f"variant_{top['name']}.m3u8"
    _, video_segments, _ = parse_variant_segments(top_playlist)
    top_is_av1 = is_av1(top.get("video_codec", ""))
    mpegts_base = 0 if top_is_av1 else 126000
    if video_segments and not top_is_av1:
        mpegts_base = _first_pts_90k(os.path.join(output_dir, video_segments[0][2]))
    job.log(f"Subtitle MPEGTS base = {mpegts_base}")

    # 7. SUBTITLES -----------------------------------------------------------------
    sub_lang = (cfg.get("subtitle_language") or "en").strip() or "en"
    sub_playlist = None
    if sub_url:
        job.set_stage("SUBTITLES")
        vtt_tmp = os.path.join(tmp_dir, f"source_{sub_lang}.vtt")
        if not convert_subtitle_to_vtt(s.ffmpeg_path, sub_url, vtt_tmp):
            raise JobFailed("The subtitle file could not be converted to WebVTT.", "SUBTITLES")
        cues = parse_vtt_cues(Path(vtt_tmp))
        merged = build_merged_timeline_cues(
            cues, [] if whole_file else [(float(a), float(b)) for a, b in clips])
        merged = merge_contiguous_cues(merged)
        sub_playlist = segment_vtt_for_hls(merged, video_segments, output_dir, sub_lang,
                                           name_tag=job.job_id[:8],
                                           mpegts_base_90k=mpegts_base)
        if not sub_playlist:
            raise JobFailed("Subtitle segmentation produced no playlist.", "SUBTITLES")
        job.log(f"Subtitles: {len(merged)} cue(s) in {len(video_segments)} segment(s)")

    # 8. MANIFEST ------------------------------------------------------------------
    job.set_stage("MANIFEST")
    _write_master_playlist(job, os.path.join(output_dir, f"{master_name}.m3u8"), rungs,
                           merged_video, output_dir, sub_lang if sub_playlist else None, has_audio)

    # 9. THUMBNAILS ----------------------------------------------------------------
    thumbs = _truthy(opts.get("thumbnails_enabled"))
    if thumbs:
        job.set_stage("THUMBNAILS")
        tdir = os.path.join(output_dir, "thumbnails")
        os.makedirs(tdir, exist_ok=True)
        with budget.acquire(THUMBNAIL_CORES, should_abort=job.should_stop):
            job.run_ffmpeg([s.ffmpeg_path, "-y", "-hide_banner", "-i", merged_video[top["name"]],
                            "-vf", "fps=1/10,scale=320:-2", "-q:v", "5",
                            os.path.join(tdir, "thumb_%04d.jpg")], "Thumbnails")

    # 10. AD_MARKERS ----------------------------------------------------------------
    if esam_events:
        job.set_stage("AD_MARKERS")
        cnt = process_esam_on_output(output_dir, esam_events, sub_playlist,
                                     mcc_xml=cfg.get("esam_mcc_xml"),
                                     video_segments=video_segments)
        job.log(f"Injected {cnt} ESAM marker line(s)")

    # 11. VALIDATING_OUTPUT ----------------------------------------------------------
    job.set_stage("VALIDATING_OUTPUT")
    from package_validator import PackageInvalid, validate_package
    try:
        summary = validate_package(output_dir, f"{master_name}.m3u8", [r["name"] for r in rungs],
                                   expected_duration=total_duration, hls_time=segment_length,
                                   expect_thumbnails=thumbs, scte35_pid=scte_pid)
    except PackageInvalid as e:
        raise JobFailed(str(e), "VALIDATING_OUTPUT")
    job.log("Package validated: " + json.dumps(summary["renditions"]))

    _finish_destination(job, cfg, dest, output_dir)
    return reservation


def _finish_destination(job: VodJob, cfg: dict, dest: str, output_dir: str) -> None:
    job.raise_if_cancelled()
    if dest == "S3":
        job.set_stage("UPLOADING")
        bucket, prefix = effective_s3_location(cfg, job.name)
        files = sum(len(f) for _, _, f in os.walk(output_dir)) or 1
        done = {"n": 0}

        def log(msg):
            job.log(msg)
            if msg.startswith("S3 publish:"):
                done["n"] += 1
                job.advance(done["n"] / 3)
        res = publish_vod_package(output_dir, bucket, prefix, build_s3_client(),
                                  threads=get_settings().s3_upload_threads,
                                  should_cancel=job.should_stop, log=log)
        job.log(f"S3 upload complete: {res['uploaded']} object(s) of {files} file(s)")
    else:
        target = (cfg.get("local_path") or "").strip()
        if target:
            _move_into(output_dir, target)
            job.log(f"Package written to {target}")
    job.set_stage("CLEANUP")


def _move_into(src: str, dest: str) -> None:
    """Move the finished package into the LOCAL destination (replacing same-named files).
    Built in the work directory first, so a cancelled or failed job leaves nothing
    half-written at the destination."""
    os.makedirs(dest, exist_ok=True)
    for name in os.listdir(src):
        target = os.path.join(dest, name)
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        elif os.path.exists(target):
            os.remove(target)
        shutil.move(os.path.join(src, name), target)


def retry_upload(job_id: str, cfg: dict, retained_path: str, update: Callable) -> None:
    """Publish a package kept after a failed upload (runs in its own thread: it must not wait
    behind queued encodes while it reports UPLOADING). Returns False when the job is already
    registered (a double click)."""
    with _jobs_lock:
        if job_id in _jobs:
            return False
        job = VodJob(job_id, cfg, update)
        _jobs[job_id] = job
    job.status = "RUNNING"
    job.stage = "UPLOADING"
    job.progress = 90
    job.persist(status="RUNNING", stage="UPLOADING", progress_pct=90, error_message=None,
                error_stage=None, completed_at=None)

    def work():
        try:
            bucket, prefix = effective_s3_location(cfg, job.name)
            publish_vod_package(retained_path, bucket, prefix, build_s3_client(),
                                threads=get_settings().s3_upload_threads,
                                should_cancel=job.should_stop, log=job.log)
            shutil.rmtree(retained_path, ignore_errors=True)
            job.log("Retry upload complete")
            job.persist(status="COMPLETED", stage="DONE", progress_pct=100,
                        completed_at=datetime.utcnow(), retained_path=None)
        except Exception as e:
            # Cancelled or not, the package is still kept: the job stays retryable.
            job.log(f"Retry upload failed: {e}", "ERROR")
            job.persist(status="FAILED", error_stage="UPLOADING", completed_at=datetime.utcnow(),
                        error_message=scrub_secrets(
                            f"{'Upload cancelled.' if job.cancelled else e}\n"
                            f"The package is still kept; you can retry again."))
        finally:
            _forget(job)
    threading.Thread(target=work, name=f"retry-{job_id[:8]}", daemon=True).start()
    return True


# ----------------------------------------------------------------------------
# Helpers: resources
# ----------------------------------------------------------------------------
def _cpu_budget():
    import cpu_budget
    s = get_settings()
    return cpu_budget.get_shared_budget(configured_budget=s.cpu_budget or None,
                                        slot_dir=str(s.cpu_slot_dir))


def _reserve_disk(job: VodJob, tmp_dir: str, source_bytes: int):
    import disk_budget
    s = get_settings()
    need = int(max(0, source_bytes) * s.disk_space_factor)
    try:
        return disk_budget.reserve(s.work_dir, tmp_dir, need, label=job.job_id, log=job.log,
                                   should_abort=job.should_stop,
                                   max_wait_seconds=s.disk_wait_seconds,
                                   min_free_bytes=s.min_free_disk_gb * 1024 ** 3)
    except disk_budget.DiskWaitCancelled:
        raise Cancelled("cancelled while waiting for disk space")
    except disk_budget.DiskSpaceError as e:
        raise JobFailed(str(e), "FETCHING_INPUT")


def _truthy(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _rung_summary(r: dict) -> dict:
    return {"name": r["name"], "width": r["width"], "height": r["height"],
            "fps": media.fps_str(r["fps"]), "gop_frames": r["gop_frames"],
            "codec": r.get("video_codec", "libx264"), "rate_control": r.get("rate_control", "cbr"),
            "bitrate": r.get("video_bitrate"), "crf": r.get("crf"),
            "pix_fmt": r["pix_fmt"], "color_range": r["color_range"],
            "color_tags": list(r["color_tags"]) if r.get("color_tags") else None,
            "audio_bitrate": r.get("audio_bitrate")}


# ----------------------------------------------------------------------------
# Helpers: clips
# ----------------------------------------------------------------------------
def _clips_from_config(clips: list, fps: Fraction, duration: float):
    """[(start, end)] exact source seconds in playback order, or None for the whole file.
    Invalid timecodes fail the job (they used to be skipped silently)."""
    if not clips:
        return None
    out = []
    for i, c in enumerate(clips):
        try:
            s = time_utils.timecode_to_seconds(c["start_timecode"], fps)
            e = time_utils.timecode_to_seconds(c["end_timecode"], fps)
        except (KeyError, ValueError) as ex:
            raise JobFailed(f"Clip {i + 1}: {ex}", "VALIDATION")
        if e <= s:
            raise JobFailed(f"Clip {i + 1}: the end timecode is not after the start", "VALIDATION")
        if duration and float(s) >= duration:
            raise JobFailed(f"Clip {i + 1}: starts at {float(s):.3f}s, after the end of the "
                            f"input ({duration:.3f}s)", "VALIDATION")
        out.append((s, e))
    return out


def _segment_times(clips, ref: dict, segment_length: float, force_times: list,
                   whole_file: bool, total: float) -> List[float]:
    """Exact cut times on the output timeline: each clip join, each clip's segment grid
    (aligned to the source-absolute grid, as the forced keyframes are), and each ESAM
    force time. Deduplicated within half a frame."""
    fps = ref["fps"]
    seg_frames = max(1, int(round(segment_length * float(fps))))
    times = []
    cum = Fraction(0)
    for cs, ce in clips:
        d = ce - cs
        start_frame = int(round(cs * fps))
        off = (seg_frames - start_frame % seg_frames) % seg_frames
        if cum > 0:
            times.append(cum)
        k = off if off else seg_frames
        while Fraction(k) / fps < d - Fraction(1, 1000):
            times.append(cum + Fraction(k) / fps)
            k += seg_frames
        cum += d
    times = sorted({round(float(t), 6) for t in times} | {round(t, 6) for t in force_times})
    out = []
    half = 0.5 / float(fps)
    for t in times:
        if 0 < t < total - half and (not out or t - out[-1] > half):
            out.append(t)
    return out


def _keyframe_expr(r: dict, clip_start: Fraction, clip_offset: float, clip_dur: float,
                   segment_length: float, force_times: list) -> str:
    """-force_key_frames expression on the rung's own frame numbers (n restarts at 0 in
    every clip): the GOP grid and the segment grid, both aligned to the source-absolute
    grid, plus every ESAM/force time inside the clip (AI-Transcoder: GOP grid +
    -scte35_cue_points)."""
    fps = r["fps"]
    terms = []
    start_frame = int(round(clip_start * fps))
    for grid in sorted({r["gop_frames"], max(1, int(round(segment_length * float(fps))))}):
        off = (grid - start_frame % grid) % grid
        terms.append(f"eq(mod(n+{(grid - off) % grid},{grid}),0)")
    for t in force_times:
        rel = t - clip_offset
        if 0.1 < rel < clip_dur - 0.5 / float(fps):
            terms.append(f"eq(n,{math.ceil(rel * float(fps) - 1e-6)})")
    return "expr:" + "+".join(terms)


# ----------------------------------------------------------------------------
# Helpers: encode
# ----------------------------------------------------------------------------
def _rate_control_args(r: dict) -> Tuple[List[str], str]:
    """(ffmpeg args, x26x-params fragment) for the rung's rate control."""
    mode = (r.get("rate_control") or "cbr").lower()
    br = int(r.get("video_bitrate") or 0)
    maxrate = int(r.get("maxrate") or 0) or br
    bufsize = int(r.get("bufsize") or 0) or 2 * maxrate
    codec = r.get("video_codec", "libx264")
    if mode == "crf":
        crf = r.get("crf")
        if crf in (None, ""):
            raise JobFailed(f"Rung {r['name']}: CRF mode needs a CRF value", "VALIDATION")
        params = []
        if maxrate:
            params = [f"vbv-maxrate={maxrate // 1000}", f"vbv-bufsize={bufsize // 1000}"]
        return ["-crf", str(crf)], ":".join(params)
    if not br:
        raise JobFailed(f"Rung {r['name']}: a video bitrate is required", "VALIDATION")
    if codec == "libx264":
        params = ["nal-hrd=cbr", f"vbv-maxrate={maxrate // 1000}", f"vbv-bufsize={bufsize // 1000}"]
    else:   # libx265
        params = [f"vbv-maxrate={maxrate // 1000}", f"vbv-bufsize={bufsize // 1000}", "hrd=1",
                  "strict-cbr=1"]
    return ["-b:v", str(br)], ":".join(params)


_SAFE_PARAMS = re.compile(r"^[A-Za-z0-9_=:.,+\-/]*$")


def _video_output_args(r: dict, preset: str, kf_expr: str, frames: Optional[int]) -> List[str]:
    codec = r.get("video_codec", "libx264")
    args: List[str] = ["-an", "-dn", "-sn"]
    if is_av1(codec):
        args += av1_video_args(codec, None, int(r.get("video_bitrate") or 2000000),
                               r["gop_frames"], r.get("av1_preset"))
    else:
        rc_args, rc_params = _rate_control_args(r)
        gop = r["gop_frames"]
        import advanced_options as ao
        # Job-level advanced settings, with a rendition's own rc_lookahead / bframes on top.
        adv = dict(r.get("advanced") or ao.resolve({}, "vod"))
        if r.get("rc_lookahead") not in (None, ""):
            adv["rc_lookahead"] = int(r["rc_lookahead"])
        if r.get("bframes") not in (None, ""):
            adv["bframes"] = int(r["bframes"])
        x = ao.x26x_params(adv, codec)
        base = x[:2] + [f"ref={int(r.get('reference_frames') or 4)}", rc_params] + ao.gop_params(adv, gop) \
            + ["repeat-headers=1"] + x[2:]
        level = r.get("level")
        if level not in (None, "", "auto"):
            base.append(f"level={level}" if codec == "libx264" else f"level-idc={level}")
        extra = (r.get("extra_params") or "").strip().strip(":")
        if extra:
            if not _SAFE_PARAMS.match(extra):
                raise JobFailed(f"Rung {r['name']}: extra encoder params contain characters "
                                f"that are not allowed", "VALIDATION")
            base.append(extra)
        params = ":".join(p for p in base if p)
        prof = r.get("profile")
        if "10" in r["pix_fmt"] and str(prof or "").lower() in ("main", "high", "baseline"):
            prof = "main10" if codec == "libx265" else "high10"   # follow-source 10-bit input
        r = dict(r, profile=prof)
        if codec == "libx265":
            args += ["-tag:v", "hvc1", "-c:v", "libx265", "-x265-params", params]
            prof = r.get("profile")
            if prof not in (None, "", "auto"):
                args += ["-profile:v", str(prof)]
        else:
            args += ["-c:v", codec]
            if codec == "libx264":
                args += ["-x264-params", params]
                prof = r.get("profile")
                if prof not in (None, "", "auto"):
                    args += ["-profile:v", str(prof)]
        args += rc_args + ["-a53cc", "0", "-preset", str(r.get("preset") or preset)]
        args += ao.tune_args(adv)
    threads = int(r.get("threads") or 0)
    if threads > 0:
        args += ["-threads:v", str(threads)]
    args += ["-pix_fmt", r["pix_fmt"], "-color_range", r["color_range"]]
    if r.get("color_tags"):
        prim, trc, spc = r["color_tags"]
        if prim:
            args += ["-color_primaries", prim]
        if trc:
            args += ["-color_trc", trc]
        if spc:
            args += ["-colorspace", spc]
    args += ["-force_key_frames", kf_expr, "-avoid_negative_ts", "make_zero"]
    if frames:
        args += ["-frames:v", str(frames)]
    return args


def _rung_cost(r: dict) -> int:
    t = int(r.get("threads") or 0)
    if t <= 0:
        px = int(r["width"]) * int(r["height"])
        t = 8 if px >= 1920 * 1080 else 4 if px >= 1280 * 720 else 2
    return max(1, t)


def _video_clip_cmd(job: VodJob, input_url: str, idx: int, clip, whole_file: bool, rungs,
                    cfg, deint: bool, aspect_mode: str, force_times, clip_offset: float,
                    clip_dir: str, src_fps: Fraction, burn=None) -> Tuple[List[str], Dict[str, str]]:
    s = get_settings()
    cs, ce = clip
    cut = media.clip_cut_args(cs, ce, src_fps, "video")
    cmd = [s.ffmpeg_path, "-y", "-hide_banner", "-nostdin", "-thread_queue_size", "1024"]
    if not whole_file:
        cmd += ["-ss", cut["ss"], "-t", cut["t"]]
    cmd += ["-i", input_url]
    n = len(rungs)
    shared_deint = deint      # one yadif before the split (every rung deinterlaces)
    head = f"[0:v]{media.YADIF + ',' if shared_deint else ''}split={n}" + \
        "".join(f"[v{i}]" for i in range(n))
    chains = [head]
    show = burn.visible(clip_offset, float(ce - cs)) if burn else []
    for i, r in enumerate(rungs):
        chains.append(f"[v{i}]{media.filter_for_rung(r, aspect_mode)}[{'vr' if show else 'vo'}{i}]")
    if show:
        args, index = burn.inputs(show, first_input=1)
        cmd += args
        chains += burn.chains(rungs, show, index, clip_offset)
    cmd += ["-filter_complex", ";".join(chains)]
    paths = {}
    clip_dur = float(ce - cs)
    preset = cfg.get("preset") or "medium"
    for i, r in enumerate(rungs):
        out = os.path.join(clip_dir, f"clip_{idx:03d}_{r['name']}.mp4")
        paths[r["name"]] = out
        frames = None
        if not whole_file and cut["frames"]:
            frames = max(1, int(round(Fraction(cut["frames"]) / src_fps * r["fps"])))
        kf = _keyframe_expr(r, cs, clip_offset, clip_dur, float(cfg.get("segment_length") or 6),
                            force_times)
        cmd += ["-map", f"[vo{i}]"] + _video_output_args(r, preset, kf, frames) + [out]
    return cmd, paths


def _audio_clip_cmd(input_url: str, idx: int, clip, whole_file: bool, bitrates: List[int],
                    codec: str, audio: dict, loudnorm: Optional[str], clip_dir: str,
                    src_fps: Fraction) -> Tuple[List[str], Dict[int, str]]:
    s = get_settings()
    cs, ce = clip
    cut = media.clip_cut_args(cs, ce, src_fps, "audio")
    cmd = [s.ffmpeg_path, "-y", "-hide_banner", "-nostdin"]
    if not whole_file:
        cmd += ["-ss", cut["ss"], "-t", cut["t"]]
    cmd += ["-i", input_url]
    paths = {}
    for br in bitrates:
        out = os.path.join(clip_dir, f"clip_{idx:03d}_audio_{br // 1000}k.mp4")
        paths[br] = out
        cmd += ["-map", "0:a:0", "-vn", "-sn", "-dn"]
        import advanced_options as ao
        af = ao.audio_filters(audio.get("advanced") or {}, loudnorm=bool(loudnorm)) + ([loudnorm] if loudnorm else [])
        if af:
            cmd += ["-af", ",".join(af)]
        if (audio.get("advanced") or {}).get("audio_language"):
            cmd += ["-metadata:s:a:0", f"language={audio['advanced']['audio_language']}"]
        cmd += ["-c:a", codec or "aac"]
        if audio.get("sample_rate"):
            cmd += ["-ar", str(audio["sample_rate"])]
        if audio.get("channels"):
            cmd += ["-ac", str(audio["channels"])]
        cmd += ["-b:a", str(br), "-avoid_negative_ts", "make_zero", out]
    return cmd, paths


def _transcode_clips(job, input_url, clips, whole_file, rungs, cfg, deint, aspect_mode, audio,
                     audio_bitrates, audio_codec, loudnorm, force_times, clip_dir, src_fps, burn=None):
    """Encode every clip (one video command per clip, all rungs via split; one audio command
    per clip, one output per distinct bitrate) in parallel under the CPU budget: video
    before audio, longest clip first. The first failure stops the rest."""
    budget = _cpu_budget()
    offsets, acc = [], Fraction(0)
    for cs, ce in clips:
        offsets.append(float(acc))
        acc += ce - cs
    total = float(acc) or 1.0
    cost = sum(_rung_cost(r) for r in rungs)
    if burn:
        cost += math.ceil(len(rungs) * burn.share())
    video_cost = budget.clamp(media.ceil_div(cost, 2))
    tasks = []
    for idx, clip in enumerate(clips):
        dur = float(clip[1] - clip[0])
        cmd, vpaths = _video_clip_cmd(job, input_url, idx, clip, whole_file, rungs, cfg, deint,
                                      aspect_mode, force_times, offsets[idx], clip_dir, src_fps, burn)
        tasks.append(("video", idx, dur, video_cost, cmd, vpaths))
        if audio_bitrates:
            acmd, apaths = _audio_clip_cmd(input_url, idx, clip, whole_file, audio_bitrates,
                                           audio_codec, audio, loudnorm, clip_dir, src_fps)
            tasks.append(("audio", idx, dur, AUDIO_CORES, acmd, apaths))
    tasks.sort(key=lambda t: (t[0] != "video", -t[2]))
    job.log(f"Transcoding {len(clips)} clip(s): {len(tasks)} task(s), video cost "
            f"{video_cost} core(s) of a {budget.budget}-core budget")

    progress = {i: 0.0 for i in range(len(clips))}
    plock = threading.Lock()

    def report(idx, frac):
        with plock:
            progress[idx] = max(progress[idx], frac)
            done = sum(progress[i] * float(clips[i][1] - clips[i][0]) for i in progress)
        job.advance(done / total)

    def run(task):
        kind, idx, dur, cost, cmd, paths = task
        lease = budget.acquire(cost, should_abort=job.should_stop)
        try:
            label = f"Encode clip {idx + 1}/{len(clips)} {kind}"
            job.run_ffmpeg(cmd, label, expected_seconds=dur,
                           on_progress=(lambda f, i=idx: report(i, f)) if kind == "video" else None)
            if kind == "video":
                report(idx, 1.0)
        finally:
            lease.release()
        return task

    import cpu_budget
    errors = []
    # Never more threads than can hold cores at once (each waits on the budget anyway).
    workers = max(1, min(len(tasks), budget.budget, 16))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="clip") as pool:
        futures = [pool.submit(run, t) for t in tasks]
        for fut in futures:
            try:
                fut.result()
            except (Cancelled, cpu_budget.BudgetAcquireAborted) as e:
                errors.append(e)
            except Exception as e:
                errors.append(e)
                job.abort_event.set()      # stop the sibling encodes
    job.abort_event.clear()
    job.raise_if_cancelled()
    real = [e for e in errors if not isinstance(e, (Cancelled, cpu_budget.BudgetAcquireAborted))]
    if real:
        raise real[0]

    per_rung = {r["name"]: [] for r in rungs}
    per_audio = {br: [] for br in audio_bitrates}
    for kind, idx, _d, _c, _cmd, paths in sorted(tasks, key=lambda t: t[1]):
        for k, p in paths.items():
            if not os.path.exists(p) or os.path.getsize(p) == 0:
                raise JobFailed(f"Clip {idx + 1} produced no {kind} output ({os.path.basename(p)})",
                                "TRANSCODING")
            (per_rung if kind == "video" else per_audio)[k].append(p)
    return per_rung, per_audio


def _loudnorm_analysis(job: VodJob, input_url, clips, whole_file, opts) -> Optional[str]:
    """Pass 1 of EBU R128 loudnorm over the span the job uses. Returns the pass-2 filter,
    or None when the analysis fails (normalisation is then skipped, as AI-Transcoder)."""
    s = get_settings()
    i_t = float(opts.get("loudnorm_i", -23.0))
    lra_t = float(opts.get("loudnorm_lra", 7.0))
    tp_t = float(opts.get("loudnorm_tp", -2.0))
    cmd = [s.ffmpeg_path, "-y", "-hide_banner", "-nostdin"]
    if not whole_file:
        start = min(c[0] for c in clips)
        end = max(c[1] for c in clips)
        cmd += ["-ss", f"{float(start):.6f}", "-t", f"{float(end - start):.6f}"]
    cmd += ["-i", input_url, "-vn", "-af",
            f"loudnorm=I={i_t}:LRA={lra_t}:TP={tp_t}:print_format=json", "-f", "null", "-"]
    try:
        with _cpu_budget().acquire(LOUDNORM_CORES, should_abort=job.should_stop):
            out = job.run_ffmpeg(cmd, "Loudnorm analysis")
        m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", out, re.S)
        data = json.loads(m.group(0)) if m else None
    except Cancelled:
        raise
    except Exception as e:
        job.log(f"Loudnorm analysis failed ({e}); continuing without normalisation", "WARNING")
        return None
    if not data:
        job.log("Loudnorm analysis printed no measurement; continuing without it", "WARNING")
        return None
    job.log(f"Loudnorm measured: I={data['input_i']} LRA={data['input_lra']} "
            f"TP={data['input_tp']} offset={data['target_offset']}")
    return (f"loudnorm=I={i_t}:LRA={lra_t}:TP={tp_t}:measured_I={data['input_i']}:"
            f"measured_LRA={data['input_lra']}:measured_TP={data['input_tp']}:"
            f"measured_thresh={data['input_thresh']}:offset={data['target_offset']}:"
            f"linear=true:print_format=summary")


def _merge(job: VodJob, per_rung: Dict[str, List[str]], per_audio: Dict[int, List[str]],
           clip_dir: str, clip_durations: Optional[List[float]] = None):
    s = get_settings()
    merged_video, merged_audio = {}, {}
    items = [("video", k, v) for k, v in per_rung.items()] + \
            [("audio", k, v) for k, v in per_audio.items()]
    for i, (kind, key, paths) in enumerate(items):
        job.raise_if_cancelled()
        if len(paths) == 1:
            result = paths[0]
        else:
            tag = key if kind == "video" else f"audio_{key // 1000}k"
            lst = os.path.join(clip_dir, f"concat_{tag}.txt")
            with open(lst, "w") as f:
                f.write("ffconcat version 1.0\n")
                for n, p in enumerate(paths):
                    f.write(f"file '{os.path.abspath(p)}'\n")
                    # AAC works in 1024-sample frames, so each audio clip runs ~21 ms past its
                    # video; without an outpoint that excess added up at every join and the
                    # audio drifted later and later. The outpoint ends each clip exactly.
                    if kind == "audio" and clip_durations and n < len(clip_durations) - 1:
                        f.write(f"outpoint {clip_durations[n]:.6f}\n")
            result = os.path.join(clip_dir, f"merged_{tag}.mp4")
            job.run_ffmpeg([s.ffmpeg_path, "-y", "-hide_banner", "-nostdin", "-f", "concat",
                            "-safe", "0", "-i", lst, "-c", "copy", "-avoid_negative_ts",
                            "make_zero", result], f"Merge {tag}")
        (merged_video if kind == "video" else merged_audio)[key] = result
        job.advance((i + 1) / max(1, len(items)))
    return merged_video, merged_audio


# ----------------------------------------------------------------------------
# Helpers: packaging
# ----------------------------------------------------------------------------
def _ts_segment_cmd(video: str, audio: Optional[str], name: str, output_dir: str,
                    seg_times: List[float], run_tag: str = "") -> List[str]:
    """Segment a merged rung at EXACT times with -c copy (stock-FFmpeg equivalent of
    AI-Transcoder's -hls_force_times)."""
    s = get_settings()
    cmd = [s.ffmpeg_path, "-y", "-hide_banner", "-nostdin", "-i", video]
    if audio:
        cmd += ["-i", audio, "-map", "0:v:0", "-c:v", "copy", "-map", "1:a:0", "-c:a", "copy"]
    else:
        cmd += ["-map", "0:v:0", "-c:v", "copy", "-an"]
    cmd += ["-dn", "-sn", "-f", "segment"]
    if seg_times:
        cmd += ["-segment_times", ",".join(f"{t:.6f}" for t in seg_times)]
    else:
        cmd += ["-segment_time", "86400"]
    cmd += ["-segment_time_delta", "0.05", "-segment_format", "mpegts",
            "-segment_list", os.path.join(output_dir, f"variant_{name}.m3u8"),
            "-segment_list_type", "m3u8", "-segment_start_number", "1",
            "-break_non_keyframes", "0", os.path.join(output_dir, f"segment_{name}{'_' + run_tag if run_tag else ''}_%05d.ts")]
    return cmd


def _fmp4_segment_cmd(video: str, audio: Optional[str], r: dict, segment_length: float,
                      run_tag: str = "") -> List[str]:
    """AV1 → fragmented MP4 via the HLS muxer, run with cwd=output_dir and bare names (see
    the Windows note in the git history). AV1 cannot be carried in MPEG-TS."""
    s = get_settings()
    name = r["name"]
    # Segment names carry the job's run tag: a re-publish to the same S3 folder never
    # overwrites the segments the live playlists still point to (old ones are removed only
    # after the new master is up).
    tag = f"_{run_tag}" if run_tag else ""
    ext = "mp4" if str(r.get("av1_segment_ext", "m4s")).lstrip(".").lower() == "mp4" else "m4s"
    seg_dur = r["gop_frames"] / float(r["fps"])
    seg_dur = max(seg_dur, segment_length) if abs(seg_dur - segment_length) > 0.5 else seg_dur
    cmd = [s.ffmpeg_path, "-y", "-hide_banner", "-nostdin", "-i", video]
    if audio:
        cmd += ["-i", audio, "-map", "0:v:0", "-map", "1:a:0", "-c", "copy"]
    else:
        cmd += ["-map", "0:v:0", "-c", "copy", "-an"]
    cmd += ["-f", "hls", "-hls_time", f"{seg_dur:.3f}", "-hls_playlist_type", "vod",
            "-hls_list_size", "0", "-hls_segment_type", "fmp4",
            "-hls_fmp4_init_filename", f"init_{name}{tag}.mp4",
            "-hls_segment_filename", f"segment_{name}{tag}_%05d.{ext}",
            "-hls_flags", "independent_segments", "-start_number", "1", f"variant_{name}.m3u8"]
    return cmd


def _normalize_variant_playlist(playlist_path: str, fix_first: bool = False) -> Optional[list]:
    """Rewrite a segment-muxer playlist with proper HLS headers and basename URIs.

    With `fix_first`, the first EXTINF is recomputed from the first video PTS of segments 1
    and 2: the segment muxer counts the first segment from the stream's start DTS, which
    adds the B-frame delay (2 frames) to it and shifts every later segment's start time
    used for subtitles and ad markers."""
    p = Path(playlist_path)
    if not p.exists():
        return None
    raw = p.read_text(encoding="utf-8").splitlines()
    pairs = []
    i = 0
    while i < len(raw):
        ln = raw[i].strip()
        if ln.startswith("#EXTINF:"):
            try:
                dur = float(ln.split(":", 1)[1].split(",", 1)[0])
            except (ValueError, IndexError):
                dur = 0.0
            if i + 1 < len(raw) and raw[i + 1].strip():
                pairs.append((dur, os.path.basename(raw[i + 1].strip())))
            i += 2
        else:
            i += 1
    if not pairs:
        return None
    if fix_first and len(pairs) >= 2:
        p1 = _first_pts_90k(str(p.parent / pairs[0][1]), default=None)
        p2 = _first_pts_90k(str(p.parent / pairs[1][1]), default=None)
        if p1 is not None and p2 is not None:
            true1 = (p2 - p1) / 90000.0
            if 0 < true1 and abs(true1 - pairs[0][0]) < 0.5:
                pairs[0] = (true1, pairs[0][1])
    target = max(1, math.ceil(round(max(d for d, _ in pairs), 3)))
    out = ["#EXTM3U\n", "#EXT-X-VERSION:6\n", f"#EXT-X-TARGETDURATION:{target}\n",
           "#EXT-X-MEDIA-SEQUENCE:1\n", "#EXT-X-PLAYLIST-TYPE:VOD\n",
           "#EXT-X-INDEPENDENT-SEGMENTS\n"]
    for dur, fname in pairs:
        out.append(f"#EXTINF:{dur:.6f},\n{fname}\n")
    out.append("#EXT-X-ENDLIST\n")
    p.write_text("".join(out), encoding="utf-8")
    return pairs


def _first_pts_90k(segment_path: str, default: Optional[int] = 126000) -> Optional[int]:
    s = get_settings()
    import subprocess
    try:
        r = subprocess.run([s.ffprobe_path, "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "packet=pts_time", "-of", "csv=p=0",
                            "-read_intervals", "%+#1", segment_path],
                           capture_output=True, text=True, timeout=30)
        for line in r.stdout.splitlines():
            line = line.strip().strip(",")
            if line:
                return int(round(float(line) * 90000))
    except Exception:
        pass
    return default


def _measured_bandwidth(playlist: Path) -> Tuple[int, int]:
    """(BANDWIDTH, AVERAGE-BANDWIDTH) measured from the real segments: peak segment
    bitrate x 1.1, and total bits / total duration (AI-Transcoder)."""
    try:
        _, segs, _ = parse_variant_segments(playlist)
    except OSError:
        return 0, 0
    rates, bits, dur = [], 0, 0.0
    init_bits = 0
    for line in playlist.read_text(encoding="utf-8").splitlines():
        m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', line)
        if m and (playlist.parent / m.group(1)).exists():
            init_bits = (playlist.parent / m.group(1)).stat().st_size * 8
    for start, end, fname, _l in segs:
        f = playlist.parent / fname
        if not f.exists():
            continue
        b = f.stat().st_size * 8
        d = end - start
        bits += b
        if d > 0:
            rates.append(b / d)
            dur += d
    if not rates:
        return 0, 0
    return int(max(rates) * 1.1), int((bits + init_bits) / dur) if dur > 0 else 0


def _codecs_for(r: dict, merged_video: str, has_audio: bool) -> Optional[str]:
    codec = r.get("video_codec", "libx264")
    if is_av1(codec):
        v = av1_codecs_string(r["height"]).split(",")[0]
        if "10" in r.get("pix_fmt", ""):
            v = v.rsplit(".", 1)[0] + ".10"
    else:
        info = ffmpeg_runner.probe_json(["-select_streams", "v:0", "-show_entries",
                                         "stream=profile,level,codec_name", "-of", "json",
                                         merged_video])
        st = (info.get("streams") or [{}])[0]
        if not st:
            return None
        if st.get("codec_name") == "hevc":
            v = media.hevc_codecs_string(st.get("profile"), st.get("level"))
        else:
            v = media.h264_codecs_string(st.get("profile"), st.get("level"))
    return f"{v},mp4a.40.2" if has_audio else v


def _write_master_playlist(job: VodJob, master_path: str, rungs: List[dict],
                           merged_video: Dict[str, str], output_dir: str,
                           sub_lang: Optional[str], has_audio: bool) -> None:
    lines = ["#EXTM3U\n", "#EXT-X-VERSION:6\n", "#EXT-X-INDEPENDENT-SEGMENTS\n"]
    if sub_lang:
        lines.append(f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{language_name(sub_lang)}",'
                     f'DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,LANGUAGE="{sub_lang}",'
                     f'URI="sub_{sub_lang}.m3u8"\n')
    for r in rungs:
        playlist = Path(output_dir) / f"variant_{r['name']}.m3u8"
        bw, avg = _measured_bandwidth(playlist)
        if not bw:
            bw = avg = int(r.get("maxrate") or r.get("video_bitrate") or 2500000) + \
                (int(r.get("audio_bitrate") or 128000) if has_audio else 0)
            job.log(f"{r['name']}: bandwidth could not be measured; using the configured rate",
                    "WARNING")
        parts = [f"BANDWIDTH={bw}", f"AVERAGE-BANDWIDTH={avg}"]
        codecs = _codecs_for(r, merged_video[r["name"]], has_audio)
        if codecs:
            parts.append(f'CODECS="{codecs}"')
        parts += [f"RESOLUTION={r['width']}x{r['height']}", f"FRAME-RATE={float(r['fps']):.3f}"]
        if sub_lang:
            parts.append('SUBTITLES="subs"')
        lines.append("#EXT-X-STREAM-INF:" + ",".join(parts) + "\n")
        lines.append(f"variant_{r['name']}.m3u8\n")
        job.log(f"{r['name']}: BANDWIDTH={bw} AVERAGE-BANDWIDTH={avg} CODECS={codecs}")
    Path(master_path).write_text("".join(lines), encoding="utf-8")


def _package_mp4(job: VodJob, rungs, merged_video, audio_for, output_dir: str, master: str):
    """MP4 output: one progressive file per rung (top rung = <master>.mp4)."""
    s = get_settings()
    job.set_stage("PACKAGING_HLS")
    for i, r in enumerate(rungs):
        name = f"{master}.mp4" if i == 0 else f"{master}_{r['name']}.mp4"
        cmd = [s.ffmpeg_path, "-y", "-hide_banner", "-nostdin", "-i", merged_video[r["name"]]]
        a = audio_for(r)
        if a:
            cmd += ["-i", a, "-map", "0:v:0", "-map", "1:a:0"]
        else:
            cmd += ["-map", "0:v:0"]
        cmd += ["-c", "copy", "-movflags", "+faststart", os.path.join(output_dir, name)]
        job.run_ffmpeg(cmd, f"MP4 {r['name']}")
        job.advance((i + 1) / len(rungs))


def _validate_mp4(job: VodJob, output_dir: str, master: str, rungs, expected: float):
    problems = []
    for i, r in enumerate(rungs):
        name = f"{master}.mp4" if i == 0 else f"{master}_{r['name']}.mp4"
        p = os.path.join(output_dir, name)
        if not os.path.exists(p) or os.path.getsize(p) == 0:
            problems.append(f"{name} is missing or empty")
            continue
        info = ffmpeg_runner.probe_json(["-show_entries", "format=duration", "-of", "json", p])
        try:
            d = float((info.get("format") or {}).get("duration") or 0)
        except (TypeError, ValueError):
            d = 0
        if expected and abs(d - expected) > 1.0:
            problems.append(f"{name} runs {d:.3f}s but {expected:.3f}s was expected")
    if problems:
        raise JobFailed("The output failed validation:\n  " + "\n  ".join(problems),
                        "VALIDATING_OUTPUT")
