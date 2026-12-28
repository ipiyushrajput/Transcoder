"""What the backend does once at startup, before serving requests.

Running jobs live in the memory of the process that started them. When that process
stops — a deploy, a crash, a reboot — systemd kills its FFmpeg children with it
(KillMode=control-group), but the database still says RUNNING. Left alone, those rows
would show "In Progress" forever and their Stop buttons would do nothing. So at startup:

- every RUNNING **VOD** job is marked FAILED (error stage INTERRUPTED) with a clear reason
  (a VOD encode cannot resume half-way; the user re-runs or clones it), and every PENDING
  (queued) VOD job is queued again from its stored configuration;
- every RUNNING **live** channel is started again under the same job id from its stored
  configuration (TRANSCODER_RESUME_LIVE=true), or marked STOPPED (false);
- leftover work directories from the dead process are deleted;
- channel logs older than LOG_RETENTION_DAYS are deleted.
"""
import json
import logging
import shutil
import time
from datetime import datetime

INTERRUPTED = "Interrupted: the transcoder service restarted while this job was running."


def cleanup_work_dir(settings) -> int:
    """Delete work directories left by a previous process. Nothing is running yet, so
    every vod_*/live_* directory here is orphaned."""
    root = settings.work_dir
    if not root.exists():
        return 0
    removed = 0
    for child in root.iterdir():
        if child.is_dir() and child.name.startswith(("vod_", "live_")):
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    if removed:
        logging.info(f"Startup: removed {removed} orphaned work director{'y' if removed == 1 else 'ies'}")
    return removed


def _newest_mtime(path) -> float:
    """The latest modification time of a directory or anything inside it."""
    import os
    newest = os.stat(path).st_mtime
    for root, dirs, files in os.walk(path):
        for name in files + dirs:
            try:
                newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
            except OSError:
                pass
    return newest


def prune_logs(settings) -> int:
    root = settings.log_dir
    if not root.exists() or settings.log_retention_days <= 0:
        return 0
    cutoff = time.time() - settings.log_retention_days * 86400
    removed = 0
    for f in root.iterdir():
        if f.is_file() and f.name != "transcoder.log" and ".log" in f.name:
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    removed += 1
            except OSError:
                pass
    vod_logs = root / "vod"
    if vod_logs.is_dir():
        for d in vod_logs.iterdir():
            try:
                if d.is_dir() and _newest_mtime(d) < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    removed += 1
            except OSError:
                pass
    if removed:
        logging.info(f"Startup: pruned {removed} channel log(s) older than "
                     f"{settings.log_retention_days} days")
    return removed


def terminate_stale_ffmpeg(pid) -> bool:
    """Stop an FFmpeg left running by a previous backend process.

    Under systemd, KillMode=control-group already ends FFmpeg with the service. This covers
    everything else (a local run, a crash, a manual restart): the stale process would keep
    writing into the same output directory as the resumed one. The PID comes from
    jobs.process_pid and is only signalled if /proc confirms it is still an FFmpeg process,
    so a recycled PID belonging to something else is never touched."""
    import os
    import signal
    from pathlib import Path
    if not pid:
        return False
    try:
        cmdline = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False  # gone, or not Linux (no safe way to verify): leave it
    if b"ffmpeg" not in cmdline:
        return False
    try:
        os.kill(int(pid), signal.SIGTERM)
        for _ in range(50):
            time.sleep(0.1)
            if not Path(f"/proc/{int(pid)}").exists():
                break
        else:
            os.kill(int(pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as e:
        logging.warning(f"Startup: could not stop stale ffmpeg {pid}: {e}")
        return False
    logging.info(f"Startup: stopped stale ffmpeg process {pid}")
    return True


def _variant_dict(v) -> dict:
    d = {"width": v.width, "height": v.height, "video_codec": v.video_codec,
         "video_bitrate": v.video_bitrate, "framerate": v.framerate, "gop": v.gop,
         "reference_frames": v.reference_frames, "profile": v.profile, "level": v.level,
         "audio_codec": v.audio_codec, "audio_bitrate": v.audio_bitrate,
         "sample_rate": v.sample_rate, "av1_preset": v.av1_preset,
         "av1_segment_ext": v.av1_segment_ext}
    try:
        extra = json.loads(v.options_json or "{}")
    except (TypeError, ValueError):
        extra = {}
    if extra.get("resolution") == "source":
        d["width"] = d["height"] = "source"
    d.update(extra)
    return d


def _live_config_from_job(job, variants) -> dict:
    """Rebuild the start payload of a live channel from its stored row."""
    from routes.live_routes import _build_channel_config
    data = {
        "name": job.name,
        "input_url": job.input_url or "",
        "input_type": job.input_type,
        "output_type": job.output_type,
        "output_destination": job.output_destination,
        "s3_bucket": job.s3_bucket or "",
        "s3_path": job.s3_path or "",
        "s3_cloudfront_domain": job.s3_cloudfront_domain or "",
        "local_path": job.local_path or "",
        "mediapackage_url": job.mediapackage_url or "",
        "mediapackage_user": job.mediapackage_user or "",
        "mediapackage_password": job.mediapackage_password or "",
        "rtmp_output_url": job.rtmp_output_url or "",
        "master_filename": job.master_filename or "live",
        "segment_length": job.segment_length or 4,
        "hls_list_size": job.hls_list_size if job.hls_list_size is not None else 6,
        "hls_flags": job.hls_flags or "delete_segments+append_list",
        "preset": job.preset or "veryfast",
        "loop_input": bool(job.loop_input),
        "variants": [_variant_dict(v) for v in variants],
    }
    try:
        data.update(json.loads(job.options_json or "{}"))
    except (TypeError, ValueError):
        pass
    return _build_channel_config(data, job.job_id)


def reconcile_jobs(settings, session_factory, start_live=None) -> dict:
    """Bring the database in line with reality after a restart. Returns counts."""
    from database import Job, JobVariant
    if start_live is None:
        from live_transcoder import start_live_channel as start_live
    from routes.live_routes import _update_live_status_in_db

    counts = {"vod_failed": 0, "vod_requeued": 0, "live_resumed": 0, "live_stopped": 0,
              "live_failed": 0}
    import json
    to_requeue = []
    db = session_factory()
    try:
        stale = db.query(Job).filter(Job.status.in_(("RUNNING", "PENDING"))).all()
        to_resume = []
        now = datetime.utcnow()
        for job in stale:
            if terminate_stale_ffmpeg(job.process_pid):
                counts["stale_ffmpeg_stopped"] = counts.get("stale_ffmpeg_stopped", 0) + 1
            job.process_pid = None
            if job.type == "VOD" and job.status == "PENDING" and job.config_json:
                try:
                    cfg = json.loads(job.config_json)
                    cfg.setdefault("esam_scc_xml", job.esam_scc_xml or "")
                    cfg.setdefault("esam_mcc_xml", job.esam_mcc_xml or "")
                    to_requeue.append(cfg)
                    job.stage = "QUEUED"
                    job.progress_pct = 0
                    continue
                except ValueError:
                    pass
            if job.type == "VOD":
                job.status = "FAILED"
                job.completed_at = now
                job.error_message = INTERRUPTED
                job.error_stage = "INTERRUPTED"
                counts["vod_failed"] += 1
            elif settings.resume_live:                  # on air, or being started
                variants = db.query(JobVariant).filter(JobVariant.job_id == job.job_id).all()
                to_resume.append((job.job_id, job.name, _live_config_from_job(job, variants)))
            else:
                job.status = "STOPPED"
                job.completed_at = now
                job.error_message = INTERRUPTED
                counts["live_stopped"] += 1
        db.commit()
    finally:
        db.close()

    if to_requeue:
        from vod_transcoder import submit_vod_job
        from routes.vod_routes import update_job_fields
        for cfg in to_requeue:
            try:
                submit_vod_job(cfg, update_job_fields)
                counts["vod_requeued"] += 1
            except Exception as e:
                logging.error(f"Startup: could not re-queue VOD job {cfg.get('job_id')}: {e}")

    # Start outside the session: start_live_channel updates the row through its callback.
    for job_id, name, cfg in to_resume:
        try:
            result = start_live(cfg, db_update_callback=_update_live_status_in_db)
        except Exception as e:  # never let one bad channel stop the API from starting
            result = {"success": False, "error": str(e)}
        if result.get("success"):
            counts["live_resumed"] += 1
            logging.info(f"Startup: resumed live channel '{name}' ({job_id})")
        else:
            counts["live_failed"] += 1
            _update_live_status_in_db(job_id, "FAILED", None,
                                      f"Could not resume after restart: {result.get('error')}")
            logging.error(f"Startup: could not resume live channel '{name}' ({job_id}): "
                          f"{result.get('error')}")

    if any(counts.values()):
        logging.info(f"Startup reconcile: {counts}")
    return counts


def prune_retained(settings, session_factory=None) -> int:
    """Delete packages kept after a failed upload once RETAINED_PACKAGE_HOURS have passed, and
    forget them on their jobs (the Retry upload action disappears)."""
    root = settings.retained_dir
    removed = []
    if root.exists() and settings.retained_package_hours > 0:
        cutoff = time.time() - settings.retained_package_hours * 3600
        try:
            from vod_transcoder import list_active_vod_jobs
            busy = {j["job_id"] for j in list_active_vod_jobs()}   # a retry in progress
        except Exception:
            busy = set()
        for d in root.iterdir():
            try:
                if d.is_dir() and d.name not in busy and _newest_mtime(d) < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    removed.append(str(d))
            except OSError:
                pass
    if session_factory is not None:
        from database import Job
        db = session_factory()
        try:
            import os
            stale = db.query(Job).filter(Job.retained_path.isnot(None)).all()
            for job in stale:
                if job.retained_path in removed or not os.path.isdir(job.retained_path):
                    job.retained_path = None
            db.commit()
        except Exception as e:
            db.rollback()
            logging.warning(f"Housekeeping: could not clear kept-package paths: {e}")
        finally:
            db.close()
    if removed:
        logging.info(f"Housekeeping: deleted {len(removed)} kept package(s) older than "
                     f"{settings.retained_package_hours} h")
    return len(removed)


def prune_orphan_work(settings, active_prefixes, min_age_s: int = 6 * 3600) -> int:
    """Delete vod_*/live_* work directories that no running job owns and that nothing has
    written to for `min_age_s` (a crash between startup cleanups)."""
    root = settings.work_dir
    if not root.exists():
        return 0
    removed = 0
    cutoff = time.time() - min_age_s
    for child in root.iterdir():
        if not (child.is_dir() and child.name.startswith(("vod_", "live_"))):
            continue
        prefix = child.name.split("_", 2)[1] if child.name.count("_") >= 1 else ""
        if prefix in active_prefixes:
            continue
        try:
            if _newest_mtime(child) < cutoff:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    if removed:
        logging.info(f"Housekeeping: removed {removed} orphaned work director{'y' if removed == 1 else 'ies'}")
    return removed


def _active_prefixes() -> set:
    out = set()
    try:
        from vod_transcoder import list_active_vod_jobs
        out |= {j["job_id"][:8] for j in list_active_vod_jobs()}
    except Exception:
        pass
    try:
        from live_transcoder import _live_channels
        out |= {cid[:8] for cid in list(_live_channels)}
    except Exception:
        pass
    return out


def _prune_overlay_cache() -> int:
    import overlay_assets
    return overlay_assets.prune_cache()


def housekeep(settings, session_factory=None) -> dict:
    """One pass: old logs, expired kept packages, orphan work directories."""
    counts = {}
    for name, step in (("logs", lambda: prune_logs(settings)),
                       ("retained", lambda: prune_retained(settings, session_factory)),
                       ("overlay cache", _prune_overlay_cache),
                       ("work", lambda: prune_orphan_work(settings, _active_prefixes()))):
        try:
            counts[name] = step()
        except Exception as e:
            logging.warning(f"Housekeeping: {name} skipped: {e}")
    return counts


_housekeeper = None


def start_housekeeping(settings) -> None:
    """Run housekeep() every HOUSEKEEPING_INTERVAL_S in a daemon thread (once per process)."""
    import threading
    global _housekeeper
    if _housekeeper is not None or settings.housekeeping_interval_s <= 0:
        return

    def loop():
        import database
        while True:
            time.sleep(settings.housekeeping_interval_s)
            housekeep(settings, database.SessionLocal)

    _housekeeper = threading.Thread(target=loop, name="housekeeping", daemon=True)
    _housekeeper.start()


def on_startup(settings) -> None:
    """Run once per process, after the database is up."""
    import database
    for step in (cleanup_work_dir, prune_logs):
        try:
            step(settings)
        except OSError as e:  # an unreadable directory is reported by /api/health
            logging.warning(f"Startup: {step.__name__} skipped: {e}")
    if database.SessionLocal is not None:
        try:
            reconcile_jobs(settings, database.SessionLocal)
        except Exception:
            logging.exception("Startup reconcile failed")
    try:
        prune_retained(settings, database.SessionLocal)
    except Exception as e:
        logging.warning(f"Startup: prune_retained skipped: {e}")
    start_housekeeping(settings)
