"""Segments that end exactly at an ad break.

FFmpeg cannot be told at run time where to cut. With exact cuts it forces a keyframe wherever
the source has one (an origin puts one at each break) and writes one small piece per keyframe.
PieceJoiner puts the pieces together into segments of the usual length, ends one early where a
break starts or ends, and writes the playlist the live publisher reads. MPEG-TS pieces join by
concatenation. Every rendition is cut at the same places."""
import os
import threading
from collections import deque
from typing import Callable, Dict, List, Optional

import ts_pts
from live_publisher import parse_media_playlist
from ts_pts import PTS_HZ, PTS_MASK, pts_diff

NEAR = PTS_HZ // 4                 # a break this close to a piece boundary is that boundary


class _Variant:
    def __init__(self, number: int):
        self.parts: List[tuple] = []           # (path, duration) of the open segment
        self.pre: List[str] = []
        self.start: Optional[int] = None
        self.end = 0
        self.planned: Optional[int] = None     # where the segment ends when no break cuts it
        self.number = number
        self.next_seq: Optional[int] = None    # FFmpeg's number of the next piece
        self.window: deque = deque()           # (uri, duration, pre)
        self.first = number
        self.dirty = False
        self.longest = 0                       # longest piece so far


class PieceJoiner:
    def __init__(self, pieces_dir: str, out_dir: str, size: float, window: int, start_number: int = 1,
                 breaks: Optional[Callable[[], List[int]]] = None, master_name: str = "live.m3u8",
                 on_start: Optional[Callable[[dict], None]] = None):
        self.src, self.out = pieces_dir, out_dir
        self.size, self.keep, self.number = round(size * PTS_HZ), max(3, window or 6), start_number
        self.breaks = breaks or (lambda: [])
        self.master_name = master_name
        self.on_start = on_start                  # told of each rendition's first piece of a run
        self.target = max(1, int(size + 0.5))
        self._v: Dict[str, _Variant] = {}
        self._cuts: deque = deque(maxlen=200)     # (output time, regular end?), for every rendition
        self._lock = threading.Lock()
        self._master = None

    def scan(self) -> None:
        with self._lock:
            try:
                names = sorted(n for n in os.listdir(self.src) if n.endswith(".m3u8"))
            except FileNotFoundError:
                return
            for n in names:
                try:
                    with open(os.path.join(self.src, n), encoding="utf-8", errors="replace") as f:
                        text = f.read()
                except OSError:
                    continue
                if n == self.master_name:
                    if text != self._master:
                        self._write(n, text)
                        self._master = text
                else:
                    self._variant(n[:-5], text)

    def _variant(self, name: str, text: str) -> None:
        header, segs, trailer = parse_media_playlist(text)
        v = self._v.setdefault(name, _Variant(self.number))
        for s in segs:
            if v.next_seq is not None and s.seq < v.next_seq:
                continue
            path = os.path.join(self.src, s.uri)
            if not os.path.isfile(path):
                break
            fresh = v.next_seq is None
            v.next_seq = s.seq + 1
            if any(x.startswith("#EXT-X-DISCONTINUITY") for x in s.pre):
                self._close(name, v)
                if not any(o.next_seq and o.next_seq >= v.next_seq and o is not v for o in self._v.values()):
                    self._cuts.clear()          # the output clock starts again
                v.planned, fresh = None, True
            pts = ts_pts.first_pts(path)
            if fresh and self.on_start is not None and pts is not None:
                self.on_start({"pts": pts, "joined": any(x.startswith("#EXT-X-DISCONTINUITY") for x in s.pre)})
            if not v.parts:
                v.pre = s.pre
                v.start = pts if pts is not None else v.end
                if v.planned is None or pts_diff(v.planned, v.start) <= NEAR:
                    v.planned = (v.start + self.size) & PTS_MASK
            v.parts.append((path, s.duration))
            ticks = round(s.duration * PTS_HZ)
            v.end = ((pts if pts is not None else v.end) + ticks) & PTS_MASK
            if self._ends_here(v, ticks):
                self._close(name, v)
        if trailer and v.parts:
            self._close(name, v)
        if v.dirty or trailer:
            self._playlist(name, v, header, trailer)

    def _ends_here(self, v: _Variant, piece: int) -> bool:
        for cut, due in self._cuts:                 # the first rendition to get here decided
            if pts_diff(cut, v.start) > NEAR:
                if pts_diff(cut, v.end) > NEAR:
                    return False
                v.planned = None if due else v.planned
                return True
        v.longest = max(v.longest, piece)
        length = pts_diff(v.end, v.start)
        # The planned end is reached, or one more piece would make the segment too long
        # (EXT-X-TARGETDURATION must hold for the whole channel).
        due = pts_diff(v.end, v.planned) >= -PTS_HZ // 10 or length + v.longest > self.size + 2 * PTS_HZ // 5
        if not due and not any(abs(pts_diff(b, v.end)) <= min(NEAR, abs(pts_diff(b, v.start)))
                              for b in self.breaks()):
            return False
        self._cuts.append((v.end, due))
        if due:
            v.planned = None                        # a break cut leaves the regular grid as it was
        return True

    def _close(self, name: str, v: _Variant) -> None:
        if not v.parts:
            return
        uri = f"seg_{name[5:] if name.startswith('live_') else name}_{v.number:05d}.ts"
        tmp = os.path.join(self.out, uri + ".tmp")
        with open(tmp, "wb") as out:
            for path, _d in v.parts:
                with open(path, "rb") as f:
                    while True:
                        chunk = f.read(1 << 20)
                        if not chunk:
                            break
                        out.write(chunk)
        os.replace(tmp, os.path.join(self.out, uri))
        duration = sum(d for _p, d in v.parts)
        for path, _d in v.parts:
            os.remove(path)
        self.target = max(self.target, int(duration + 0.5))
        v.window.append((uri, duration, v.pre))
        v.number += 1
        v.parts, v.pre, v.dirty = [], [], True
        while len(v.window) > self.keep:
            v.window.popleft()
            v.first += 1

    def _playlist(self, name: str, v: _Variant, header: List[str], trailer: List[str]) -> None:
        lines = []
        for h in header:
            if h.startswith("#EXT-X-TARGETDURATION"):
                h = f"#EXT-X-TARGETDURATION:{self.target}"
            elif h.startswith("#EXT-X-MEDIA-SEQUENCE"):
                h = f"#EXT-X-MEDIA-SEQUENCE:{v.first}"
            lines.append(h)
        for uri, duration, pre in v.window:
            lines += pre + [f"#EXTINF:{duration:.6f},", uri]
        self._write(f"{name}.m3u8", "\n".join(lines + trailer) + "\n")
        v.dirty = False

    def _write(self, name: str, text: str) -> None:
        path = os.path.join(self.out, name)
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == text:
                    return
        except OSError:
            pass
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(path + ".tmp", path)
