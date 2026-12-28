"""Ad breaks of one live channel, and the marker lines each output segment carries.

All times are on the output's 90 kHz PTS timeline. Input cues are
put on it by live_timeline (HLS) or are on it already (TS feeds, -copyts), and land on the
segment boundary nearest to them: with exact cuts (live_pieces) that is the break itself. It
is the same boundary in every rendition.

Breaks come from:
  * the input (passthrough): add_input_cue(), fed by live_input_cues;
  * the schedule (ad insertion): a break every `interval` seconds from the first segment;
  * the operator: manual_out() / manual_in() ("Insert ad break now" / "End break now").

The publisher asks tags(variant, segment) once per segment, in order, per rendition.
"""
import logging
import threading
from datetime import datetime, timezone
from typing import Dict, List, Optional

import hls_ad_tags as tags_mod
import scte35
from ts_pts import PTS_HZ, PTS_MASK, pts_diff

# ------------------------------------------------------------------------ settings ---
INPUT_MODES = ("passthrough", "block")
OUTPUT_STYLES = ("source", "selected")
COMMANDS = ("splice_insert", "time_signal")
UPID_TYPES = {0x00: "none", 0x08: "TI", 0x09: "ADI", 0x0C: "MPU", 0x0E: "ADS-INFO", 0x0F: "URI"}
MAX_ASSET_PAIRS = 10

DEFAULTS = {
    "input": "block",                  # what to do with markers that arrive in the input
    "output_style": "source",          # passthrough: keep the input's tag family, or use `styles`
    "triggers": list(scte35.DEFAULT_AD_TRIGGERS),
    "styles": list(tags_mod.DEFAULT_STYLES),
    "cue_out_format": "duration",
    "cont_format": "full",
    "insertion": {
        "enabled": False,
        "interval": 300.0,             # seconds between break starts
        "duration": 60.0,              # seconds per break
        "first_offset": 60.0,          # seconds from the first segment to the first break
        "count": 0,                    # 0 = for as long as the channel runs
        "command": "splice_insert",
        "segmentation_type_id": 0x34,  # time_signal: provider placement opportunity
        "event_id_start": 1,
        "unique_program_id": 0,
        "avail_num": 0,
        "avails_expected": 0,
        "upid_type": 0x00,
        "upid": "",
        "asset": {},
    },
}


def normalize(cfg) -> dict:
    """Defaults filled in; unknown keys dropped."""
    cfg = cfg if isinstance(cfg, dict) else {}
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items() if k != "insertion"}
    for k in out:
        if k in cfg and cfg[k] is not None:
            out[k] = cfg[k]
    ins = dict(DEFAULTS["insertion"])
    for k, v in (cfg.get("insertion") or {}).items():
        if k in ins and v is not None:
            ins[k] = v
    out["insertion"] = ins
    return out


def problem(cfg) -> str:
    """Why an ad_markers setting cannot be used, or ''."""
    if cfg in (None, {}):
        return ""
    if not isinstance(cfg, dict):
        return "ad_markers must be an object"
    c = normalize(cfg)
    if c["input"] not in INPUT_MODES:
        return f"ad_markers.input must be one of {', '.join(INPUT_MODES)}"
    if c["output_style"] not in OUTPUT_STYLES:
        return f"ad_markers.output_style must be one of {', '.join(OUTPUT_STYLES)}"
    if not isinstance(c["styles"], list) or any(s not in tags_mod.STYLES for s in c["styles"]):
        return f"ad_markers.styles must be a list of: {', '.join(tags_mod.STYLES)}"
    if not isinstance(c["triggers"], list) or any(t not in scte35.AD_TRIGGERS for t in c["triggers"]):
        return f"ad_markers.triggers must be a list of: {', '.join(scte35.AD_TRIGGERS)}"
    if c["cue_out_format"] not in tags_mod.CUE_OUT_FORMATS:
        return "ad_markers.cue_out_format must be duration or plain"
    if c["cont_format"] not in tags_mod.CONT_FORMATS:
        return "ad_markers.cont_format must be full, no_scte35 or none"
    ins = c["insertion"]
    try:
        interval, duration = float(ins["interval"]), float(ins["duration"])
        first, count = float(ins["first_offset"]), int(ins["count"])
        event_start, type_id = int(ins["event_id_start"]), int(ins["segmentation_type_id"])
        upid_type = int(ins["upid_type"])
        for k in ("unique_program_id", "avail_num", "avails_expected"):
            int(ins[k])
    except (TypeError, ValueError):
        return "ad_markers.insertion has a value that is not a number"
    if ins["enabled"]:
        if not 10 <= interval <= 86400:
            return "The ad break interval must be 10 s to 24 h"
        if not 0 <= duration <= 3600:
            return "The ad break duration must be 0 to 3600 s"
        if duration >= interval:
            return "The ad break duration must be shorter than the interval between breaks"
        if not 0 <= first <= 86400:
            return "The first break offset must be 0 s to 24 h"
        if not 0 <= count <= 100000:
            return "The break count must be 0 (no limit) to 100000"
    if ins["command"] not in COMMANDS:
        return "ad_markers.insertion.command must be splice_insert or time_signal"
    if type_id not in scte35.SEGMENTATION_TYPES or not scte35.SEGMENTATION_TYPES[type_id][1]:
        return "The segmentation type must be a break start type (e.g. 0x30, 0x32, 0x34, 0x36)"
    if not 0 <= event_start < 2 ** 32:
        return "The splice event id must fit in 32 bits"
    if upid_type not in UPID_TYPES:
        return "Unsupported UPID type"
    if len(str(ins["upid"] or "")) > 64:
        return "The UPID is limited to 64 characters"
    for k in ("unique_program_id",):
        if not 0 <= int(ins[k]) < 65536:
            return f"{k} must be 0 to 65535"
    for k in ("avail_num", "avails_expected"):
        if not 0 <= int(ins[k]) < 256:
            return f"{k} must be 0 to 255"
    asset = ins["asset"]
    if not isinstance(asset, dict) or len(asset) > MAX_ASSET_PAIRS:
        return f"The EXT-X-ASSET values must be at most {MAX_ASSET_PAIRS} key=value pairs"
    for k, v in asset.items():
        if not str(k).replace("_", "").replace("-", "").isalnum() or len(str(k)) > 32 or len(str(v)) > 200:
            return "EXT-X-ASSET keys are letters, digits, '-' and '_' (32 max); values 200 characters max"
    return ""


def is_active(cfg) -> bool:
    """Whether a channel needs the cue engine's input side or schedule at all."""
    c = normalize(cfg)
    return c["input"] == "passthrough" or bool(c["insertion"]["enabled"])


def needs_program_date_time(cfg) -> bool:
    c = normalize(cfg)
    return "daterange" in c["styles"] and (c["insertion"]["enabled"] or c["output_style"] == "selected")


# --------------------------------------------------------------------------- breaks ---
class Break:
    __slots__ = ("id", "event_id", "source", "out_pts", "duration", "in_pts", "styles", "cue_out_format",
                 "cont_format", "cont_duration", "scte_out", "scte_in", "command", "type_id", "asset", "raw", "in_styles", "run",
                 "upid_type", "upid", "unique_program_id", "avail_num", "avails_expected", "placed",
                 "out_pdt", "ended", "_splice_out", "_splice_in")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))
        self.placed = {}            # variant -> out segment PTS
        self.ended = set()          # variants that wrote CUE-IN
        self.out_pdt = {}

    @property
    def in_point(self) -> Optional[int]:
        if self.in_pts is not None:
            return self.in_pts
        if self.duration is not None:
            return (self.out_pts + round(self.duration * PTS_HZ)) & PTS_MASK
        return None

    # The SCTE-35 messages, built from the break (or kept verbatim from the input).
    def out_message(self, pts: Optional[int]) -> bytes:
        if self.scte_out is not None:
            return self.scte_out
        if self.command == "time_signal":
            return scte35.time_signal(pts, [self._descriptor(self.type_id, self.duration)])
        return scte35.splice_insert(self.event_id, True, pts, self.duration,
                                    unique_program_id=self.unique_program_id or 0,
                                    avail_num=self.avail_num or 0, avails_expected=self.avails_expected or 0)

    def in_message(self, pts: Optional[int]) -> bytes:
        if self.scte_in is not None:
            return self.scte_in
        if self.command == "time_signal":
            return scte35.time_signal(pts, [self._descriptor((self.type_id or 0x34) + 1, None)])
        return scte35.splice_insert(self.event_id, False, pts, None,
                                    unique_program_id=self.unique_program_id or 0,
                                    avail_num=self.avail_num or 0, avails_expected=self.avails_expected or 0)

    def splicepoint_message(self, pts: Optional[int], out: bool) -> bytes:
        """EXT-X-SPLICEPOINT-SCTE35 needs a time_signal with type 0x34 (out) or 0x35 (in)."""
        if out and self.scte_out is not None and _type_of(self.scte_out) == 0x34:
            return self.scte_out
        if not out and self.scte_in is not None and _type_of(self.scte_in) == 0x35:
            return self.scte_in
        return scte35.time_signal(pts, [self._descriptor(0x34 if out else 0x35, self.duration if out else None)])

    def _descriptor(self, type_id, duration):
        upid = (self.upid or "").encode("ascii", "replace")
        return scte35.segmentation_descriptor(self.event_id, type_id or 0x34, duration,
                                              upid_type=self.upid_type or 0, upid=upid)


def _type_of(section: bytes) -> Optional[int]:
    try:
        for d in scte35.decode(section).get("descriptors", []):
            if d.get("tag") == 0x02:
                return d.get("type_id")
    except scte35.Scte35Error:
        return None
    return None


def _pdt_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------- engine ---
class CueEngine:
    """Breaks of one channel and the tags each output segment gets. Thread safe."""

    def __init__(self, cfg=None, log=logging.info):
        self.cfg = normalize(cfg)
        self.log = log
        self._lock = threading.Lock()
        self.breaks: List[Break] = []
        self._next_id = 1
        self._next_event = int(self.cfg["insertion"]["event_id_start"]) & 0xFFFFFFFF
        self._origin: Optional[int] = None
        self._scheduled = 0
        self.last_end: Optional[int] = None       # latest segment end seen, any rendition
        self._last_start: Dict[str, int] = {}
        self._active: Dict[str, Break] = {}       # variant -> break it is inside
        self.placed_log: List[dict] = []          # recent placements (for the UI and tests)
        self._dur_cache: Dict[str, int] = {}
        self._run = 1                             # FFmpeg run whose input is being read
        self._runs: Dict[str, int] = {}           # variant -> run its segments come from

    # -- breaks in --
    def _new_break(self, **kw) -> Break:
        ins = self.cfg["insertion"]
        b = Break(id=self._next_id, styles=list(kw.pop("styles", None) or self.cfg["styles"]),
                  cue_out_format=kw.pop("cue_out_format", None) or self.cfg["cue_out_format"],
                  cont_format=kw.pop("cont_format", None) or self.cfg["cont_format"],
                  command=kw.pop("command", None) or ins["command"],
                  type_id=int(kw.pop("type_id", None) or ins["segmentation_type_id"]),
                  asset=kw.pop("asset", None) or dict(ins["asset"] or {}),
                  upid_type=int(ins["upid_type"]), upid=str(ins["upid"] or ""),
                  unique_program_id=int(ins["unique_program_id"]), avail_num=int(ins["avail_num"]),
                  avails_expected=int(ins["avails_expected"]), **kw)
        if b.event_id is None:
            b.event_id = self._next_event
            self._next_event = (self._next_event + 1) & 0xFFFFFFFF
        self._next_id += 1
        self.breaks.append(b)
        return b

    def _open_break(self) -> Optional[Break]:
        """A break that has started (or is about to) and has not ended everywhere."""
        for b in self.breaks:
            if b.in_point is None or self.last_end is None or pts_diff(b.in_point, self.last_end) > 0:
                if self.last_end is None or pts_diff(b.out_pts, self.last_end + 30 * PTS_HZ) <= 0:
                    return b
        return None

    def add_input_cue(self, kind: str, pts: int, duration: Optional[float] = None,
                      event_id: Optional[int] = None, scte_b64: Optional[str] = None,
                      source_styles: Optional[List[str]] = None, cue_out_format: Optional[str] = None,
                      cont_duration: Optional[float] = None, asset: Optional[dict] = None,
                      raw_tags: Optional[dict] = None, run: Optional[int] = None) -> Optional[Break]:
        """A cue read from the input. 'out' opens a break (unless one with the same event id is
        already known), 'in' ends the open input break at `pts`."""
        if self.cfg["input"] != "passthrough":
            return None
        try:
            raw = scte35.to_bytes(scte_b64) if scte_b64 else None
        except Exception:
            raw = None
        # "Same as the input": the input's own SCTE-35 message, and its tag family when it
        # came from a manifest (in-band messages have none: the selected styles are used).
        keep_source = self.cfg["output_style"] == "source"
        source_styles = [x for x in (source_styles or []) if x in tags_mod.STYLES] or None
        with self._lock:
            run = run or self._run
            if kind == "out":
                for b in self.breaks:
                    # The same event id counts while that break runs: some origins use one id for all.
                    if b.source == "input" and b.run == run and ((event_id is not None and b.event_id == event_id and
                                                 (b.in_point is None or pts_diff(b.in_point, pts) > 0))
                                                or abs(pts_diff(b.out_pts, pts)) < PTS_HZ // 2):
                        return None                       # the same cue seen again
                return self._new_break(source="input", run=run, out_pts=pts & PTS_MASK, duration=duration,
                                       event_id=event_id, scte_out=raw if keep_source else None,
                                       cont_duration=cont_duration,
                                       styles=source_styles if keep_source else None,
                                       cue_out_format=cue_out_format if keep_source else None,
                                       raw=raw_tags if keep_source else None,
                                       asset=asset if keep_source and asset else None)
            for b in reversed(self.breaks):
                if b.source == "input" and b.run == run and b.in_pts is None and pts_diff(pts, b.out_pts) >= 0:
                    b.in_pts = pts & PTS_MASK
                    if keep_source and source_styles and raw is None:
                        b.in_styles = [x for x in b.styles if x not in ("oatcls", "scte35", "splicepoint")]
                    if keep_source and raw is not None:
                        b.scte_in = raw
                    return b
        return None

    def input_restarted(self) -> None:
        """A new FFmpeg run starts the output clock again: breaks read from the input for the
        old run mean nothing on it."""
        with self._lock:
            self._forget_unplaced(self._run)
            self._run += 1

    def _forget_unplaced(self, run: int) -> None:
        self.breaks = [b for b in self.breaks if b.source != "input" or b.placed or b.run != run]

    def cut_points(self, run: Optional[int] = None) -> List[int]:
        """Output times where breaks read from the input start or end."""
        with self._lock:
            points = [p for b in self.breaks if b.source == "input" and b.run == (run or self._run) for p in (b.out_pts, b.in_point)]
        return [p for p in points if p is not None]

    def manual_out(self, duration: Optional[float]) -> Break:
        with self._lock:
            if self.last_end is None:
                raise RuntimeError("The channel has not produced any output yet.")
            for b in self.breaks:
                running = b.placed and len(b.ended) < len(b.placed)
                queued = not b.placed and pts_diff(b.out_pts, self.last_end + 30 * PTS_HZ) <= 0
                if (running or queued) and (b.in_point is None or pts_diff(b.in_point, self.last_end) > 0):
                    raise RuntimeError("An ad break is already running or about to start. End it first.")
            return self._new_break(source="manual", out_pts=self.last_end,
                                   duration=float(duration) if duration else None)

    def manual_in(self) -> Break:
        with self._lock:
            if self.last_end is None:
                raise RuntimeError("The channel has not produced any output yet.")
            for b in reversed(self.breaks):
                running = b.placed and len(b.ended) < len(b.placed)
                queued = not b.placed and pts_diff(b.out_pts, self.last_end + 30 * PTS_HZ) <= 0
                if running or queued:
                    later = pts_diff(self.last_end, b.out_pts) > 0
                    b.in_pts = self.last_end if later else b.out_pts
                    return b
            raise RuntimeError("No ad break is running.")

    def _schedule_upto(self, s: int):
        ins = self.cfg["insertion"]
        if not ins["enabled"] or self._origin is None:
            return
        count = int(ins["count"])
        while count == 0 or self._scheduled < count:
            at = (self._origin + round((float(ins["first_offset"])
                                        + self._scheduled * float(ins["interval"])) * PTS_HZ)) & PTS_MASK
            if pts_diff(at, s) > 30 * PTS_HZ:      # created a little ahead, for every rendition
                return
            self._scheduled += 1
            busy = next((b for b in self.breaks if b.source == "input" and b.out_pts is not None
                         and pts_diff(at, b.out_pts) >= 0
                         and (b.in_point is None or pts_diff(b.in_point, at) > 0)), None)
            if busy is not None:
                self.log(f"Scheduled ad break #{self._scheduled} skipped: the input is in a break")
                continue
            self._new_break(source="schedule", out_pts=at, duration=float(ins["duration"]))

    # -- tags out --
    def tags(self, variant: str, info: dict) -> List[str]:
        dur_ticks = round(float(info.get("duration") or 0) * PTS_HZ)
        with self._lock:
            lines: List[str] = []
            pdt = info.get("pdt") or _pdt_now()
            s = info.get("pts")
            if (info.get("run") or 0) > self._runs.get(variant, 1):
                lines += self._other_input(variant, info["run"], s or 0, pdt, info)
            elif info.get("joined"):            # FFmpeg's first segment of a run
                self._runs[variant] = self._runs.get(variant, 0) + 1
            run = self._runs.get(variant, 1)
            if s is None:                      # not MPEG-TS: build a timeline from durations
                prev = self._last_start.get(variant)
                s = 0 if prev is None else (prev + self._dur_cache.get(variant, 0)) & PTS_MASK
            self._dur_cache[variant] = dur_ticks
            prev = self._last_start.get(variant)
            if prev is not None and pts_diff(s, prev) <= 0:
                # Timestamps went back (the input looped or restarted): start over.
                self.log("Output timeline restarted; open ad breaks closed")
                self._reset_variant(variant)
                self._dur_cache[variant] = dur_ticks
            self._last_start[variant] = s
            if self._origin is None:
                self._origin = s
            end = (s + dur_ticks) & PTS_MASK
            if self.last_end is None or pts_diff(end, self.last_end) > 0:
                self.last_end = end
            self._schedule_upto(s)
            half = dur_ticks // 2

            b = self._active.get(variant)
            if b is not None:
                ip = b.in_point
                if ip is not None and pts_diff(ip, s + half) <= 0:
                    lines += self._in(b, variant, s, pdt, info)
                    b = None
                else:
                    began = b.placed[variant]
                    if b.source == "input" and pts_diff(began, b.out_pts) > PTS_HZ:
                        began = b.out_pts           # the channel started inside this break
                    elapsed = pts_diff(s, began) / PTS_HZ
                    lines += tags_mod.cont_lines(
                        b.styles, event_id=b.event_id, elapsed=elapsed,
                        duration=b.cont_duration if b.cont_duration is not None else b.duration,
                        scte_b64=scte35.b64(b.out_message(b.placed[variant])), cont_format=b.cont_format, raw=b.raw)
            if b is None:
                for nb in self.breaks:
                    if nb.run is not None and nb.run != run:
                        continue                    # on the clock of another run
                    if variant in nb.placed or pts_diff(nb.out_pts, s + half) > 0:
                        continue
                    ip = nb.in_point
                    if ip is not None and pts_diff(ip, s - half) <= 0 and nb.duration:
                        nb.placed[variant] = None        # over before this rendition got there
                        nb.ended.add(variant)
                        continue
                    lines += self._out(nb, variant, s, pdt, info)
                    if ip is not None and pts_diff(ip, s + half) <= 0:
                        lines += self._in(nb, variant, s, pdt, info)    # 0-duration break
                    break
            self._prune()
            return lines

    def _other_input(self, variant: str, run: int, s: int, pdt: str, info: dict) -> List[str]:
        """The channel changed to another input, whose clock starts here, at `s`: the break this
        rendition is in ends, and what is scheduled keeps its distance."""
        b = self._active.get(variant)
        lines = self._in(b, variant, s, pdt, info) if b is not None else []
        if run > self._run:                           # the first rendition to get there
            self._forget_unplaced(self._run)
            if self.last_end is not None:
                shift = pts_diff(s, self.last_end)
                if self._origin is not None:
                    self._origin = (self._origin + shift) & PTS_MASK
                for x in self.breaks:
                    if x.source != "input" and not x.placed:
                        x.out_pts = (x.out_pts + shift) & PTS_MASK
                        x.in_pts = None if x.in_pts is None else (x.in_pts + shift) & PTS_MASK
            self._run, self.last_end = run, None
        self._runs[variant] = run
        self._last_start.pop(variant, None)
        self._dur_cache.pop(variant, None)
        return lines

    def _out(self, b: Break, variant: str, s: int, pdt: str, info: dict) -> List[str]:
        b.placed[variant] = s
        b.out_pdt[variant] = pdt
        self._active[variant] = b
        msg = b.out_message(s)
        # The same message, for the segment itself (in-band SCTE-35, read by MediaPackage).
        info.setdefault("scte35", []).append(msg)
        splice = scte35.b64(b.splicepoint_message(s, True)) if "splicepoint" in b.styles else None
        self._note("out", b, variant, s)
        return tags_mod.out_lines(b.styles, event_id=b.event_id, duration=b.duration,
                                  scte_b64=scte35.b64(msg), scte_hex=scte35.hexstr(msg), splice_b64=splice,
                                  pdt=pdt, asset=b.asset, cue_out_format=b.cue_out_format, raw=b.raw)

    def _in(self, b: Break, variant: str, s: int, pdt: str, info: dict) -> List[str]:
        self._active.pop(variant, None)
        b.ended.add(variant)
        in_msg = b.in_message(s)
        info.setdefault("scte35", []).append(in_msg)
        styles = b.in_styles or b.styles
        needs_msg = bool({"oatcls", "scte35", "daterange"} & set(styles))
        msg = in_msg if needs_msg else None
        splice = scte35.b64(b.splicepoint_message(s, False)) if "splicepoint" in styles else None
        start = b.placed.get(variant)
        self._note("in", b, variant, s)
        return tags_mod.in_lines(styles, event_id=b.event_id, scte_b64=scte35.b64(msg) if msg else None,
                                 scte_hex=scte35.hexstr(msg) if msg else None, splice_b64=splice,
                                 out_pdt=b.out_pdt.get(variant), pdt=pdt,
                                 actual_duration=None if start is None else pts_diff(s, start) / PTS_HZ)

    def _note(self, kind, b, variant, s):
        self.placed_log.append({"kind": kind, "break": b.id, "event_id": b.event_id, "source": b.source,
                                "variant": variant, "pts": s})
        del self.placed_log[:-200]

    def _reset_variant(self, variant):
        """The timeline restarted (FFmpeg relaunched for a looping input, or the input's clock
        jumped back). Every rendition starts over: open breaks are closed, the schedule
        restarts from the next segment."""
        self._active.clear()
        self._last_start.clear()
        self._dur_cache.clear()
        for b in self.breaks:
            for v in list(b.placed):
                b.ended.add(v)
            if b.in_pts is None and b.duration is None:
                b.in_pts = b.out_pts
        # Breaks the old timeline had scheduled but not reached would land at random points
        # of the new one.
        self.breaks = [b for b in self.breaks if b.placed or b.source == "input"]
        self._origin = None
        self._scheduled = 0
        self.last_end = None

    def _prune(self):
        """Forget breaks every rendition has finished, keeping the last few."""
        if len(self.breaks) <= 20:
            return
        keep = [b for b in self.breaks if not (b.placed and len(b.ended) >= len(b.placed))]
        done = [b for b in self.breaks if b not in keep]
        self.breaks = done[-10:] + keep

    # -- status for the API --
    def status(self) -> dict:
        with self._lock:
            running = next((b for b in self.breaks if b.placed and len(b.ended) < len(b.placed)), None)
            nxt = None
            if self.cfg["insertion"]["enabled"] and self._origin is not None:
                ins = self.cfg["insertion"]
                if int(ins["count"]) == 0 or self._scheduled < int(ins["count"]):
                    at = self._origin + round((float(ins["first_offset"])
                                               + self._scheduled * float(ins["interval"])) * PTS_HZ)
                    if self.last_end is not None:
                        nxt = max(0.0, pts_diff(at & PTS_MASK, self.last_end) / PTS_HZ)
            return {
                "input": self.cfg["input"],
                "insertion": bool(self.cfg["insertion"]["enabled"]),
                "in_break": running is not None,
                "break": None if running is None else {
                    "event_id": running.event_id, "source": running.source, "duration": running.duration},
                "next_scheduled_in_s": None if nxt is None else round(nxt, 1),
                "breaks_seen": self._next_id - 1,
            }


class RunCues:
    """The cue engine as one run sees it, after the channel changed its input. The next input's
    markers are read while the present one is still on air: they must not mix."""

    def __init__(self, engine: CueEngine, run: int):
        self.engine, self.run = engine, run

    def add_input_cue(self, *args, **kw):
        return self.engine.add_input_cue(*args, run=self.run, **kw)

    def cut_points(self) -> List[int]:
        return self.engine.cut_points(self.run)

    def input_restarted(self) -> None:
        self.run += 1
        self.engine.input_restarted()

    @property
    def last_end(self):
        return self.engine.last_end if self.engine._run >= self.run else None
