"""Uploading transcoder output to S3.

The server is only a staging area for an S3 destination: nothing is meant to stay on it.

- VOD: the whole package is built in the job's work directory, uploaded once it is final
  (ESAM markers and playlists rewritten), and the work directory is then deleted. A failed
  upload fails the job — its files are not silently lost.
- Live: segments are uploaded as soon as FFmpeg has finished writing them (it writes to
  `name.tmp` and renames, so a half-written segment is never uploaded) and are then deleted
  locally. Only playlists, the fMP4 init segment and the segment being written remain, and the
  channel's work directory is removed when it stops.

Objects carry the right Content-Type (players reject an HLS playlist served as
binary/octet-stream) and live playlists a short Cache-Control, so CloudFront never serves a
stale window.
"""
import glob
import logging
import os
import threading
import time

import boto3
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

UPLOAD_SUFFIXES = (".ts", ".m3u8", ".mp4", ".m4s", ".vtt", ".fmp4", ".aac")

_CONTENT_TYPES = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/mp2t",
    ".m4s": "video/iso.segment",
    ".mp4": "video/mp4",
    ".fmp4": "video/mp4",
    ".vtt": "text/vtt",
    ".aac": "audio/aac",
}


class S3UploadError(RuntimeError):
    """Some files did not reach S3."""


def extra_args_for(path: str, live: bool = False) -> dict:
    ext = os.path.splitext(path)[1].lower()
    args = {"ContentType": _CONTENT_TYPES.get(ext, "application/octet-stream")}
    if ext == ".m3u8":
        # A live window changes every segment; a VOD playlist may be replaced by a re-run.
        args["CacheControl"] = "max-age=1" if live else "max-age=60"
    return args


def is_media_segment(path: str) -> bool:
    """A segment that can be deleted locally once uploaded (not a playlist, not an init)."""
    name = os.path.basename(path)
    if name.endswith(".m3u8") or name.startswith("init_"):
        return False
    return name.endswith((".ts", ".m4s", ".mp4", ".vtt", ".aac"))


class S3UploadHandler(FileSystemEventHandler):
    """Uploads files from `local_root` as FFmpeg completes them.

    A file is uploaded when it is closed after writing or renamed into place — never on
    creation, when it may still be empty. Each version (mtime, size) is uploaded once.
    With `delete_after_upload`, a media segment is removed locally as soon as S3 has it."""

    def __init__(self, s3_client, bucket: str, s3_prefix: str, local_root: str,
                 delete_after_upload: bool = False, live: bool = False):
        self.s3_client = s3_client
        self.bucket = bucket
        self.s3_prefix = s3_prefix
        self.local_root = local_root
        self.delete_after_upload = delete_after_upload
        self.live = live
        self.uploaded = {}          # path -> (mtime_ns, size) of the version uploaded
        self.failed = 0
        self._lock = threading.Lock()
        self.active = True

    def _should_upload(self, path: str) -> bool:
        if not self.active:
            return False
        if path.endswith(".tmp") or ".tmp." in path:
            return False
        return path.endswith(UPLOAD_SUFFIXES)

    def _key(self, local_path: str) -> str:
        rel = os.path.relpath(local_path, self.local_root)
        return f"{self.s3_prefix}/{rel}".replace("\\", "/").lstrip("/")

    def _upload(self, local_path: str, retries: int = 3, delay: float = 1.0) -> bool:
        if not self.active:
            return False
        for attempt in range(retries):
            try:
                st = os.stat(local_path)
            except FileNotFoundError:
                return False  # already uploaded and deleted, or replaced by FFmpeg
            version = (st.st_mtime_ns, st.st_size)
            with self._lock:
                if self.uploaded.get(local_path) == version:
                    return True
            try:
                self.s3_client.upload_file(local_path, self.bucket, self._key(local_path),
                                           ExtraArgs=extra_args_for(local_path, self.live))
                with self._lock:
                    self.uploaded[local_path] = version
                if self.delete_after_upload and is_media_segment(local_path):
                    try:
                        os.remove(local_path)
                    except OSError:
                        pass
                return True
            except Exception as e:
                if attempt == retries - 1:
                    self.failed += 1
                    logging.error(f"S3 upload failed for {local_path}: {e}")
                else:
                    time.sleep(delay)
        return False

    def on_closed(self, event):
        if not event.is_directory and self._should_upload(event.src_path):
            self._upload(event.src_path)

    def on_moved(self, event):
        if not event.is_directory and self._should_upload(event.dest_path):
            self._upload(event.dest_path)

    def stop(self):
        self.active = False


class PeriodicUploader:
    """Safety net: every few seconds, upload any finished file the events missed.
    A file counts as finished once it has not changed for a second."""

    def __init__(self, handler: S3UploadHandler, interval: float = 2.0, settle: float = 1.0):
        self.handler = handler
        self.interval = interval
        self.settle = settle
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop_event.set()

    def scan_once(self):
        now = time.time()
        for path in glob.glob(os.path.join(self.handler.local_root, "**", "*"), recursive=True):
            if not os.path.isfile(path) or not self.handler._should_upload(path):
                continue
            try:
                if now - os.path.getmtime(path) < self.settle:
                    continue
            except OSError:
                continue
            self.handler._upload(path)

    def _run(self):
        while not self._stop_event.is_set():
            try:
                self.scan_once()
            except Exception as e:
                logging.error(f"Periodic uploader error: {e}")
            self._stop_event.wait(timeout=self.interval)


def build_s3_client():
    """S3 client from the instance's IAM role (or the developer's own AWS profile).

    No access key is ever accepted here or read from a job: on EC2 the instance profile
    supplies short-lived credentials through IMDSv2. Region and an optional endpoint
    (e.g. LocalStack) come from backend/.env."""
    from config import get_settings
    s = get_settings()
    kwargs = {}
    if s.s3_region:
        kwargs["region_name"] = s.s3_region
    if s.s3_endpoint_url:
        kwargs["endpoint_url"] = s.s3_endpoint_url
    return boto3.client("s3", **kwargs)


def effective_s3_location(job_config: dict, default_name: str = ""):
    """(bucket, key_prefix) a job writes to.

    The bucket defaults to S3_BUCKET; the job's own s3_path (or its name) sits under the
    environment's S3_PREFIX, so dev/stg/prd never collide in a shared bucket."""
    from config import get_settings
    s = get_settings()
    bucket = (job_config.get("s3_bucket") or s.s3_bucket or "").strip()
    path = (job_config.get("s3_path") or default_name or "").strip().strip("/")
    prefix = "/".join(part for part in (s.s3_prefix, path) if part)
    return bucket, prefix


def s3_playback_url(job_config: dict, master_filename: str, default_name: str = "") -> str:
    """Player URL of the master playlist: through CloudFront when one is configured
    (job value, else CLOUDFRONT_DOMAIN), otherwise the S3 regional endpoint."""
    from config import get_settings
    s = get_settings()
    bucket, prefix = effective_s3_location(job_config, default_name)
    key = f"{prefix}/{master_filename}.m3u8" if prefix else f"{master_filename}.m3u8"
    cf = (job_config.get("s3_cloudfront_domain") or s.cloudfront_domain or "").strip().rstrip("/")
    if cf:
        base = cf if cf.startswith(("http://", "https://")) else f"https://{cf}"
        return f"{base}/{key}"
    region = s.s3_region or "us-east-1"
    return f"https://{bucket}.s3.{region}.amazonaws.com/{key}"


def upload_directory_to_s3(local_dir: str, bucket: str, s3_prefix: str, s3_client=None,
                          retries: int = 3) -> int:
    """Upload every output file under `local_dir`. Returns how many were uploaded.

    Raises S3UploadError if any file could not be uploaded after `retries` attempts, so the
    caller can fail the job instead of deleting output that never reached S3."""
    if not bucket:
        raise S3UploadError("No S3 bucket (job s3_bucket or S3_BUCKET) to upload to.")
    if s3_client is None:
        s3_client = build_s3_client()

    count, failed = 0, []
    for root, _dirs, files in os.walk(local_dir):
        for filename in sorted(files, key=lambda f: f.endswith(".m3u8")):  # playlists last
            if not filename.endswith(UPLOAD_SUFFIXES):
                continue
            local_path = os.path.join(root, filename)
            rel = os.path.relpath(local_path, local_dir)
            s3_key = f"{s3_prefix}/{rel}".replace("\\", "/").lstrip("/")
            for attempt in range(retries):
                try:
                    s3_client.upload_file(local_path, bucket, s3_key, ExtraArgs=extra_args_for(local_path))
                    count += 1
                    break
                except Exception as e:
                    if attempt == retries - 1:
                        failed.append(f"{rel}: {e}")
                        logging.error(f"Failed to upload {local_path}: {e}")
                    else:
                        time.sleep(1.0 * (attempt + 1))
    if failed:
        raise S3UploadError(f"{len(failed)} of {count + len(failed)} files did not reach "
                            f"s3://{bucket}/{s3_prefix}/ — first: {failed[0]}")
    logging.info(f"Uploaded {count} files to s3://{bucket}/{s3_prefix}/")
    return count


def start_live_upload_watcher(local_dir: str, bucket: str, s3_prefix: str, s3_client=None,
                              delete_after_upload: bool = True):
    """Upload a live channel's output as it is produced, deleting each segment locally once
    S3 has it. Returns (observer, handler, periodic) for _stop_watchers."""
    if s3_client is None:
        s3_client = build_s3_client()

    handler = S3UploadHandler(s3_client, bucket, s3_prefix, local_dir,
                              delete_after_upload=delete_after_upload, live=True)
    observer = Observer()
    observer.schedule(handler, local_dir, recursive=True)
    observer.start()

    periodic = PeriodicUploader(handler)
    periodic.start()

    return observer, handler, periodic
