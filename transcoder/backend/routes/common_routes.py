from flask import Blueprint, request, jsonify
import json
import logging
from database import get_db, close_db, Job, JobVariant, JobClip
from input_validator import validate_input_url, parse_probe_info
from vod_transcoder import list_active_vod_jobs, get_vod_job_status, get_vod_job_logs
from live_transcoder import list_active_live_channels, get_live_channel_status, get_live_channel_logs
from av1_utils import available_av1_encoders, default_av1_encoder, AV1_ENCODERS, is_av1

common_bp = Blueprint("common", __name__, url_prefix="/api")

TEMPLATES = {
    "4K_AVC": {
        "label": "4K (AVC - H.264)",
        "variants": [
            {"width": 3840, "height": 2160, "video_codec": "libx264", "video_bitrate": 12000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "5.1",
             "audio_codec": "aac", "audio_bitrate": 192000, "sample_rate": 48000},
            {"width": 1920, "height": 1080, "video_codec": "libx264", "video_bitrate": 5000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 1280, "height": 720, "video_codec": "libx264", "video_bitrate": 3000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
        ],
    },
    "4K_HEVC": {
        "label": "4K (HEVC - H.265)",
        "variants": [
            {"width": 3840, "height": 2160, "video_codec": "libx265", "video_bitrate": 8000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "5.1",
             "audio_codec": "aac", "audio_bitrate": 192000, "sample_rate": 48000},
            {"width": 1920, "height": 1080, "video_codec": "libx265", "video_bitrate": 3200000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 1280, "height": 720, "video_codec": "libx265", "video_bitrate": 1700000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
        ],
    },
    "FHD_AVC": {
        "label": "Full HD (AVC - H.264)",
        "variants": [
            {"width": 1920, "height": 1080, "video_codec": "libx264", "video_bitrate": 4000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 1280, "height": 720, "video_codec": "libx264", "video_bitrate": 2000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 960, "height": 540, "video_codec": "libx264", "video_bitrate": 1000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "3.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 640, "height": 360, "video_codec": "libx264", "video_bitrate": 700000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "3.0",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
        ],
    },
    "FHD_HEVC": {
        "label": "Full HD (HEVC - H.265)",
        "variants": [
            {"width": 1920, "height": 1080, "video_codec": "libx265", "video_bitrate": 3000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 1280, "height": 720, "video_codec": "libx265", "video_bitrate": 1500000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 960, "height": 540, "video_codec": "libx265", "video_bitrate": 700000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "3.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 640, "height": 360, "video_codec": "libx265", "video_bitrate": 400000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "3.0",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
        ],
    },
    "HD": {
        "label": "HD (720p)",
        "variants": [
            {"width": 1280, "height": 720, "video_codec": "libx264", "video_bitrate": 2000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 960, "height": 540, "video_codec": "libx264", "video_bitrate": 1000000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "3.1",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 640, "height": 360, "video_codec": "libx264", "video_bitrate": 700000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "3.0",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
        ],
    },
    "FHD_AV1": {
        "label": "Full HD (AV1 - SVT-AV1)",
        "variants": [
            {"width": 1920, "height": 1080, "video_codec": "libsvtav1", "video_bitrate": 2500000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "av1_preset": 8, "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 1280, "height": 720, "video_codec": "libsvtav1", "video_bitrate": 1200000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "4.1",
             "av1_preset": 8, "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
            {"width": 640, "height": 360, "video_codec": "libsvtav1", "video_bitrate": 500000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "3.0",
             "av1_preset": 8, "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
        ],
    },
    "SD": {
        "label": "SD (360p)",
        "variants": [
            {"width": 640, "height": 360, "video_codec": "libx264", "video_bitrate": 700000,
             "framerate": "source", "reference_frames": 4, "profile": "main", "level": "3.0",
             "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000},
        ],
    },
}


# Every template rung follows the source for frame rate, video format and audio sample
# rate; GOP follows the segment length. CBR, as before. The form lets the user change all
# of it.
for _t in TEMPLATES.values():
    for _v in _t["variants"]:
        _v.setdefault("rate_control", "cbr")
        _v.setdefault("gop_seconds", "source")
        _v.setdefault("video_format", "source")
        _v.pop("sample_rate", None)


def _int_arg(name: str, default: int) -> int:
    try:
        return int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default


@common_bp.route("/options/advanced", methods=["GET"])
def advanced_settings():
    """The advanced settings a VOD job and a live channel accept, with their defaults (the
    values used when a job does not set them)."""
    import advanced_options
    resp = jsonify({"vod": advanced_options.schema("vod"), "live": advanced_options.schema("live")})
    resp.headers["Cache-Control"] = "max-age=3600"
    return resp


@common_bp.route("/templates", methods=["GET"])
def get_templates():
    """Serve quick templates. AV1 templates are remapped to an AV1 encoder this
    server actually has (or dropped entirely if none is available), so applying
    a template never yields a codec the FFmpeg build can't run."""
    avail = available_av1_encoders()
    if avail is None:
        # Detection unavailable — serve templates as-is.
        return jsonify(TEMPLATES), 200

    out = {}
    for key, tmpl in TEMPLATES.items():
        has_av1 = any(is_av1(v.get("video_codec", "")) for v in tmpl["variants"])
        if not has_av1:
            out[key] = tmpl
            continue
        if not avail:
            continue  # no AV1 encoder on this build -> drop AV1 template
        enc = default_av1_encoder()
        remapped = dict(tmpl)
        remapped["variants"] = [
            {**v, "video_codec": enc} if is_av1(v.get("video_codec", "")) else v
            for v in tmpl["variants"]
        ]
        out[key] = remapped
    return jsonify(out), 200


@common_bp.route("/av1-encoders", methods=["GET"])
def get_av1_encoders():
    """Report which AV1 encoders this server's FFmpeg supports, so the UI only
    offers libraries that will actually work. `available` is null when detection
    could not be run (FFmpeg not found), in which case the UI offers all three."""
    avail = available_av1_encoders()
    return jsonify({
        "all": sorted(AV1_ENCODERS),
        "available": None if avail is None else sorted(avail),
        "default": default_av1_encoder(),
    }), 200


@common_bp.route("/probe", methods=["POST"])
def probe_input():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL is required"}), 400

    validation = validate_input_url(url)
    if validation.get("busy"):
        return jsonify({"error": validation["message"]}), 429
    probe_info = None
    if validation.get("probe"):
        probe_info = parse_probe_info(validation["probe"])

    return jsonify({
        "valid": validation["valid"],
        "message": validation["message"],
        "probe": probe_info,
        "raw_probe": validation.get("probe"),
    }), 200 if validation["valid"] else 400


@common_bp.route("/jobs", methods=["GET"])
def list_jobs():
    db = get_db()
    if db is None:
        return jsonify({"error": "Database unavailable"}), 503

    try:
        page = max(1, _int_arg("page", 1))
        per_page = min(200, max(1, _int_arg("per_page", 20)))
        job_type = request.args.get("type")
        status = request.args.get("status")

        query = db.query(Job)
        if job_type:
            query = query.filter(Job.type == job_type.upper())
        if status:
            query = query.filter(Job.status == status.upper())

        total = query.count()
        jobs = query.order_by(Job.created_at.desc()).offset((page - 1) * per_page).limit(per_page).all()

        job_list = []
        for j in jobs:
            d = _serialize_job(j, summary=True)
            # LIVE has no known end, so it never carries a completion
            # percentage — the UI shows "Running" instead of a bar.
            if j.type == "LIVE":
                d["progress_pct"] = None
                if j.status == "RUNNING":
                    try:
                        s = get_live_channel_status(j.job_id)
                        d["loop_active"] = s.get("loop", False)
                        d["restart_count"] = s.get("restart_count", 0)
                        inputs = s.get("inputs") or {}
                        if len(inputs.get("items") or []) > 1:
                            d["input_name"] = next((i["name"] for i in inputs["items"]
                                                    if i["id"] == inputs["active"]), None)
                    except Exception:
                        pass
            elif j.status in ("RUNNING", "PENDING"):
                live = get_vod_job_status(j.job_id)
                if live.get("status") != "NOT_FOUND":
                    d["progress_pct"] = live.get("progress_pct", 0)
                    d["stage"] = live.get("stage") or d.get("stage")
                else:
                    d["progress_pct"] = j.progress_pct or 0
            elif j.status == "COMPLETED":
                d["progress_pct"] = 100
            else:
                d["progress_pct"] = None
            job_list.append(d)

        return jsonify({
            "total": total,
            "page": page,
            "per_page": per_page,
            "jobs": job_list,
        }), 200
    except Exception as e:
        logging.error(f"List jobs error: {e}")
        logging.exception("Request failed")
        return jsonify({"error": f"The request failed ({type(e).__name__}); see the server log."}), 500
    finally:
        close_db(db)


@common_bp.route("/jobs/summary", methods=["GET"])
def jobs_summary():
    """Everything the Jobs page's tiles need, in one small call: counts by status, and what
    is encoding or on air now."""
    from sqlalchemy import func
    db = get_db()
    if db is None:
        return jsonify({"error": "Database unavailable"}), 503
    try:
        rows = db.query(Job.type, Job.status, func.count(Job.id)).group_by(Job.type, Job.status).all()
    finally:
        close_db(db)
    by_status, by_type = {}, {"VOD": {}, "LIVE": {}}
    for kind, status, n in rows:
        by_status[status] = by_status.get(status, 0) + n
        by_type.setdefault(kind, {})[status] = n
    vod = list_active_vod_jobs()
    return jsonify({
        "by_status": by_status,
        "by_type": by_type,
        "vod_running": sum(1 for j in vod if j.get("status") == "RUNNING"),
        "vod_queued": sum(1 for j in vod if j.get("status") == "PENDING"),
        "live_running": len(list_active_live_channels()),
    }), 200


@common_bp.route("/jobs/<job_id>", methods=["GET"])
def get_job(job_id):
    db = get_db()
    if db is None:
        return jsonify({"error": "Database unavailable"}), 503

    try:
        job = db.query(Job).filter(Job.job_id == job_id).first()
        if not job:
            return jsonify({"error": "Job not found"}), 404

        variants = db.query(JobVariant).filter(JobVariant.job_id == job_id).all()
        clips = db.query(JobClip).filter(JobClip.job_id == job_id).order_by(JobClip.clip_order).all()

        job_data = _serialize_job(job)
        job_data["variants"] = [_serialize_variant(v) for v in variants]
        job_data["clips"] = [_serialize_clip(c) for c in clips]
        # The job exactly as submitted ("source" kept literally), for Clone / Copy config.
        cfg = _loads(job.config_json)
        if cfg:
            cfg.pop("mediapackage_password", None)
            cfg.setdefault("esam_scc_xml", job.esam_scc_xml or "")
            cfg.setdefault("esam_mcc_xml", job.esam_mcc_xml or "")
            job_data["config"] = cfg

        # Merge live status if job is running
        if job.status == "RUNNING":
            if job.type == "VOD":
                live_status = get_vod_job_status(job_id)
            else:
                live_status = get_live_channel_status(job_id)
            if live_status.get("status") not in ("NOT_FOUND",):
                job_data["live_status"] = live_status

        return jsonify(job_data), 200
    except Exception as e:
        logging.error(f"Get job error: {e}")
        logging.exception("Request failed")
        return jsonify({"error": f"The request failed ({type(e).__name__}); see the server log."}), 500
    finally:
        close_db(db)


@common_bp.route("/jobs/<job_id>/logs", methods=["GET"])
def get_job_logs(job_id):
    tail = min(20000, max(1, _int_arg("tail", 100)))
    log_type = request.args.get("type", "job")
    db = get_db()
    job = None
    if db:
        try:
            job = db.query(Job).filter(Job.job_id == job_id).first()
        finally:
            close_db(db)

    if job and job.type == "LIVE":
        logs = get_live_channel_logs(job_id, tail)
    else:
        logs = get_vod_job_logs(job_id, tail, log_type)

    # Fall back to DB error_message when no log file is available (older jobs)
    if not logs and job and job.error_message:
        logs = f"[No log file found. Last recorded error:]\n\n{job.error_message}"

    return jsonify({"job_id": job_id, "type": log_type, "logs": logs}), 200


@common_bp.route("/jobs/<job_id>", methods=["DELETE"])
def delete_job(job_id):
    db = get_db()
    if db is None:
        return jsonify({"error": "Database unavailable"}), 503
    try:
        job = db.query(Job).filter(Job.job_id == job_id).first()
        if not job:
            return jsonify({"error": "Job not found"}), 404
        if job.status in ("RUNNING", "PENDING"):
            return jsonify({"error": "Cannot delete a running or queued job. Stop it first."}), 400
        if job.retained_path:
            import shutil
            shutil.rmtree(job.retained_path, ignore_errors=True)
        db.delete(job)
        db.commit()
        return jsonify({"message": "Job deleted"}), 200
    except Exception as e:
        db.rollback()
        logging.exception("Request failed")
        return jsonify({"error": f"The request failed ({type(e).__name__}); see the server log."}), 500
    finally:
        close_db(db)


@common_bp.route("/status", methods=["GET"])
def system_status():
    vod_jobs = list_active_vod_jobs()
    live_channels = list_active_live_channels()
    return jsonify({
        "active_vod_jobs": len(vod_jobs),
        "active_live_channels": len(live_channels),
        "vod_jobs": vod_jobs,
        "live_channels": live_channels,
    }), 200


# Large or detail-only fields left out of the Jobs list: each list row stays a few hundred
# bytes however big a job's ESAM XML is. GET /api/jobs/<id> returns them.
_DETAIL_ONLY = ("esam_scc_xml", "esam_mcc_xml", "options", "resolved", "hls_playlist_type",
                "hls_flags", "hls_list_size", "subtitle_url", "subtitle_language",
                "mediapackage_user", "s3_cloudfront_domain")


def _serialize_job(j: Job, summary: bool = False) -> dict:
    d = _serialize_job_full(j)
    if summary:
        for k in _DETAIL_ONLY:
            d.pop(k, None)
        if d.get("error_message") and len(d["error_message"]) > 500:
            d["error_message"] = d["error_message"][:500] + "…"
    return d


def _serialize_job_full(j: Job) -> dict:
    return {
        "id": j.id,
        "job_id": j.job_id,
        "type": j.type,
        "status": j.status,
        "name": j.name,
        "input_url": j.input_url,
        "input_type": j.input_type,
        "output_type": j.output_type,
        "output_destination": j.output_destination,
        "s3_bucket": j.s3_bucket,
        "s3_path": j.s3_path,
        "s3_cloudfront_domain": j.s3_cloudfront_domain,
        "local_path": j.local_path,
        "mediapackage_url": j.mediapackage_url,
        "mediapackage_user": j.mediapackage_user,
        # Write-only: the stored password never leaves the server. The UI learns only
        # whether one is set, and an edit that leaves it blank keeps the stored value.
        "mediapackage_password_set": bool(j.mediapackage_password),
        "rtmp_output_url": j.rtmp_output_url,
        "master_filename": j.master_filename,
        "segment_length": j.segment_length,
        "hls_playlist_type": j.hls_playlist_type,
        "hls_flags": j.hls_flags,
        "hls_list_size": j.hls_list_size,
        "preset": j.preset,
        "loop_input": bool(j.loop_input) if j.loop_input is not None else False,
        "subtitle_url": j.subtitle_url,
        "subtitle_language": j.subtitle_language,
        "esam_enabled": j.esam_enabled,
        "esam_scc_xml": j.esam_scc_xml,
        "esam_mcc_xml": j.esam_mcc_xml,
        "playback_url": j.playback_url,
        "error_message": j.error_message,
        "stage": j.stage,
        "error_stage": j.error_stage,
        "progress_pct": 100 if j.status == "COMPLETED" else j.progress_pct,
        "options": _loads(j.options_json),
        "resolved": _loads(j.resolved_json),
        "upload_retryable": bool(j.retained_path) and j.status == "FAILED",
        "started_at": j.started_at.isoformat() if j.started_at else None,
        "completed_at": j.completed_at.isoformat() if j.completed_at else None,
        "created_at": j.created_at.isoformat() if j.created_at else None,
    }


def _loads(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _serialize_variant(v: JobVariant) -> dict:
    extra = _loads(v.options_json) or {}
    base = {
        "id": v.id,
        "width": v.width,
        "height": v.height,
        "video_codec": v.video_codec,
        "video_bitrate": v.video_bitrate,
        "framerate": v.framerate,
        "gop": v.gop,
        "reference_frames": v.reference_frames,
        "profile": v.profile,
        "level": v.level,
        "audio_codec": v.audio_codec,
        "audio_bitrate": v.audio_bitrate,
        "sample_rate": v.sample_rate,
        "av1_preset": v.av1_preset,
        "av1_segment_ext": v.av1_segment_ext,
    }
    if extra.get("resolution") == "source":
        base["width"] = base["height"] = None
    return {**base, **extra}


def _serialize_clip(c: JobClip) -> dict:
    return {
        "id": c.id,
        "start_timecode": c.start_timecode,
        "end_timecode": c.end_timecode,
        "clip_order": c.clip_order,
    }
