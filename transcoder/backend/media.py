"""Source probing, "follow source" resolution, and frame-exact timing helpers.

Shared by VOD and Live. A job's encode parameters may say ``"source"`` (follow the input)
instead of a fixed value — resolution, frame rate, video format, colour tags, audio
sample rate and channels. The job keeps the literal ``"source"`` (so Clone keeps
following the source); :func:`resolve_variants` turns it into concrete values from one
ffprobe of the input just before the commands are built, and the resolved values are
logged and stored with the job.

Frame-rate normalisation and frame-exact clip cuts are ported from AI-Transcoder
(``hls_toolkit/ffmpeg_wrapper.py``, SDK v2.3 / v2.7 rules).
"""
import contextlib
import json
import re
import subprocess
import threading
from fractions import Fraction
from typing import Any, Dict, List, Optional

from config import get_settings
import time_utils

SOURCE = "source"

# Standard broadcast rates a measured average frame rate is snapped to (SDK v2.3).
STANDARD_BROADCAST_FPS = (Fraction(24000, 1001), Fraction(30000, 1001), Fraction(60000, 1001),
                          Fraction(24, 1), Fraction(25, 1), Fraction(30, 1),
                          Fraction(50, 1), Fraction(60, 1))
INTERLACED_FIELD_ORDERS = ("tt", "bb", "tb", "bt")

# Video format choices: name -> (pix_fmt, color_range). AI-Transcoder's video_format.
VIDEO_FORMATS = {
    "yuv420p": ("yuv420p", "tv"),
    "yuvj420p": ("yuvj420p", "pc"),
    "yuv420p10le": ("yuv420p10le", "tv"),
    "yuvj420p10le": ("yuv420p10le", "pc"),
}
# Colour tag choices: name -> (color_primaries, color_trc, colorspace).
COLOR_TAGS = {
    "bt709": ("bt709", "bt709", "bt709"),
    "bt601": ("smpte170m", "smpte170m", "smpte170m"),
    "bt2020": ("bt2020", "bt2020-10", "bt2020nc"),
}
ASPECT_MODES = ("pad", "stretch", "crop")
DEINTERLACE_MODES = ("auto", "always", "never")


class ResolveError(ValueError):
    """A follow-source value could not be resolved (the probe did not answer)."""


def is_source(value) -> bool:
    return value is None or (isinstance(value, str) and value.strip().lower() in ("", SOURCE, "auto"))


# ----------------------------------------------------------------------------
# Frame rates and cuts
# ----------------------------------------------------------------------------
def normalize_encoder_framerate(frame_rate) -> Fraction:
    """Frame rate for the encoder's fps filter, without high-denominator values.

    A missing/malformed/non-positive rate becomes 25/1; a rate whose denominator is 1001
    or less is kept; otherwise it snaps to a standard broadcast rate within 0.05 fps, or
    is reduced with limit_denominator(1001)."""
    try:
        rate = frame_rate if isinstance(frame_rate, Fraction) else Fraction(str(frame_rate))
    except (ValueError, ZeroDivisionError, TypeError):
        return Fraction(25, 1)
    if rate <= 0:
        return Fraction(25, 1)
    # A measured rate within 0.01 fps of a broadcast rate IS that rate: RTMP/FLV sources
    # report e.g. 989/33 (29.9697) for 29.97, which must not become the encoder's rate.
    f = float(rate)
    for std in STANDARD_BROADCAST_FPS:
        if rate != std and abs(f - float(std)) < 0.01:
            return std
    if rate.denominator > 1001:
        for std in STANDARD_BROADCAST_FPS:
            if abs(f - float(std)) < 0.05:
                return std
        return rate.limit_denominator(1001)
    return rate


def parse_rate(value) -> Fraction:
    """'25', '29.97', '30000/1001', 23.976 -> exact Fraction (aliases as time_utils)."""
    fps, _df = time_utils.parse_fps(str(value).strip())
    if fps <= 0:
        raise ValueError(f"frame rate {value!r} must be positive")
    return fps


def fps_str(fps: Fraction) -> str:
    return f"{fps.numerator}/{fps.denominator}"


def clip_cut_args(start_seconds, end_seconds, video_fps, stream_type: str = "video") -> dict:
    """Frame-exact ``-ss`` / ``-t`` (and frame count) for one clip (AI-Transcoder).

    With the clip's first frame S and frame count N (end exclusive):
    * video: ss = (S - 1/4)/fps (0 when S = 0), t = (N + 1/2)/fps, frames = N;
    * audio: ss = S/fps, t = N/fps.
    Returns {"ss", "t", "frames"} with %.6f strings; frames is None for audio."""
    try:
        fps = video_fps if isinstance(video_fps, Fraction) else Fraction(str(video_fps))
        if fps <= 0:
            raise ValueError(video_fps)
        start_frame = int(round(Fraction(start_seconds) * fps))
        frame_count = max(1, int(round((Fraction(end_seconds) - Fraction(start_seconds)) * fps)))
    except (ValueError, ZeroDivisionError, TypeError):
        duration = float(end_seconds) - float(start_seconds)
        return {"ss": f"{float(start_seconds):.3f}", "t": f"{duration:.3f}", "frames": None}
    if stream_type == "video":
        ss = (start_frame - Fraction(1, 4)) / fps if start_frame > 0 else 0
        t = (frame_count + Fraction(1, 2)) / fps
        return {"ss": f"{float(ss):.6f}", "t": f"{float(t):.6f}", "frames": frame_count}
    ss = Fraction(start_frame) / fps
    t = Fraction(frame_count) / fps
    return {"ss": f"{float(ss):.6f}", "t": f"{float(t):.6f}", "frames": None}


# ----------------------------------------------------------------------------
# Probe
# ----------------------------------------------------------------------------
def _frac(value) -> Optional[Fraction]:
    try:
        if value in (None, "", "0/0", "N/A"):
            return None
        f = Fraction(str(value).replace(":", "/"))
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _bit_depth(stream: dict) -> int:
    raw = stream.get("bits_per_raw_sample")
    try:
        if raw and int(raw) > 0:
            return int(raw)
    except (TypeError, ValueError):
        pass
    pix = str(stream.get("pix_fmt") or "")
    m = re.search(r"p(\d{2})(le|be)?$", pix)
    return int(m.group(1)) if m else 8


def _rotation(stream: dict) -> int:
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(round(float(sd["rotation"]))) % 360
            except (TypeError, ValueError):
                pass
    try:
        return int((stream.get("tags") or {}).get("rotate", 0)) % 360
    except (TypeError, ValueError):
        return 0


_limit = threading.local()


@contextlib.contextmanager
def probe_limit(seconds: float):
    """Inside this block (this thread only) an ffprobe read waits at most `seconds`."""
    _limit.seconds = seconds
    try:
        yield
    finally:
        _limit.seconds = None


def _probe_timeout() -> float:
    usual = get_settings().ffprobe_timeout_seconds
    return min(usual, getattr(_limit, "seconds", None) or usual)


def _first_frame_interlaced(url: str) -> Optional[bool]:
    s = get_settings()
    cmd = [s.ffprobe_path, "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
           "-show_entries", "frame=interlaced_frame,top_field_first", "-of", "json", url]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=_probe_timeout())
        frames = json.loads(r.stdout or "{}").get("frames") or []
        if not frames or "interlaced_frame" not in frames[0]:
            return None
        return int(frames[0]["interlaced_frame"]) == 1
    except (subprocess.SubprocessError, OSError, ValueError, TypeError):
        return None


def detect_closed_captions(url: str, frames: int = 60) -> Optional[bool]:
    """Whether the first video frames carry A/53 (CEA-608/708) caption data. ffprobe's own
    closed_captions stream flag is not reliable for this, so the frames' side data is read.
    None when the input could not be read."""
    s = get_settings()
    cmd = [s.ffprobe_path, "-v", "error", "-select_streams", "v:0", "-read_intervals", f"%+#{int(frames)}",
           "-show_entries", "frame=side_data_list:side_data=side_data_type", "-of", "json", url]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=_probe_timeout())
        data = json.loads(r.stdout or "{}")
    except (subprocess.SubprocessError, OSError, ValueError, TypeError):
        return None
    # With a side_data section filter, ffprobe lists packets and frames together.
    found = data.get("frames")
    if found is None and "packets_and_frames" in data:
        found = [x for x in data["packets_and_frames"] if x.get("type") == "frame"]
    if found is None:
        return None
    return any("Closed Captions" in str(sd.get("side_data_type", ""))
               for f in found for sd in (f.get("side_data_list") or []))


def probe_media(url: str, detect_interlace: bool = True) -> Dict[str, Any]:
    """One ffprobe of the input. Raises ResolveError when it cannot be read at all."""
    s = get_settings()
    cmd = [s.ffprobe_path, "-v", "error", "-show_streams", "-show_format", "-of", "json"]
    if url.lower().startswith(("rtmp://", "rtmps://", "srt://", "udp://", "rtsp://")):
        cmd += ["-analyzeduration", "5000000", "-probesize", "5000000"]
    cmd.append(url)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=_probe_timeout())
        data = json.loads(r.stdout or "{}")
    except subprocess.TimeoutExpired:
        raise ResolveError(f"no answer within {_probe_timeout():g} s")
    except (OSError, ValueError) as e:
        raise ResolveError(f"ffprobe could not read the input: {e}")
    streams = data.get("streams") or []
    v = next((x for x in streams if x.get("codec_type") == "video"
              and not (x.get("disposition") or {}).get("attached_pic")), None)
    a = next((x for x in streams if x.get("codec_type") == "audio"), None)
    fmt = data.get("format") or {}
    if v is None and a is None:
        err = (r.stderr or "").strip().splitlines()[-1:] if r.stderr else []
        raise ResolveError("ffprobe found no audio or video stream in the input"
                           + (f": {err[0]}" if err else ""))

    info: Dict[str, Any] = {"has_video": v is not None, "has_audio": a is not None,
                            "has_scte35": any(x.get("codec_name") == "scte_35" for x in streams)}
    try:
        info["duration"] = float(fmt.get("duration") or (v or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        info["duration"] = 0.0
    try:
        info["start_time"] = float(fmt.get("start_time"))
    except (TypeError, ValueError):
        info["start_time"] = None
    try:
        info["size_bytes"] = int(fmt.get("size") or 0)
    except (TypeError, ValueError):
        info["size_bytes"] = 0
    try:
        info["bit_rate"] = int(fmt.get("bit_rate") or 0)
    except (TypeError, ValueError):
        info["bit_rate"] = 0

    if v is not None:
        raw_fps = _frac(v.get("avg_frame_rate")) or _frac(v.get("r_frame_rate"))
        info["fps_raw"] = str(raw_fps) if raw_fps else None
        info["fps"] = normalize_encoder_framerate(raw_fps) if raw_fps else None
        w, h = int(v.get("width") or 0), int(v.get("height") or 0)
        sar = _frac(v.get("sample_aspect_ratio")) or Fraction(1)
        rot = _rotation(v)
        dw = int(round(w * sar)) if w else 0
        dh = h
        if rot in (90, 270):
            dw, dh = dh, dw
        info.update({
            "width": w, "height": h, "sar": str(sar), "rotation": rot,
            "display_width": dw, "display_height": dh,
            "dar": str(Fraction(dw, dh)) if dw and dh else None,
            "codec": v.get("codec_name"), "pix_fmt": v.get("pix_fmt"),
            "bit_depth": _bit_depth(v),
            "color_range": v.get("color_range") or "unknown",
            "color_space": v.get("color_space") or "unknown",
            "color_transfer": v.get("color_transfer") or "unknown",
            "color_primaries": v.get("color_primaries") or "unknown",
            "field_order": v.get("field_order") or "unknown",
        })
        fo = info["field_order"]
        if fo in INTERLACED_FIELD_ORDERS:
            info["is_interlaced"] = True
        elif fo == "progressive":
            info["is_interlaced"] = False
        else:
            info["is_interlaced"] = _first_frame_interlaced(url) if detect_interlace else None
    if a is not None:
        try:
            sr = int(a.get("sample_rate") or 0)
        except (TypeError, ValueError):
            sr = 0
        info.update({"audio_codec": a.get("codec_name"), "audio_sample_rate": sr or None,
                     "audio_channels": int(a.get("channels") or 0) or None,
                     "audio_layout": a.get("channel_layout")})
    return info


def describe_source(p: Dict[str, Any]) -> str:
    """'1920x1080 @ 29.97 fps, 8-bit, bt709, progressive, stereo 48 kHz' for logs and UI."""
    parts = []
    if p.get("has_video"):
        fps = p.get("fps")
        parts.append(f"{p.get('display_width')}x{p.get('display_height')}"
                     + (f" @ {float(fps):.3f} fps" if fps else ""))
        parts.append(f"{p.get('bit_depth', 8)}-bit {p.get('pix_fmt')}")
        if p.get("color_primaries") not in (None, "unknown"):
            parts.append(p["color_primaries"])
        il = p.get("is_interlaced")
        parts.append("interlaced" if il else "progressive" if il is False else "scan unknown")
    if p.get("has_audio"):
        parts.append(f"audio {p.get('audio_channels')}ch {p.get('audio_sample_rate')} Hz")
    else:
        parts.append("no audio")
    return ", ".join(parts)


# ----------------------------------------------------------------------------
# Resolution of follow-source values
# ----------------------------------------------------------------------------
def _even(x: float) -> int:
    return max(2, int(round(x / 2.0)) * 2)


def parse_aspect(value) -> Optional[Fraction]:
    """'16:9' / '4:3' / '1.85' -> Fraction; None for 'rung'/'source'/empty."""
    if value in (None, "", "rung", SOURCE):
        return None
    txt = str(value).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*[:/xX]\s*(\d+(?:\.\d+)?)", txt)
    try:
        if m:
            a = Fraction(m.group(1)) / Fraction(m.group(2))
        else:
            a = Fraction(txt)
    except (ValueError, ZeroDivisionError):
        raise ValueError(f"output aspect {value!r} is not W:H")
    if not (Fraction(1, 4) <= a <= 4):
        raise ValueError(f"output aspect {value!r} is outside 1:4 .. 4:1")
    return a


def rung_name(variant: dict, index: int = 0) -> str:
    """The rung's file-name tag: '<height>p', '-<n>' appended for duplicate heights."""
    return variant.get("name") or f"{variant.get('height', 'v' + str(index))}p"


def resolve_variants(variants: List[dict], opts: Dict[str, Any], probe: Dict[str, Any],
                     segment_length: float) -> List[dict]:
    """Concrete copies of `variants` with every follow-source value filled in.

    Adds: width/height (ints), fps (Fraction), gop_seconds, gop_frames, pix_fmt,
    color_range, color_tags (tuple or None), name (unique)."""
    if not probe.get("has_video"):
        raise ResolveError("The input has no video stream.")
    src_fps = probe.get("fps")
    out_aspect_raw = opts.get("output_aspect") or "rung"
    src_dar = (Fraction(probe["display_width"], probe["display_height"])
               if probe.get("display_width") and probe.get("display_height") else None)
    resolved = []
    for i, v in enumerate(variants):
        r = dict(v)
        # Resolution
        if str(v.get("resolution", "")).lower() == SOURCE or is_source_dim(v.get("width")) \
                or is_source_dim(v.get("height")):
            if not probe.get("display_width"):
                raise ResolveError("Rung resolution follows the source, but the source size "
                                   "could not be read.")
            w, h = _even(probe["display_width"]), _even(probe["display_height"])
            r["resolution"] = SOURCE
        else:
            w, h = int(v["width"]), int(v["height"])
            if out_aspect_raw == SOURCE:
                if not src_dar:
                    raise ResolveError("Output aspect follows the source, but the source "
                                       "size could not be read.")
                w = _even(h * src_dar)
            else:
                a = parse_aspect(out_aspect_raw)
                if a is not None:
                    w = _even(h * a)
        r["width"], r["height"] = w, h

        # Frame rate
        fr = v.get("framerate", SOURCE)
        if is_source(fr) or str(fr).lower() == "half":
            if not src_fps:
                raise ResolveError("Frame rate follows the source, but the source frame rate "
                                   "could not be read.")
            fps = src_fps / 2 if str(fr).lower() == "half" else src_fps
        else:
            fps = parse_rate(fr)
        fps = normalize_encoder_framerate(fps)
        r["fps"] = fps

        # GOP (seconds); "source" = the segment length.
        gs = v.get("gop_seconds")
        gop_s = float(segment_length) if is_source(gs) else float(gs)
        r["gop_seconds"] = gop_s
        r["gop_frames"] = max(1, int(round(gop_s * float(fps))))

        # Video format
        vf = v.get("video_format", SOURCE)
        if is_source(vf):
            ten = int(probe.get("bit_depth") or 8) > 8
            full = probe.get("color_range") == "pc"
            vf = ("yuvj420p10le" if full else "yuv420p10le") if ten else \
                 ("yuvj420p" if full else "yuv420p")
        if vf not in VIDEO_FORMATS:
            raise ValueError(f"video format {vf!r} is not one of {', '.join(VIDEO_FORMATS)}")
        r["video_format"] = vf
        r["pix_fmt"], r["color_range"] = VIDEO_FORMATS[vf]

        # Colour tags (job level)
        col = opts.get("color", SOURCE)
        if is_source(col):
            prim, trc, spc = (probe.get("color_primaries"), probe.get("color_transfer"),
                              probe.get("color_space"))
            known = [x if x not in (None, "unknown", "reserved") else None for x in (prim, trc, spc)]
            r["color_tags"] = tuple(known) if any(known) else None
        elif col in ("none", "untagged"):
            r["color_tags"] = None
        elif col in COLOR_TAGS:
            r["color_tags"] = COLOR_TAGS[col]
        else:
            raise ValueError(f"colour {col!r} is not one of source, {', '.join(COLOR_TAGS)}")
        resolved.append(r)

    # Unique rung names (a duplicate height gets a suffix rather than overwriting files).
    seen: Dict[str, int] = {}
    for r in resolved:
        base = f"{r['height']}p"
        seen[base] = seen.get(base, 0) + 1
        r["name"] = base if seen[base] == 1 else f"{base}-{seen[base]}"
    return resolved


def is_source_dim(value) -> bool:
    return isinstance(value, str) and value.strip().lower() == SOURCE


def resolve_audio(opts: Dict[str, Any], probe: Dict[str, Any], variants: List[dict]) -> dict:
    """{'sample_rate': int|None, 'channels': int|None} (None = leave as source)."""
    sr = opts.get("audio_sample_rate")
    if sr is None and variants and variants[0].get("sample_rate") not in (None, ""):
        sr = variants[0].get("sample_rate")              # legacy per-rung value
    ch = opts.get("audio_channels", SOURCE)
    out = {"sample_rate": None, "channels": None}
    if not is_source(sr):
        out["sample_rate"] = int(sr)
    elif probe.get("audio_sample_rate"):
        out["sample_rate"] = int(probe["audio_sample_rate"])
    if not is_source(ch):
        out["channels"] = int(ch)
    return out


def filter_for_rung(r: dict, aspect_mode: str) -> str:
    """scale/pad/crop + fps + setsar for one resolved rung (no deinterlace)."""
    w, h = r["width"], r["height"]
    mode = aspect_mode if aspect_mode in ASPECT_MODES else "pad"
    if r.get("resolution") == SOURCE:
        geo = f"scale=w={w}:h={h}"
    elif mode == "stretch":
        geo = f"scale=w={w}:h={h}"
    elif mode == "crop":
        geo = (f"scale=w={w}:h={h}:force_original_aspect_ratio=increase,"
               f"crop={w}:{h}")
    else:
        geo = (f"scale=w={w}:h={h}:force_original_aspect_ratio=decrease,"
               f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")
    return f"{geo},setsar=1,fps={fps_str(r['fps'])}"


def should_deinterlace(mode: str, probe: Dict[str, Any]) -> bool:
    """auto: unless the source is known progressive; always; never (SDK v2.7)."""
    mode = (mode or "auto").lower()
    if mode == "never":
        return False
    if mode == "always":
        return True
    return probe.get("is_interlaced") is not False


YADIF = "yadif=mode=0:parity=auto:deint=1"


def h264_codecs_string(profile: str, level) -> str:
    p = str(profile or "").lower()
    idc = {"high": "64", "high 10": "6e", "high10": "6e", "main": "4d",
           "constrained baseline": "42", "baseline": "42", "high 4:2:2": "7a"}.get(p, "64")
    constraint = {"4d": "40", "42": "e0" if p == "constrained baseline" else "00"}.get(idc, "00")
    try:
        lv = int(level)
        if lv < 10:                      # "4.1" style
            raise ValueError
    except (TypeError, ValueError):
        try:
            lv = int(round(float(level) * 10))
        except (TypeError, ValueError):
            lv = 40
    return f"avc1.{idc}{constraint}{lv:02x}"


def hevc_codecs_string(profile, level) -> str:
    """RFC 6381 HEVC string from the probed profile and level (AI-Transcoder)."""
    idc = {"main": 1, "main 10": 2, "main10": 2, "main still picture": 3, "rext": 4}.get(
        str(profile or "main").strip().lower(), 1)
    try:
        lv = int(level)
    except (TypeError, ValueError):
        lv = 93
    if lv <= 0:
        lv = 93
    return f"hvc1.{idc}.6.L{lv}.B0"


def ceil_div(a: int, b: int) -> int:
    return -(-a // b)


__all__ = ["probe_media", "resolve_variants", "resolve_audio", "filter_for_rung",
           "clip_cut_args", "normalize_encoder_framerate", "should_deinterlace", "YADIF",
           "describe_source", "ResolveError", "SOURCE"]
