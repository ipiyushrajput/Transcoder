"""Overlays burned into the output (VOD and Live): the types, their options and their rules.

Types and coordinates come from the Instream-Overlay tool. "Layout" types resize the video into
a pocket and put art around it (L-band, bands, PIP, double box); "graphic" types sit on top of
the full-size video (logo, lower third, ticker, clock, QR).

A job carries `overlays`, a list of
    {"id", "type", "asset_id" (None = built-in art), "all_time", "start", "end", "options"}
VOD times are seconds on the OUTPUT timeline (after clips are joined). Live times are ISO 8601
instants. Images are never stored here: `asset_id` names one in overlay_assets.
"""
import math
import re
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

MAX_OVERLAYS = 20
MAX_IMAGE_LAYERS = 4          # logo / QR / lower third on screen together (live has 4 slots)
RAMP = 0.6                    # seconds a layout takes to squeeze in and out
GRAPHIC_RAMP = 0.5
LIVE_LEAD_S = 15              # a running FFmpeg reads image files a few seconds ahead
LIVE_GAP_S = 15               # between two overlays that share the one slot of their kind

# Where the video goes, as fractions of the frame: (width, height, x, y).
POCKETS = {
    "lband":       (1460 / 1920, 780 / 1080, 460 / 1920, 0.0),
    "rband":       (1460 / 1920, 780 / 1080, 0.0, 0.0),
    "top_band":    (1.0, 930 / 1080, 0.0, 150 / 1080),
    "bottom_band": (1.0, 840 / 1080, 0.0, 0.0),
    "pip":         (820 / 1920, 460 / 1080, 1010 / 1920, 310 / 1080),
    "double_box":  (1180 / 1920, 664 / 1080, 60 / 1920, 208 / 1080),
}
ART_BEHIND = {"pip", "double_box"}          # art fills the frame behind the video
LAYOUTS = tuple(POCKETS)
CORNERS = ("top_right", "top_left", "bottom_right", "bottom_left")
ANIMATIONS = ("fade", "slide", "none")
IMAGE_LAYERS = ("logo", "qr", "lower_third")


def _t(key, label, group, description, art, options, image="optional"):
    return {"key": key, "label": label, "group": group, "description": description, "art": art,
            "image": image, "options": options, "pocket": POCKETS.get(key)}


# Order is the order of the dropdown.
TYPES: Dict[str, dict] = {t["key"]: t for t in (
    _t("lband", "L-band", "layout", "Video moves to the top right. Art fills the left and bottom.", "frame_window", {}),
    _t("rband", "Right L", "layout", "Video moves to the top left. Art fills the right and bottom.", "frame_window", {}),
    _t("top_band", "Top band", "layout", "Video moves down. Art runs across the top.", "frame_window", {}),
    _t("bottom_band", "Bottom band", "layout", "Video moves up. Art runs across the bottom.", "frame_window", {}),
    _t("pip", "PIP", "layout", "Video shrinks into a window over your art.", "frame", {}),
    _t("double_box", "Double box", "layout", "Video plays in a large box. Art fills the frame around it.", "frame", {}),
    _t("logo", "Logo", "graphic", "An image in a corner of the video.", "free",
       {"corner": "top_right", "size": 0.08, "opacity": 1.0, "animation": "fade"}),
    _t("lower_third", "Lower third", "graphic", "A headline strap at the bottom left.", "free",
       {"title": "", "subtitle": "", "animation": "slide"}),
    _t("ticker", "Ticker", "graphic", "Text moving along a bar at the bottom.", "free", {"text": "", "speed": 140}),
    _t("clock", "Clock", "graphic", "The time or a countdown in a corner.", "free",
       {"mode": "clock", "corner": "top_left", "size": 0.075, "tz_offset_minutes": 0,
        "clock_start": "00:00", "target": None}),
    _t("qr", "QR code", "graphic", "A QR code in a corner, made from a link or your image.", "free",
       {"corner": "bottom_right", "size": 0.24, "url": "", "animation": "fade"}),
)}
SIZE_RANGE = {"logo": (0.02, 0.4), "qr": (0.08, 0.45), "clock": (0.04, 0.2)}

_ID = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")
_ASSET = re.compile(r"^[a-z_]{2,20}-[0-9a-f]{24}$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def epoch(value) -> Optional[float]:
    """An ISO 8601 instant (with an offset or Z) as Unix time, else None."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        d = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.timestamp() if d.tzinfo else None


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def options_of(item: dict) -> dict:
    """The overlay's options with its type's defaults filled in."""
    base = dict(TYPES[item["type"]]["options"])
    for k, v in (item.get("options") or {}).items():
        if k in base and v is not None:
            base[k] = v
    return base


def window(item: dict, kind: str) -> tuple:
    """(start, end) as numbers; (None, None) for all time."""
    if item.get("all_time"):
        return None, None
    if kind == "live":
        return epoch(item.get("start")), epoch(item.get("end"))
    return float(item["start"]), float(item["end"])


def lane(overlay_type: str) -> str:
    """Overlays in the same lane share the picture area (and, live, the same slots)."""
    if overlay_type in LAYOUTS:
        return "layout"
    return "image" if overlay_type in IMAGE_LAYERS else overlay_type


LANE_NAMES = {"layout": "Overlays that resize the video (L-band, bands, PIP, double box)",
              "ticker": "Tickers", "clock": "Clocks"}


def problem(items, kind: str, duration: Optional[float] = None, now: Optional[float] = None,
            running: Optional[dict] = None) -> str:
    """Why this list cannot be used, or ''.

    duration: the VOD output length, when known. running: for a live channel already on air,
    {overlay id: stored overlay}; anything new or changed needs LIVE_LEAD_S of notice."""
    if items in (None, []):
        return ""
    if not isinstance(items, list):
        return "overlays must be a list"
    if len(items) > MAX_OVERLAYS:
        return f"At most {MAX_OVERLAYS} overlays per job"
    seen = set()
    for i, it in enumerate(items):
        err = _item_problem(it, kind, duration)
        if err:
            label = TYPES[it["type"]]["label"] if isinstance(it, dict) and it.get("type") in TYPES else "?"
            return f"Overlay {i + 1} ({label}): {err}"
        if it["id"] in seen:
            return f"Overlay {i + 1}: duplicate id"
        seen.add(it["id"])
    if kind == "live":
        now = time.time() if now is None else now
        for i, it in enumerate(items):
            start, end = window(it, kind)
            if end is None or (running is not None and running.get(it["id"]) == clean([it])[0]):
                continue
            label = TYPES[it["type"]]["label"]
            if end <= now:
                return f"Overlay {i + 1} ({label}): its end time has passed"
            old = (running or {}).get(it["id"])
            same_start = old is not None and old.get("start") == it.get("start")
            if running is not None and not same_start and start < now + LIVE_LEAD_S - 1:
                return (f"Overlay {i + 1} ({label}): on a running channel the start must be at least "
                        f"{LIVE_LEAD_S} s from now")
    return _clash(items, kind)


def _clash(items: List[dict], kind: str) -> str:
    def span(it):
        s, e = window(it, kind)
        return (-math.inf if s is None else s), (math.inf if e is None else e)
    gap = LIVE_GAP_S if kind == "live" else 0
    for ln, what in LANE_NAMES.items():
        spans = sorted((span(it) for it in items if lane(it["type"]) == ln), key=lambda x: x[0])
        for a, b in zip(spans, spans[1:]):
            if b[0] < a[1]:
                return f"{what} cannot be on screen together. Change the times so they do not overlap."
            if b[0] < a[1] + gap:
                return f"{what}: leave at least {gap} s between one and the next on a live channel."
    images = [span(it) for it in items if lane(it["type"]) == "image"]
    for s, _e in images:
        if sum(1 for a, b in images if a <= s < b + gap) > MAX_IMAGE_LAYERS:
            return f"At most {MAX_IMAGE_LAYERS} logos, QR codes and lower thirds can be on screen together."
    return ""


def _latin(text: str) -> bool:
    """Characters the bundled font can draw."""
    from overlay_art import supported_text
    return supported_text(text)


def _item_problem(it, kind: str, duration: Optional[float]) -> str:  # noqa: C901
    if not isinstance(it, dict):
        return "not an object"
    t = it.get("type")
    if t not in TYPES:
        return "unknown type"
    if not isinstance(it.get("id"), str) or not _ID.match(it["id"]):
        return "missing or bad id"
    asset = it.get("asset_id")
    if asset not in (None, "") and (not isinstance(asset, str) or not _ASSET.match(asset)
                                    or not asset.startswith(f"{t}-")):
        return "its image does not belong to this overlay type"
    if not isinstance(it.get("all_time", False), bool):
        return "all_time must be true or false"
    if not it.get("all_time"):
        if kind == "live":
            s, e = epoch(it.get("start")), epoch(it.get("end"))
            if s is None or e is None:
                return "set a start and an end time, or choose All time"
        else:
            s, e = it.get("start"), it.get("end")
            if not is_num(s) or not is_num(e):
                return "set a start and an end time, or choose All time"
            if s < 0:
                return "the start cannot be before the video begins"
            if duration is not None and e > duration + 0.05:
                return f"it ends at {hms(e)}, after the video does ({hms(duration)})"
        if e <= s:
            return "the end must be after the start"
        if e - s < 2:
            return "it must stay on screen for at least 2 seconds"
    if not isinstance(it.get("options") or {}, dict):
        return "options must be an object"
    o = options_of(it)
    if t in SIZE_RANGE:
        lo, hi = SIZE_RANGE[t]
        if not is_num(o["size"]) or not lo <= o["size"] <= hi:
            return f"size must be {lo:.0%} to {hi:.0%} of the picture height"
        if o["corner"] not in CORNERS:
            return "unknown corner"
    if "animation" in o and o["animation"] not in ANIMATIONS:
        return "unknown animation"
    if t == "logo" and (not is_num(o["opacity"]) or not 0.05 <= o["opacity"] <= 1):
        return "opacity must be 5% to 100%"
    for key, label, limit, needed in (("title", "headline", 80, True), ("subtitle", "second line", 100, False),
                                      ("text", "ticker text", 400, True)):
        if key in o:
            v = o[key]
            if not isinstance(v, str) or len(v) > limit:
                return f"the {label} can have at most {limit} characters"
            if needed and not v.strip():
                return f"enter the {label}"
            if not _latin(v):
                return f"the {label} has characters the overlay font cannot draw (Latin letters only)"
    if t == "ticker" and (not is_num(o["speed"]) or not 20 <= o["speed"] <= 600):
        return "speed must be 20 to 600"
    if t == "qr" and not asset:
        u = o["url"]
        if not isinstance(u, str) or len(u) > 500 or not re.match(r"^https?://\S+$", u.strip()):
            return "enter the link for the QR code (http or https), or add an image"
    if t == "clock":
        if o["mode"] not in ("clock", "countdown"):
            return "unknown clock mode"
        if not is_num(o["tz_offset_minutes"]) or abs(o["tz_offset_minutes"]) > 14 * 60:
            return "bad time zone offset"
        if o["mode"] == "countdown":
            if kind == "live" and epoch(o["target"]) is None:
                return "choose the time to count down to"
            if kind == "vod":
                if o["target"] is None and it.get("all_time") and duration is None:
                    return ""
                if o["target"] is not None and (not is_num(o["target"]) or o["target"] < 0):
                    return "choose the point in the video to count down to"
        elif kind == "vod" and (not isinstance(o["clock_start"], str) or not _HHMM.match(o["clock_start"])):
            return "the clock's starting time must be HH:MM"
    return ""


def hms(seconds: float) -> str:
    s = max(0.0, float(seconds))
    return f"{int(s // 3600):02d}:{int(s % 3600 // 60):02d}:{int(s % 60):02d}"


def clean(items) -> List[dict]:
    """The list as stored: known keys only."""
    out = []
    for it in items or []:
        o = {k: v for k, v in (it.get("options") or {}).items() if k in TYPES[it["type"]]["options"]}
        out.append({"id": it["id"], "type": it["type"], "asset_id": it.get("asset_id") or None,
                    "all_time": bool(it.get("all_time")),
                    "start": None if it.get("all_time") else it.get("start"),
                    "end": None if it.get("all_time") else it.get("end"), "options": o})
    return out


def public_types() -> list:
    return [dict(t, size_range=SIZE_RANGE.get(k)) for k, t in TYPES.items()]
