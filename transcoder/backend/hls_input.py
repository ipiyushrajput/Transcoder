"""HLS input handling for the Live transcoder.

Two responsibilities:

1. ABR master-playlist resolution
   When a live input points at an HLS *master* playlist (one listing several
   #EXT-X-STREAM-INF variants), feeding that master straight to FFmpeg makes it
   re-fetch and re-evaluate the master repeatedly and lets it pick whichever
   variant it likes — often not the best one. Instead we fetch the master once,
   pick the highest-quality variant, and hand FFmpeg that variant's media
   playlist URL directly.

   Selection rule: greatest resolution (pixel area) wins; BANDWIDTH breaks ties.
   Variants advertising no RESOLUTION rank below any that do, ordered by
   bandwidth. I-frame-only renditions (#EXT-X-I-FRAME-STREAM-INF) are never
   selectable — they are trick-play tracks, not playable sources.

2. Finiteness detection
   "Loop input" only makes sense for a source that ends. A media playlist
   carrying #EXT-X-ENDLIST (or #EXT-X-PLAYLIST-TYPE:VOD) is finite; a rolling
   live window is not. Plain files are finite; RTMP/SRT never are.

Every network touch is funnelled through an injectable `fetch` callable so the
parsing/selection logic is unit-testable without a server.
"""
import logging
import re
from typing import Callable, List, Optional, Tuple
from urllib.parse import urljoin

try:
    import requests
except ImportError:  # pragma: no cover - requests is in requirements.txt
    requests = None

DEFAULT_TIMEOUT = 10

# Matches ATTR=value pairs, honouring quoted values that may contain commas
# (e.g. CODECS="avc1.4d401f,mp4a.40.2"). Quoted alternative comes first so a
# quoted value is never truncated at an inner comma.
_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_RESOLUTION_RE = re.compile(r'^(\d+)\s*[xX]\s*(\d+)$')

# Input types that are always continuous — looping never applies to them.
_ALWAYS_LIVE_TYPES = {"RTMP", "SRT"}


class HlsInputError(Exception):
    """Raised when an HLS input cannot be understood or reached."""


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def _parse_attributes(attr_text: str) -> dict:
    """Parse an EXT-X tag's attribute list into a dict (quotes stripped)."""
    attrs = {}
    for match in _ATTR_RE.finditer(attr_text or ""):
        key = match.group(1).strip()
        val = (match.group(2) or "").strip()
        if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
            val = val[1:-1]
        if key:
            attrs[key] = val
    return attrs


def _parse_resolution(value: str) -> Tuple[Optional[int], Optional[int]]:
    m = _RESOLUTION_RE.match((value or "").strip())
    if not m:
        return None, None
    try:
        return int(m.group(1)), int(m.group(2))
    except ValueError:
        return None, None


def _to_int(value: str) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def is_master_playlist(text: str) -> bool:
    """True when the playlist lists variant streams rather than media segments."""
    return "#EXT-X-STREAM-INF" in (text or "")


def is_media_playlist(text: str) -> bool:
    return "#EXTINF" in (text or "")


def playlist_is_finite(text: str) -> bool:
    """True when a *media* playlist has ended (VOD), i.e. it will not grow."""
    t = text or ""
    if "#EXT-X-ENDLIST" in t:
        return True
    for line in t.splitlines():
        line = line.strip().upper()
        if line.startswith("#EXT-X-PLAYLIST-TYPE:") and line.split(":", 1)[1].strip() == "VOD":
            return True
    return False


def parse_master_playlist(text: str, base_url: str = "") -> List[dict]:
    """Parse a master playlist into a list of playable variant dicts.

    Each variant: {url, bandwidth, average_bandwidth, width, height, codecs,
    frame_rate, resolution}. Relative URIs are resolved against `base_url`.
    I-frame-only renditions are skipped. Malformed entries are skipped rather
    than aborting the whole parse — a partially-valid master still yields the
    variants it does declare.
    """
    variants: List[dict] = []
    if not text:
        return variants

    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line.startswith("#EXT-X-STREAM-INF"):
            i += 1
            continue

        attrs = _parse_attributes(line.split(":", 1)[1] if ":" in line else "")

        # The URI is the next non-blank, non-comment line.
        uri = None
        j = i + 1
        while j < len(lines):
            candidate = lines[j].strip()
            if candidate and not candidate.startswith("#"):
                uri = candidate
                break
            # Another tag before a URI => this STREAM-INF is malformed; stop.
            if candidate.startswith("#EXT-X-STREAM-INF"):
                break
            j += 1

        if not uri:
            logging.warning("HLS master: #EXT-X-STREAM-INF without a URI, skipping")
            i += 1
            continue

        width, height = _parse_resolution(attrs.get("RESOLUTION", ""))
        try:
            frame_rate_num = float(attrs.get("FRAME-RATE") or 0)
        except ValueError:
            frame_rate_num = 0.0
        variants.append({
            "url": urljoin(base_url, uri) if base_url else uri,
            "uri": uri,
            "bandwidth": _to_int(attrs.get("BANDWIDTH")),
            "average_bandwidth": _to_int(attrs.get("AVERAGE-BANDWIDTH")),
            "width": width,
            "height": height,
            "resolution": f"{width}x{height}" if width and height else None,
            "codecs": attrs.get("CODECS"),
            "frame_rate": attrs.get("FRAME-RATE"),
            "frame_rate_num": frame_rate_num,
            "audio_group": attrs.get("AUDIO"),
            "subtitles_group": attrs.get("SUBTITLES"),
            "cc_group": attrs.get("CLOSED-CAPTIONS"),
        })
        i = j + 1

    return variants


def parse_media_renditions(text: str, base_url: str = "") -> List[dict]:
    """The master's #EXT-X-MEDIA renditions (alternate audio, subtitles, captions)."""
    out: List[dict] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        a = _parse_attributes(line.split(":", 1)[1])
        uri = a.get("URI")
        out.append({
            "type": (a.get("TYPE") or "").upper(),
            "group_id": a.get("GROUP-ID"),
            "name": a.get("NAME"),
            "language": a.get("LANGUAGE"),
            "default": (a.get("DEFAULT") or "").upper() == "YES",
            "autoselect": (a.get("AUTOSELECT") or "").upper() == "YES",
            "channels": a.get("CHANNELS"),
            "instream_id": a.get("INSTREAM-ID"),
            "uri": uri,
            "url": (urljoin(base_url, uri) if base_url else uri) if uri else None,
        })
    return out


def select_audio_rendition(renditions: List[dict], group_id: Optional[str]) -> Optional[dict]:
    """The separate audio playlist that goes with the chosen variant, or None when the
    variant carries its own audio (no group, or a group member without a URI).

    Preference: DEFAULT=YES, then AUTOSELECT=YES, then the first listed."""
    if not group_id:
        return None
    members = [r for r in renditions or [] if r["type"] == "AUDIO" and r.get("group_id") == group_id]
    if not members:
        return None
    pick = (next((r for r in members if r["default"]), None)
            or next((r for r in members if r["autoselect"]), None) or members[0])
    return pick if pick.get("url") else None


def _variant_rank(v: dict) -> tuple:
    """Sort key: resolution area first, then frame rate, then bandwidth. Variants without a
    RESOLUTION rank below every variant that has one."""
    width, height = v.get("width"), v.get("height")
    area = (width or 0) * (height or 0)
    has_res = 1 if area > 0 else 0
    bandwidth = v.get("bandwidth") or v.get("average_bandwidth") or 0
    return (has_res, area, v.get("frame_rate_num") or 0.0, bandwidth)


def select_best_variant(variants: List[dict]) -> Optional[dict]:
    """Highest-quality playable variant, or None when there is nothing usable."""
    playable = [v for v in (variants or []) if v.get("url")]
    if not playable:
        return None
    return max(playable, key=_variant_rank)


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def _default_fetch(url: str, timeout: int = DEFAULT_TIMEOUT) -> Tuple[str, str]:
    """Fetch a playlist. Returns (text, final_url_after_redirects)."""
    if requests is None:
        raise HlsInputError("The 'requests' library is unavailable; cannot read HLS playlists")
    from safety import check_input_url, UnsafeRequest
    try:
        check_input_url(url, "Playlist URL")
    except UnsafeRequest as e:
        raise HlsInputError(str(e)) from e
    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": "Transcoder/1.0"})
        resp.raise_for_status()
    except Exception as e:
        raise HlsInputError(f"Could not fetch HLS playlist: {e}") from e
    final = resp.url or url
    if final != url:
        try:
            check_input_url(final, "Playlist redirect")
        except UnsafeRequest as e:
            raise HlsInputError(str(e)) from e
    return resp.text, final


def looks_like_hls(url: str, input_type: str = "") -> bool:
    if (input_type or "").upper() == "HLS":
        return True
    base = (url or "").split("?", 1)[0].split("#", 1)[0]
    return base.lower().endswith(".m3u8")


# ---------------------------------------------------------------------------
# Public resolution API
# ---------------------------------------------------------------------------
def resolve_live_input(url: str,
                       input_type: str = "HLS",
                       timeout: int = DEFAULT_TIMEOUT,
                       fetch: Optional[Callable[..., Tuple[str, str]]] = None,
                       probe_finite: bool = True,
                       guard: Optional[Callable[[str], None]] = None) -> dict:
    """Resolve a live input URL to the URL FFmpeg should actually read.

    For an HLS master playlist this returns the highest-quality variant's media
    playlist URL. For anything else the original URL is returned unchanged.

    Never raises: any failure degrades to the original URL with a warning, so a
    transient manifest hiccup cannot block a channel from starting. `error` is
    set when resolution was attempted and failed, for callers (like the
    validate endpoint) that want to surface it.

    Returns dict:
      url                resolved URL to hand FFmpeg
      original_url       what the user supplied
      is_master          whether the input was an ABR master playlist
      selected_variant   the chosen variant dict (None when not a master)
      variants           all parsed variants (empty when not a master)
      finite             True/False/None (None = unknown)
      audio_url          separate audio rendition of the chosen variant (None = muxed in)
      audio_rendition    that rendition's attributes (language, name, ...)
      warnings           list[str] of non-fatal notes
      error              str or None
    """
    original = (url or "").strip()
    result = {
        "url": original,
        "original_url": original,
        "is_master": False,
        "selected_variant": None,
        "variants": [],
        "finite": None,
        "audio_url": None,
        "renditions": [],
        "audio_rendition": None,
        "warnings": [],
        "error": None,
    }
    if not original:
        result["error"] = "Input URL is empty"
        return result

    itype = (input_type or "").upper()
    if itype in _ALWAYS_LIVE_TYPES:
        result["finite"] = False
        return result

    if not looks_like_hls(original, itype):
        # Plain file/HTTP progressive input: finite by nature.
        result["finite"] = True
        return result

    fetcher = fetch or _default_fetch
    try:
        text, final_url = fetcher(original)
    except HlsInputError as e:
        result["error"] = str(e)
        result["warnings"].append(f"{e}. Using the original URL as-is.")
        return result
    except Exception as e:  # pragma: no cover - defensive
        result["error"] = f"Could not read HLS playlist: {e}"
        result["warnings"].append(f"{result['error']} Using the original URL as-is.")
        return result

    if not is_master_playlist(text):
        if is_media_playlist(text):
            result["finite"] = playlist_is_finite(text)
        else:
            result["warnings"].append(
                "The URL did not return a recognisable HLS playlist; using it as-is.")
        return result

    result["is_master"] = True
    variants = parse_master_playlist(text, final_url)
    result["variants"] = variants

    best = select_best_variant(variants)
    if not best:
        result["error"] = (
            "The HLS master playlist declares no playable variant streams "
            "(it may contain only I-frame renditions or be malformed).")
        result["warnings"].append(f"{result['error']} Using the master URL as-is.")
        return result

    # A manifest is untrusted input: its variant URIs may point anywhere, including hosts
    # the master's own URL check would never have allowed. Check what FFmpeg will read.
    if guard is not None:
        try:
            guard(best["url"])
        except Exception as e:
            # Not a fallback to the master: FFmpeg's HLS reader would open that same variant
            # itself. The caller refuses the start.
            result["error"] = f"The selected variant URL was refused: {e}"
            result["refused"] = True
            return result

    # Alternate audio: a variant that names an AUDIO group whose member has a URI carries no
    # sound of its own. Reading only the video playlist would give a silent channel.
    result["renditions"] = parse_media_renditions(text, final_url)
    audio = select_audio_rendition(result["renditions"], best.get("audio_group"))
    if audio is not None and guard is not None:
        try:
            guard(audio["url"])
        except Exception as e:
            result["error"] = f"The audio rendition URL was refused: {e}"
            result["refused"] = True
            return result

    result["selected_variant"] = best
    result["url"] = best["url"]
    if audio is not None:
        result["audio_url"] = audio["url"]
        result["audio_rendition"] = audio
        result["warnings"].append(
            f"Audio comes from a separate rendition: {audio.get('name') or audio['url']}"
            + (f" ({audio['language']})" if audio.get("language") else ""))

    if len(variants) > 1:
        result["warnings"].append(
            f"Selected the highest-quality of {len(variants)} ABR variants: "
            f"{best.get('resolution') or 'unknown resolution'}"
            + (f" @ {best['bandwidth']} bps" if best.get("bandwidth") else ""))

    if probe_finite:
        try:
            variant_text, _ = fetcher(best["url"])
            result["finite"] = playlist_is_finite(variant_text)
        except Exception as e:
            result["warnings"].append(
                f"Could not read the selected variant playlist to determine whether "
                f"the source is finite: {e}")

    return result


def should_loop(loop_enabled: bool, input_type: str = "", finite: Optional[bool] = None) -> bool:
    """Whether looping should actually be applied.

    Looping is only meaningful for a source that ends. True live transports
    (RTMP/SRT) never loop even when the box is ticked — the option stays
    available in the UI but is a no-op for them. When finiteness is unknown
    (None) we honour the user's choice: FFmpeg's -stream_loop is harmless on a
    source that never ends.
    """
    if not loop_enabled:
        return False
    if (input_type or "").upper() in _ALWAYS_LIVE_TYPES:
        return False
    return finite is not False
