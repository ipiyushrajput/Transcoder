"""gunicorn settings for the Transcoder backend.

ONE worker process, many threads, on purpose: running VOD jobs and live channels — their
FFmpeg processes, progress and stop handles — live in the memory of the process that
started them. A second worker would not see them, so a stop or a log request could land on
the wrong process. Concurrency comes from threads (each API call is short; encodes run in
background threads and child processes, not in request threads).
"""
import os

from config import get_settings

_s = get_settings()

bind = f"{_s.host}:{_s.port}"
workers = 1
threads = int(os.environ.get("GUNICORN_THREADS", "16"))
worker_class = "gthread"
# Probing a slow input or fetching a master playlist can take a while; nginx allows 120 s.
timeout = 120
graceful_timeout = 30
keepalive = 5
accesslog = None          # nginx logs requests
errorlog = "-"            # stdout -> journald
loglevel = "info"
# Builds the app (and its job registry) in the master before forking the single worker
# would duplicate threads; load it in the worker instead.
preload_app = False


def worker_exit(server, worker):
    """Stopping (deploy or restart): live channels stay RUNNING in the database and are resumed
    by the next process; running VOD jobs are recorded as interrupted and queued ones stay
    queued, instead of failing with FFmpeg errors."""
    for module in ("live_transcoder", "vod_transcoder"):
        try:
            __import__(module).shutdown()
        except Exception:
            pass
