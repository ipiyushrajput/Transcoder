"""The live subtitle rendition: one WebVTT segment per video segment.

    {"mode": "off" | "input" | "captions", "language": "en", "name": "English",
     "channel": "CC1", "default": true}

input:    the subtitle playlist an HLS master input lists (InputSubtitles).
captions: CEA-608 captions inside the input's picture, read as text (CaptionText).

SubtitleTrack follows the top rendition: same segments, EXTINF, numbering, discontinuities,
dates and ad tags. Subtitles never hold up the video: they have a playlist of their own, and a
segment whose text does not come in time is published without it."""
import logging
import os
import re
import subprocess
import threading
import time
from typing import Callable, List, Optional
from urllib.parse import urljoin

import ts_pts
from ts_pts import PTS_HZ, PTS_MASK, pts_diff

MODES = ("off", "input", "captions")
DEFAULTS = {"mode": "off", "language": "en", "name": "", "channel": "CC1", "default": True}
REBASE = 12 * 3600 * PTS_HZ               # the 33-bit clock wraps after 26.5 hours
_NAME = re.compile(r'^[^"\r\n]{0,40}$')


def normalize(cfg) -> dict:
    cfg = cfg if isinstance(cfg, dict) else {}
    out = dict(DEFAULTS)
    for k in ("mode", "language", "name", "channel"):
        if cfg.get(k) not in (None, ""):
            out[k] = str(cfg[k]).strip()
    if "default" in cfg:
        out["default"] = bool(cfg["default"])
    return out


def problem(cfg) -> str:
    if cfg in (None, {}):
        return ""
    if not isinstance(cfg, dict):
        return "subtitles must be an object"
    c = normalize(cfg)
    if c["mode"] not in MODES:
        return "subtitles.mode must be off, input or captions"
    if c["mode"] == "off":
        return ""
    if not re.match(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$", c["language"]):
        return "The subtitle language must be a language code such as en or es"
    if not _NAME.match(c["name"]):
        return "The subtitle name may have 40 characters at most, without quotes"
    if c["channel"] not in ("CC1", "CC2", "CC3", "CC4"):
        return "The caption channel for subtitles must be CC1 to CC4"
    return ""


def pick_track(tracks: List[dict], language: str) -> Optional[dict]:
    """The input track in `language` (en also matches en-US), else the default, else the first."""
    subs = [t for t in tracks or [] if t["type"] == "SUBTITLES" and t.get("url")]
    short = language.lower().split("-")[0]
    return (next((t for t in subs if (t["language"] or "").lower() == language.lower()), None)
            or next((t for t in subs if (t["language"] or "").lower().split("-")[0] == short), None)
            or next((t for t in subs if t["default"]), None) or (subs[0] if subs else None))


# ------------------------------------------------------------------------------ text ---
def _seconds(ts: str) -> float:
    parts = ts.strip().replace(",", ".").split(":")
    return sum(float(p) * 60 ** i for i, p in enumerate(reversed(parts)))


def parse_vtt(text: str):
    """(PTS of local time 0, [(start_s, end_s, settings, text)]) of a WebVTT segment."""
    zero, cues = 0, []
    for block in re.split(r"\n[ \t]*\n", (text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\ufeff\n ")):
        lines = block.split("\n")
        for ln in lines:
            if ln.startswith("X-TIMESTAMP-MAP="):
                pts = re.search(r"MPEGTS:(\d+)", ln)
                local = re.search(r"LOCAL:([\d:.]+)", ln)
                zero = int(pts.group(1) if pts else 0) - round(_seconds(local.group(1) if local else "0") * PTS_HZ)
        at = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if at is None:
            continue
        a, _, rest = lines[at].partition("-->")
        end, _, settings = rest.strip().partition(" ")
        try:
            start, stop = _seconds(a), _seconds(end)
        except ValueError:
            continue
        body = "\n".join(ln for ln in lines[at + 1:] if ln.strip())
        if body and stop > start:
            cues.append((start, stop, settings.strip(), body))
    return zero, cues


def _stamp(ticks: int) -> str:
    ms = max(0, round(ticks / 90))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


class CueStore:
    """Cues on the output clock, kept apart per FFmpeg run (each run starts the clock again).
    The same cue read twice (sources repeat a cue in every segment it crosses) is one cue; a
    longer end wins."""

    def __init__(self):
        self._lock = threading.Lock()
        self._runs = {1: []}                     # run -> [[start, end, settings, text, when added]]
        self.run = 1

    def new_run(self) -> None:
        with self._lock:
            self.run += 1
            self._runs = {self.run - 1: self._runs[self.run - 1], self.run: []}

    def add(self, start: int, end: int, settings: str, text: str) -> None:
        with self._lock:
            cues, now = self._runs[self.run], time.monotonic()
            for c in cues:
                if c[3] == text and pts_diff(start, c[1]) <= 9000 and pts_diff(c[0], end) <= 9000:
                    if pts_diff(end, c[1]) > 0:
                        c[1] = end
                    return
            if cues and now - cues[0][4] > 1200:           # long since shown
                self._runs[self.run] = cues = [c for c in cues if now - c[4] < 600]
            cues.append([start & PTS_MASK, end & PTS_MASK, settings, text, now])

    def between(self, start: int, end: int, run: int = 1) -> List[list]:
        with self._lock:
            hit = [c[:4] for c in self._runs.get(run, []) if pts_diff(c[1], start) > 0 and pts_diff(end, c[0]) > 0]
        return sorted(hit, key=lambda c: pts_diff(c[0], start))


# --------------------------------------------------------------------------- sources ---
class InputSubtitles:
    """Follows the input's subtitle playlist and puts its cues on the output clock."""

    def __init__(self, url: str, timeline, store: CueStore, fetch_text: Callable[[str], str],
                 log=logging.info):
        self.url, self.timeline, self.store, self.fetch, self.log = url, timeline, store, fetch_text, log
        self._seen = -1
        self._waiting: List[dict] = []           # read, but their clock is not known yet
        self._upto: Optional[int] = None         # output time the text is known up to
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="input-subtitles")
        self.errors = 0

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()

    def restart(self):
        with self._lock:
            self._seen, self._upto, self._waiting = -1, None, []

    def _run(self):
        while not self._stop.is_set():
            try:
                delay = self.poll_once()
                self.errors = 0
            except Exception as e:
                self.errors += 1
                if self.errors in (1, 10) or self.errors % 100 == 0:
                    self.log(f"The input's subtitles could not be read ({self.errors}x): {e}")
                delay = min(30.0, 2.0 * self.errors)
            self._stop.wait(delay)

    def poll_once(self) -> float:
        from live_input_cues import parse_media_segments, playlist_numbers
        text = self.fetch(self.url)
        segs, target = parse_media_segments(text)
        disc, _ = playlist_numbers(text)
        fresh = []
        for seq, uri, dur, tags in segs:
            disc += "#EXT-X-DISCONTINUITY" in tags
            if seq > self._seen:
                fresh.append((seq, uri, dur, disc))
        for seq, uri, dur, d in fresh:
            if self._stop.is_set():
                break
            try:
                zero, cues = parse_vtt(self.fetch(urljoin(self.url, uri)))
            except Exception as e:
                self.log(f"Subtitle segment {uri} skipped: {e}")
                zero, cues = 0, []
            with self._lock:
                self._seen = seq
                self._waiting.append({"seq": seq, "disc": d, "dur": dur, "zero": zero, "cues": cues, "at": time.time()})
        self.settle()
        return max(1.0, min(6.0, target / 2))

    def settle(self) -> None:
        with self._lock:
            keep = []
            for w in self._waiting:
                vseq = self.timeline.seq_for(w["seq"], w["disc"]) if self.timeline.anchored else None
                begin = self.timeline.segment_out(vseq) if vseq is not None else None
                if begin is None:
                    if time.time() - w["at"] < 120:
                        keep.append(w)
                    continue
                for start, stop, settings, body in w["cues"]:
                    a = self.timeline.to_output(vseq, (w["zero"] + round(start * PTS_HZ)) & PTS_MASK)
                    if abs(pts_diff(a, begin)) > 300 * PTS_HZ:
                        continue                 # not on the video's clock: showing it would be wrong
                    self.store.add(a, a + round((stop - start) * PTS_HZ), settings, body)
                end = (begin + round(w["dur"] * PTS_HZ)) & PTS_MASK
                if self._upto is None or pts_diff(end, self._upto) > 0:
                    self._upto = end
            self._waiting = keep

    def ready(self, end: int) -> bool:
        self.settle()
        return self._upto is not None and pts_diff(self._upto, end) >= -PTS_HZ // 2


class NoText:
    """The input on air has no subtitle track: its segments are empty, and never late."""

    def start(self):
        return self

    def stop(self):
        pass

    def restart(self):
        pass

    def ready(self, end: int) -> bool:
        return True


class CaptionText:
    """CEA-608 captions as text. The channel's FFmpeg writes a tiny copy of the input picture
    (with its captions) in two-second pieces; before each subtitle segment the last ~20 s of
    them are decoded, which takes about a tenth of a second."""
    LOOK_BACK = 16 * PTS_HZ
    LOOK_AHEAD = 3 * PTS_HZ

    def __init__(self, directory: str, store: CueStore, ffmpeg: str, channel: str = "CC1", log=logging.info):
        self.dir, self.store, self.ffmpeg, self.log = directory, store, ffmpeg, log
        self.field = "1" if channel in ("CC3", "CC4") else "0"
        self._pieces: List[tuple] = []           # (path, first pts), complete ones
        self._shift: Optional[int] = None        # side copy's clock -> output clock
        self._done: Optional[int] = None

    def start(self):
        return self

    def stop(self):
        pass

    def restart(self):
        for p, _ in self._pieces:
            _remove(p)
        for n in os.listdir(self.dir):
            _remove(os.path.join(self.dir, n))
        self._pieces, self._shift, self._done = [], None, None

    def first_output(self, out_pts: int) -> None:
        """The run's first segment: the same frame as the first piece's."""
        self._look()
        if self._shift is None and self._pieces:
            self._shift = pts_diff(out_pts, self._pieces[0][1])

    def _look(self) -> None:
        names = sorted(n for n in os.listdir(self.dir) if n.endswith(".ts"))
        known = {p for p, _ in self._pieces}
        for n in names[:-1]:                     # the last one is still being written
            path = os.path.join(self.dir, n)
            if path in known:
                continue
            pts = ts_pts.first_pts(path)
            if pts is None:
                _remove(path)
            else:
                self._pieces.append((path, pts))

    def ready(self, end: int) -> bool:
        self._look()
        if self._shift is None or not self._pieces:
            return False
        if self._done is not None and pts_diff(self._done, end) >= 0:
            return True
        at = [(p, (pts + self._shift) & PTS_MASK) for p, pts in self._pieces]
        if pts_diff(at[-1][1], end) < self.LOOK_AHEAD:
            return False
        while len(at) > 1 and pts_diff(at[1][1], end) < -(self.LOOK_BACK + 8 * PTS_HZ):
            _remove(at.pop(0)[0])
            self._pieces.pop(0)
        self._decode(at)
        self._done = end
        return True

    def _decode(self, at: List[tuple]) -> None:
        window = os.path.join(self.dir, "window.mpg")
        with open(window, "wb") as out:
            for p, _ in at:
                with open(p, "rb") as f:
                    out.write(f.read())
        r = subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-data_field", self.field,
                            "-f", "lavfi", "-i", "movie=window.mpg[out0+subcc]", "-map", "0:s", "-f", "webvtt", "-"],
                           cwd=self.dir, capture_output=True, timeout=20)
        _, cues = parse_vtt(r.stdout.decode("utf-8", errors="replace"))
        zero = at[0][1]
        for start, stop, settings, body in cues:
            self.store.add((zero + round(start * PTS_HZ)) & PTS_MASK, (zero + round(stop * PTS_HZ)) & PTS_MASK,
                           settings, body)


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# ----------------------------------------------------------------------------- track ---
class SubtitleTrack:
    """Writes live_sub.m3u8 and its .vtt segments, following one video rendition."""
    PLAYLIST = "live_sub.m3u8"

    def __init__(self, cfg: dict, sink_bytes, sink_delete, source, store: CueStore,
                 log=logging.info):
        self.cfg = normalize(cfg)
        self.put, self.delete, self.source, self.store, self.log = sink_bytes, sink_delete, source, store, log
        self._base: Optional[int] = None
        self._last: Optional[int] = None
        self._out: dict = {}                     # video uri -> vtt name
        self._first_seen: dict = {}
        self._run, self._joined = 0, None
        self._others = {}                        # publisher run -> (source, store) of another input
        self._at = None                          # the publisher run the text comes from
        self.late = 0
        self.out = False                         # the playlist exists at the destination

    def other_input(self, run: int, source, store: CueStore) -> None:
        """From the segments of this publisher run on, the text comes from here."""
        self._others[run] = (source, store)

    def follow(self, header: List[str], ready, trailer: List[str], published: dict, final: bool = False) -> bool:
        """Called after the video playlist is out. True when every listed segment has its text."""
        lines, last_ok, done = list(header), 0, True
        window = {s.uri for s in ready}
        for seg in ready:
            info = published.get(seg.uri) or {}
            if seg.uri not in self._out and not self._segment(seg, info, final):
                done = False
                break
            lines += seg.pre + (info.get("tags") or []) + [seg.extinf, self._out[seg.uri]]
            last_ok += 1
        if last_ok:
            lines = [ln for ln in lines if not ln.startswith("#EXT-X-MAP")]
            text = "\n".join(lines + (trailer if done else [])) + "\n"
            self.out = self.put(self.PLAYLIST, text.encode()) or self.out
        for uri in [u for u in self._out if u not in window]:
            self.delete(self._out.pop(uri))
            self._first_seen.pop(uri, None)
        return done

    def _segment(self, seg, info: dict, final: bool) -> bool:
        run = info.get("run")
        if run != self._at and run in self._others:
            self.source, self.store = self._others.pop(run)
            self._at, self._run = run, 0
        start = info.get("pts")
        if start is None:
            start = self._last if self._last is not None else 0
        end = (start + round(seg.duration * PTS_HZ)) & PTS_MASK
        since = self._first_seen.setdefault(seg.uri, time.monotonic())
        try:
            ok = self.source.ready(end)
        except Exception as e:
            ok = False
            self.log(f"Subtitle text failed: {e}")
        if not ok:
            if not final and time.monotonic() - since < max(4.0, seg.duration):
                return False
            self.late += 1
            if self.late in (1, 10) or self.late % 100 == 0:
                self.log(f"Subtitles for {seg.uri} did not come in time ({self.late}x)")
        joined = "#EXT-X-DISCONTINUITY" in seg.pre
        if joined and seg.uri != self._joined:
            self._run, self._joined = self._run + 1, seg.uri
        if self._base is None or joined or not 0 <= pts_diff(start, self._base) < REBASE:
            self._base = start
        name = f"sub_{self.cfg['language']}_{seg.seq:05d}.vtt"
        body = [f"WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:{self._base}\n"]
        for a, b, settings, text in self.store.between(start, end, max(1, self._run)):
            a = a if pts_diff(a, self._base) > 0 else self._base
            body.append(f"{_stamp(pts_diff(a, self._base))} --> {_stamp(pts_diff(b, self._base))}"
                        f"{' ' + settings if settings else ''}\n{text}\n")
        if not self.put(name, "\n".join(body).encode("utf-8")):
            return False
        self._out[seg.uri], self._last = name, end
        return True


def in_master(text: str, cfg: dict) -> str:
    """List the subtitle rendition in the master playlist."""
    from subtitle_processor import language_name
    c = normalize(cfg)
    flag = "YES" if c["default"] else "NO"
    media = (f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{c["name"] or language_name(c["language"])}",'
             f'DEFAULT={flag},AUTOSELECT=YES,FORCED=NO,LANGUAGE="{c["language"]}",URI="{SubtitleTrack.PLAYLIST}"')
    out, placed = [], False
    for line in text.splitlines():
        if line.startswith("#EXT-X-STREAM-INF:"):
            if not placed:
                out.append(media)
                placed = True
            line += ',SUBTITLES="subs"'
        out.append(line)
    return "\n".join(out) + "\n"
