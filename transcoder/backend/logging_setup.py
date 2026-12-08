"""Process logging.

Everything goes to stdout, which systemd sends to journald (and the CloudWatch agent ships
from there). Deployed environments write one JSON object per line so the log pipeline can
index fields; TRANSCODER_ENV=local keeps the readable text format and also writes
TRANSCODER_LOG_DIR/transcoder.log as before. Per-channel FFmpeg logs are separate files in
TRANSCODER_LOG_DIR, written by the transcoders.
"""
import json
import logging
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

_CONFIGURED = False


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def configure_logging(settings) -> None:
    """Idempotent: gunicorn and tests may build the app more than once."""
    global _CONFIGURED
    if _CONFIGURED:
        return
    from config import writable_dir
    # Never let an unwritable log directory stop the API from booting: log to stdout
    # (journald) regardless, and let /api/health report the directory as a problem.
    log_dir_ok = writable_dir(settings.log_dir)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)

    stream = logging.StreamHandler(sys.stdout)
    if settings.is_local:
        text = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        stream.setFormatter(text)
        if log_dir_ok:
            file_handler = RotatingFileHandler(settings.log_dir / "transcoder.log",
                                               maxBytes=50 * 1024 * 1024, backupCount=10)
            file_handler.setFormatter(text)
            root.addHandler(file_handler)
    else:
        stream.setFormatter(JsonFormatter())
    root.addHandler(stream)

    # Request lines are nginx's job; werkzeug's would duplicate them.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    if not log_dir_ok:
        logging.error(f"Log directory {settings.log_dir} is not writable; channel logs cannot be "
                      f"written and jobs will fail until TRANSCODER_LOG_DIR points somewhere this "
                      f"service may write (on a server: under /var/lib/transcoder).")
    if getattr(settings, "db_note", ""):
        logging.info(settings.db_note)
    _CONFIGURED = True


def rotate_channel_log(path, keep: int = 3) -> None:
    """Keep the previous runs of a channel's log: name.log -> name.log.1 -> ... -> .{keep}.

    Channel logs are named after the channel, so a re-run (or a live edit/restart) would
    otherwise overwrite the log of the run before it — often the one being investigated."""
    import os
    p = str(path)
    if not os.path.exists(p) or os.path.getsize(p) == 0:
        return
    for i in range(keep, 0, -1):
        src = p if i == 1 else f"{p}.{i - 1}"
        dst = f"{p}.{i}"
        if os.path.exists(src):
            try:
                os.replace(src, dst)
            except OSError:
                pass
