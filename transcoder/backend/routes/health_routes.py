"""Health and metrics.

- GET /api/health  — what the UI's health pill and operators read (public path
  /transcoder/health): database, schema revision, ffmpeg/ffprobe, the AV1 encoders this
  build has, free disk, and what is running. Always 200 while the process can answer;
  `status` is "ok" or "degraded" and `degraded` names what is wrong. The ALB checks
  /transcoder/healthz instead, which nginx answers without touching the backend.
- GET /api/metrics — Prometheus text format. nginx/ALB restrict it to the monitoring net.
"""
import logging
import subprocess
import threading
import time
from datetime import datetime, timezone

from flask import Blueprint, Response, jsonify
from sqlalchemy import text

from config import get_settings

health_bp = Blueprint("health", __name__, url_prefix="/api")

_TOOL_CACHE = {}
_TOOL_TTL_S = 300


def _tool_version(path: str) -> dict:
    """`<tool> -version`, cached for five minutes (health is polled)."""
    hit = _TOOL_CACHE.get(path)
    if hit and time.monotonic() - hit[0] < _TOOL_TTL_S:
        return hit[1]
    try:
        out = subprocess.run([path, "-hide_banner", "-version"], capture_output=True,
                             text=True, timeout=10)
        first = (out.stdout or "").splitlines()[0] if out.stdout else ""
        info = {"ok": out.returncode == 0, "version": first, "path": path}
    except Exception as e:
        info = {"ok": False, "version": "", "path": path, "detail": f"{path}: {e}"}
    _TOOL_CACHE[path] = (time.monotonic(), info)
    return info


def _database() -> dict:
    import database
    if database.engine is None or database.SessionLocal is None:
        return {"ok": False, "detail": "The database is not connected; jobs are not persisted."}
    try:
        with database.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "detail": f"The database does not answer: {type(e).__name__}"}


def _schema() -> dict:
    import database
    if database.engine is None:
        return {"ok": False, "detail": "No database connection."}
    from migrations import schema_status
    return schema_status(database.engine)


def _disk(settings) -> dict:
    from safety import disk_free_bytes
    free = disk_free_bytes(settings.work_dir)
    need = settings.min_free_disk_gb * 1024 ** 3
    return {"ok": free >= need, "path": str(settings.work_dir),
            "free_gb": round(free / 1024 ** 3, 1), "min_free_gb": settings.min_free_disk_gb,
            "detail": "" if free >= need else
            f"Only {free / 1024 ** 3:.1f} GB free in {settings.work_dir}; new jobs are refused."}


def _directories(settings) -> dict:
    from config import writable_dir
    paths = {"data": settings.data_dir, "work": settings.work_dir, "logs": settings.log_dir}
    if settings.output_root is not None:
        paths["output"] = settings.output_root
    bad = [f"{k}={v}" for k, v in paths.items() if not writable_dir(v)]
    return {"ok": not bad, "paths": {k: str(v) for k, v in paths.items()},
            "detail": "" if not bad else
            "Not writable by the service: " + ", ".join(bad) + ". On a server they must be under /var/lib/transcoder."}


def _running() -> dict:
    from vod_transcoder import list_active_vod_jobs
    from live_transcoder import list_active_live_channels
    return {
        "vod_running": sum(1 for j in list_active_vod_jobs() if j.get("status") == "RUNNING"),
        "vod_queued": sum(1 for j in list_active_vod_jobs() if j.get("status") == "PENDING"),
        "live_running": len(list_active_live_channels()),
    }


# The full check (two subprocesses, database queries, disk) runs at most once per
# HEALTH_INTERVAL_S (an hour): every page load reads the cached result, so the UI's health dot
# costs nothing. A failure a job runs into (FFmpeg missing, database error) is recorded at once
# with mark_degraded() and shows until the next full check.
_cache = {"key": None, "at": 0.0, "checks": None}
_cache_lock = threading.Lock()


def _compute_checks(s) -> dict:
    from av1_utils import available_av1_encoders
    av1 = available_av1_encoders()
    checks = {
        "database": _database(),
        "schema": _schema(),
        "ffmpeg": _tool_version(s.ffmpeg_path),
        "ffprobe": _tool_version(s.ffprobe_path),
        "av1": {"ok": True, "available": sorted(av1) if av1 is not None else None},
        "disk": _disk(s),
        "directories": _directories(s),
    }
    if checks["database"]["ok"] is False:
        checks["schema"] = {"ok": False, "detail": "Database unavailable."}
    return checks


def cached_checks(force: bool = False) -> tuple:
    """(checks, checked_at): recomputed when older than HEALTH_INTERVAL_S."""
    s = get_settings()
    now = time.time()
    with _cache_lock:
        fresh = (_cache["checks"] is not None and _cache["key"] is s
                 and now - _cache["at"] < max(1, s.health_interval_s))
        if fresh and not force:
            return _cache["checks"], _cache["at"]
    checks = _compute_checks(s)
    with _cache_lock:
        _cache.update(key=s, at=now, checks=checks)
    return checks, now


def mark_degraded(name: str, detail: str) -> None:
    """Record a failure seen outside the hourly check, so the health dot turns red now."""
    with _cache_lock:
        if _cache["checks"] is not None:
            _cache["checks"] = {**_cache["checks"], name: {"ok": False, "detail": detail}}


def clear_cache() -> None:
    with _cache_lock:
        _cache.update(key=None, at=0.0, checks=None)


_refresher = None


def start_health_refresher(settings) -> None:
    """Run the full check at startup and then every HEALTH_INTERVAL_S, in the background."""
    global _refresher
    if _refresher is not None or settings.health_interval_s <= 0:
        return

    def loop():
        while True:
            try:
                cached_checks(force=True)
            except Exception as e:
                logging.warning(f"Health check failed: {e}")
            time.sleep(settings.health_interval_s)

    _refresher = threading.Thread(target=loop, name="health", daemon=True)
    _refresher.start()


@health_bp.route("/health", methods=["GET"])
def health():
    s = get_settings()
    checks, checked_at = cached_checks()
    degraded = [name for name, c in checks.items() if not c.get("ok", True)]
    resp = jsonify({
        "status": "ok" if not degraded else "degraded",
        "service": "transcoder-api",
        "env": s.env,
        "checked_at": datetime.fromtimestamp(checked_at, timezone.utc).isoformat(),
        "degraded": degraded,
        "checks": checks,
        "running": _running(),
        "limits": {"max_vod_jobs": s.max_vod_jobs, "max_live_channels": s.max_live_channels},
        # What the forms may offer in this environment.
        "ui": {"vod_destinations": list(s.allowed_vod_destinations),
               "live_destinations": list(s.allowed_live_destinations)},
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


@health_bp.route("/metrics", methods=["GET"])
def metrics():
    s = get_settings()
    from live_transcoder import _live_channels
    from safety import disk_free_bytes

    lines = []

    def metric(name, kind, help_text, samples):
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        for labels, value in samples:
            label = ",".join(f'{k}="{v}"' for k, v in labels.items())
            lines.append(f"{name}{{{label}}} {value}" if label else f"{name} {value}")

    env = {"env": s.env}
    running = _running()
    metric("transcoder_up", "gauge", "1 while the API answers.", [(env, 1)])
    metric("transcoder_vod_jobs_running", "gauge", "VOD jobs encoding now.",
           [(env, running["vod_running"])])
    metric("transcoder_vod_jobs_queued", "gauge", "VOD jobs waiting for a worker.",
           [(env, running["vod_queued"])])
    metric("transcoder_live_channels_running", "gauge", "Live channels on air now.",
           [(env, running["live_running"])])
    metric("transcoder_live_loop_restarts", "gauge",
           "Loop restarts summed over the running live channels.",
           [(env, sum(int(p.get("restart_count", 0)) for p in list(_live_channels.values())))])
    metric("transcoder_work_disk_free_bytes", "gauge", "Free bytes on the work volume.",
           [(env, disk_free_bytes(s.work_dir))])
    db = _database()
    metric("transcoder_database_up", "gauge", "1 when the database answers.",
           [(env, 1 if db["ok"] else 0)])
    if db["ok"]:
        import database
        from database import Job
        from sqlalchemy import func
        session = database.SessionLocal()
        try:
            rows = session.query(Job.type, Job.status, func.count()).group_by(Job.type, Job.status).all()
        finally:
            session.close()
        metric("transcoder_jobs", "gauge", "Jobs in the database by type and status.",
               [({**env, "type": t, "status": st}, n) for t, st, n in rows])
    return Response("\n".join(lines) + "\n", mimetype="text/plain; version=0.0.4")
