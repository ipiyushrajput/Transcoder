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
                             set_live_overlays, live_inputs_status, set_live_inputs, cancel_start, LIVE_OPTION_KEYS)
import json
import time
from config import get_settings
from safety import check_job_urls, check_s3_destination, confine_output_path, ensure_free_space, UnsafeRequest
from av1_utils import validate_av1_variants

live_bp = Blueprint("live", __name__, url_prefix="/api/live")


def _update_live_status_in_db(channel_id: str, status: str, pid: int = None, error_message: str = None):
    db = get_db()
    if not db:
        return
    try:
        job = db.query(Job).filter(Job.job_id == channel_id).first()
        if job:
            if status == "RUNNING" and job.status != "RUNNING":     # not a loop restart
                job.started_at, job.completed_at, job.error_message = datetime.utcnow(), None, None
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
    if isinstance(data, dict):
        import live_inputs
        err = live_inputs.apply(data)            # the default input becomes the request's input
        if err:
            return err, 400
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


# ---------------------------------------------------------------------------- starting ---
# Every start (new channel, edit, Start button) goes the same way: the settings are saved with
# status PENDING ("Starting"), and a background thread reads the input and launches FFmpeg. An
# input that does not answer can take a minute, longer than a browser waits: the request then
# answers "starting" and the row tells how it went.
START_WAIT_SECONDS = 20
STILL_STARTING = "This channel is still starting. Wait a moment, or stop it first."


class _Start:
    def __init__(self):
        self.cancelled, self.done = threading.Event(), threading.Event()
        self.result = {}


_starting = {}                       # channel_id -> _Start
_starting_guard = threading.Lock()


def _reserve(channel_id: str):
    """(_Start, None, None), or (None, message, status). Channels still starting count."""
    cap = get_settings().max_live_channels
    with _starting_guard:
        if channel_id in _starting:
            return None, STILL_STARTING, 409
        active = [c.get("channel_id") for c in list_active_live_channels()]
        others = sum(1 for c in active if c != channel_id) + sum(1 for c in _starting if c not in active)
        if others >= cap:
            return None, f"The maximum of {cap} live channels is already running. Stop one first.", 429
        _starting[channel_id] = start = _Start()
        return start, None, None


def _release(channel_id: str, start: _Start) -> None:
    with _starting_guard:
        if _starting.get(channel_id) is start:
            del _starting[channel_id]


def _run_start(start: _Start, cfg: dict, stop_first: bool) -> None:
    channel_id = cfg["channel_id"]
    try:
        if stop_first and not start.cancelled.is_set():
            stopped = stop_live_channel(channel_id)
            if not stopped.get("success"):
                # Not fatal: the process may already be gone (e.g. after a restart of the API).
                logging.warning(f"Live restart: stop for {channel_id} reported: {stopped.get('error')}")
        result = start_live_channel(cfg, db_update_callback=_update_live_status_in_db, cancelled=start.cancelled)
    except Exception as e:
        logging.exception(f"Live channel {channel_id} could not start")
        result = {"success": False, "error": f"The start failed ({type(e).__name__}); see the server log."}
    try:
        if not result.get("cancelled") and not start.cancelled.is_set():
            _record_start(channel_id, result)
    finally:
        start.result = result
        _release(channel_id, start)
        start.done.set()


def _record_start(channel_id: str, result: dict) -> None:
    db = get_db()
    if db is None:
        return
    try:
        job = db.query(Job).filter(Job.job_id == channel_id).first()
        if job is None:
            return
        if result.get("success"):
            job.playback_url = result.get("playback_url") or job.playback_url
            # start_live_channel reported RUNNING itself; a run that has ended since stays ended.
            if job.status == "PENDING":
                job.status, job.started_at, job.process_pid = "RUNNING", datetime.utcnow(), result.get("pid")
        else:
            job.status, job.completed_at = "FAILED", datetime.utcnow()
            job.error_message = f"Could not start: {result.get('error')}"[-8000:]
        db.commit()
    except Exception as e:
        db.rollback()
        logging.error(f"DB save of a live start failed: {e}")
    finally:
        close_db(db)


def _launch(start: _Start, cfg: dict, message: str, stop_first: bool = False, **extra):
    """Start in the background and wait a little: most starts, and most errors, take seconds."""
    channel_id = cfg["channel_id"]
    threading.Thread(target=_run_start, args=(start, cfg, stop_first), daemon=True,
                     name=f"live-start-{channel_id[:8]}").start()
    if not start.done.wait(START_WAIT_SECONDS):
        return jsonify({"message": "The input is slow to answer; the channel is still starting.",
                        "channel_id": channel_id, "status": "PENDING", **extra}), 202
    result = start.result
    if start.cancelled.is_set() or result.get("cancelled"):
        return jsonify({"message": "The channel was stopped before it started.", "channel_id": channel_id,
                        "status": "STOPPED", **extra}), 200
    if not result.get("success"):
        return jsonify({"error": result.get("error", "Failed to start channel")}), 500
    return jsonify({"message": message, "channel_id": channel_id, "status": "RUNNING",
                    "playback_url": result.get("playback_url"), **extra}), 200


@live_bp.route("/start", methods=["POST"])
def start_channel():
    data = request.get_json(silent=True)

    err, code = _validate_channel_request(data)
    if err:
        return jsonify({"error": err}), code

    channel_id = str(uuid.uuid4())
    start, err, code = _reserve(channel_id)
    if err:
        return jsonify({"error": err}), code
    cfg = _build_channel_config(data, channel_id)
    # Saved before it starts: a request that is given up on leaves a channel that can be seen
    # and stopped, not a second one writing to the same place.
    db = get_db()
    try:
        if db is None:
            raise RuntimeError("no database")
        job = Job(job_id=channel_id, type="LIVE")
        db.add(job)
        _apply_config_to_job(db, job, cfg, "", "PENDING")
        db.commit()
    except Exception as e:
        _release(channel_id, start)
        if db is not None:
            db.rollback()
        logging.error(f"DB save live channel failed: {e}")
        return jsonify({"error": "The channel could not be saved, so it was not started."}), 503
    finally:
        if db is not None:
            close_db(db)

    response, status = _launch(start, cfg, "Live channel started successfully")
    if status == 500:
        _forget_failed(channel_id)         # the form shows why, and is still filled in
    return response, status


def _forget_failed(channel_id: str) -> None:
    db = get_db()
    if db is None:
        return
    try:
        job = db.query(Job).filter(Job.job_id == channel_id, Job.status == "FAILED").first()
        if job:
            db.delete(job)
            db.commit()
    except Exception as e:
        db.rollback()
        logging.error(f"DB cleanup of a failed start: {e}")
    finally:
        close_db(db)


@live_bp.route("/<channel_id>/start", methods=["POST"])
def start_existing_channel(channel_id):
    """Start a stopped channel again: same id, same saved settings."""
    from lifecycle import _live_config_from_job
    db = get_db()
    if db is None:
        return jsonify({"error": "Database unavailable"}), 503
    start = None
    try:
        job = db.query(Job).filter(Job.job_id == channel_id).first()
        if not job:
            return jsonify({"error": "Live channel not found"}), 404
        if job.type != "LIVE":
            return jsonify({"error": "Only live channels can be started again. Clone a VOD job instead."}), 400
        if channel_id in {c.get("channel_id") for c in list_active_live_channels()}:
            return jsonify({"message": "The channel is already running.", "channel_id": channel_id,
                            "status": "RUNNING", "playback_url": job.playback_url}), 200
        variants = db.query(JobVariant).filter(JobVariant.job_id == channel_id).all()
        cfg = _live_config_from_job(job, variants)
        err, code = _validate_channel_request(cfg)
        if err:
            return jsonify({"error": err}), code
        start, err, code = _reserve(channel_id)
        if err:
            return jsonify({"error": err}), code
        job.status, job.error_message, job.process_pid = "PENDING", None, None
        job.started_at = job.completed_at = None
        options = json.loads(job.options_json or "{}")
        if options.pop("active_input", None):         # it starts with the default input
            job.options_json = json.dumps(options)
        db.commit()
    except Exception as e:
        db.rollback()
        if start:
            _release(channel_id, start)
        logging.exception("Live start failed")
        return jsonify({"error": f"The start failed ({type(e).__name__}); see the server log."}), 500
    finally:
        close_db(db)
    return _launch(start, cfg, "Live channel started")


@live_bp.route("/stop", methods=["POST"])
def stop_channel():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    channel_id = data.get("channel_id", "").strip()
    if not channel_id:
        return jsonify({"error": "channel_id is required"}), 400

    with _starting_guard:
        start = _starting.pop(channel_id, None)
    if start is not None:
        cancel_start(start.cancelled)          # from here it is either running, or never will be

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
                    return jsonify({"message": "The start was cancelled" if start is not None else
                                    "Channel was not running; marked stopped",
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
    import overlays
    now = time.time()
    items = _not_over(data["overlays"])        # overlays that are over need no more checks
    body = {"overlays": items}
    err = _overlays_problem(body, running={it["id"]: it for it in ctl.items()})
    if err:
        return jsonify({"error": err, "earliest_start": overlays.iso(now + overlays.LIVE_LEAD_S + 1)}), 400
    set_live_overlays(channel_id, body["overlays"])
    save_live_options(channel_id, {"overlays": body["overlays"]})
    return jsonify(ctl.status()), 200


def save_live_options(channel_id: str, changes: dict, **columns) -> None:
    """Keep what was changed on a running channel, for its next start."""
    db = get_db()
    if db is None:
        return
    try:
        job = db.query(Job).filter(Job.job_id == channel_id, Job.type == "LIVE").first()
        if job:
            job.options_json = json.dumps({**json.loads(job.options_json or "{}"), **changes})
            for k, v in columns.items():
                setattr(job, k, v)
            db.commit()
    except Exception as e:
        db.rollback()
        logging.error(f"DB save of live options failed: {e}")
    finally:
        close_db(db)


NOT_HERE = "The channel is not running here, or its output cannot switch inputs."


@live_bp.route("/<channel_id>/inputs", methods=["GET"])
def get_inputs(channel_id):
    status = live_inputs_status(channel_id)
    return (jsonify(status), 200) if status else (jsonify({"error": NOT_HERE}), 404)


@live_bp.route("/<channel_id>/inputs", methods=["PUT"])
def put_inputs(channel_id):
    """Replace a running channel's list: {"inputs", "default_input", "auto_switch"}. Nothing
    on air changes."""
    import live_inputs
    if live_inputs_status(channel_id) is None:
        return jsonify({"error": NOT_HERE}), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data.get("inputs"):
        return jsonify({"error": "inputs must be a list with at least one input"}), 400
    body = {k: data[k] for k in ("inputs", "default_input", "auto_switch") if k in data}
    err = live_inputs.apply(body)
    err = err or set_live_inputs(channel_id, body["inputs"], body["default_input"], body.get("auto_switch", False))
    if err:
        return jsonify({"error": err}), 400
    save_live_options(channel_id, {"inputs": body["inputs"], "default_input": body["default_input"],
                                   "auto_switch": body.get("auto_switch", False)},
                      input_url=body["input_url"], input_type=body["input_type"], loop_input=body["loop_input"])
    return jsonify(live_inputs_status(channel_id)), 200


@live_bp.route("/<channel_id>/inputs/switch", methods=["POST"])
def switch_input(channel_id):
    """{"input": id} brings another input on air; {"cancel": true} gives up a switch."""
    import live_switch
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    result = live_switch.cancel(channel_id) if data.get("cancel") is True else \
        live_switch.request(channel_id, str(data.get("input") or ""))
    if not result["success"]:
        return jsonify({"error": result["error"]}), result["code"]
    return jsonify({"message": result["message"], **(live_inputs_status(channel_id) or {})}), 200


@live_bp.route("/inputs/check", methods=["POST"])
def check_input():
    """{"url", "type"}: connect once, and return what the input is and a picture of it."""
    import live_inputs
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    item = {"id": "x", "name": "Input", "url": data.get("url"), "type": data.get("type")}
    err = live_inputs.problem([item])
    if err:
        return jsonify({"error": err}), 400
    result = live_inputs.check(item["url"].strip(), item["type"].upper())
    if result.pop("busy", False):
        return jsonify({"error": result["message"]}), 429
    return jsonify(result), 200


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
    if status == "PENDING":
        job.started_at = job.completed_at = None      # of the previous run

    # Replace the variant set wholesale — an edit may add/remove rungs.
    db.query(JobVariant).filter(JobVariant.job_id == job.job_id).delete()
    for v in cfg.get("variants", []):
        db.add(_variant_row(job.job_id, v))


@live_bp.route("/update", methods=["POST"])
def update_channel():
    """Update an EXISTING live channel in place, never a duplicate.

    1. Look up the job by channel_id (404 if unknown).
    2. Save the edited settings on it, so they are kept even when the start fails.
    3. Stop it if it runs, then start it again under the same id (see _launch), unless
       auto_start=false: then the settings are only saved, and a running channel is stopped.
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
    start = None
    auto_start = bool(data.get("auto_start", True))
    try:
        job = db.query(Job).filter(Job.job_id == channel_id).first()
        if not job:
            return jsonify({"error": "Live channel not found"}), 404
        if job.type != "LIVE":
            return jsonify({"error": "Only LIVE channels can be edited"}), 400
        # One change per channel at a time: two would both start FFmpeg, and the first would
        # no longer be tracked.
        start, err, code = _reserve(channel_id)
        if err and (auto_start or code == 409):
            return jsonify({"error": err}), code

        was_running = job.status == "RUNNING"
        cfg = _build_channel_config(data, channel_id)
        # The password is write-only in the UI: blank on an edit means "keep the stored one".
        if not cfg.get("mediapackage_password") and job.mediapackage_password:
            cfg["mediapackage_password"] = job.mediapackage_password

        if not auto_start:
            if was_running:
                stop_live_channel(channel_id)
            status = "STOPPED" if was_running else job.status
            _apply_config_to_job(db, job, cfg, "", status)
            if was_running:
                job.completed_at = datetime.utcnow()
            db.commit()
            if start:
                _release(channel_id, start)
            return jsonify({"message": "Live channel updated", "channel_id": channel_id, "status": status,
                            "was_running": was_running, "playback_url": job.playback_url or ""}), 200

        _apply_config_to_job(db, job, cfg, "", "PENDING")
        db.commit()
    except Exception as e:
        db.rollback()
        if start:
            _release(channel_id, start)
        logging.exception("Live update failed")
        return jsonify({"error": f"The update failed ({type(e).__name__}); see the server log."}), 500
    finally:
        close_db(db)
    return _launch(start, cfg, "Live channel updated and restarted", stop_first=was_running, was_running=was_running)
