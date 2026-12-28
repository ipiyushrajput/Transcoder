"""The inputs of a live channel: a named list, one of them on air.

    "inputs": [{"id", "name", "url", "type", "loop"}], "default_input": id, "auto_switch": bool

They are stored with the job's options. The default input is also the job's own input_url,
input_type and loop_input, so a channel with one input is what it always was, and has no list.
Only the input on air is open; live_switch.py brings another one on air."""
import base64
import os
import re
import subprocess
import tempfile
from typing import List, Optional

MAX_INPUTS = 10
TYPES = ("RTMP", "SRT", "HLS", "HTTP", "FILE")
_ID = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")
CHECK_SECONDS = 20


def inputs_of(cfg: dict) -> List[dict]:
    """The channel's inputs; one that was never given a list has its single input."""
    if cfg.get("inputs"):
        return cfg["inputs"]
    return [{"id": "main", "name": "Input 1", "url": cfg.get("input_url") or "",
             "type": (cfg.get("input_type") or "HLS").upper(), "loop": bool(cfg.get("loop_input"))}]


def default_id(cfg: dict) -> str:
    items = inputs_of(cfg)
    want = cfg.get("default_input")
    return want if any(i["id"] == want for i in items) else items[0]["id"]


def find(cfg: dict, input_id: Optional[str]) -> Optional[dict]:
    return next((i for i in inputs_of(cfg) if i["id"] == input_id), None)


def starting_input(cfg: dict) -> dict:
    """A resumed channel goes on with the input that was on air; any other start has the default."""
    return find(cfg, cfg.get("active_input")) or find(cfg, default_id(cfg))


def config_for(cfg: dict, item: dict) -> dict:
    """The channel's settings, reading `item`."""
    return dict(cfg, input_url=item["url"], input_type=item["type"], loop_input=bool(item["loop"]))


def auto_switches(cfg: dict) -> bool:
    return bool(cfg.get("auto_switch")) and len(inputs_of(cfg)) > 1


def candidates(cfg: dict, after: str) -> List[dict]:
    """The other inputs, in the order they are tried when `after` fails."""
    items = inputs_of(cfg)
    at = next((n for n, i in enumerate(items) if i["id"] == after), -1)
    return items[at + 1:] + items[:max(at, 0)]


def problem(items, default: Optional[str] = None) -> str:
    """Why this list cannot be used, or ''."""
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        return "inputs must be a list"
    if not items:
        return "A channel needs at least one input"
    if len(items) > MAX_INPUTS:
        return f"A channel can have {MAX_INPUTS} inputs at most"
    ids, names = set(), set()
    from safety import UnsafeRequest, check_input_url
    for n, i in enumerate(items, 1):
        name = i.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 60 or re.search(r"[\r\n]", name):
            return f"Input {n}: give it a name of 1 to 60 characters"
        if name.strip().lower() in names:
            return f"Two inputs are called {name.strip()}. Give each its own name"
        if not isinstance(i.get("id"), str) or not _ID.match(i["id"]) or i["id"] in ids:
            return f"{name}: id must be unique, with letters, digits, - and _"
        if not isinstance(i.get("url"), str) or not i["url"].strip():
            return f"{name}: enter its URL"
        if str(i.get("type") or "").upper() not in TYPES:
            return f"{name}: type must be {', '.join(TYPES)}"
        if not isinstance(i.get("loop", False), bool):
            return f"{name}: loop must be true or false"
        try:
            check_input_url(i["url"].strip(), name.strip())
        except UnsafeRequest as e:
            return str(e)
        ids.add(i["id"])
        names.add(name.strip().lower())
    if default is not None and default not in ids:
        return "default_input must be one of the inputs"
    return ""


def clean(items: List[dict]) -> List[dict]:
    return [{"id": i["id"], "name": i["name"].strip(), "url": i["url"].strip(), "type": i["type"].upper(),
             "loop": bool(i.get("loop", False))} for i in items]


def apply(data: dict) -> str:
    """Check a request's inputs and make the default one its input. Returns a problem or ''.
    A request without a list is left as it is."""
    data.pop("active_input", None)
    if not isinstance(data.get("auto_switch", False), bool):
        return "auto_switch must be true or false"
    if not data.get("inputs"):
        for k in ("inputs", "default_input", "auto_switch"):
            data.pop(k, None)
        return ""
    err = problem(data["inputs"], data.get("default_input"))
    if err:
        return err
    data["inputs"] = clean(data["inputs"])
    data["default_input"] = default_id(data)
    if len(data["inputs"]) > 1 and str(data.get("output_type") or "HLS").upper() != "HLS":
        return "Several inputs need an HLS output: an RTMP re-stream would drop at every switch"
    main = find(data, data["default_input"])
    data.update(input_url=main["url"], input_type=main["type"], loop_input=main["loop"])
    return ""


def output_shape(resolved: dict) -> dict:
    """What the output is, once and for all: every other input is fitted to it."""
    probe, audio = resolved["probe"], dict(resolved.get("audio") or {})
    audio["sample_rate"] = audio.get("sample_rate") or 48000
    audio["channels"] = audio.get("channels") or probe.get("audio_channels") or 2
    # A rendition that followed the source is a fixed size now, so another shape gets borders
    # instead of being stretched.
    rungs = [dict(r, resolution=f"{r['width']}x{r['height']}") for r in resolved["rungs"]]
    return {"rungs": rungs, "audio": audio, "has_audio": resolved["has_audio"]}


def check(url: str, input_type: str) -> dict:
    """Connect once: does the input answer, what is in it, and a picture of it."""
    from config import get_settings
    from hls_input import resolve_live_input
    from input_validator import _probe_slots
    from safety import check_input_url
    import media
    if not _probe_slots.acquire(blocking=False):
        return {"ok": False, "busy": True, "message": "Too many inputs are being checked right now. Try again in a moment."}
    path = None
    try:
        found = resolve_live_input(url, input_type, guard=lambda u: check_input_url(u, "Variant URL"))
        if found.get("refused") or found.get("error"):
            return {"ok": False, "message": found["error"]}
        fd, path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        limit = [] if input_type in ("RTMP", "SRT") else ["-rw_timeout", str(CHECK_SECONDS * 1_000_000 // 2)] \
            if url.lower().startswith("http") else []
        # One connection for both: some senders take only one. The log names the streams.
        cmd = [get_settings().ffmpeg_path, "-y", "-nostdin", "-hide_banner", *limit, "-i", found.get("url") or url,
               "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5", "-f", "image2", "-update", "1", path]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=CHECK_SECONDS)
        except subprocess.TimeoutExpired:
            return {"ok": False, "message": f"No picture within {CHECK_SECONDS} s."}
        if r.returncode or not os.path.getsize(path):
            from live_transcoder import redact
            last = next((ln for ln in reversed(r.stderr.strip().splitlines()) if ln.strip()), "no answer")
            return {"ok": False, "message": f"The input could not be read: {redact(last)[:200]}"}
        video = re.search(r"Stream #0.*Video: (\w+).*?(\d{2,5})x(\d{2,5}).*?([\d.]+) fps", r.stderr)
        with open(path, "rb") as f:
            picture = base64.b64encode(f.read()).decode()
        return {"ok": True, "message": "The input answers", "image": f"data:image/jpeg;base64,{picture}",
                "width": int(video.group(2)) if video else None, "height": int(video.group(3)) if video else None,
                "fps": float(video.group(4)) if video else None, "codec": video.group(1) if video else None,
                "has_audio": bool(re.search(r"Stream #0.*Audio:", r.stderr.split("Output #0")[0]))}
    except (media.ResolveError, OSError) as e:
        return {"ok": False, "message": str(e)}
    finally:
        _probe_slots.release()
        if path:
            try:
                os.remove(path)
            except OSError:
                pass
