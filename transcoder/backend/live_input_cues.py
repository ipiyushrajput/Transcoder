"""Ad markers arriving in a live input, fed to the channel's cue engine (passthrough).

Two sources:

* HLS manifest tags. ManifestCueWatcher polls the media playlist FFmpeg reads (about once per
  target duration: playlist text only, from the origin, never through our ALB) and reads the
  tags before each new segment: EXT-X-CUE-OUT / CUE-OUT-CONT / CUE-IN, EXT-OATCLS-SCTE35,
  EXT-X-DATERANGE (SCTE35-OUT/IN), EXT-X-SCTE35, EXT-X-SPLICEPOINT-SCTE35 and EXT-X-ASSET.
  A cue is placed by the PTS of its segment: the first 64 KB of that one segment are fetched
  (HTTP Range) to read it. Other segments' times follow from EXTINF.

* In-band SCTE-35 (a TS input with a SCTE-35 PID: SRT, UDP, RTP, TS over HTTP). The channel's
  own FFmpeg writes the scte_35 data stream, raw, into a FIFO (`-map 0:d -c copy -f data`);
  InbandCueReader parses each splice_info_section and uses its splice time (with -copyts
  the output keeps the input's clock).

Both apply the channel's SCTE-35 trigger filter (splice insert, provider ad, ...).
"""
import logging
import os
import re
import select
import stat
import threading
import time
from typing import Callable, Dict, List, Optional
from urllib.parse import urljoin

import scte35
import ts_pts
from ts_pts import PTS_HZ, PTS_MASK

CUE_TAGS = ("#EXT-X-CUE", "#EXT-OATCLS", "#EXT-X-DATERANGE", "#EXT-X-SCTE35", "#EXT-X-SPLICEPOINT", "#EXT-X-ASSET")
_ATTR = re.compile(r'([A-Za-z0-9_-]+)=("[^"]*"|[^,]*)')


def _attrs(text: str) -> Dict[str, str]:
    out = {}
    for m in _ATTR.finditer(text or ""):
        v = m.group(2)
        out[m.group(1)] = v[1:-1] if len(v) >= 2 and v[0] == v[-1] == '"' else v
    return out


def _float(v) -> Optional[float]:
    try:
        f = float(v)
        return f if f >= 0 else None
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ tag parsing ---
def segment_cues(tags: List[str], triggers=scte35.DEFAULT_AD_TRIGGERS) -> List[dict]:
    """The ad events carried by the tags placed before one segment, in order:
    [{'kind': 'out'|'in', 'duration', 'event_id', 'scte', 'styles', 'cue_out_format',
      'cont_duration', 'elapsed' (for a break joined mid-way), 'asset'}].
    A tag whose SCTE-35 message is not one of `triggers` is ignored."""
    styles, scte, asset, raw = set(), None, {}, {}
    out: Optional[dict] = None
    events: List[dict] = []
    cont: Optional[dict] = None

    def summary(b64):
        try:
            return scte35.summarize(scte35.decode(b64), triggers)
        except scte35.Scte35Error:
            return None

    for line in tags:
        tag, _, value = line.partition(":")
        if tag == "#EXT-OATCLS-SCTE35":
            styles.add("oatcls")
            scte = value.strip()
        elif tag == "#EXT-X-ASSET":
            styles.add("asset")
            asset, raw["asset"] = _attrs(value), value.strip()
        elif tag == "#EXT-X-CUE-OUT":
            styles.add("cue")
            a = _attrs(value)
            text = (a.get("DURATION") if "DURATION" in a else value or "").strip()
            dur = _float(text) if text else None
            if dur is not None:
                raw["duration"] = text
            out = {"kind": "out", "duration": dur, "cue_out_format": "duration" if "DURATION" in a else "plain"}
        elif tag == "#EXT-X-CUE-OUT-CONT":
            a = _attrs(value)
            if "/" in value and "ElapsedTime" not in a:             # 12.0/120.0 form
                el, _, du = value.partition("/")
                a = {"ElapsedTime": el, "Duration": du}
            cont = {"elapsed": _float(a.get("ElapsedTime")), "duration": _float(a.get("Duration")),
                    "scte": a.get("SCTE35"), "raw": {"duration": a["Duration"]} if a.get("Duration") else {}}
        elif tag == "#EXT-X-CUE-IN":
            styles.add("cue")
            events.append({"kind": "in", "scte": scte, "styles": sorted(styles)})
        elif tag == "#EXT-X-DATERANGE":
            a = _attrs(value)
            if "SCTE35-OUT" in a:
                s = summary(a["SCTE35-OUT"])
                if s is None and a["SCTE35-OUT"]:
                    continue
                dur = _float(a.get("DURATION") or a.get("PLANNED-DURATION"))
                events.append({"kind": "out", "duration": dur if dur is not None else (s or {}).get("duration"),
                               "event_id": (s or {}).get("event_id"), "scte": _hex_b64(a["SCTE35-OUT"]),
                               "styles": ["daterange"]})
            elif "SCTE35-IN" in a:
                events.append({"kind": "in", "scte": _hex_b64(a["SCTE35-IN"]), "styles": ["daterange"]})
        elif tag == "#EXT-X-SCTE35":
            a = _attrs(value)
            s = summary(a.get("CUE", ""))
            if a.get("CUE-OUT", "").upper() == "YES":
                if s is None and a.get("CUE"):
                    continue
                events.append({"kind": "out", "duration": _float(a.get("DURATION")) or (s or {}).get("duration"),
                               "event_id": (s or {}).get("event_id"), "scte": a.get("CUE"), "styles": ["scte35"]})
            elif a.get("CUE-IN", "").upper() == "YES":
                events.append({"kind": "in", "scte": a.get("CUE"), "styles": ["scte35"]})
            elif a.get("CUE-OUT", "").upper() == "CONT":
                cont = {"elapsed": _float(a.get("ELAPSED")), "duration": _float(a.get("DURATION")), "scte": a.get("CUE")}
        elif tag == "#EXT-X-SPLICEPOINT-SCTE35":
            s = summary(value.strip()) or (summary_any(value.strip()))
            if s is not None and s.get("type_id") in (0x34, 0x35, None):
                events.append({"kind": s["kind"], "duration": s.get("duration"), "event_id": s.get("event_id"),
                               "scte": value.strip(), "styles": ["splicepoint"]})

    if out is not None:
        s = summary(scte) if scte else None
        if scte and s is None:
            out = None                       # a message that is not an ad trigger
        elif s is not None and s["kind"] == "in":
            out = None
            events.insert(0, {"kind": "in", "scte": scte, "styles": sorted(styles)})
        else:
            out.update(event_id=(s or {}).get("event_id"), scte=scte, styles=sorted(styles), asset=asset, raw=raw)
            if out["duration"] is None and s is not None:
                out["duration"] = s.get("duration")
            if cont is not None:
                out["cont_duration"] = cont.get("duration")
            events.insert(0, out)
    elif cont is not None:
        events.insert(0, {"kind": "cont", "elapsed": cont.get("elapsed"), "duration": cont.get("duration"),
                          "raw": cont.get("raw"), "scte": cont.get("scte"), "styles": ["cue"] + (["oatcls"] if "oatcls" in styles else [])})
    for e in events:
        e.setdefault("styles", sorted(styles))
    return events


def summary_any(b64: str):
    try:
        return scte35.summarize(scte35.decode(b64), tuple(scte35.AD_TRIGGERS))
    except scte35.Scte35Error:
        return None


def _hex_b64(value: str) -> Optional[str]:
    """DATERANGE carries SCTE-35 as 0x-hex: keep it as base64 like the other tags."""
    try:
        return scte35.b64(scte35.to_bytes(value)) if value else None
    except Exception:
        return None


def parse_media_segments(text: str):
    """[(seq, uri, duration, tags_before)] of a media playlist, and the target duration."""
    seq, target = 0, 6.0
    out = []
    pending: List[str] = []
    dur = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(_float(line.split(":", 1)[1]) or 0)
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            target = _float(line.split(":", 1)[1]) or target
        elif line.startswith("#EXTINF:"):
            dur = _float(line[8:].split(",", 1)[0]) or 0.0
        elif line.startswith("#"):
            pending.append(line)
        elif dur is not None:
            out.append((seq + len(out), line, dur, pending))
            pending, dur = [], None
    return out, target


def playlist_numbers(text: str):
    """(EXT-X-DISCONTINUITY-SEQUENCE, EXT-X-MEDIA-SEQUENCE) of a media playlist."""
    d = re.search(r"^#EXT-X-DISCONTINUITY-SEQUENCE:(\d+)", text or "", re.M)
    m = re.search(r"^#EXT-X-MEDIA-SEQUENCE:(\d+)", text or "", re.M)
    return int(d.group(1)) if d else 0, int(m.group(1)) if m else 0


# ------------------------------------------------------------- manifest watcher ---
class ManifestCueWatcher:
    """Follows a live HLS media playlist and hands its ad markers to the cue engine.

    With `timeline` the output has its own clock: every segment is reported to the timeline,
    and cues wait until it knows where the output starts. `engine` None: timeline only."""

    def __init__(self, url: str, engine, triggers=scte35.DEFAULT_AD_TRIGGERS,
                 fetch_text: Optional[Callable[[str], str]] = None,
                 fetch_head: Optional[Callable[[str], bytes]] = None,
                 guard: Optional[Callable[[str], None]] = None, log=logging.info, timeline=None):
        self.url = url
        self.timeline = timeline
        self._waiting: List[tuple] = []             # (seq, input pts, event): no output clock yet
        self._lock = threading.RLock()
        self.polled = threading.Event()
        self.engine = engine
        self.triggers = tuple(triggers)
        self.fetch_text = fetch_text or _http_text
        self.fetch_head = fetch_head or _http_head
        self.guard = guard
        self.log = log
        self._seen = -1
        self._anchor: Optional[tuple] = None        # (seq, start_offset_s, pts)
        self._offsets: Dict[int, float] = {}        # seq -> seconds from the anchor segment
        self._open = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="input-cues")
        self.errors = 0
        self.cues = 0

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()

    def restart(self):
        """FFmpeg starts again from the beginning of the playlist."""
        with self._lock:
            self._seen, self._anchor, self._offsets, self._open, self._waiting = -1, None, {}, False, []
            self.polled.clear()

    def anchored(self, out_pts: int) -> None:
        """The timeline now knows the output's clock (it starts at `out_pts`): hand over what
        was waiting. Of the breaks before it, only one still running matters."""
        with self._lock:
            waiting, self._waiting = self._waiting, []
            placed = [(self.timeline.to_output(seq, p) if p is not None else self.timeline.segment_out(seq), ev)
                      for seq, p, ev in waiting]
            before = [i for i, (at, _e) in enumerate(placed) if at is not None and ts_pts.pts_diff(at, out_pts) < -9000]
            keep = 0
            if before:
                keep = before[-1] + 1
                if placed[before[-1]][1]["kind"] != "in":
                    keep = before[-1]
                    if placed[keep][1]["kind"] == "cont":
                        keep = next((i for i in reversed(before) if placed[i][1]["kind"] == "out"), keep)
            for at, ev in placed[keep:]:
                if at is not None:
                    self._feed(ev, at)

    def _run(self):
        delay = 2.0
        while not self._stop.is_set():
            try:
                delay = self.poll_once()
                self.errors = 0
            except Exception as e:
                self.errors += 1
                if self.errors in (1, 10) or self.errors % 100 == 0:
                    self.log(f"Input ad marker check failed ({self.errors}x): {e}")
                delay = min(30.0, 2.0 * self.errors)
            self._stop.wait(delay)

    def poll_once(self) -> float:
        if self.timeline is not None:
            return self._follow()
        text = self.fetch_text(self.url)
        segments, target = parse_media_segments(text)
        if not segments:
            return max(1.0, target / 2)
        # Seconds from the window's first segment, for every listed segment.
        t = 0.0
        for seq, _uri, dur, _tags in segments:
            if seq not in self._offsets:
                prev = self._offsets.get(seq - 1)
                self._offsets[seq] = (prev + self._dur_of(segments, seq - 1)) if prev is not None else t
            t += dur
        for seq, uri, dur, tags in segments:
            if seq <= self._seen:
                continue
            self._seen = seq
            cue_tags = [x for x in tags if x.startswith(CUE_TAGS)]
            if self._anchor is None:
                pts = self._segment_pts(uri)
                if pts is not None:
                    self._anchor = (seq, self._offsets[seq], pts)
            if not cue_tags:
                continue
            events = segment_cues(cue_tags, self.triggers)
            if not events:
                continue
            pts = self._segment_pts(uri)
            if pts is None:
                pts = self._estimate(seq)
            if pts is None:
                self.log(f"Ad marker on {uri} skipped: its time could not be read")
                continue
            for ev in events:
                self._feed(ev, pts)
        # Forget offsets for segments long gone.
        if len(self._offsets) > 2000:
            for k in sorted(self._offsets)[:-500]:
                self._offsets.pop(k, None)
        return max(1.0, min(10.0, target / 2))

    def _follow(self) -> float:
        text = self.fetch_text(self.url)
        segments, target = parse_media_segments(text)
        disc, _ = playlist_numbers(text)
        with self._lock:
            first = self._seen < 0
            for i, (seq, uri, dur, tags) in enumerate(segments):
                joined = "#EXT-X-DISCONTINUITY" in tags
                disc += joined
                if seq <= self._seen:
                    continue
                gap = self._seen >= 0 and seq != self._seen + 1
                self._seen = seq
                events = segment_cues([x for x in tags if x.startswith(CUE_TAGS)], self.triggers) if self.engine else []
                # Read where the clock is: at joins and cues, and around where FFmpeg starts.
                read = joined or gap or events or (first and (i == 0 or i >= len(segments) - 5))
                pts = self._segment_pts(uri) if read else None
                self.timeline.add_segment(seq, urljoin(self.url, uri), dur, joined or gap, disc, pts)
                for ev in events:
                    at = None
                    if self.timeline.anchored:
                        at = self.timeline.to_output(seq, pts) if pts is not None else self.timeline.segment_out(seq)
                    if at is None:
                        self._waiting.append((seq, pts, ev))
                    else:
                        self._feed(ev, at)
            if segments:
                self.polled.set()
        return max(1.0, min(4.0, target / 2))

    @staticmethod
    def _dur_of(segments, seq):
        return next((d for s, _u, d, _t in segments if s == seq), 0.0)

    def _estimate(self, seq) -> Optional[int]:
        if self._anchor is None or seq not in self._offsets:
            return None
        a_seq, a_off, a_pts = self._anchor
        return (a_pts + round((self._offsets[seq] - a_off) * PTS_HZ)) & PTS_MASK

    def _segment_pts(self, uri: str) -> Optional[int]:
        url = urljoin(self.url, uri)
        try:
            if self.guard:
                self.guard(url)
            return ts_pts.first_pts_bytes(self.fetch_head(url))
        except Exception as e:
            self.log(f"Could not read the time of input segment {uri}: {e}")
            return None

    def _feed(self, ev: dict, pts: int):
        kind = ev["kind"]
        if kind == "cont":
            if self._open or ev.get("elapsed") is None:
                return
            # Joined during a break: open it where it started.
            start = (pts - round(ev["elapsed"] * PTS_HZ)) & PTS_MASK
            b = self.engine.add_input_cue("out", start, duration=ev.get("duration"), scte_b64=ev.get("scte"),
                                          source_styles=ev.get("styles"), cont_duration=ev.get("duration"),
                                          raw_tags=ev.get("raw"))
            if b is not None:
                self._open = True
                self.cues += 1
            return
        b = self.engine.add_input_cue(kind, pts, duration=ev.get("duration"), event_id=ev.get("event_id"),
                                      scte_b64=ev.get("scte"), source_styles=ev.get("styles"),
                                      cue_out_format=ev.get("cue_out_format"),
                                      cont_duration=ev.get("cont_duration"), asset=ev.get("asset"),
                                      raw_tags=ev.get("raw"))
        self._open = kind == "out" and (ev.get("duration") is None or ev.get("duration") > 0)
        if b is not None:
            self.cues += 1
            self.log(f"Input ad marker: {kind.upper()} at PTS {pts}"
                     + (f", {ev['duration']:.3f} s" if ev.get("duration") else ""))


def _http_text(url: str) -> str:
    from hls_input import _default_fetch
    text, _final = _default_fetch(url)
    return text


def _http_head(url: str, size: int = 65535) -> bytes:
    import requests
    r = requests.get(url, headers={"Range": f"bytes=0-{size}", "User-Agent": "Transcoder/1.0"},
                     timeout=10, stream=True, allow_redirects=False)
    r.raise_for_status()
    data = b""
    for chunk in r.iter_content(16384):
        data += chunk
        if len(data) > size:
            break
    r.close()
    return data[:size + 1]


# --------------------------------------------------------------- in-band reader ---
class InbandCueReader:
    """Reads the raw scte_35 data stream FFmpeg writes into a FIFO and feeds the engine.

    The FIFO is opened read-write, so FFmpeg's open for writing never blocks and a relaunched
    FFmpeg (looping input) can open it again; reads use select() so stop() is prompt."""

    def __init__(self, fifo_path: str, engine, triggers=scte35.DEFAULT_AD_TRIGGERS, log=logging.info):
        self.path = fifo_path
        self.engine = engine
        self.triggers = tuple(triggers)
        self.log = log
        self._stop = threading.Event()
        self.cues = 0
        if not os.path.exists(fifo_path):
            os.mkfifo(fifo_path, 0o600)
        elif not stat.S_ISFIFO(os.stat(fifo_path).st_mode):
            raise ValueError(f"{fifo_path} is not a FIFO")
        self._fd = os.open(fifo_path, os.O_RDWR | os.O_NONBLOCK)
        self._thread = threading.Thread(target=self._run, daemon=True, name="inband-cues")

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=3)
        try:
            os.close(self._fd)
        except OSError:
            pass

    def _run(self):
        buf = b""
        while not self._stop.is_set():
            r, _, _ = select.select([self._fd], [], [], 0.5)
            if not r:
                continue
            try:
                chunk = os.read(self._fd, 65536)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not chunk:
                time.sleep(0.2)
                continue
            buf = self.feed(buf + chunk)

    def feed(self, buf: bytes) -> bytes:
        """Consume whole sections from `buf`; returns what is left (a partial section)."""
        while True:
            i = buf.find(b"\xfc")
            if i < 0:
                return b""
            buf = buf[i:]
            if len(buf) < 3:
                return buf
            length = ((buf[1] & 0x0F) << 8 | buf[2]) + 3
            if length > 4096:
                buf = buf[1:]
                continue
            if len(buf) < length:
                return buf
            section, buf = buf[:length], buf[length:]
            try:
                s = scte35.summarize(scte35.decode(section), self.triggers)
            except scte35.Scte35Error:
                continue
            if s is None:
                continue
            pts = s.get("pts")
            if pts is None:                       # splice immediately: the current output time
                pts = self.engine.last_end
            if pts is None:
                continue
            b = self.engine.add_input_cue(s["kind"], pts, duration=s.get("duration"), event_id=s.get("event_id"),
                                          scte_b64=scte35.b64(section))
            if b is not None:
                self.cues += 1
                self.log(f"In-band SCTE-35: {s['kind'].upper()} event {s.get('event_id')} at PTS {pts}")
