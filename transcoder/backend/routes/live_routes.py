import uuid
import logging
from datetime import datetime
from flask import Blueprint, request, jsonify
from database import get_db, close_db, Job, JobVariant
from input_validator import validate_input_url, parse_probe_info
from live_transcoder import (start_live_channel, stop_live_channel, get_live_channel_status,
                             list_active_live_channels)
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
            # Recorded here, not by the start callback: the callback fires before this row
            # exists. The startup reconcile uses it to stop an FFmpeg a crash left behind.
            process_pid=pid,
            started_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()

        for v in channel_config.get("variants", []):
            variant = JobVariant(
                job_id=channel_id,
                width=v.get("width"),
                height=v.get("height"),
                video_codec=v.get("video_codec", "libx264"),
                video_bitrate=v.get("video_bitrate"),
                framerate=str(v.get("framerate", "25")),
                gop=v.get("gop"),
                reference_frames=v.get("reference_frames"),
                profile=v.get("profile"),
                level=str(v.get("level", "")),
                audio_codec=v.get("audio_codec", "aac"),
                audio_bitrate=v.get("audio_bitrate"),
                sample_rate=v.get("sample_rate"),
                av1_preset=v.get("av1_preset"),
                av1_segment_ext=v.get("av1_segment_ext"),
            )
            db.add(variant)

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
                job.error_message = error_message
            db.commit()
    except Exception as e:
        db.rollback()
        logging.error(f"DB update live status failed: {e}")
    finally:
        close_db(db)


@live_bp.route("/validate-input", methods=["POST"])
def validate_input():
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL is required"}), 400

    result = validate_input_url(url)
    probe_info = None
    if result.get("probe"):
        probe_info = parse_probe_info(result["probe"])

    return jsonify({
        "valid": result["valid"],
        "message": result["message"],
        "probe": probe_info,
    }), 200 if result["valid"] else 400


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
        "segment_length": int(data.get("segment_length", 4)),
        "hls_list_size": int(data.get("hls_list_size", 6)),
        "hls_flags": data.get("hls_flags", "delete_segments+append_list"),
        "preset": data.get("preset", "ultrafast"),
        "loop_input": bool(data.get("loop_input", False)),
        "variants": data.get("variants", []),
    }


def _validate_channel_request(data: dict):
    """Returns an (error_message, status) tuple, or (None, None) when valid."""
    for field in ("input_url", "variants"):
        if not data.get(field):
            return f"Missing required field: {field}", 400
    if not data.get("variants"):
        return "At least one output variant is required", 400
    av1_error = validate_av1_variants(data.get("variants", []))
    if av1_error:
        return av1_error, 400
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
    data = request.get_json() or {}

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
    data = request.get_json() or {}
    channel_id = data.get("channel_id", "").strip()
    if not channel_id:
        return jsonify({"error": "channel_id is required"}), 400

    result = stop_live_channel(channel_id, db_update_callback=_update_live_status_in_db)
    if not result["success"]:
        return jsonify({"error": result.get("error", "Failed to stop channel")}), 400

    return jsonify({"message": result["message"], "channel_id": channel_id}), 200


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
        db.add(JobVariant(
            job_id=job.job_id,
            width=v.get("width"),
            height=v.get("height"),
            video_codec=v.get("video_codec", "libx264"),
            video_bitrate=v.get("video_bitrate"),
            framerate=str(v.get("framerate", "25")),
            gop=v.get("gop"),
            reference_frames=v.get("reference_frames"),
            profile=v.get("profile"),
            level=str(v.get("level", "")),
            audio_codec=v.get("audio_codec", "aac"),
            audio_bitrate=v.get("audio_bitrate"),
            sample_rate=v.get("sample_rate"),
            av1_preset=v.get("av1_preset"),
            av1_segment_ext=v.get("av1_segment_ext"),
        ))


@live_bp.route("/update", methods=["POST"])
def update_channel():
    """Update an EXISTING live channel in place — never create a duplicate.

    Flow:
      1. Look up the job by channel_id (404 if unknown).
      2. If it is currently running, stop that process first so the new
         settings are applied to a clean slate.
      3. Overwrite the job row + variants, keeping the same job_id.
      4. Restart (was running) or start (was stopped) that same channel_id,
         unless auto_start=false, in which case only the config is saved.
    """
    data = request.get_json() or {}
    channel_id = (data.get("channel_id") or "").strip()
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
        return jsonify({"error": str(e)}), 500
    finally:
        close_db(db)
