"""Overlay images: checked, re-encoded to a clean PNG and kept in S3.

An image is added once, by upload or from a URL, and from then on is known by an id made of its
type and content hash ("lband-3f2a..."). FFmpeg never reads the user's URL: it only sees the
stored copy, so a slow or changed CDN file cannot stall or alter a job.

Kept at s3://S3_BUCKET/<S3_PREFIX>/_overlay-assets/<id>.png with a local cache under the data
directory (pruned by housekeeping; fetched again when needed). Without a bucket (local
development) the local copy is the only one and is not pruned.
"""
import hashlib
import io
import logging
import os
import re
import threading
import time
import warnings
from pathlib import Path
from typing import Optional

from PIL import Image

import overlay_art
import overlays
from config import get_settings

MAX_BYTES = 10 * 1024 * 1024
MAX_SIDE = 4096
FOLDER = "_overlay-assets"
FORMATS = ("PNG", "JPEG", "WEBP")
CACHE_DAYS = 7
_ID = re.compile(r"^([a-z_]{2,20})-([0-9a-f]{24})$")
_processing = threading.BoundedSemaphore(2)       # decoding a large picture takes memory


class AssetError(ValueError):
    """An image that cannot be used, with a message for the user."""


def _dir() -> Path:
    d = Path(get_settings().data_dir) / "overlay-assets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _s3_key(asset_id: str) -> str:
    return "/".join(p for p in (get_settings().s3_prefix, FOLDER, f"{asset_id}.png") if p)


def _bucket() -> str:
    return (get_settings().s3_bucket or "").strip()


# -------------------------------------------------------------------------- checks ---
def _check(overlay_type: str, data: bytes) -> Image.Image:
    spec = overlays.TYPES[overlay_type]
    if not data:
        raise AssetError("The file is empty")
    if len(data) > MAX_BYTES:
        raise AssetError(f"The image is larger than {MAX_BYTES // 1048576} MB")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            im = Image.open(io.BytesIO(data), formats=FORMATS)
            w, h = im.size
            if max(w, h) > MAX_SIDE:
                raise AssetError(f"The image is {w}x{h}; the largest side can be {MAX_SIDE} px")
            if getattr(im, "n_frames", 1) > 1:
                raise AssetError("Animated images are not supported. Use a still PNG, WebP or JPEG")
            im = im.convert("RGBA")
    except AssetError:
        raise
    except Exception:
        raise AssetError("That file is not an image that can be read. Use PNG, WebP or JPEG") from None
    if w < 16 or h < 16:
        raise AssetError("The image is too small")
    label = spec["label"]
    if spec["art"] in ("frame", "frame_window"):
        if abs(w / h - 16 / 9) > 0.02 or w < 1280:
            raise AssetError(f"{label} art must be a full 16:9 frame, at least 1280x720 "
                             f"(1920x1080 recommended). This one is {w}x{h}")
    if spec["art"] == "frame_window":
        fw, fh, fx, fy = spec["pocket"]
        # The inner 80% of the video area, so a soft or rounded edge does not count.
        box = [int(w * (fx + fw * 0.1)), int(h * (fy + fh * 0.1)), int(w * (fx + fw * 0.9)), int(h * (fy + fh * 0.9))]
        alpha = im.getchannel("A").crop(box).resize((32, 18), Image.BOX)
        if sum(alpha.getdata()) / (32 * 18) > 40:
            raise AssetError(f"{label} art needs a transparent area where the video shows. "
                             f"Export it as a PNG with that area cut out")
    return im


def add(overlay_type: str, data: bytes) -> dict:
    if overlay_type not in overlays.TYPES:
        raise AssetError("Unknown overlay type")
    if not _processing.acquire(timeout=20):
        raise AssetError("Other images are being processed. Try again in a moment")
    try:
        im = _check(overlay_type, data)
        clean = Image.frombytes("RGBA", im.size, im.tobytes())     # pixels only: no metadata
        digest = hashlib.sha256(b"%dx%d" % im.size + im.tobytes()).hexdigest()[:24]
        asset_id = f"{overlay_type}-{digest}"
        path = _dir() / f"{asset_id}.png"
        if not path.exists():
            tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            clean.save(tmp, "PNG", compress_level=6)
            os.replace(tmp, path)
    finally:
        _processing.release()
    if _bucket():
        try:
            from s3_uploader import build_s3_client
            build_s3_client().upload_file(str(path), _bucket(), _s3_key(asset_id),
                                          ExtraArgs={"ContentType": "image/png"})
        except Exception as e:
            logging.error(f"Overlay image {asset_id} could not be stored in S3: {e}")
            path.unlink(missing_ok=True)
            raise AssetError("The image could not be saved to S3. Try again, or check the "
                             "server's access to the overlay folder") from e
    return {"id": asset_id, "type": overlay_type, "width": im.width, "height": im.height}


def add_url(overlay_type: str, url: str) -> dict:
    return add(overlay_type, fetch(url))


def fetch(url: str) -> bytes:
    """Download an image over http(s), checking every redirect target before contacting it."""
    import requests
    from urllib.parse import urljoin
    from safety import UnsafeRequest, check_input_url
    current = (url or "").strip()
    deadline = time.monotonic() + 30
    for _ in range(4):
        if not re.match(r"^https?://", current, re.I) or len(current) > 2000:
            raise AssetError("Enter an http or https image URL")
        try:
            check_input_url(current, "Image URL")
        except UnsafeRequest as e:
            raise AssetError(str(e)) from e
        try:
            with requests.get(current, timeout=(5, 10), allow_redirects=False, stream=True,
                              headers={"User-Agent": "Transcoder/1.0"}) as r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    current = urljoin(current, r.headers["Location"])
                    continue
                if r.status_code != 200:
                    raise AssetError(f"The image URL answered HTTP {r.status_code}")
                data = b""
                for chunk in r.iter_content(65536):
                    data += chunk
                    if len(data) > MAX_BYTES:
                        raise AssetError(f"The image is larger than {MAX_BYTES // 1048576} MB")
                    if time.monotonic() > deadline:
                        raise AssetError("The image took too long to download")
                return data
        except requests.RequestException as e:
            raise AssetError("The image could not be downloaded from that URL") from e
    raise AssetError("The image URL redirects too many times")


# -------------------------------------------------------------------------- lookup ---
def path_of(asset_id: str) -> Path:
    """The local file of an asset, fetched from S3 when this server does not have it."""
    if asset_id.startswith("builtin-"):
        p = overlay_art.builtin(asset_id[8:])
        if asset_id[8:] in overlays.TYPES and p.exists():
            return p
        raise AssetError("Unknown image")
    if not _ID.match(asset_id or ""):
        raise AssetError("Unknown image")
    path = _dir() / f"{asset_id}.png"
    if path.exists():
        try:
            os.utime(path)                  # in use: housekeeping keeps it
        except OSError:
            pass
        return path
    if _bucket():
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            from s3_uploader import build_s3_client
            build_s3_client().download_file(_bucket(), _s3_key(asset_id), str(tmp))
            os.replace(tmp, path)
            return path
        except Exception as e:
            tmp.unlink(missing_ok=True)
            logging.warning(f"Overlay image {asset_id} could not be read from S3: {e}")
    raise AssetError("The overlay image is no longer available. Add it again")


def art_for(item: dict) -> Path:
    return path_of(item.get("asset_id") or f"builtin-{item['type']}")


def missing(items) -> Optional[str]:
    """Why an overlay's image cannot be used, or None (fetches them into the cache)."""
    for i, it in enumerate(items or []):
        try:
            art_for(it)
        except AssetError as e:
            return f"Overlay {i + 1} ({overlays.TYPES[it['type']]['label']}): {e}"
    return None


def prune_cache(now: Optional[float] = None) -> int:
    """Drop local copies unused for CACHE_DAYS. Only when S3 holds the originals."""
    if not _bucket():
        return 0
    limit = (now or time.time()) - CACHE_DAYS * 86400
    n = 0
    for p in _dir().iterdir():
        try:
            if p.is_file() and p.stat().st_mtime < limit:
                p.unlink()
                n += 1
        except OSError:
            pass
    return n
