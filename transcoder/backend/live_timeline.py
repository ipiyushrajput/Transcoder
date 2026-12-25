"""Where a moment of an HLS input lands in the channel's output.

A stitched channel (shows and ads joined with EXT-X-DISCONTINUITY) restarts its clock at every
join. FFmpeg turns that into one continuous output clock: it adds an offset, and logs the new
one each time ("timestamp discontinuity ..., new offset= N"). This class follows both sides:

* the input playlist, segment by segment (from ManifestCueWatcher), and
* FFmpeg's log (FfmpegLog): the first segment it opened, and every offset it applied.

They meet at the first published output segment, whose first PTS is the first input frame.
A join FFmpeg has not reached yet is predicted from EXTINF, and becomes exact once its offset
is logged, so nothing drifts over days of joins. All times are 90 kHz ticks, modulo 2^33.
"""
import logging
import re
import threading
from collections import OrderedDict, deque
from typing import List, Optional

from ts_pts import PTS_HZ, PTS_MASK, pts_diff

_OFFSET = re.compile(r"ist#0:.*timestamp discontinuity .*new offset=\s*(-?\d+)")
_OPENING = re.compile(r"Opening '(?:crypto\+)?([^']+)' for reading")
_START = re.compile(r"^\s*Duration: .*start: (-?[\d.]+)")
_NOISE = re.compile(r"\] (?:Skip \('#|Opening ')|timestamp discontinuity ")
NEAR = 3 * PTS_HZ // 2            # a logged offset this close to the prediction is the one
FFMPEG_DELTA = 10 * PTS_HZ        # FFmpeg leaves a smaller forward jump as a gap


class _Show:
    """A run of segments on one input clock. out = in + offset."""
    __slots__ = ("offset", "exact", "in0", "out0", "prev")

    def __init__(self, in0: int, out0: int, offset: int, exact: bool, prev: Optional[int] = None):
        self.in0, self.out0, self.offset, self.exact, self.prev = in0, out0, offset & PTS_MASK, exact, prev


class InputTimeline:
    def __init__(self, log=logging.info):
        self.log = log
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        """A new FFmpeg run: nothing is known until its first segment is published."""
        with self._lock:
            self._segs: "OrderedDict[int, dict]" = OrderedDict()
            self._opened: List[str] = []
            self._start: Optional[int] = None
            self._logged: deque = deque(maxlen=60)      # FFmpeg's offsets, ticks
            self._zero: Optional[int] = None            # out = in + FFmpeg offset + zero
            self._skipped = False
            self._show: Optional[_Show] = None

    # ------------------------------------------------------------------- FFmpeg's log ---
    def feed_log(self, line: str) -> None:
        m = _OFFSET.search(line)
        with self._lock:
            if m:
                ticks = round(int(m.group(1)) * 9 / 100)
                if self._skipped and self._show is not None and self._zero is not None:
                    # FFmpeg fell behind and skipped input: its new offset holds from here on.
                    self._show.offset, self._show.exact = (ticks + self._zero) & PTS_MASK, True
                    self._skipped = False
                if ticks not in self._logged:
                    self._logged.append(ticks)
                return
            m = _OPENING.search(line)
            if m and self._zero is None and len(self._opened) < 12:
                self._opened.append(m.group(1))
                return
            m = _START.search(line)
            if m and self._start is None:
                self._start = round(float(m.group(1)) * PTS_HZ)
            elif "segments ahead, expired from playlists" in line:
                self._skipped = True

    # ----------------------------------------------------------------- input playlist ---
    def add_segment(self, seq: int, uri: str, duration: float, joined: bool, disc_seq: int,
                    in_pts: Optional[int]) -> None:
        """A new segment of the input playlist, in order. `joined`: an EXT-X-DISCONTINUITY
        precedes it. `in_pts`: its first PTS, when it was read."""
        with self._lock:
            if seq in self._segs:
                return
            last = self._segs[next(reversed(self._segs))] if self._segs else None
            ticks = round(duration * PTS_HZ)
            guess = (last["in"] + last["ticks"]) & PTS_MASK if last and not joined and last["in"] is not None else None
            if in_pts is not None and guess is not None and abs(pts_diff(in_pts, guess)) > PTS_HZ:
                joined = True                           # the clock jumped without a tag
            seg = {"seq": seq, "uri": uri, "ticks": ticks, "joined": joined or last is None, "disc": disc_seq,
                   "in": in_pts if in_pts is not None else guess, "show": None}
            self._segs[seq] = seg
            if self._zero is not None:
                self._place(seg, last)
            while len(self._segs) > 2000:
                self._segs.popitem(last=False)

    def _place(self, seg: dict, last: Optional[dict]) -> None:
        """Give a segment after the anchor its show."""
        if last is None or last["show"] is None:
            return
        if not seg["joined"]:
            seg["show"] = last["show"]
            return
        show = last["show"]
        self._settle(show)
        out0 = (last["in"] + last["ticks"] + show.offset) & PTS_MASK
        in0 = seg["in"]
        if in0 is None:                                 # unreadable: keep time from EXTINF
            in0 = seg["in"] = 0
        ahead = pts_diff((in0 + show.offset) & PTS_MASK, out0)
        keep = -PTS_HZ // 10 <= ahead < FFMPEG_DELTA    # FFmpeg makes no correction
        new = _Show(in0, out0, show.offset if keep else out0 - in0, keep and show.exact, show.offset)
        self._show = seg["show"] = new

    def _settle(self, show: _Show) -> None:
        """Replace a predicted offset with the one FFmpeg logged for this join."""
        if show.exact or self._zero is None:
            return
        best = None
        for ticks in self._logged:
            off = (ticks + self._zero) & PTS_MASK
            miss = abs(pts_diff((show.in0 + off) & PTS_MASK, show.out0))
            if miss <= NEAR and off != show.prev and (best is None or miss < best[0]):
                best = (miss, off)
        if best:
            show.offset, show.exact = best[1], True

    # ------------------------------------------------------------------------- anchor ---
    @property
    def anchored(self) -> bool:
        return self._zero is not None

    def anchor(self, out_pts: int) -> bool:
        """The run's first published segment starts at `out_pts`."""
        with self._lock:
            if self._zero is not None:
                return True
            segs = list(self._segs.values())
            first = None
            for opened in self._opened:
                name = opened.rsplit("/", 1)[-1]
                first = (next((s for s in segs if s["uri"] == opened), None)
                         or next((s for s in segs if s["uri"].rsplit("/", 1)[-1] == name), None))
                if first:
                    break
            if first is None or (first["in"] is None and self._start is None):
                return False
            if first["in"] is None:
                first["in"] = self._start & PTS_MASK
            # Output time 0 is FFmpeg's "start", which may be sound a little before the first
            # picture (it repeats that picture to fill the gap).
            zero_in = first["in"]
            if self._start is not None and 0 <= pts_diff(first["in"], self._start & PTS_MASK) < 2 * PTS_HZ:
                zero_in = self._start & PTS_MASK
            self._zero = (out_pts - zero_in) & PTS_MASK
            self._show = first["show"] = _Show(first["in"], out_pts, self._zero, True)
            i = segs.index(first)
            for a, b in zip(segs[i:], segs[i + 1:]):
                if b["in"] is None and not b["joined"]:
                    b["in"] = (a["in"] + a["ticks"]) & PTS_MASK
                self._place(b, a)
            # Earlier segments of the window: never in the output, but a break may have begun there.
            nxt, out = first, out_pts
            for s in reversed(segs[:i]):
                out = (out - s["ticks"]) & PTS_MASK
                same = not nxt["joined"]
                if s["in"] is None:
                    s["in"] = (nxt["in"] - s["ticks"]) & PTS_MASK if same else 0
                s["show"] = nxt["show"] if same else _Show(s["in"], out, out - s["in"], True)
                nxt = s
            return True

    # ------------------------------------------------------------------------ mapping ---
    def segment_out(self, seq: int) -> Optional[int]:
        with self._lock:
            s = self._segs.get(seq)
            return None if s is None or s["show"] is None else self.to_output(seq, s["in"])

    def to_output(self, seq: int, in_pts: int) -> Optional[int]:
        """Output PTS of `in_pts` on the clock of input segment `seq`."""
        with self._lock:
            s = self._segs.get(seq)
            if s is None or s["show"] is None:
                return None
            self._settle(s["show"])
            return (in_pts + s["show"].offset) & PTS_MASK

    def seq_for(self, seq: int, disc_seq: int) -> Optional[int]:
        """The video segment that shares its clock with segment `seq` of another rendition."""
        with self._lock:
            if seq in self._segs and self._segs[seq]["disc"] == disc_seq:
                return seq
            return next((k for k in reversed(self._segs) if self._segs[k]["disc"] == disc_seq), None)


class FfmpegLog(threading.Thread):
    """Copies FFmpeg's log to the channel's log file without its per-segment lines, and shows
    every line to the timeline."""

    def __init__(self, stream, path: str, timeline: InputTimeline):
        super().__init__(daemon=True, name="ffmpeg-log")
        self.stream, self.path, self.timeline = stream, path, timeline

    def run(self):
        with open(self.path, "ab", buffering=0) as out:
            for raw in iter(self.stream.readline, b""):
                line = raw.decode("utf-8", errors="replace")
                try:
                    self.timeline.feed_log(line)
                except Exception as e:
                    logging.warning(f"FFmpeg log line not understood: {e}")
                if not _NOISE.search(line):
                    try:
                        out.write(raw)
                    except OSError:
                        pass                    # a full disk must not stop FFmpeg
        self.stream.close()
