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
import re
import os
import threading
import time

import boto3
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

UPLOAD_SUFFIXES = (".ts", ".m3u8", ".mp4", ".m4s", ".vtt", ".fmp4", ".aac", ".jpg")

_CONTENT_TYPES = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/mp2t",
    ".m4s": "video/iso.segment",
    ".mp4": "video/mp4",
    ".fmp4": "video/mp4",
    ".vtt": "text/vtt",
    ".aac": "audio/aac",
    ".jpg": "image/jpeg",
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
                    # Gone from disk, so nothing to remember: a 24/7 channel would otherwise
                    # keep one entry per segment for ever.
                    with self._lock:
                        self.uploaded.pop(local_path, None)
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


_S3_SEGMENT = re.compile(r"^[A-Za-z0-9._\-]+$")


def s3_path_problem(path: str) -> str:
    """Why a job's s3_path cannot be used, or ''. Each part must be a plain name: an empty
    path, '/', '..' or odd characters could aim a job (and its cleanup) at other content."""
    parts = [p for p in (path or "").strip().strip("/").split("/")]
    if not path or not path.strip().strip("/"):
        return ""          # empty: the job name is used
    for part in parts:
        if not part or part in (".", "..") or not _S3_SEGMENT.match(part):
            return ("The S3 path may contain only letters, digits, '.', '-', '_' and '/' "
                    "between non-empty names.")
    if "_overlay-assets" in parts:
        return "That S3 path is reserved for overlay images."
    if len(parts) > 10:
        return "The S3 path is too deep (at most 10 levels)."
    return ""


def effective_s3_location(job_config: dict, default_name: str = ""):
    """(bucket, key_prefix) a job writes to.

    The bucket defaults to S3_BUCKET; the job's own s3_path (or its name) sits under the
    environment's S3_PREFIX, so dev/stg/prd never collide in a shared bucket."""
    from config import get_settings
    s = get_settings()
    bucket = (job_config.get("s3_bucket") or s.s3_bucket or "").strip()
    # Never empty: an empty path part would make the job's folder the whole environment
    # prefix, and its stale-object cleanup would then reach every other job's output.
    path = (job_config.get("s3_path") or "").strip().strip("/")
    if not path:
        path = re.sub(r"[^A-Za-z0-9._\-]", "_", (default_name or "").strip()).strip("._") or "untitled"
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


# ----------------------------------------------------------------------------
# VOD publish (AI-Transcoder parity: s3_io.upload_directory + remove_stale_objects)
# ----------------------------------------------------------------------------
PUBLISH_PHASES = ("media", "playlists", "master playlist")


def _is_master_playlist(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return "#EXT-X-STREAM-INF" in f.read()
    except OSError:
        return False


def publish_phases(files):
    """Segments/subtitles/thumbnails first, then variant and subtitle playlists, the master
    last: whenever a player or CDN fetches a playlist, everything it references is already
    in S3 (a CDN could otherwise cache 404s)."""
    phases = [[], [], []]
    for path in files:
        if not path.endswith(".m3u8"):
            phases[0].append(path)
        else:
            phases[2 if _is_master_playlist(path) else 1].append(path)
    return [sorted(g) for g in phases]


def _transfer_config():
    from boto3.s3.transfer import TransferConfig
    return TransferConfig(multipart_threshold=64 * 1024 * 1024,
                          multipart_chunksize=32 * 1024 * 1024,
                          max_concurrency=8, use_threads=True)


def publish_vod_package(local_dir: str, bucket: str, prefix: str, s3_client=None,
                        threads: int = 16, should_cancel=lambda: False,
                        log=logging.info, remove_stale: bool = True) -> dict:
    """Upload a finished VOD package in three phases, verify every object with HEAD
    (size), then delete objects under `prefix/` left over from an earlier run.

    Stops at a phase boundary on any failure (S3UploadError), so a master playlist is never
    published over media that did not arrive intact; the previously published package, if
    any, stays live."""
    from concurrent.futures import ThreadPoolExecutor
    if not bucket:
        raise S3UploadError("No S3 bucket (job s3_bucket or S3_BUCKET) to upload to.")
    prefix = (prefix or "").strip("/")
    client = s3_client or build_s3_client()
    files = []
    for root, _d, names in os.walk(local_dir):
        for n in names:
            if n.endswith(UPLOAD_SUFFIXES):
                files.append(os.path.join(root, n))
    if not files:
        raise S3UploadError(f"No output files were produced in {local_dir}")
    total_bytes = sum(os.path.getsize(f) for f in files)
    log(f"Uploading {len(files)} file(s), {total_bytes / 1048576:.1f} MB -> s3://{bucket}/{prefix}")
    config = _transfer_config()

    def key_for(path):
        rel = os.path.relpath(path, local_dir).replace("\\", "/")
        return f"{prefix}/{rel}" if prefix else rel

    def upload_one(path):
        if should_cancel():
            return None, "cancelled"
        key = key_for(path)
        last = None
        for attempt in range(3):
            try:
                client.upload_file(path, bucket, key, ExtraArgs=extra_args_for(path), Config=config)
                head = client.head_object(Bucket=bucket, Key=key)
                if int(head.get("ContentLength", -1)) != os.path.getsize(path):
                    raise S3UploadError("size mismatch after upload")
                return key, None
            except Exception as e:
                last = e
                time.sleep(1.0 * (attempt + 1))
        logging.error(f"Upload failed for {key}: {last}")
        return None, f"{os.path.relpath(path, local_dir)}: {last}"

    keys = []
    with ThreadPoolExecutor(max_workers=max(1, threads), thread_name_prefix="s3-publish") as pool:
        for phase_name, group in zip(PUBLISH_PHASES, publish_phases(files)):
            outcomes = list(pool.map(upload_one, group))
            if should_cancel():
                raise S3UploadError("Upload cancelled")
            failures = [err for _, err in outcomes if err]
            keys.extend(k for k, _ in outcomes if k)
            if failures:
                remaining = PUBLISH_PHASES[PUBLISH_PHASES.index(phase_name) + 1:]
                raise S3UploadError(
                    f"{len(failures)} file(s) failed to upload to s3://{bucket}/{prefix}: "
                    + "; ".join(failures[:5]) + (" ..." if len(failures) > 5 else "")
                    + (f". The {' and '.join(remaining)} were not uploaded, so the previously "
                       f"published package (if any) is still the live one." if remaining else ""))
            log(f"S3 publish: {phase_name} done ({len(group)} file(s))")

    stale = {"deleted": 0, "failed": 0}
    if remove_stale and prefix:
        stale = remove_stale_objects(client, bucket, prefix, set(keys), log=log)
    log(f"All {len(keys)} object(s) verified in s3://{bucket}/{prefix}")
    return {"uploaded": len(keys), "bytes": total_bytes, "stale_removed": stale["deleted"],
            "keys": keys}


_PACKAGE_FILE = re.compile(
    r"^(variant_[\w-]+\.m3u8|segment_[\w-]+\.(ts|m4s|mp4)|init_[\w-]+\.mp4|sub_[\w-]+\.(m3u8|vtt)"
    r"|[\w-]+\.m3u8|[\w-]+\.mp4)$")


def _is_package_object(prefix: str, key: str) -> bool:
    """Only files this transcoder writes, directly in the package folder (or its
    thumbnails/), are ever cleaned up: never another job's folder nested below it."""
    rest = key[len(prefix) + 1:]
    if rest.startswith("thumbnails/"):
        return re.fullmatch(r"thumbnails/thumb_\d+\.jpg", rest) is not None
    return "/" not in rest and _PACKAGE_FILE.match(rest) is not None


def remove_stale_objects(client, bucket: str, prefix: str, keep_keys, log=logging.info) -> dict:
    """Delete this package's own leftovers from an earlier run under ``prefix/``. Runs only
    after the new package is fully uploaded and verified; failures are warnings only."""
    prefix = (prefix or "").strip("/")
    if not prefix:
        raise S3UploadError("Refusing to clean an empty S3 prefix (the whole bucket).")
    stale = []
    try:
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket,
                                                                      Prefix=f"{prefix}/"):
            stale.extend(o["Key"] for o in page.get("Contents", [])
                         if o["Key"] not in keep_keys and _is_package_object(prefix, o["Key"]))
    except Exception as e:
        logging.warning(f"Could not list s3://{bucket}/{prefix} for stale objects: {e}")
        return {"deleted": 0, "failed": 0}
    deleted = failed = 0
    for i in range(0, len(stale), 1000):
        batch = stale[i:i + 1000]
        try:
            resp = client.delete_objects(Bucket=bucket,
                                         Delete={"Objects": [{"Key": k} for k in batch]})
            failed += len(resp.get("Errors") or [])
            deleted += len(batch) - len(resp.get("Errors") or [])
        except Exception as e:
            logging.warning(f"Could not delete {len(batch)} stale object(s): {e}")
            failed += len(batch)
    if deleted:
        log(f"Removed {deleted} object(s) left from an earlier run under s3://{bucket}/{prefix}/")
    return {"deleted": deleted, "failed": failed}


def parse_s3_url(url: str):
    """'s3://bucket/key' -> (bucket, key)."""
    rest = url[len("s3://"):]
    bucket, _, key = rest.partition("/")
    if not bucket or not key:
        raise ValueError(f"{url!r} is not s3://bucket/key")
    return bucket, key


def download_s3_object(url: str, dest_path: str, s3_client=None, should_cancel=lambda: False,
                       log=logging.info) -> str:
    """Download an s3:// input (video or subtitle) with the instance role. Returns the path."""
    bucket, key = parse_s3_url(url)
    client = s3_client or build_s3_client()
    head = client.head_object(Bucket=bucket, Key=key)
    size = int(head.get("ContentLength", 0))
    log(f"Downloading s3://{bucket}/{key} ({size / 1048576:.1f} MB)")
    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)

    def _cb(_n):
        if should_cancel():
            raise S3UploadError("Download cancelled")
    client.download_file(bucket, key, dest_path, Config=_transfer_config(), Callback=_cb)
    got = os.path.getsize(dest_path)
    if size and got != size:
        raise S3UploadError(f"Short download of s3://{bucket}/{key}: {got} of {size} bytes")
    return dest_path


def s3_object_size(url: str, s3_client=None) -> int:
    bucket, key = parse_s3_url(url)
    client = s3_client or build_s3_client()
    return int(client.head_object(Bucket=bucket, Key=key).get("ContentLength", 0))
