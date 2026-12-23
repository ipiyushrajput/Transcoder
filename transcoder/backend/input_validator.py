import subprocess
import json
import logging
import requests
import os


MAX_REDIRECTS = 5


SAMPLE_BYTES = 512 * 1024


def _fetch_checked(url, check, unsafe_error):
    """GET the URL, following redirects one hop at a time and checking every target BEFORE it
    is contacted: requests' own allow_redirects would reach an internal host first and only
    then let us look at where it went. Not HEAD: some origins (channel assembly behind
    CloudFront, signed URLs) answer HEAD with 403 or 404 for a file that GET serves.

    Returns the final response, or a refusal message. `resp.sample` holds the whole body of a
    small playlist, else just enough to know the server delivers; the rest is not read."""
    from urllib.parse import urljoin
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        resp = requests.get(current, timeout=15, allow_redirects=False, stream=True)
        try:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                current = urljoin(current, resp.headers["Location"])
                try:
                    check(current, "Redirect target")
                except unsafe_error as e:
                    return str(e)
                continue
            data = b""
            if resp.status_code < 400:
                for chunk in resp.iter_content(16384):
                    data += chunk
                    if not data.lstrip(b"\xef\xbb\xbf\r\n ").startswith(b"#EXTM3U") or len(data) > SAMPLE_BYTES:
                        break
            resp.sample, resp.final_url = data, current
            return resp
        finally:
            resp.close()
    return f"Too many redirects (more than {MAX_REDIRECTS})."


def _http_problem(status: int) -> str:
    if status == 403:
        return "Access denied (HTTP 403)"
    if status == 404:
        return "File not found (HTTP 404)"
    return f"HTTP error {status}" if status >= 400 else ""


def _check_hls(resp, check, unsafe_error) -> dict:
    """For an HLS master: that its best variant can be read, and the text tracks it lists.
    {'problem': str, 'subtitles': [...], 'captions': [...]}; {} when it is not a master."""
    import hls_input
    text = resp.sample.decode("utf-8-sig", errors="replace")
    if not hls_input.is_master_playlist(text):
        return {}
    tracks = hls_input.parse_media_renditions(text, resp.final_url)
    out = {"problem": "",
           "subtitles": [{"language": t["language"], "name": t["name"], "default": t["default"]}
                         for t in tracks if t["type"] == "SUBTITLES" and t["url"]],
           "captions": [{"language": t["language"], "name": t["name"], "channel": t["instream_id"]}
                        for t in tracks if t["type"] == "CLOSED-CAPTIONS"]}
    best = hls_input.select_best_variant(hls_input.parse_master_playlist(text, resp.final_url))
    if best is None:
        out["problem"] = "The master playlist lists no playable variant"
        return out
    try:
        check(best["url"], "Variant URL")
        child = _fetch_checked(best["url"], check, unsafe_error)
        why = child if isinstance(child, str) else _http_problem(child.status_code)
    except unsafe_error as e:
        why = str(e)
    except requests.exceptions.RequestException:
        why = "cannot connect"
    if why:
        out["problem"] = f"The master playlist opens, but its top variant does not: {why}"
    return out


# Probing an input can take up to a minute (HTTP checks + ffprobe). The backend has a small,
# fixed set of request threads (one of them must stay free for the login check nginx asks for
# every request), so only a few probes run at once; the rest are told to retry (429).
import threading  # noqa: E402
PROBE_CONCURRENCY = 4
_probe_slots = threading.BoundedSemaphore(PROBE_CONCURRENCY)


def validate_input_url(url: str) -> dict:
    if not _probe_slots.acquire(blocking=False):
        return {"valid": False, "busy": True, "probe": None,
                "message": "Too many inputs are being checked right now. Try again in a moment."}
    try:
        return _validate_input_url(url)
    finally:
        _probe_slots.release()


def _validate_input_url(url: str) -> dict:
    """
    Validate input URL accessibility. Returns dict with:
    - valid: bool
    - message: str
    - probe: dict (ffprobe output if available)
    """
    result = {"valid": False, "message": "", "probe": None}

    if not url:
        result["message"] = "Input URL is empty"
        return result

    # Never let the probe reach internal hosts or the metadata service (see safety.py).
    from safety import check_input_url, UnsafeRequest
    try:
        check_input_url(url)
    except UnsafeRequest as e:
        result["message"] = str(e)
        return result

    # HTTP/HTTPS URL check
    if url.startswith(("http://", "https://")):
        try:
            resp = _fetch_checked(url, check_input_url, UnsafeRequest)
            if isinstance(resp, str):
                result["message"] = resp
                return result
            problem = _http_problem(resp.status_code)
            if problem:
                result["message"] = problem
                return result
            hls = _check_hls(resp, check_input_url, UnsafeRequest)
            if hls.get("problem"):
                result["message"] = hls["problem"]
                return result
            if hls:
                result["tracks"] = {k: hls[k] for k in ("subtitles", "captions")}
            result["valid"] = True
            result["message"] = "URL is accessible"
        except requests.exceptions.ConnectionError:
            result["message"] = "Cannot connect to URL"
            return result
        except requests.exceptions.Timeout:
            result["message"] = "Connection timeout"
            return result
        except Exception as e:
            result["message"] = f"URL check failed: {str(e)}"
            return result

    # S3 URL (s3://)
    elif url.startswith("s3://"):
        result["valid"] = True
        result["message"] = "S3 URL accepted"

    # RTMP / SRT - nothing to GET, accept as-is
    elif url.startswith(("rtmp://", "rtmps://", "srt://")):
        result["valid"] = True
        result["message"] = "Stream URL accepted"

    # Local file
    else:
        if os.path.exists(url):
            if os.access(url, os.R_OK):
                result["valid"] = True
                result["message"] = "Local file is accessible"
            else:
                result["message"] = "Local file is not readable (permission denied)"
                return result
        else:
            result["message"] = f"File not found: {url}"
            return result

    # Run ffprobe if URL is valid
    if result["valid"]:
        probe = run_ffprobe(url)
        if probe:
            result["probe"] = probe

    return result


def run_ffprobe(url: str) -> dict:
    """Run ffprobe and return stream info as dict."""
    try:
        from config import get_settings
        ffprobe = get_settings().ffprobe_path
        cmd = [
            ffprobe,
            "-v", "quiet",
            "-print_format", "json",
            "-show_streams",
            "-show_format",
            "-analyzeduration", "10000000",
            "-probesize", "10000000",
        ]

        # For RTMP/SRT live streams, limit analysis time
        if url.startswith(("rtmp://", "srt://")):
            cmd = [ffprobe, "-v", "quiet", "-print_format", "json",
                   "-show_streams", "-show_format", "-t", "5",
                   "-analyzeduration", "5000000", "-probesize", "5000000"]

        cmd.append(url)

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
        )

        if result.returncode == 0 and result.stdout:
            return json.loads(result.stdout)
        else:
            logging.warning(f"ffprobe failed for {url}: {result.stderr[:200]}")
            return None
    except FileNotFoundError:
        logging.warning("ffprobe not found in PATH")
        return None
    except subprocess.TimeoutExpired:
        logging.warning(f"ffprobe timeout for {url}")
        return None
    except Exception as e:
        logging.warning(f"ffprobe error: {e}")
        return None


def parse_probe_info(probe: dict) -> dict:
    """Extract human-readable info from ffprobe output."""
    if not probe:
        return {}

    info = {
        "format": {},
        "video": [],
        "audio": [],
        "subtitle": [],
    }

    fmt = probe.get("format", {})
    info["format"] = {
        "container": fmt.get("format_long_name", fmt.get("format_name", "Unknown")),
        "duration": round(float(fmt.get("duration", 0)), 2) if fmt.get("duration") else None,
        "size_mb": round(int(fmt.get("size", 0)) / 1024 / 1024, 2) if fmt.get("size") else None,
        "bitrate_kbps": round(int(fmt.get("bit_rate", 0)) / 1000) if fmt.get("bit_rate") else None,
    }

    for stream in probe.get("streams", []):
        codec_type = stream.get("codec_type", "")
        if codec_type == "video":
            info["video"].append({
                "codec": stream.get("codec_name"),
                "profile": stream.get("profile"),
                "width": stream.get("width"),
                "height": stream.get("height"),
                "fps": stream.get("avg_frame_rate"),
                "bitrate_kbps": round(int(stream.get("bit_rate", 0)) / 1000) if stream.get("bit_rate") else None,
                "pixel_format": stream.get("pix_fmt"),
                "pix_fmt": stream.get("pix_fmt"),
                "field_order": stream.get("field_order"),
                "sample_aspect_ratio": stream.get("sample_aspect_ratio"),
                "color_primaries": stream.get("color_primaries"),
            })
        elif codec_type == "audio":
            info["audio"].append({
                "codec": stream.get("codec_name"),
                "channels": stream.get("channels"),
                "sample_rate": stream.get("sample_rate"),
                "bitrate_kbps": round(int(stream.get("bit_rate", 0)) / 1000) if stream.get("bit_rate") else None,
                "language": stream.get("tags", {}).get("language"),
            })
        elif codec_type == "subtitle":
            info["subtitle"].append({
                "codec": stream.get("codec_name"),
                "language": stream.get("tags", {}).get("language"),
            })

    return info
