import hashlib
import json
import logging
import re
import threading
import uuid
from datetime import datetime

from flask import Blueprint, jsonify, request

import media
import time_utils
from av1_utils import is_av1, validate_av1_variants
from config import get_settings
from database import Job, JobClip, JobVariant, close_db, get_db
from input_validator import parse_probe_info, validate_input_url
from safety import (UnsafeRequest, check_job_urls, check_s3_destination, confine_output_path,
                    ensure_free_space)
from vod_transcoder import (get_vod_job_status, list_active_vod_jobs, queued_count,
                            retry_upload, running_count, stop_vod_job, submit_vod_job,
                            build_playback_url)

vod_bp = Blueprint("vod", __name__, url_prefix="/api/vod")

VIDEO_CODECS = ("libx264", "libx265", "libsvtav1", "libaom-av1", "librav1e")
JOB_OPTION_KEYS = ("advanced", "overlays", "deinterlace", "aspect_mode", "output_aspect", "color", "audio_sample_rate",
                   "audio_channels", "loudnorm_enabled", "loudnorm_i", "loudnorm_lra",
                   "loudnorm_tp", "thumbnails_enabled", "scte35_pid_in_pmt", "scte35_pid")
# Variant keys with their own DB column; everything else goes to job_variants.options_json.
VARIANT_COLUMNS = ("width", "height", "video_codec", "video_bitrate", "framerate", "gop",
                   "reference_frames", "profile", "level", "audio_codec", "audio_bitrate",
                   "sample_rate", "av1_preset", "av1_segment_ext")
_TC = re.compile(r"^\d+:\d{2}:\d{2}[;:]\d{2}$")


# ----------------------------------------------------------------------------
# Persistence
# ----------------------------------------------------------------------------
def _variant_row(job_id: str, v: dict) -> JobVariant:
    def num(x):
        try:
            return int(x)
        except (TypeError, ValueError):
            return None
    extras = {k: val for k, val in v.items() if k not in VARIANT_COLUMNS}
    if media.is_source_dim(v.get("width")) or media.is_source_dim(v.get("height")):
        extras["resolution"] = "source"
    return JobVariant(
        job_id=job_id, width=num(v.get("width")), height=num(v.get("height")),
        video_codec=v.get("video_codec", "libx264"), video_bitrate=num(v.get("video_bitrate")),
        framerate=str(v.get("framerate") or "source"), gop=num(v.get("gop")),
        reference_frames=num(v.get("reference_frames")), profile=v.get("profile"),
        level=str(v.get("level") or ""), audio_codec=v.get("audio_codec", "aac"),
        audio_bitrate=num(v.get("audio_bitrate")), sample_rate=num(v.get("sample_rate")),
        av1_preset=num(v.get("av1_preset")), av1_segment_ext=v.get("av1_segment_ext"),
        options_json=json.dumps(extras) if extras else None)


def _save_job_to_db(job_config: dict, job_id: str, playback_url: str,
                    idempotency_key=None, request_hash=None) -> bool:
    db = get_db()
    if not db:
        return True    # no database: run anyway (local without DB)
    try:
        opts = {k: job_config[k] for k in JOB_OPTION_KEYS if k in job_config}
        job = Job(
            job_id=job_id, type="VOD", status="PENDING", stage="QUEUED", progress_pct=0,
            name=job_config.get("name", job_id),
            input_url=job_config.get("input_url"), input_type=job_config.get("input_type"),
            output_type=job_config.get("output_type", "HLS"),
            output_destination=job_config.get("output_destination", "LOCAL"),
            s3_bucket=job_config.get("s3_bucket"), s3_path=job_config.get("s3_path"),
            s3_cloudfront_domain=job_config.get("s3_cloudfront_domain"),
            local_path=job_config.get("local_path"),
            master_filename=job_config.get("master_filename", "master"),
            segment_length=int(round(float(job_config.get("segment_length", 6)))),
            hls_playlist_type=job_config.get("hls_playlist_type", "vod"),
            hls_flags=job_config.get("hls_flags"), hls_list_size=job_config.get("hls_list_size"),
            preset=job_config.get("preset", "medium"),
            subtitle_url=job_config.get("subtitle_url"),
            subtitle_language=job_config.get("subtitle_language", "en"),
            esam_enabled=job_config.get("esam_enabled", False),
            esam_scc_xml=job_config.get("esam_scc_xml"),
            esam_mcc_xml=job_config.get("esam_mcc_xml"),
            playback_url=playback_url,
            # The ESAM XML has its own columns; it is not stored a second time in config_json.
            config_json=json.dumps({k: v for k, v in job_config.items()
                                    if k not in ("esam_scc_xml", "esam_mcc_xml")}),
            options_json=json.dumps(opts), idempotency_key=idempotency_key,
            request_hash=request_hash)
        db.add(job)
        db.flush()
        for v in job_config.get("variants", []):
            db.add(_variant_row(job_id, v))
        for i, clip in enumerate(job_config.get("clips", [])):
            db.add(JobClip(job_id=job_id, start_timecode=clip.get("start_timecode"),
                           end_timecode=clip.get("end_timecode"), clip_order=i))
        db.commit()
        return True
    except Exception as e:
        db.rollback()
        logging.error(f"DB save job failed: {e}")
        return False
    finally:
        close_db(db)


_UPDATABLE = ("status", "stage", "error_stage", "progress_pct", "error_message", "started_at",
              "completed_at", "resolved_json", "retained_path", "process_pid")


def update_job_fields(job_id: str, **fields) -> None:
    """Persist state reported by the VOD worker (status, stage, progress, error, ...)."""
    db = get_db()
    if not db:
        return
    try:
        job = db.query(Job).filter(Job.job_id == job_id).first()
        if job:
            for k, v in fields.items():
                if k in _UPDATABLE:
                    setattr(job, k, v)
            db.commit()
    except Exception as e:
        db.rollback()
        logging.error(f"DB update for {job_id} failed: {e}")
        from routes.health_routes import mark_degraded
        mark_degraded("database", "A job's state could not be saved to the database.")
    finally:
        close_db(db)


def _update_job_status_in_db(job_id: str, status: str, pid: int = None, error_message: str = None):
    """Older callback shape, kept for callers that still use it."""
    fields = {"status": status}
    if pid is not None:
        fields["process_pid"] = pid
    if status in ("COMPLETED", "FAILED", "STOPPED", "CANCELLED"):
        fields["completed_at"] = datetime.utcnow()
    if error_message is not None:
        fields["error_message"] = error_message
    update_job_fields(job_id, **fields)


# ----------------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------------
def _is_num(x) -> bool:
    """A finite number (or numeric string). Booleans, inf and NaN are not numbers here."""
    import math
    if isinstance(x, bool):
        return False
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError, OverflowError):
        return False


_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


def validate_common(data) -> str:
    """Shape checks every start/update request shares. Returns an error or ''."""
    if not isinstance(data, dict):
        return "The request body must be a JSON object."
    if not isinstance(data.get("variants"), list) or not all(isinstance(v, dict) for v in data["variants"]):
        return "variants must be a list of objects"
    if len(data["variants"]) > 12:
        return "At most 12 renditions"
    mf = data.get("master_filename")
    if mf not in (None, "") and not _NAME_RE.match(str(mf)):
        return "The master playlist name may contain only letters, digits, '-' and '_' (at most 64)."
    for key, limit in (("name", 200), ("input_url", 2000), ("subtitle_url", 2000), ("s3_bucket", 63),
                       ("s3_path", 400), ("s3_cloudfront_domain", 400), ("local_path", 400),
                       ("mediapackage_url", 450), ("mediapackage_user", 200),
                       ("mediapackage_password", 200), ("rtmp_output_url", 450),
                       ("subtitle_language", 10), ("preset", 40), ("hls_flags", 90)):
        val = data.get(key)
        if val is not None and not isinstance(val, (str, int, float)):
            return f"{key} must be a string"
        if val is not None and len(str(val)) > limit:
            return f"{key} is longer than {limit} characters"
    clips = data.get("clips")
    if clips is not None and (not isinstance(clips, list) or not all(isinstance(c, dict) for c in clips)):
        return "clips must be a list of objects"
    if clips and len(clips) > 200:
        return "At most 200 clips per job"
    return ""


def validate_variant(i: int, v: dict, vod: bool = True):
    """Return an error string for one rung, or None."""
    tag = f"Variant {i + 1}"
    codec = v.get("video_codec", "libx264")
    if codec not in VIDEO_CODECS:
        return f"{tag}: video codec {codec!r} is not one of {', '.join(VIDEO_CODECS)}"
    src_res = str(v.get("resolution", "")).lower() == "source" or \
        media.is_source_dim(v.get("width")) or media.is_source_dim(v.get("height"))
    if not src_res:
        try:
            w, h = int(v.get("width")), int(v.get("height"))
        except (TypeError, ValueError):
            return f"{tag}: width and height are required (or choose Follow source)"
        if not (16 <= w <= 7680 and 16 <= h <= 4320) or w % 2 or h % 2:
            return f"{tag}: resolution {w}x{h} must be even numbers within 16x16 .. 7680x4320"
    mode = (v.get("rate_control") or "cbr").lower()
    if mode not in ("cbr", "crf"):
        return f"{tag}: rate control must be cbr or crf"
    if mode == "crf" and not is_av1(codec):
        if not _is_num(v.get("crf")) or not (0 <= float(v["crf"]) <= 51):
            return f"{tag}: CRF must be a number from 0 to 51"
        if not _is_num(v.get("maxrate") or v.get("video_bitrate")):
            return f"{tag}: capped CRF needs a max rate (or a video bitrate)"
    elif not _is_num(v.get("video_bitrate")) or not 1000 <= float(v["video_bitrate"]) <= 200_000_000:
        return f"{tag}: video_bitrate is required"
    for k in ("maxrate", "bufsize"):
        if v.get(k) not in (None, "") and (not _is_num(v[k]) or float(v[k]) <= 0):
            return f"{tag}: {k} must be a positive number (bits per second)"
    fr = v.get("framerate", "source")
    if not (media.is_source(fr) or str(fr).lower() == "half"):
        try:
            f = media.parse_rate(fr)
            if not (0 < f <= 120):
                raise ValueError
        except (ValueError, ZeroDivisionError):
            return f"{tag}: frame rate {fr!r} must be Follow source, Half of source or 1..120"
    gs = v.get("gop_seconds")
    if not media.is_source(gs) and (not _is_num(gs) or not (0.04 <= float(gs) <= 60)):
        return f"{tag}: GOP must be Follow segment length or 0.04..60 seconds"
    vf = v.get("video_format", "source")
    if not media.is_source(vf) and vf not in media.VIDEO_FORMATS:
        return f"{tag}: video format must be one of source, {', '.join(media.VIDEO_FORMATS)}"
    if v.get("audio_bitrate") not in (None, ""):
        if not _is_num(v["audio_bitrate"]) or not (32000 <= int(float(v["audio_bitrate"])) <= 512000):
            return f"{tag}: audio bitrate must be 32k..512k"
    if v.get("threads") not in (None, "") and (not _is_num(v["threads"]) or float(v["threads"]) != int(float(v["threads"]))
                                                or not 0 <= int(float(v["threads"])) <= 64):
        return f"{tag}: threads must be 0 (auto) .. 64"
    extra = (v.get("extra_params") or "").strip()
    if extra and not re.match(r"^[A-Za-z0-9_=:.,+\-/]*$", extra):
        return f"{tag}: extra encoder params may contain only letters, digits and = : . , + - _ /"
    prof = str(v.get("profile") or "auto").lower()
    ten_bit = "10" in str(vf)
    if codec == "libx264" and ten_bit and prof not in ("auto", "high10", ""):
        return f"{tag}: 10-bit H.264 needs profile High 10 (or Auto)"
    if codec == "libx265" and ten_bit and prof not in ("auto", "main10", ""):
        return f"{tag}: 10-bit HEVC needs profile Main 10 (or Auto)"
    return None


def validate_job_options(data: dict, vod: bool = True):
    if data.get("deinterlace", "auto") not in media.DEINTERLACE_MODES:
        return "deinterlace must be auto, always or never"
    if data.get("aspect_mode", "pad") not in media.ASPECT_MODES:
        return "aspect handling must be pad, stretch or crop"
    try:
        media.parse_aspect(data.get("output_aspect") or "rung")
    except ValueError as e:
        return str(e)
    col = data.get("color", "source")
    if not media.is_source(col) and col not in media.COLOR_TAGS and col not in ("none",):
        return "colour must be source, bt709, bt601, bt2020 or none"
    sr = data.get("audio_sample_rate", "source")
    if not media.is_source(sr) and str(sr) not in ("32000", "44100", "48000"):
        return "audio sample rate must be source, 32000, 44100 or 48000"
    ch = data.get("audio_channels", "source")
    if not media.is_source(ch) and str(ch) not in ("1", "2", "6"):
        return "audio channels must be source, 1, 2 or 6"
    for key, lo, hi in (("loudnorm_i", -70, -5), ("loudnorm_lra", 1, 50), ("loudnorm_tp", -9, 0)):
        if data.get(key) not in (None, "") and (not _is_num(data[key]) or not lo <= float(data[key]) <= hi):
            return f"{key} must be within {lo} .. {hi}"
    import advanced_options
    adv_error = advanced_options.problem(data.get("advanced"), "vod" if vod else "live")
    if adv_error:
        return adv_error
    if vod and data.get("scte35_pid") not in (None, ""):
        from ts_pmt import parse_pid
        try:
            parse_pid(data["scte35_pid"])
        except ValueError as e:
            return str(e)
    return None


def _validate_clips(clips) -> str:
    if not isinstance(clips, list):
        return "clips must be a list"
    for i, c in enumerate(clips):
        for k in ("start_timecode", "end_timecode"):
            tc = str((c or {}).get(k, "")).strip()
            if not _TC.match(tc):
                return f"Clip {i + 1}: {k} {tc!r} must be HH:MM:SS:FF or HH:MM:SS;FF"
            hh, mm, ss, ff = time_utils.parse_timecode(tc)
            if mm > 59 or ss > 59 or ff > 59:
                return f"Clip {i + 1}: {k} {tc} is not a valid timecode"
        if (c["start_timecode"].replace(";", ":") >= c["end_timecode"].replace(";", ":")
                and len(c["start_timecode"]) == len(c["end_timecode"])):
            return f"Clip {i + 1}: the end timecode must be after the start"
    return None


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
@vod_bp.route("/validate-input", methods=["POST"])
def validate_input():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL is required"}), 400
    if url.lower().startswith("s3://"):
        return jsonify({"valid": True, "message": "S3 input: read with the instance role when "
                                                  "the job runs.", "probe": None}), 200
    result = validate_input_url(url)
    if result.get("busy"):
        return jsonify({"error": result["message"]}), 429
    probe_info = parse_probe_info(result["probe"]) if result.get("probe") else None
    # An input that cannot be read is an answer, not a bad request to this API.
    return jsonify({"valid": result["valid"], "message": result["message"],
                    "probe": probe_info, "tracks": result.get("tracks")}), 200


# One submission at a time passes the "is there room?" check and is saved and queued, so two
# simultaneous requests can neither both take the last slot nor both claim one
# Idempotency-Key. Each pass is a quick database insert.
_submit_lock = threading.Lock()


def _prior_for_key(idem, req_hash):
    """The response for an Idempotency-Key already used, or None."""
    db = get_db()
    if not db:
        return None
    try:
        prior = db.query(Job).filter(Job.idempotency_key == idem).first()
        if not prior:
            return None
        if prior.request_hash != req_hash:
            return jsonify({"error": "This Idempotency-Key was used with a different request."}), 422
        return jsonify({"message": "VOD job already submitted", "job_id": prior.job_id,
                        "status": prior.status, "playback_url": prior.playback_url}), 200
    finally:
        close_db(db)


@vod_bp.route("/start", methods=["POST"])
def start_job():
    data = request.get_json(silent=True)
    s = get_settings()
    err = validate_common(data)
    if err:
        return jsonify({"error": err}), 400

    for field in ("input_url", "variants"):
        if not data.get(field):
            return jsonify({"error": f"Missing required field: {field}"}), 400
    variants = data.get("variants") or []
    if not isinstance(variants, list) or not variants:
        return jsonify({"error": "At least one output variant is required"}), 400
    for i, v in enumerate(variants):
        err = validate_variant(i, v)
        if err:
            return jsonify({"error": err}), 400
    seen = set()
    for i, v in enumerate(variants):
        key = (v.get("resolution") or f"{v.get('width')}x{v.get('height')}", v.get("video_codec"),
               v.get("video_bitrate"), v.get("crf"))
        if key in seen:
            return jsonify({"error": f"Variant {i + 1} duplicates another rung"}), 400
        seen.add(key)
    err = validate_job_options(data) or _validate_clips(data.get("clips") or [])
    if err:
        return jsonify({"error": err}), 400
    limit_kb = s.esam_xml_max_kb
    for key, label in (("esam_scc_xml", "SCC"), ("esam_mcc_xml", "MCC")):
        if len((data.get(key) or "").encode("utf-8")) > limit_kb * 1024:
            return jsonify({"error": f"The {label} XML is larger than {limit_kb} KB "
                                     f"(ESAM_XML_MAX_KB)."}), 400
    if not data.get("esam_enabled"):
        # ESAM off: nothing of it is stored.
        data["esam_scc_xml"] = data["esam_mcc_xml"] = ""
    if data.get("esam_enabled"):
        from esam_processor import mcc_problem, normalize_xml_input, scc_problem
        err = scc_problem(data.get("esam_scc_xml") or "") or mcc_problem(data.get("esam_mcc_xml") or "")
        if err:
            return jsonify({"error": err}), 400
        # Stored and used as clean XML (an escaped paste is unescaped once, here).
        data["esam_scc_xml"] = normalize_xml_input(data.get("esam_scc_xml"))
        data["esam_mcc_xml"] = normalize_xml_input(data.get("esam_mcc_xml"))
    try:
        seg = float(data.get("segment_length", 6))
        if not 0.5 <= seg <= 60:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": "segment_length must be 0.5 .. 60 seconds"}), 400
    allowed = s.allowed_vod_destinations
    dest = (data.get("output_destination") or allowed[0]).upper()
    if dest not in allowed:
        return jsonify({"error": f"VOD output destination must be {' or '.join(allowed)} "
                                 f"in this environment."}), 400
    if (data.get("output_type") or "HLS").upper() not in ("HLS", "MP4"):
        return jsonify({"error": "VOD output type must be HLS or MP4"}), 400

    av1_error = validate_av1_variants(variants)
    if av1_error:
        return jsonify({"error": av1_error}), 400
    url_error = check_job_urls(data)
    if url_error:
        return jsonify({"error": url_error}), 400
    from s3_uploader import s3_path_problem
    if s3_path_problem(data.get("s3_path") or ""):
        return jsonify({"error": s3_path_problem(data.get("s3_path") or "")}), 400
    s3_error = check_s3_destination(data)
    if s3_error:
        return jsonify({"error": s3_error}), 400
    if dest == "LOCAL":
        try:
            data["local_path"] = confine_output_path(data.get("local_path", ""), data.get("name", ""))
        except UnsafeRequest as e:
            return jsonify({"error": str(e)}), 400

    if data.get("overlays"):
        import overlay_assets
        import overlays
        ov_error = overlays.problem(data["overlays"], "vod")
        if not ov_error:
            data["overlays"] = overlays.clean(data["overlays"])
            ov_error = overlay_assets.missing(data["overlays"])
        if ov_error:
            return jsonify({"error": ov_error}), 400

    space_error = ensure_free_space()
    if space_error:
        return jsonify({"error": space_error}), 507
    idem = (request.headers.get("Idempotency-Key") or "").strip()[:128] or None
    req_hash = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()
    with _submit_lock:
        return _submit(data, s, dest, seg, variants, idem, req_hash)


def _submit(data, s, dest, seg, variants, idem, req_hash):
    if idem:
        prior = _prior_for_key(idem, req_hash)
        if prior is not None:
            return prior
    capacity = s.max_vod_jobs + max(0, s.max_queued_vod_jobs)
    if running_count() + queued_count() >= capacity:
        resp = jsonify({"error": f"The VOD queue is full ({s.max_vod_jobs} running, "
                                 f"{s.max_queued_vod_jobs} waiting). Try again later."})
        resp.headers["Retry-After"] = "60"
        return resp, 429

    job_id = str(uuid.uuid4())
    job_config = {
        "job_id": job_id,
        "name": data.get("name") or f"vod-{job_id[:8]}",
        "input_url": data["input_url"].strip(),
        "input_type": data.get("input_type", "FILE"),
        "clips": data.get("clips", []),
        "subtitle_url": data.get("subtitle_url"),
        "subtitle_language": data.get("subtitle_language", "en"),
        "output_type": (data.get("output_type") or "HLS").upper(),
        "output_destination": dest,
        "s3_bucket": data.get("s3_bucket", ""),
        "s3_path": data.get("s3_path", ""),
        "s3_cloudfront_domain": data.get("s3_cloudfront_domain", ""),
        "local_path": data.get("local_path", ""),
        "master_filename": data.get("master_filename", "master"),
        "segment_length": seg,
        "hls_playlist_type": "vod",
        "hls_flags": "independent_segments",
        "hls_list_size": 0,
        "preset": data.get("preset", "medium"),
        "variants": variants,
        "esam_enabled": bool(data.get("esam_enabled", False)),
        "esam_scc_xml": data.get("esam_scc_xml", ""),
        "esam_mcc_xml": data.get("esam_mcc_xml", ""),
    }
    for k in JOB_OPTION_KEYS:
        if k in data:
            job_config[k] = data[k]

    playback_url = build_playback_url(job_config)
    queued = running_count() + queued_count() >= s.max_vod_jobs
    if not _save_job_to_db(job_config, job_id, playback_url, idem, req_hash):
        return jsonify({"error": "The job could not be saved to the database."}), 500
    result = submit_vod_job(job_config, update_job_fields)
    return jsonify({
        "message": "VOD job queued" if queued else "VOD job started",
        "job_id": job_id, "status": "PENDING",
        "playback_url": result.get("playback_url"),
    }), 202 if queued else 200


@vod_bp.route("/stop", methods=["POST"])
def stop_job():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    job_id = (data.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"error": "job_id is required"}), 400
    result = stop_vod_job(job_id)
    if not result["success"]:
        return jsonify({"error": result.get("error", "Failed to stop job")}), 400
    return jsonify({"message": result["message"], "job_id": job_id}), 200


@vod_bp.route("/<job_id>/cancel", methods=["POST"])
def cancel_job(job_id):
    result = stop_vod_job(job_id)
    if not result["success"]:
        return jsonify({"error": result.get("error")}), 400
    return jsonify({"message": result["message"], "job_id": job_id}), 200


@vod_bp.route("/<job_id>/retry-upload", methods=["POST"])
def retry_upload_route(job_id):
    import os
    db = get_db()
    if db is None:
        return jsonify({"error": "Database unavailable"}), 503
    try:
        job = db.query(Job).filter(Job.job_id == job_id).first()
        if not job or job.type != "VOD":
            return jsonify({"error": "Job not found"}), 404
        if job.status != "FAILED" or not job.retained_path:
            return jsonify({"error": "This job has no kept package to upload."}), 400
        if not os.path.isdir(job.retained_path):
            return jsonify({"error": "The kept package is no longer on the server; "
                                     "run the job again."}), 410
        cfg = json.loads(job.config_json or "{}") or {"name": job.name}
        path = job.retained_path
    finally:
        close_db(db)
    if not retry_upload(job_id, cfg, path, update_job_fields):
        return jsonify({"error": "The job is already running."}), 409
    return jsonify({"message": "Upload retry started", "job_id": job_id}), 200


@vod_bp.route("/status/<job_id>", methods=["GET"])
def job_status(job_id):
    return jsonify(get_vod_job_status(job_id)), 200


@vod_bp.route("/queue", methods=["GET"])
def queue_status():
    s = get_settings()
    return jsonify({"running": running_count(), "queued": queued_count(),
                    "max_running": s.max_vod_jobs, "max_queued": s.max_queued_vod_jobs,
                    "jobs": list_active_vod_jobs()}), 200
