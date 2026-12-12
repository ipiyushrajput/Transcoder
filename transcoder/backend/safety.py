"""Guards on what a job may read and write.

Two rules, both enforced on the server whatever the UI sends:

1. Output confinement. A LOCAL destination is a directory on this host. With
   TRANSCODER_OUTPUT_ROOT set (always outside TRANSCODER_ENV=local) every local_path must
   resolve inside it, so a job cannot have FFmpeg write over /etc, the application, or
   another job's tree. A relative path is taken under the root; ".." and symlinks that
   escape it are refused.

2. Input URLs (SSRF). Inputs, subtitles and probes are fetched by this server, so a URL
   pointing at the EC2 metadata service (169.254.169.254) or an internal VPC host would
   make the transcoder an open proxy into the network. Outside local, a URL whose host
   resolves to a private, loopback, link-local, multicast or reserved address is refused,
   and plain file paths are refused. The metadata endpoints are refused in every
   environment.

Limitation: the host is resolved when the job is submitted; a DNS record that changes
between this check and FFmpeg's own lookup (DNS rebinding) is not caught here. The
instance's security group and IMDSv2 (hop limit 1) are the second line of defence.
"""
import ipaddress
import socket
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from config import get_settings

ALLOWED_SCHEMES = {"http", "https", "rtmp", "rtmps", "rtmpt", "srt", "rtsp", "udp"}

# Never reachable from a job, whatever INPUT_ALLOW_PRIVATE_HOSTS says.
_METADATA_HOSTS = {"169.254.169.254", "fd00:ec2::254", "metadata.google.internal"}


class UnsafeRequest(ValueError):
    """A job asked for something the server will not do. The message is user-facing."""


# ------------------------------------------------------------------ output paths ---
def confine_output_path(local_path: str, job_name: str = "", settings=None) -> str:
    """Return the absolute directory a LOCAL job may write to, or raise UnsafeRequest."""
    s = settings or get_settings()
    raw = (local_path or "").strip()
    root = s.output_root

    if root is None:
        # Local development: any path the developer names (the historical behaviour).
        if not raw:
            raise UnsafeRequest("Local output path is required")
        return raw

    root = Path(root).resolve()
    if not raw:
        raw = _safe_segment(job_name) or "output"
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    # resolve() follows symlinks, so a link inside the root that points outside is caught.
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise UnsafeRequest(
            f"Local output must be inside {root}. Use a relative path (e.g. "
            f"'{_safe_segment(job_name) or 'my-channel'}') or a path under that directory.")
    return str(resolved)


def _safe_segment(name: str) -> str:
    import re
    return re.sub(r"[^\w\-]", "_", (name or "").strip())[:80]


# -------------------------------------------------------------------- input URLs ---
# Carrier-grade NAT space: not "private" to Python, but AWS VPCs can use it for secondary CIDRs.
_SHARED_ADDRESS_SPACE = ipaddress.ip_network("100.64.0.0/10")


def _is_blocked_ip(ip: ipaddress._BaseAddress) -> bool:
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified
            or (ip.version == 4 and ip in _SHARED_ADDRESS_SPACE))


def _resolve(host: str):
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise UnsafeRequest(f"Cannot resolve host '{host}': {e.strerror or e}") from e
    return {ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos}


def check_input_url(url: str, field: str = "Input URL", settings=None) -> None:
    """Raise UnsafeRequest if this server must not read `url`."""
    s = settings or get_settings()
    value = (url or "").strip()
    if not value:
        return

    parts = urlsplit(value)
    scheme = parts.scheme.lower()

    # A bare path, a Windows drive path (C:\...), or file://.
    if not scheme or scheme == "file" or (len(scheme) == 1 and value[1:3] in (":\\", ":/")):
        if not s.input_allow_local_files:
            raise UnsafeRequest(f"{field}: local file paths are not accepted in this environment. "
                                f"Use an http(s), rtmp or srt URL.")
        return

    if scheme == "s3":
        # Read with the instance role (no network address involved); must name an object.
        if not parts.netloc or not parts.path.strip("/"):
            raise UnsafeRequest(f"{field}: an S3 input must be s3://bucket/key.")
        return

    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeRequest(f"{field}: the '{scheme}' scheme is not supported.")

    host = (parts.hostname or "").strip("[]").lower()
    if not host:
        raise UnsafeRequest(f"{field}: the URL has no host.")
    if host in _METADATA_HOSTS:
        raise UnsafeRequest(f"{field}: this address is not allowed.")

    try:
        literal = ipaddress.ip_address(host)
        addresses = {literal}
    except ValueError:
        try:
            addresses = _resolve(host)
        except UnsafeRequest:
            if s.input_allow_private_hosts:
                return        # local development: an unresolvable name is FFmpeg's problem
            raise

    for ip in addresses:
        if str(ip) in _METADATA_HOSTS:
            raise UnsafeRequest(f"{field}: this address is not allowed.")
        if not s.input_allow_private_hosts and _is_blocked_ip(ip):
            raise UnsafeRequest(
                f"{field}: '{host}' resolves to a private or internal address ({ip}), "
                f"which this environment does not read from.")


def check_job_urls(data: dict, settings=None) -> Optional[str]:
    """Check every URL a job submission names. Returns a user-facing error or None."""
    try:
        check_input_url(data.get("input_url", ""), "Input URL", settings)
        if data.get("subtitle_url"):
            check_input_url(data["subtitle_url"], "Subtitle URL", settings)
    except UnsafeRequest as e:
        return str(e)
    return None


def check_s3_destination(data: dict, settings=None) -> Optional[str]:
    """An S3 destination needs a bucket: the job's own, or the environment's S3_BUCKET."""
    s = settings or get_settings()
    if (data.get("output_destination") or "").upper() != "S3":
        return None
    if (data.get("output_type") or "HLS").upper() == "RTMP":
        return None
    if (data.get("s3_bucket") or "").strip() or s.s3_bucket:
        return None
    return "S3 bucket is required: none was given and this environment has no default S3_BUCKET."


def disk_free_bytes(path) -> int:
    import shutil
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free


def ensure_free_space(settings=None) -> Optional[str]:
    """Refuse to start an encode when the work volume is nearly full."""
    s = settings or get_settings()
    need = s.min_free_disk_gb * 1024 ** 3
    free = disk_free_bytes(s.work_dir)
    if free < need:
        return (f"Not enough free disk space to start: {free / 1024 ** 3:.1f} GB free in "
                f"{s.work_dir}, {s.min_free_disk_gb} GB required.")
    return None


__all__ = ["UnsafeRequest", "confine_output_path", "check_input_url", "check_job_urls",
           "check_s3_destination",
           "ensure_free_space", "disk_free_bytes"]
