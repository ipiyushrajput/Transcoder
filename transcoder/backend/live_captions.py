"""Live captions: embedded CEA-608/708 (A/53) caption passthrough.

Captions that arrive inside the input video (SEI user data, the usual form on broadcast,
RTMP and SRT feeds) are kept by the H.264/HEVC encoders (a53cc) and listed in the master
playlist as a CLOSED-CAPTIONS rendition, so players offer them. `ccrepack` re-times the
caption data on each rendition, so a frame-rate change does not garble it.

    {"mode": "auto" | "passthrough" | "off", "channel": "CC1", "language": "en", "name": "English"}

auto: kept, and listed in the master when the input's first frames carry captions.
passthrough: always listed. off: removed from the output.
"""
import re

MODES = ("auto", "passthrough", "off")
DEFAULTS = {"mode": "auto", "channel": "CC1", "language": "en", "name": ""}
_CHANNEL = re.compile(r"^(CC[1-4]|SERVICE([1-9]|[1-5][0-9]|6[0-3]))$")
_LANG = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$")
_NAME = re.compile(r"^[A-Za-z0-9 ._()\-]{0,40}$")


def normalize(cfg) -> dict:
    cfg = cfg if isinstance(cfg, dict) else {}
    out = dict(DEFAULTS)
    for k in out:
        if cfg.get(k) not in (None, ""):
            out[k] = str(cfg[k]).strip()
    return out


def problem(cfg) -> str:
    if cfg in (None, {}):
        return ""
    if not isinstance(cfg, dict):
        return "captions must be an object"
    c = normalize(cfg)
    if c["mode"] not in MODES:
        return "captions.mode must be auto, passthrough or off"
    if not _CHANNEL.match(c["channel"]):
        return "The caption channel must be CC1 to CC4 or SERVICE1 to SERVICE63"
    if not _LANG.match(c["language"]):
        return "The caption language must be a language code such as en or es"
    if not _NAME.match(c["name"]):
        return "The caption name may hold letters, digits, spaces and . _ ( ) - (40 max)"
    return ""


def plan(cfg, detected) -> dict:
    """What the command builder does: {'keep': bool, 'signal': bool, ...the settings}."""
    c = normalize(cfg)
    if c["mode"] == "off":
        return dict(c, keep=False, signal=False)
    signal = c["mode"] == "passthrough" or bool(detected)
    # Re-timing only matters when there are captions (or we could not look).
    return dict(c, keep=True, signal=signal, repack=signal or detected is None)


def cc_stream_map(p: dict) -> str:
    """FFmpeg's -cc_stream_map (it takes no name: the publisher writes NAME, see below)."""
    return ",".join(["ccgroup:cc", f"instreamid:{p['channel']}", f"language:{p['language']}"])


def name_in_master(text: str, name: str) -> str:
    """Set NAME on the CLOSED-CAPTIONS rendition of a master playlist (FFmpeg writes the
    channel, e.g. NAME="CC1")."""
    if not name:
        return text
    safe = name.replace('"', "'")
    out = []
    for line in text.splitlines():
        if line.startswith("#EXT-X-MEDIA:") and "TYPE=CLOSED-CAPTIONS" in line:
            line = re.sub(r'NAME="[^"]*"', f'NAME="{safe}"', line)
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")
