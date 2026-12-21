"""Advanced configuration: encoder, audio, packaging and input settings that used to be fixed
in the command builders. One table drives the API (GET /api/options/advanced), validation and
the builders, so the UI always shows the values a job really uses.

A job sends only what it changes, as `advanced: {key: value}`; everything else keeps the
default for its kind (VOD or Live), which is exactly what the builders used before.
"""
from typing import Any, Dict, List, Optional

# type: int | float | bool | choice | text.  default: (vod, live); None = not passed to FFmpeg.
SCHEMA: List[dict] = [
    # ---- video (libx264 / libx265) ----
    {"key": "rc_lookahead", "group": "video", "label": "Rate-control lookahead (frames)", "type": "int",
     "min": 0, "max": 250, "default": (32, 16)},
    {"key": "bframes", "group": "video", "label": "B-frames", "type": "int", "min": 0, "max": 16, "default": (3, 2)},
    {"key": "b_pyramid", "group": "video", "label": "B-pyramid", "type": "choice",
     "choices": ["default", "none", "strict", "normal"], "default": ("default", "default")},
    {"key": "aq_mode", "group": "video", "label": "Adaptive quantization mode", "type": "choice",
     "choices": ["default", "0", "1", "2", "3"], "default": ("default", "default")},
    {"key": "aq_strength", "group": "video", "label": "AQ strength", "type": "float", "min": 0, "max": 3,
     "default": (None, None)},
    {"key": "psy_rd", "group": "video", "label": "Psy-RD strength", "type": "float", "min": 0, "max": 5,
     "default": (None, None)},
    {"key": "tune", "group": "video", "label": "Tune", "type": "choice",
     "choices": ["none", "zerolatency", "film", "animation", "grain", "stillimage", "fastdecode"],
     "default": ("none", "none")},
    {"key": "scenecut", "group": "video", "label": "Scene-cut threshold (0 = fixed GOP)", "type": "int",
     "min": 0, "max": 100, "default": (0, 0)},
    {"key": "open_gop", "group": "video", "label": "Open GOP", "type": "bool", "default": (False, False)},
    {"key": "min_keyint", "group": "video", "label": "Minimum keyframe interval (frames)", "type": "int",
     "min": 1, "max": 600, "default": (1, 1)},
    {"key": "weightp", "group": "video", "label": "Weighted P-frame prediction", "type": "choice",
     "choices": ["default", "0", "1", "2"], "default": ("default", "default")},
    # ---- audio ----
    {"key": "audio_gain_db", "group": "audio", "label": "Audio gain (dB)", "type": "float", "min": -30, "max": 30,
     "default": (0.0, 0.0), "help": "Not applied when loudness normalisation is on"},
    {"key": "audio_delay_ms", "group": "audio", "label": "Audio delay (ms)", "type": "int", "min": 0, "max": 5000,
     "default": (0, 0)},
    {"key": "audio_language", "group": "audio", "label": "Audio language tag", "type": "text",
     "pattern": r"^([a-z]{2,3})?$", "default": ("", "")},
    {"key": "live_loudnorm", "group": "audio", "label": "Loudness normalisation (EBU R128, single pass)",
     "type": "bool", "default": (None, False), "kinds": ("live",)},
    {"key": "live_loudnorm_i", "group": "audio", "label": "Target loudness (LUFS)", "type": "float",
     "min": -70, "max": -5, "default": (None, -23.0), "kinds": ("live",)},
    # ---- HLS packaging (live) ----
    {"key": "hls_segment_type", "group": "hls", "label": "Segment container", "type": "choice",
     "choices": ["mpegts", "fmp4"], "default": (None, "mpegts"), "kinds": ("live",),
     "help": "AV1 renditions always use fMP4"},
    {"key": "program_date_time", "group": "hls", "label": "EXT-X-PROGRAM-DATE-TIME", "type": "bool",
     "default": (None, False), "kinds": ("live",)},
    {"key": "independent_segments", "group": "hls", "label": "EXT-X-INDEPENDENT-SEGMENTS", "type": "bool",
     "default": (None, False), "kinds": ("live",)},
    {"key": "start_number", "group": "hls", "label": "First segment number", "type": "int", "min": 0,
     "max": 1_000_000_000, "default": (None, 1), "kinds": ("live",)},
    # ---- live input ----
    {"key": "live_start_index", "group": "input", "label": "HLS input: start segments from the live edge",
     "type": "int", "min": -20, "max": 0, "default": (None, -3), "kinds": ("live",)},
    {"key": "reconnect", "group": "input", "label": "HTTP input: reconnect on drop", "type": "bool",
     "default": (None, False), "kinds": ("live",)},
    {"key": "reconnect_delay_max", "group": "input", "label": "Reconnect: longest wait (s)", "type": "int",
     "min": 1, "max": 60, "default": (None, 10), "kinds": ("live",)},
    {"key": "rw_timeout", "group": "input", "label": "Input read timeout (s, 0 = none)", "type": "int",
     "min": 0, "max": 120, "default": (None, 0), "kinds": ("live",)},
    {"key": "realtime_read", "group": "input", "label": "Read at native speed (-re)", "type": "bool",
     "default": (None, True), "kinds": ("live",)},
    {"key": "preview_height", "group": "input", "label": "Preview height (lines)", "type": "int",
     "min": 90, "max": 720, "default": (None, 270), "kinds": ("live",)},
]
_BY_KEY = {e["key"]: e for e in SCHEMA}
_KIND_INDEX = {"vod": 0, "live": 1}


def _applies(entry: dict, kind: str) -> bool:
    return kind in entry.get("kinds", ("vod", "live"))


def schema(kind: str) -> List[dict]:
    """The settings for `kind`, with that kind's default (for GET /api/options/advanced)."""
    i = _KIND_INDEX[kind]
    out = []
    for e in SCHEMA:
        if not _applies(e, kind):
            continue
        item = {k: v for k, v in e.items() if k not in ("default", "kinds")}
        item["default"] = e["default"][i]
        out.append(item)
    return out


def problem(values, kind: str) -> str:
    """Why an `advanced` object cannot be used, or ''."""
    if values in (None, {}):
        return ""
    if not isinstance(values, dict):
        return "advanced must be an object"
    if len(values) > len(SCHEMA):
        return "advanced has too many entries"
    import re
    for k, v in values.items():
        e = _BY_KEY.get(k)
        if e is None or not _applies(e, kind):
            return f"advanced.{k} is not a {kind.upper()} setting"
        if v is None:
            continue
        t = e["type"]
        if t == "bool":
            if not isinstance(v, bool):
                return f"{e['label']} must be true or false"
        elif t in ("int", "float"):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
                return f"{e['label']} must be a number"
            if t == "int" and int(v) != v:
                return f"{e['label']} must be a whole number"
            if not e["min"] <= v <= e["max"]:
                return f"{e['label']} must be {e['min']} to {e['max']}"
        elif t == "choice":
            if str(v) not in e["choices"]:
                return f"{e['label']} must be one of {', '.join(e['choices'])}"
        elif t == "text":
            if not isinstance(v, str) or not re.match(e.get("pattern", r"^.{0,64}$"), v):
                return f"{e['label']} is not valid"
    return ""


def resolve(values, kind: str) -> Dict[str, Any]:
    """Every setting of `kind`: the job's value where it set one, else the default."""
    i = _KIND_INDEX[kind]
    values = values if isinstance(values, dict) else {}
    out = {}
    for e in SCHEMA:
        if not _applies(e, kind):
            continue
        v = values.get(e["key"])
        out[e["key"]] = e["default"][i] if v is None else v
    return out


def x26x_params(adv: Dict[str, Any], codec: str) -> List[str]:
    """libx264 / libx265 parameters from the video settings, in -x264-params form."""
    p = [f"rc-lookahead={int(adv['rc_lookahead'])}", f"bframes={int(adv['bframes'])}"]
    if adv.get("b_pyramid") not in (None, "default"):
        if codec == "libx265":
            p.append("b-pyramid=" + ("0" if adv["b_pyramid"] == "none" else "1"))
        else:
            p.append(f"b-pyramid={adv['b_pyramid']}")
    if adv.get("aq_mode") not in (None, "default"):
        p.append(f"aq-mode={adv['aq_mode']}")
    if adv.get("aq_strength") is not None:
        p.append(f"aq-strength={float(adv['aq_strength']):g}")
    if adv.get("psy_rd") is not None:
        p.append(f"psy-rd={float(adv['psy_rd']):g}")
    if adv.get("weightp") not in (None, "default"):
        p.append(f"weightp={adv['weightp']}")
    return p


def gop_params(adv: Dict[str, Any], gop: int) -> List[str]:
    return [f"keyint={gop}", f"min-keyint={int(adv['min_keyint'])}", f"scenecut={int(adv['scenecut'])}",
            f"open-gop={1 if adv['open_gop'] else 0}"]


def tune_args(adv: Dict[str, Any], stream: Optional[int] = None) -> List[str]:
    t = adv.get("tune")
    if t in (None, "", "none"):
        return []
    return [f"-tune:v:{stream}" if stream is not None else "-tune:v", t]


def audio_filters(adv: Dict[str, Any], loudnorm: bool = False) -> List[str]:
    """Filters for the audio chain: delay, then gain (skipped under loudness normalisation)."""
    f = []
    if int(adv.get("audio_delay_ms") or 0) > 0:
        f.append(f"adelay={int(adv['audio_delay_ms'])}:all=1")
    if not loudnorm and float(adv.get("audio_gain_db") or 0) != 0:
        f.append(f"volume={float(adv['audio_gain_db']):g}dB")
    return f
