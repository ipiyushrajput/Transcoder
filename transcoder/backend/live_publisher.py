"""Publishes a live channel's HLS output from its staging directory.

FFmpeg writes every playlist and segment into the channel's staging directory (complete
files only: `temp_file`). This publisher, one thread per channel, takes them from there:

  1. each variant playlist is read whenever FFmpeg rewrites it;
  2. every segment it lists that is not yet published is handed to the segment hook (in-band
     SCTE-35 for MediaPackage), then sent to the destination and deleted locally;
  3. the playlist itself is sent, rewritten by the tagger with the ad markers due on each
     segment (or as FFmpeg wrote it when there is no tagger);
  4. the master playlist goes once a variant is out, and again whenever FFmpeg rewrites it.

So a player never sees a playlist that names a segment the destination does not have yet,
and the markers on a segment stay on it for as long as it is in the window.

Destinations ("sinks"): S3 (the instance role), MediaPackage HLS ingest (HTTP PUT with digest
auth, as FFmpeg's own -method PUT did) and a local folder.
"""
import logging
import os
import re
import shutil
import threading
import time
from collections import deque
from typing import Callable, Dict, List, Optional

import ts_pts

_CONTENT_TYPES = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/MP2T",
    ".m4s": "video/iso.segment",
    ".mp4": "video/mp4",
    ".vtt": "text/vtt",
    ".aac": "audio/aac",
}
_URI_ATTR = re.compile(r'URI="([^"]+)"')


def content_type(name: str) -> str:
    return _CONTENT_TYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream")


# ----------------------------------------------------------------------------- sinks ---
class Sink:
    """Where published files go. `name` is relative to the channel's output root."""
    label = "destination"

    def put_file(self, name: str, path: str) -> None:
        raise NotImplementedError

    def put_bytes(self, name: str, data: bytes) -> None:
        raise NotImplementedError

    def delete(self, name: str) -> None:
        """Remove a segment that left the window (only sinks that keep a window do this)."""

    def close(self) -> None:
        pass


class S3Sink(Sink):
    label = "S3"

    def __init__(self, client, bucket: str, prefix: str):
        self.client, self.bucket, self.prefix = client, bucket, prefix.strip("/")

    def _key(self, name: str) -> str:
        return f"{self.prefix}/{name}" if self.prefix else name

    def _args(self, name: str) -> dict:
        from s3_uploader import extra_args_for
        return extra_args_for(name, live=True)

    def put_file(self, name, path):
        self.client.upload_file(path, self.bucket, self._key(name), ExtraArgs=self._args(name))

    def put_bytes(self, name, data):
        self.client.put_object(Bucket=self.bucket, Key=self._key(name), Body=data, **self._args(name))


class MediaPackageSink(Sink):
    """MediaPackage HLS ingest: an HTTP PUT per file to the channel's ingest directory,
    authenticated with HTTP digest (the ingest username and password)."""
    label = "MediaPackage"

    def __init__(self, base_url: str, user: str = "", password: str = "", timeout: float = 20.0):
        import requests
        from requests.auth import HTTPDigestAuth
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.auth = HTTPDigestAuth(user, password) if user else None
        self.timeout = timeout

    def _put(self, name: str, body) -> None:
        r = self.session.put(f"{self.base}/{name}", data=body, auth=self.auth, timeout=self.timeout,
                             headers={"Content-Type": content_type(name)})
        if r.status_code >= 300:
            raise IOError(f"HTTP {r.status_code} from the ingest endpoint")

    def put_file(self, name, path):
        with open(path, "rb") as f:
            self._put(name, f.read())

    def put_bytes(self, name, data):
        self._put(name, data)

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass


class LocalSink(Sink):
    """A folder on this server (local runs). Files appear atomically (temp name + rename);
    with `keep_window`, segments are removed once they leave the playlist, like FFmpeg's
    delete_segments."""
    label = "local folder"

    def __init__(self, directory: str, keep_window: bool = True):
        self.dir = directory
        self.keep_window = keep_window
        os.makedirs(directory, exist_ok=True)

    def _dest(self, name: str) -> str:
        dest = os.path.normpath(os.path.join(self.dir, name))
        if not dest.startswith(os.path.normpath(self.dir) + os.sep):
            raise IOError(f"refused to write outside the output folder: {name}")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        return dest

    def put_file(self, name, path):
        dest = self._dest(name)
        shutil.copyfile(path, dest + ".tmp")
        os.replace(dest + ".tmp", dest)

    def put_bytes(self, name, data):
        dest = self._dest(name)
        with open(dest + ".tmp", "wb") as f:
            f.write(data)
        os.replace(dest + ".tmp", dest)

    def delete(self, name):
        if self.keep_window:
            try:
                os.remove(self._dest(name))
            except OSError:
                pass


# ------------------------------------------------------------------ playlist parsing ---
class Segment:
    __slots__ = ("uri", "duration", "pre", "extinf", "seq")

    def __init__(self, uri: str, duration: float, pre: List[str], extinf: str, seq: int):
        self.uri, self.duration, self.pre, self.extinf, self.seq = uri, duration, pre, extinf, seq


def parse_media_playlist(text: str):
    """(header_lines, segments, trailer_lines) of a media playlist. `pre` holds the tags
    FFmpeg put before a segment's EXTINF (discontinuity, program date time, ...)."""
    header: List[str] = []
    segments: List[Segment] = []
    pending: List[str] = []
    extinf, duration = None, 0.0
    seq = 0
    started = False
    trailer: List[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq = int(line.split(":", 1)[1])
            except ValueError:
                pass
        if line == "#EXT-X-ENDLIST":
            trailer.append(line)
            continue
        if line.startswith("#EXTINF:"):
            started = True
            extinf = line
            try:
                duration = float(line[8:].split(",", 1)[0])
            except ValueError:
                duration = 0.0
            continue
        if line.startswith("#"):
            if not started and not line.startswith(("#EXT-X-PROGRAM-DATE-TIME", "#EXT-X-DISCONTINUITY")):
                header.append(line)
            else:
                started = True
                pending.append(line)
            continue
        if extinf is not None:
            segments.append(Segment(line, duration, pending, extinf, seq + len(segments)))
        pending, extinf = [], None
    return header, segments, trailer


def is_master(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in (text or "")


DISCONTINUITY = "#EXT-X-DISCONTINUITY"
_NUMBER = re.compile(r"\d+(\.\w+)$")


class _Joined:
    """One rendition's playlist over several runs."""

    def __init__(self, header: List[str], segments: List[Segment]):
        self.entries = list(segments)
        self.next_seq = segments[-1].seq + 1 if segments else 1
        self.target = _target(header)
        self.gone: deque = deque()                # uris that left the window
        self.joins_gone = 0                       # EXT-X-DISCONTINUITY-SEQUENCE
        old_map = next((ln for ln in header if ln.startswith("#EXT-X-MAP")), None)
        self.maps = {s.uri: old_map for s in segments if old_map}
        self.new_run(0)

    def new_run(self, skip: int) -> None:
        self.taken, self.skip, self.begun, self.waiting, self.map = set(), skip, False, None, None

    def add(self, entry: Segment, own_uri: str) -> None:
        self.entries.append(entry)
        self.taken.add(own_uri)
        if self.map:
            self.maps[entry.uri] = self.map
        self.next_seq, self.begun, self.waiting = entry.seq + 1, True, None

    def trim(self, window: int, grace: int) -> List[str]:
        """Drop what left the window; returns the files that can go."""
        while len(self.entries) > window:
            old = self.entries.pop(0)
            self.joins_gone += DISCONTINUITY in old.pre
            self.maps.pop(old.uri, None)
            self.gone.append(old.uri)
        return [self.gone.popleft() for _ in range(len(self.gone) - grace)]

    def header(self, own: List[str]) -> List[str]:
        """The new run's header, for the whole playlist."""
        self.target = max(self.target, _target(own))
        out = []
        for ln in own:
            if ln.startswith("#EXT-X-TARGETDURATION"):
                ln = f"#EXT-X-TARGETDURATION:{self.target}"
            elif ln.startswith("#EXT-X-MEDIA-SEQUENCE"):
                out.append(f"#EXT-X-MEDIA-SEQUENCE:{self.entries[0].seq}")
                ln = f"#EXT-X-DISCONTINUITY-SEQUENCE:{self.joins_gone}"
            elif ln.startswith("#EXT-X-MAP"):
                continue
            out.append(ln)
        first = self.entries[0]
        if self.maps.get(first.uri) and not any(ln.startswith("#EXT-X-MAP") for ln in first.pre):
            out.append(self.maps[first.uri])
        return out


def _target(header: List[str]) -> int:
    ln = next((x for x in header if x.startswith("#EXT-X-TARGETDURATION:")), ":0")
    return int(float(ln.split(":", 1)[1] or 0))


# ------------------------------------------------------------------------ publisher ---
class LivePublisher:
    """Moves one channel's output from `staging_dir` to `sink`. See the module docstring.

    tagger:       object with `tags(variant, seg_info) -> list[str]` (lines placed before the
                  segment's EXTINF) and optionally `header_tags(variant) -> list[str]`, or None.
    segment_hook: called with seg_info before a segment is sent (may rewrite the file).
    """

    def __init__(self, staging_dir: str, sink: Sink, tagger=None,
                 segment_hook: Optional[Callable[[dict], None]] = None,
                 poll: float = 0.5, retries: int = 3, log: Callable[[str], None] = logging.info,
                 window_grace: int = 2, master_name: Optional[str] = None,
                 orphan_age: float = 60.0, master_filter: Optional[Callable[[str], str]] = None,
                 joiner=None, prepare: Optional[Callable[[dict], None]] = None):
        self.dir = staging_dir
        self.sink = sink
        self.tagger = tagger
        self.segment_hook = segment_hook
        self.poll = poll
        self.retries = retries
        self.log = log
        self.window_grace = window_grace
        self.master_name = master_name
        self.master_filter = master_filter
        self.joiner = joiner                # live_pieces.PieceJoiner: fills staging_dir
        self.prepare = prepare              # told of each new segment before it is tagged
        self.subtitles, self.sub_variant, self._sub_args = None, None, None
        self.orphan_age = orphan_age
        self.dropped = 0
        self._last_sweep = 0.0
        self._pending = self._master_out = False
        self.window = 6
        self._seen: Dict[str, tuple] = {}            # playlist path -> (mtime_ns, size)
        self._published: Dict[str, Dict[str, dict]] = {}   # variant -> uri -> seg_info
        self._order: Dict[str, deque] = {}           # variant -> published uris, oldest first
        self._maps: Dict[str, tuple] = {}            # init file -> version published
        self._variants_out = False
        # While True the end FFmpeg writes at the end of a run is not passed on: another run
        # follows (a loop, or another input), and a player would stop at EXT-X-ENDLIST.
        self.keep_open = False
        self._last: Dict[str, tuple] = {}            # variant -> (header, segments) as last sent
        self._joined: Dict[str, _Joined] = {}        # set by hand_over: one playlist over several runs
        self.run_id: Optional[int] = None
        self.failed = 0
        self.published_segments = 0
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True, name="live-publisher")

    # -- lifecycle --
    def start(self):
        self._thread.start()
        return self

    def stop(self, final_scan: bool = True):
        """Stop after one last pass, so the final segment and playlist are published."""
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=15)
        if final_scan:
            try:
                if self.keep_open:
                    self.keep_open = False
                    self._seen.clear()            # the end may have been held back
                self.scan_once()
            except Exception as e:
                self.log(f"Publisher final pass failed: {e}")
        self.sink.close()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.scan_once()
            except Exception as e:                # never let the thread die mid-channel
                logging.exception(f"Live publisher pass failed: {e}")
            self._stop.wait(self.poll)

    def follow_subtitles(self, track, variant: str) -> None:
        """Publish a subtitle rendition whose segments match those of `variant`."""
        self.subtitles, self.sub_variant = track, variant

    def _subtitles(self) -> None:
        if self._sub_args is None:
            return
        try:
            if self.subtitles.follow(*self._sub_args, final=self._stop.is_set()):
                self._sub_args = None
        except Exception as e:                   # subtitles never stop the video
            logging.exception(f"Subtitle rendition failed: {e}")
            self._sub_args = None

    # -- another run --
    def hand_over(self, run_id: int, staging_dir: str, window: int, variants: List[str], skip: int = 0,
                  joiner=None, prepare=None, segment_hook=None) -> None:
        """Go on with the output of another FFmpeg run, in the same playlists. The old run has
        ended: its last segments are sent first. `skip` segments of the new run are left out
        (they show moments the old one has shown)."""
        with self._lock:
            for _ in range(3):
                self._scan()
                if not self._pending:
                    break
            for variant in variants:
                header, segments = self._last.get(variant, ([], []))
                j = self._joined.get(variant)
                if j is None:
                    j = self._joined[variant] = _Joined(header, segments)
                j.new_run(skip)
            self.window = max(3, window)
            self.run_id, self.dir = run_id, staging_dir
            self.joiner, self.prepare, self.segment_hook = joiner, prepare, segment_hook
            self._seen.clear()
            self._maps.clear()

    # -- one pass --
    def scan_once(self):
        with self._lock:
            self._scan()

    def _scan(self):
        if self.joiner is not None:
            self.joiner.scan()
        masters, variants = [], []
        try:
            names = sorted(os.listdir(self.dir))
        except FileNotFoundError:
            return
        for name in names:
            if not name.endswith(".m3u8"):
                continue
            path = os.path.join(self.dir, name)
            text = _read(path)
            if text is None:
                continue
            master = name == self.master_name if self.master_name else is_master(text)
            (masters if master else variants).append((name, path, text))
        self._pending = False
        publish = self._publish_joined if self._joined else self._publish_variant
        for name, path, text in variants:
            if self._changed(path) and not publish(name, text):
                self._seen.pop(path, None)       # something is still pending: retry next pass
                self._pending = True
        if self._variants_out:
            self._subtitles()
        if self._variants_out and (self.subtitles is None or self.subtitles.out):
            for name, path, text in masters:
                # The renditions are the same whatever the input: one master for all runs.
                if not (self._joined and self._master_out) and self._changed(path):
                    if self.master_filter is not None:
                        text = self.master_filter(text)
                    self._master_out = self._send_bytes(name, text.encode("utf-8")) or self._master_out
        if time.monotonic() - self._last_sweep > 10:
            self._last_sweep = time.monotonic()
            self._sweep_orphans(names, variants)

    def _sweep_orphans(self, names: List[str], variants) -> None:
        """Delete media files no playlist lists any more that were never sent (the window
        moved past them while the destination was slow): otherwise they would stay on this
        disk for the life of the channel."""
        listed = set()
        for _n, _p, text in variants:
            listed.update(s.uri for s in parse_media_playlist(text)[1])
        now = time.time()
        for name in names:
            if not name.endswith((".ts", ".m4s", ".aac", ".vtt")) or name in listed:
                continue
            path = os.path.join(self.dir, name)
            try:
                if now - os.path.getmtime(path) < self.orphan_age:
                    continue
                os.remove(path)
            except OSError:
                continue
            self.dropped += 1
            self.log(f"Segment {name} left the playlist before it could be sent; removed")

    def _changed(self, path: str) -> bool:
        try:
            st = os.stat(path)
        except OSError:
            return False
        version = (st.st_mtime_ns, st.st_size)
        if self._seen.get(path) == version:
            return False
        self._seen[path] = version
        return True

    def _publish_variant(self, name: str, text: str) -> bool:
        """True when every listed segment is out."""
        variant = name[:-5]
        header, segments, trailer = parse_media_playlist(text)
        if self.keep_open:
            trailer = []
        published = self._published.setdefault(variant, {})
        order = self._order.setdefault(variant, deque())
        for line in header:                       # fMP4 init segment(s)
            if line.startswith("#EXT-X-MAP"):
                m = _URI_ATTR.search(line)
                if m:
                    self._publish_init(m.group(1))
        ready: List[Segment] = []
        for seg in segments:
            if seg.uri in published:
                ready.append(seg)
                continue
            path = os.path.join(self.dir, seg.uri)
            if not os.path.isfile(path):
                # Listed but not on disk and never published: FFmpeg removed it, or it is
                # not there yet. Either way the playlist is cut before it.
                break
            info = {"variant": variant, "uri": seg.uri, "path": path, "duration": seg.duration,
                    "seq": seg.seq, "pts": ts_pts.first_pts(path),
                    "pdt": next((ln.split(":", 1)[1] for ln in seg.pre
                                 if ln.startswith("#EXT-X-PROGRAM-DATE-TIME:")), None),
                    "joined": "#EXT-X-DISCONTINUITY" in seg.pre}
            if self.prepare is not None:
                try:
                    self.prepare(info)
                except Exception as e:
                    self.log(f"Input timing failed on {seg.uri}: {e}")
            if self.tagger is not None:
                # Decided once, when the segment is published: its markers never change after.
                try:
                    info["tags"] = list(self.tagger.tags(variant, info))
                except Exception as e:
                    self.log(f"Ad marker tagging failed on {seg.uri}: {e}")
                    info["tags"] = []
            if self.segment_hook:
                # After tagging: the hook may write the same breaks into the segment (in-band).
                try:
                    self.segment_hook(info)
                except Exception as e:
                    self.log(f"Segment hook failed on {seg.uri}: {e}")
            ok = self._send_file(seg.uri, path)
            if not ok:
                break                     # keep it on disk; the next pass tries again
            info.pop("path", None)
            info.pop("scte35", None)
            published[seg.uri] = info
            order.append(seg.uri)
            self.published_segments += 1
            try:
                os.remove(path)
            except OSError:
                pass
            ready.append(seg)
        if not ready:
            return not segments
        sent = self._send_bytes(name, render_playlist(header, ready, trailer if len(ready) == len(segments) else [],
                                               published, self.tagger, variant).encode("utf-8"))
        self._variants_out = self._variants_out or sent
        self._last[variant] = (header, list(ready))
        if self.subtitles is not None and variant == self.sub_variant:
            self._sub_args = (header, list(ready), trailer if len(ready) == len(segments) else [],
                              {s.uri: published.get(s.uri, {}) for s in ready})
        # Forget segments that left the window (and delete them where the sink keeps one).
        window = {s.uri for s in segments}
        while order and order[0] not in window and len(order) > len(window) + self.window_grace:
            old = order.popleft()
            published.pop(old, None)
            self.sink.delete(old)
        return sent and len(ready) == len(segments)

    def _publish_joined(self, name: str, text: str) -> bool:
        """After a hand_over: add this run's new segments to the playlist viewers already have,
        numbered on, with EXT-X-DISCONTINUITY where the run begins."""
        variant = name[:-5]
        header, segments, trailer = parse_media_playlist(text)
        j = self._joined.get(variant)
        if j is None:
            return True                               # not one of the channel's renditions
        published = self._published.setdefault(variant, {})
        for line in header:
            m = _URI_ATTR.search(line) if line.startswith("#EXT-X-MAP") else None
            if m:
                stem, ext = os.path.splitext(m.group(1))
                j.map = line.replace(m.group(1), f"{stem}_r{self.run_id}{ext}")
                self._publish_init(m.group(1), f"{stem}_r{self.run_id}{ext}")
        complete = True
        for seg in segments:
            if seg.uri in j.taken:
                continue
            path = os.path.join(self.dir, seg.uri)
            if not os.path.isfile(path):
                complete = False
                break
            info = j.waiting
            if info is None:
                joined = DISCONTINUITY in seg.pre or not j.begun
                info = j.waiting = {
                    "variant": variant, "uri": seg.uri, "path": path, "duration": seg.duration, "seq": j.next_seq,
                    "pts": ts_pts.first_pts(path), "joined": joined, "run": self.run_id,
                    "pdt": next((ln.split(":", 1)[1] for ln in seg.pre
                                 if ln.startswith("#EXT-X-PROGRAM-DATE-TIME:")), None)}
                skipped = j.skip > 0
                self._describe(variant, info, tag=not skipped)
                if skipped:
                    j.skip -= 1
                    j.taken.add(seg.uri)
                    j.waiting = None
                    os.remove(path)
                    continue
            uri = _NUMBER.sub(lambda m: f"{info['seq']:05d}{m.group(1)}", seg.uri)
            if not self._send_file(uri, path):
                complete = False
                break
            joined = info["joined"]
            info.pop("path", None)
            info.pop("scte35", None)
            pre = [ln for ln in seg.pre if ln != DISCONTINUITY]
            entry = Segment(uri, seg.duration, ([DISCONTINUITY] + ([j.map] if j.map else []) if joined else []) + pre,
                            seg.extinf, info["seq"])
            published[uri] = info
            j.add(entry, seg.uri)
            self.published_segments += 1
            os.remove(path)
        for old in j.trim(self.window, self.window_grace):
            published.pop(old, None)
            self.sink.delete(old)
        if not j.entries:
            return complete
        head = j.header(header)
        end = trailer if complete and not self.keep_open else []
        sent = self._send_bytes(name, render_playlist(head, j.entries, end, published, self.tagger, variant).encode("utf-8"))
        self._variants_out = self._variants_out or sent
        self._last[variant] = (header, list(j.entries))
        if self.subtitles is not None and variant == self.sub_variant:
            self._sub_args = (head, list(j.entries), end, {s.uri: published.get(s.uri, {}) for s in j.entries})
        return sent and complete

    def _describe(self, variant: str, info: dict, tag: bool = True) -> None:
        for step, what in ((self.prepare, "Input timing"), (self._tag if tag else None, "Ad marker tagging"),
                           (self.segment_hook, "Segment hook")):
            if step is None:
                continue
            try:
                step(info)
            except Exception as e:
                self.log(f"{what} failed on {info['uri']}: {e}")

    def _tag(self, info: dict) -> None:
        info["tags"] = []
        if self.tagger is not None:
            info["tags"] = list(self.tagger.tags(info["variant"], info))

    def _publish_init(self, uri: str, name: Optional[str] = None):
        path = os.path.join(self.dir, uri)
        try:
            st = os.stat(path)
        except OSError:
            return
        version = (st.st_mtime_ns, st.st_size)
        if self._maps.get(uri) != version and self._send_file(name or uri, path):
            self._maps[uri] = version

    # -- transport with retry --
    def _send_file(self, name: str, path: str) -> bool:
        return self._retry(name, lambda: self.sink.put_file(name, path))

    def _send_bytes(self, name: str, data: bytes) -> bool:
        return self._retry(name, lambda: self.sink.put_bytes(name, data))

    def _retry(self, name: str, fn) -> bool:
        for attempt in range(self.retries):
            try:
                fn()
                return True
            except Exception as e:
                if attempt == self.retries - 1:
                    self.failed += 1
                    self.log(f"Publishing {name} to {self.sink.label} failed: {_redact(str(e))}")
                else:
                    time.sleep(0.5 * (attempt + 1))
        return False


def render_playlist(header: List[str], segments: List[Segment], trailer: List[str],
                    published: Dict[str, dict], tagger, variant: str) -> str:
    """The playlist as published: FFmpeg's header and segment lines, with each segment's
    ad marker lines placed just before its EXTINF."""
    out = list(header)
    if tagger is not None and hasattr(tagger, "header_tags"):
        out.extend(tagger.header_tags(variant, [published.get(s.uri, {}) for s in segments]))
    for seg in segments:
        out.extend(seg.pre)
        out.extend((published.get(seg.uri) or {}).get("tags") or [])
        out.append(seg.extinf)
        out.append(seg.uri)
    out.extend(trailer)
    return "\n".join(out) + "\n"


def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _redact(text: str) -> str:
    return re.sub(r"(://[^/\s:@]+):[^/\s@]*@", r"\1:***@", text)
