import uuid
import logging
import threading
from datetime import datetime
from flask import Blueprint, request, jsonify
from database import get_db, close_db, Job, JobVariant
from routes.vod_routes import _variant_row
from input_validator import validate_input_url, parse_probe_info
from live_transcoder import (start_live_channel, stop_live_channel, get_live_channel_status,
                             list_active_live_channels, get_live_preview, live_cue, live_overlays_of,
                             set_live_overlays, LIVE_OPTION_KEYS)
import json
from config import get_settings
from safety import check_job_urls, check_s3_destination, confine_output_path, ensure_free_space, UnsafeRequest
from av1_utils import validate_av1_variants

live_bp = Blueprint("live", __name__, url_prefix="/api/live")


def _save_live_job_to_db(channel_config: dict, channel_id: str, playback_url: str,
                         pid: int = None):
    db = get_db()
    if not db:
        return
    try:
        job = Job(
            job_id=channel_id,
            type="LIVE",
            status="RUNNING",
            name=channel_config.get("name", channel_id),
            input_url=channel_config.get("input_url"),
            input_type=channel_config.get("input_type"),
            output_type=channel_config.get("output_type", "HLS"),
            output_destination=channel_config.get("output_destination", "LOCAL"),
            s3_bucket=channel_config.get("s3_bucket"),
            s3_path=channel_config.get("s3_path"),
            s3_cloudfront_domain=channel_config.get("s3_cloudfront_domain"),
            local_path=channel_config.get("local_path"),
            mediapackage_url=channel_config.get("mediapackage_url"),
            mediapackage_user=channel_config.get("mediapackage_user"),
            mediapackage_password=channel_config.get("mediapackage_password"),
            rtmp_output_url=channel_config.get("rtmp_output_url"),
            master_filename=channel_config.get("master_filename", "live"),
            segment_length=channel_config.get("segment_length", 4),
            hls_list_size=channel_config.get("hls_list_size", 6),
            hls_flags=channel_config.get("hls_flags"),
            preset=channel_config.get("preset", "ultrafast"),
            loop_input=bool(channel_config.get("loop_input", False)),
            playback_url=playback_url,
            options_json=json.dumps({k: channel_config[k] for k in LIVE_OPTION_KEYS
                                     if k in channel_config}),
            # Recorded here, not by the start callback: the callback fires before this row
            # exists. The startup reconcile uses it to stop an FFmpeg a crash left behind.
            process_pid=pid,
            started_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()

        for v in channel_config.get("variants", []):
            db.add(_variant_row(channel_id, v))

        db.commit()
    except Exception as e:
        db.rollback()
        logging.error(f"DB save live channel failed: {e}")
    finally:
        close_db(db)


def _update_live_status_in_db(channel_id: str, status: str, pid: int = None, error_message: str = None):
    db = get_db()
    if not db:
        return
    try:
        job = db.query(Job).filter(Job.job_id == channel_id).first()
        if job:
            job.status = status
            if pid is not None:
                job.process_pid = pid
            if status in ("COMPLETED", "FAILED", "STOPPED"):
                job.completed_at = datetime.utcnow()
            if error_message is not None:
                job.error_message = error_message[-8000:]
            db.commit()
    except Exception as e:
        db.rollback()
        logging.error(f"DB update live status failed: {e}")
    finally:
        close_db(db)


@live_bp.route("/validate-input", methods=["POST"])
def validate_input():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL is required"}), 400

    result = validate_input_url(url)
    if result.get("busy"):
        return jsonify({"error": result["message"]}), 429
    probe_info = None
    if result.get("probe"):
        probe_info = parse_probe_info(result["probe"])

    return jsonify({
        "valid": result["valid"],
        "message": result["message"],
        "probe": probe_info,
        "tracks": result.get("tracks"),        # text tracks an HLS master lists
    }), 200                                    # an unreadable input is an answer, not a bad request


def _build_channel_config(data: dict, channel_id: str) -> dict:
    """Normalize a request body into a channel config. Shared by start & update
    so an edited channel is built exactly like a freshly-started one."""
    return {
        "channel_id": channel_id,
        "name": data.get("name", f"live-{channel_id[:8]}"),
        "input_url": data["input_url"].strip(),
        "input_type": data.get("input_type", "HLS"),
        "output_type": data.get("output_type", "HLS"),
        "output_destination": data.get("output_destination", "LOCAL"),
        "s3_bucket": data.get("s3_bucket", ""),
        "s3_path": data.get("s3_path", ""),
        "s3_cloudfront_domain": data.get("s3_cloudfront_domain", ""),
        "local_path": data.get("local_path", ""),
        "mediapackage_url": data.get("mediapackage_url", ""),
        "mediapackage_user": data.get("mediapackage_user", ""),
        "mediapackage_password": data.get("mediapackage_password", ""),
        "rtmp_output_url": data.get("rtmp_output_url", ""),
        "master_filename": data.get("master_filename", "live"),
        "segment_length": int(float(data.get("segment_length") or 4)),
        "hls_list_size": int(float(data.get("hls_list_size") or 6)),
        "hls_flags": data.get("hls_flags", "delete_segments+append_list"),
        "preset": data.get("preset", "ultrafast"),
        "loop_input": bool(data.get("loop_input", False)),
        "variants": data.get("variants", []),
        **{k: data[k] for k in LIVE_OPTION_KEYS if k in data},
    }


def _not_over(items: list) -> list:
    import time
    import overlays
    now = time.time()
    return [it for it in items if not (isinstance(it, dict) and not it.get("all_time")
                                       and (overlays.epoch(it.get("end")) or now + 1) <= now)]


def _overlays_problem(data: dict, running=None) -> str:
    """Checks data["overlays"] and tidies it in place."""
    if not isinstance(data.get("overlays_on_air", False), bool):
        return "overlays_on_air must be true or false"
    if not data.get("overlays"):
        return ""
    import overlay_assets
    import overlays
    err = overlays.problem(data["overlays"], "live", running=running)
    if not err:
        data["overlays"] = overlays.clean(data["overlays"])
        err = overlay_assets.missing(data["overlays"])
    return err or ""


def _validate_channel_request(data: dict):
    """Returns an (error_message, status) tuple, or (None, None) when valid."""
    from routes.vod_routes import _is_num, validate_common
    from s3_uploader import s3_path_problem
    err = validate_common(data) or s3_path_problem(data.get("s3_path") or "")
    if err:
        return err, 400
    for key, lo, hi in (("segment_length", 1, 30), ("hls_list_size", 1, 100)):
        if data.get(key) not in (None, "") and (not _is_num(data[key]) or not lo <= float(data[key]) <= hi):
            return f"{key} must be {lo} to {hi}", 400
    for field in ("input_url", "variants"):
        if not data.get(field):
            return f"Missing required field: {field}", 400
    if not data.get("variants"):
        return "At least one output variant is required", 400
    if (data.get("output_type") or "HLS").upper() == "HLS":
        allowed = get_settings().allowed_live_destinations
        dest = (data.get("output_destination") or allowed[0]).upper()
        data["output_destination"] = dest
        if dest not in allowed:
            return (f"Live output destination must be {', '.join(allowed)} in this environment.", 400)
    from routes.vod_routes import validate_job_options, validate_variant
    for i, v in enumerate(data.get("variants") or []):
        err = validate_variant(i, v, vod=False)
        if err:
            return err, 400
    err = validate_job_options(data, vod=False)
    if err:
        return err, 400
    av1_error = validate_av1_variants(data.get("variants", []))
    if av1_error:
        return av1_error, 400
    import live_cues
    if (data.get("output_type") or "HLS").upper() != "HLS" and data.get("ad_markers"):
        data.pop("ad_markers", None)          # an RTMP re-stream is a straight copy
    ad_error = live_cues.problem(data.get("ad_markers"))
    if ad_error:
        return ad_error, 400
    import live_captions
    cc_error = live_captions.problem(data.get("captions"))
    if cc_error:
        return cc_error, 400
    if (data.get("output_type") or "HLS").upper() != "HLS":
        data.pop("subtitles", None)
    import live_subtitles
    sub_error = live_subtitles.problem(data.get("subtitles"))
    if sub_error:
        return sub_error, 400
    if (data.get("output_type") or "HLS").upper() != "HLS":
        data.pop("overlays", None)
        data.pop("overlays_on_air", None)
    if data.get("channel_id") and isinstance(data.get("overlays"), list):
        data["overlays"] = _not_over(data["overlays"])       # an edit: what has aired is done with
    ov_error = _overlays_problem(data)
    if ov_error:
        return ov_error, 400
    url_error = check_job_urls(data)
    if url_error:
        return url_error, 400
    s3_error = check_s3_destination(data)
    if s3_error:
        return s3_error, 400
    if ((data.get("output_type") or "HLS").upper() == "HLS"
            and (data.get("output_destination") or "LOCAL").upper() == "LOCAL"):
        try:
            # Normalised in place, so the stored and the used path are the same one.
            data["local_path"] = confine_output_path(data.get("local_path", ""), data.get("name", ""))
        except UnsafeRequest as e:
            return str(e), 400
    space_error = ensure_free_space()
    if space_error:
        return space_error, 507
    return None, None


@live_bp.route("/start", methods=["POST"])
def start_channel():
    data = request.get_json(silent=True)

    err, code = _validate_channel_request(data)
    if err:
        return jsonify({"error": err}), code

    cap = get_settings().max_live_channels
    if len(list_active_live_channels()) >= cap:
        return jsonify({"error": f"The maximum of {cap} live channels is already running. "
                                 f"Stop one first."}), 429

    channel_id = str(uuid.uuid4())
    channel_config = _build_channel_config(data, channel_id)

    result = start_live_channel(channel_config, db_update_callback=_update_live_status_in_db)

    if not result["success"]:
        return jsonify({"error": result.get("error", "Failed to start channel")}), 500

    _save_live_job_to_db(channel_config, channel_id, result.get("playback_url", ""),
                         result.get("pid"))

    return jsonify({
        "message": "Live channel started successfully",
        "channel_id": channel_id,
        "status": "RUNNING",
        "playback_url": result.get("playback_url"),
    }), 200


@live_bp.route("/stop", methods=["POST"])
def stop_channel():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    channel_id = data.get("channel_id", "").strip()
    if not channel_id:
        return jsonify({"error": "channel_id is required"}), 400

    result = stop_live_channel(channel_id, db_update_callback=_update_live_status_in_db)
    if not result["success"]:
        # Not running in this process, but the database may still say RUNNING (a failed
        # restart, a crash): record it as stopped so the row can be cleaned up.
        db = get_db()
        if db is not None:
            try:
                job = db.query(Job).filter(Job.job_id == channel_id, Job.type == "LIVE").first()
                if job and job.status in ("RUNNING", "PENDING"):
                    job.status = "STOPPED"
                    job.completed_at = datetime.utcnow()
                    db.commit()
                    return jsonify({"message": "Channel was not running; marked stopped",
                                    "channel_id": channel_id}), 200
            except Exception:
                db.rollback()
            finally:
                close_db(db)
        return jsonify({"error": result.get("error", "Failed to stop channel")}), 400

    return jsonify({"message": result["message"], "channel_id": channel_id}), 200


@live_bp.route("/<channel_id>/preview.jpg", methods=["GET"])
def channel_preview(channel_id):
    """The input thumbnail of a running channel. Never cached: the file is rewritten every
    couple of seconds. X-Preview-Age says how old the frame is (a stalled input stops
    updating it)."""
    from flask import send_file
    info = (get_live_preview(channel_id, output=True) if request.args.get("view") == "output"
            else get_live_preview(channel_id))
    if not info:
        return jsonify({"error": "No preview: the channel is not running here yet."}), 404
    try:
        with open(info["path"], "rb") as f:
            data = f.read(2 * 1024 * 1024)
    except OSError:
        return jsonify({"error": "No preview frame yet."}), 404
    import io
    resp = send_file(io.BytesIO(data), mimetype="image/jpeg", max_age=0)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Preview-Age"] = f"{info['age']:.1f}"
    resp.headers["Access-Control-Expose-Headers"] = "X-Preview-Age"
    return resp


@live_bp.route("/<channel_id>/cue", methods=["POST"])
def channel_cue(channel_id):
    """Start ({"action": "out", "duration": 60}) or end ({"action": "in"}) an ad break now."""
    from routes.vod_routes import _is_num
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    action = str(data.get("action") or "").lower()
    duration = data.get("duration")
    if duration in ("", 0, "0"):
        duration = None
    if duration is not None and (not _is_num(duration) or not 1 <= float(duration) <= 3600):
        return jsonify({"error": "duration must be 1 to 3600 seconds (or empty to end it by hand)"}), 400
    result = live_cue(channel_id, action, float(duration) if duration is not None else None)
    if not result["success"]:
        return jsonify({"error": result["error"]}), result.get("code", 400)
    return jsonify({"message": result["message"], "event_id": result["event_id"]}), 200


@live_bp.route("/<channel_id>/overlays", methods=["GET"])
def get_overlays(channel_id):
    ctl = live_overlays_of(channel_id)
    if ctl is None:
        return jsonify({"error": "This channel is not running with overlays."}), 404
    return jsonify(ctl.status()), 200


@live_bp.route("/<channel_id>/overlays", methods=["PUT"])
def put_overlays(channel_id):
    """Replace a running channel's overlay list, without restarting it."""
    ctl = live_overlays_of(channel_id)
    if ctl is None:
        return jsonify({"error": "This channel was started without overlays. Edit it and turn on "
                                 "'Allow overlays while running' (this restarts it once)."}), 409
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("overlays"), list):
        return jsonify({"error": "overlays must be a list"}), 400
    import time
    import overlays
    now = time.time()
    items = _not_over(data["overlays"])        # overlays that are over need no more checks
    body = {"overlays": items}
    err = _overlays_problem(body, running={it["id"]: it for it in ctl.items()})
    if err:
        return jsonify({"error": err, "earliest_start": overlays.iso(now + overlays.LIVE_LEAD_S + 1)}), 400
    set_live_overlays(channel_id, body["overlays"])
    db = get_db()
    if db is not None:
        try:
            job = db.query(Job).filter(Job.job_id == channel_id, Job.type == "LIVE").first()
            if job:
                job.options_json = json.dumps({**json.loads(job.options_json or "{}"), "overlays": body["overlays"]})
                db.commit()
        except Exception as e:
            db.rollback()
            logging.error(f"DB save of live overlays failed: {e}")
        finally:
            close_db(db)
    return jsonify(ctl.status()), 200


@live_bp.route("/status/<channel_id>", methods=["GET"])
def channel_status(channel_id):
    status = get_live_channel_status(channel_id)
    return jsonify(status), 200


def _apply_config_to_job(db, job: Job, cfg: dict, playback_url: str, status: str,
                         pid: int = None):
    """Overwrite an existing Job row (and its variants) in place. The job_id is
    never touched — editing must update the record, not create a duplicate."""
    job.name = cfg.get("name", job.name)
    job.input_url = cfg.get("input_url")
    job.input_type = cfg.get("input_type")
    job.output_type = cfg.get("output_type")
    job.output_destination = cfg.get("output_destination")
    job.s3_bucket = cfg.get("s3_bucket")
    job.s3_path = cfg.get("s3_path")
    job.s3_cloudfront_domain = cfg.get("s3_cloudfront_domain")
    job.local_path = cfg.get("local_path")
    job.mediapackage_url = cfg.get("mediapackage_url")
    job.mediapackage_user = cfg.get("mediapackage_user")
    job.mediapackage_password = cfg.get("mediapackage_password")
    job.rtmp_output_url = cfg.get("rtmp_output_url")
    job.master_filename = cfg.get("master_filename")
    job.segment_length = cfg.get("segment_length")
    job.hls_list_size = cfg.get("hls_list_size")
    job.hls_flags = cfg.get("hls_flags")
    job.preset = cfg.get("preset")
    job.loop_input = bool(cfg.get("loop_input", False))
    job.options_json = json.dumps({k: cfg[k] for k in LIVE_OPTION_KEYS if k in cfg})
    job.status = status
    job.process_pid = pid
    if playback_url:
        job.playback_url = playback_url
    job.error_message = None
    if status == "RUNNING":
        job.started_at = datetime.utcnow()
        job.completed_at = None

    # Replace the variant set wholesale — an edit may add/remove rungs.
    db.query(JobVariant).filter(JobVariant.job_id == job.job_id).delete()
    for v in cfg.get("variants", []):
        db.add(_variant_row(job.job_id, v))


_update_locks = {}
_update_locks_guard = threading.Lock()


@live_bp.route("/update", methods=["POST"])
def update_channel():
    """One update per channel at a time: two overlapping edits would both start FFmpeg and
    the first would no longer be tracked."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "The request body must be a JSON object."}), 400
    channel_id = str(body.get("channel_id") or "").strip()
    with _update_locks_guard:
        lock = _update_locks.setdefault(channel_id, threading.Lock())
    if not lock.acquire(blocking=False):
        return jsonify({"error": "This channel is already being updated."}), 409
    try:
        return _update_channel()
    finally:
        lock.release()
        with _update_locks_guard:
            _update_locks.pop(channel_id, None)


def _update_channel():  # noqa: C901
    """Update an EXISTING live channel in place — never create a duplicate.

    Flow:
      1. Look up the job by channel_id (404 if unknown).
      2. If it is currently running, stop that process first so the new
         settings are applied to a clean slate.
      3. Overwrite the job row + variants, keeping the same job_id.
      4. Restart (was running) or start (was stopped) that same channel_id,
         unless auto_start=false, in which case only the config is saved.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "The request body must be a JSON object."}), 400
    channel_id = str(data.get("channel_id") or "").strip()
    if not channel_id:
        return jsonify({"error": "channel_id is required"}), 400

    err, code = _validate_channel_request(data)
    if err:
        return jsonify({"error": err}), code

    db = get_db()
    if db is None:
        return jsonify({"error": "Database unavailable"}), 503
    try:
        job = db.query(Job).filter(Job.job_id == channel_id).first()
        if not job:
            return jsonify({"error": "Live channel not found"}), 404
        if job.type != "LIVE":
            return jsonify({"error": "Only LIVE channels can be edited"}), 400

        was_running = job.status == "RUNNING"
        auto_start = bool(data.get("auto_start", True))
        running_here = channel_id in {c.get("channel_id") for c in list_active_live_channels()}
        if auto_start and not running_here:
            cap = get_settings().max_live_channels
            if len(list_active_live_channels()) >= cap:
                return jsonify({"error": f"The maximum of {cap} live channels is already "
                                         f"running. Stop one first."}), 429

        # 1) Stop the existing process before changing anything.
        if was_running:
            stop_result = stop_live_channel(channel_id)
            if not stop_result.get("success"):
                # Not fatal: the process may already be gone (e.g. after a
                # restart of the API). Log and continue with the update.
                logging.warning(
                    f"Live update: stop for {channel_id} reported: {stop_result.get('error')}")

        channel_config = _build_channel_config(data, channel_id)
        # The password is write-only in the UI: blank on an edit means "keep the stored one".
        if not channel_config.get("mediapackage_password") and job.mediapackage_password:
            channel_config["mediapackage_password"] = job.mediapackage_password

        # 2) Start again under the SAME channel_id when appropriate.
        result = {"success": True}
        playback_url = job.playback_url or ""
        if auto_start:
            result = start_live_channel(channel_config,
                                        db_update_callback=_update_live_status_in_db)
            if not result.get("success"):
                # The old run is stopped and the new one did not start: say so on the row,
                # so it can be stopped, edited again or deleted.
                job.status = "FAILED"
                job.completed_at = datetime.utcnow()
                job.error_message = f"Restart after edit failed: {result.get('error')}"[-8000:]
                db.commit()
                return jsonify({"error": result.get("error", "Failed to restart channel")}), 500
            playback_url = result.get("playback_url", playback_url)

        # 3) Persist the edited config onto the existing row.
        new_status = "RUNNING" if auto_start else (job.status if not was_running else "STOPPED")
        _apply_config_to_job(db, job, channel_config, playback_url, new_status,
                             result.get("pid") if auto_start else None)
        db.commit()

        return jsonify({
            "message": "Live channel updated" + (" and restarted" if auto_start else ""),
            "channel_id": channel_id,
            "status": new_status,
            "was_running": was_running,
            "playback_url": playback_url,
        }), 200
    except Exception as e:
        db.rollback()
        logging.error(f"Live update failed: {e}")
        logging.exception("Live update failed")
        return jsonify({"error": f"The update failed ({type(e).__name__}); see the server log."}), 500
    finally:
        close_db(db)
