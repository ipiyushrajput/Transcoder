"""SCTE-35 splice_info_section: decode, encode, and carry in MPEG-TS packets.

Covers what ad workflows use: splice_insert (0x05), time_signal (0x06) and splice_null
(0x00) commands, with segmentation descriptors (tag 0x02, "CUEI"). Times are 90 kHz ticks.

    decode("/DAgAAAAAAAAAP/wDwUAABFvf//+APcxQAAAAAAAAOjtfxo=")
      -> splice_insert, event 0x116F, out of network, duration 180.0 s
"""
import base64
import binascii
from typing import List, Optional

from ts_pmt import _crc32_mpeg2

SPLICE_NULL, SPLICE_INSERT, TIME_SIGNAL = 0x00, 0x05, 0x06
PTS_MASK = (1 << 33) - 1

# segmentation_type_id -> (name, starts a break?, ends a break?)
SEGMENTATION_TYPES = {
    0x10: ("program start", False, False), 0x11: ("program end", False, False),
    0x20: ("chapter start", False, False), 0x21: ("chapter end", False, False),
    0x22: ("break start", True, False), 0x23: ("break end", False, True),
    0x30: ("provider advertisement start", True, False), 0x31: ("provider advertisement end", False, True),
    0x32: ("distributor advertisement start", True, False), 0x33: ("distributor advertisement end", False, True),
    0x34: ("provider placement opportunity start", True, False),
    0x35: ("provider placement opportunity end", False, True),
    0x36: ("distributor placement opportunity start", True, False),
    0x37: ("distributor placement opportunity end", False, True),
    0x38: ("provider overlay placement opportunity start", True, False),
    0x39: ("provider overlay placement opportunity end", False, True),
    0x40: ("unscheduled event start", True, False), 0x41: ("unscheduled event end", False, True),
    0x50: ("network start", False, False), 0x51: ("network end", False, False),
}
_SUB_SEGMENT_TYPES = {0x34, 0x36, 0x38, 0x3A, 0x44, 0x46}

# Which messages count as ad breaks (MediaPackage's default set is splice insert, provider
# advertisement and distributor advertisement).
AD_TRIGGERS = {
    "splice_insert": None,
    "break": {0x22, 0x23},
    "provider_ad": {0x30, 0x31},
    "distributor_ad": {0x32, 0x33},
    "provider_po": {0x34, 0x35},
    "distributor_po": {0x36, 0x37},
    "unscheduled": {0x40, 0x41},
}
DEFAULT_AD_TRIGGERS = ("splice_insert", "provider_ad", "distributor_ad")


class Scte35Error(ValueError):
    pass


# ------------------------------------------------------------------------- bit I/O ---
class _Reader:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def bits(self, n: int) -> int:
        v = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]
            v = (v << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def bytes(self, n: int) -> bytes:
        if self.pos & 7:
            raise Scte35Error("unaligned read")
        start = self.pos >> 3
        out = self.data[start:start + n]
        if len(out) != n:
            raise Scte35Error("truncated")
        self.pos += 8 * n
        return out

    @property
    def byte_pos(self) -> int:
        return self.pos >> 3


class _Writer:
    def __init__(self):
        self.v, self.n = 0, 0

    def bits(self, n: int, value: int):
        self.v = (self.v << n) | (int(value) & ((1 << n) - 1))
        self.n += n
        return self

    def raw(self, data: bytes):
        for b in data:
            self.bits(8, b)
        return self

    def done(self) -> bytes:
        if self.n % 8:
            raise Scte35Error("not byte aligned")
        return self.v.to_bytes(self.n // 8, "big") if self.n else b""


# -------------------------------------------------------------------------- decode ---
def _splice_time(r: _Reader) -> Optional[int]:
    if r.bits(1):
        r.bits(6)
        return r.bits(33)
    r.bits(7)
    return None


def _segmentation_descriptor(body: bytes) -> dict:
    r = _Reader(body)
    if r.bytes(4) != b"CUEI":
        return {"tag": 0x02, "identifier": "other"}
    d = {"tag": 0x02, "event_id": r.bits(32), "cancel": bool(r.bits(1))}
    r.bits(7)
    if d["cancel"]:
        return d
    program = r.bits(1)
    has_dur = r.bits(1)
    not_restricted = r.bits(1)
    if not_restricted:
        r.bits(5)
    else:
        d["web_delivery_allowed"] = bool(r.bits(1))
        d["no_regional_blackout"] = bool(r.bits(1))
        d["archive_allowed"] = bool(r.bits(1))
        d["device_restrictions"] = r.bits(2)
    if not program:
        count = r.bits(8)
        for _ in range(count):
            r.bits(8)
            r.bits(7)
            r.bits(33)
    if has_dur:
        d["duration"] = r.bits(40)
    d["upid_type"] = r.bits(8)
    ulen = r.bits(8)
    d["upid"] = r.bytes(ulen).hex() if ulen else ""
    d["type_id"] = r.bits(8)
    d["segment_num"] = r.bits(8)
    d["segments_expected"] = r.bits(8)
    if d["type_id"] in _SUB_SEGMENT_TYPES and r.byte_pos + 2 <= len(body):
        d["sub_segment_num"] = r.bits(8)
        d["sub_segments_expected"] = r.bits(8)
    return d


def decode(data) -> dict:
    """Parse a splice_info_section from bytes, base64 or hex ('0xFC...')."""
    raw = to_bytes(data)
    if len(raw) < 17 or raw[0] != 0xFC:
        raise Scte35Error("not a splice_info_section (table_id 0xFC)")
    r = _Reader(raw)
    r.bits(8)
    r.bits(4)
    length = r.bits(12)
    if length + 3 > len(raw):
        raise Scte35Error("truncated section")
    if _crc32_mpeg2(raw[:length + 3]) != 0:
        raise Scte35Error("CRC mismatch")
    out = {"protocol_version": r.bits(8)}
    if r.bits(1):
        raise Scte35Error("encrypted sections are not supported")
    r.bits(6)
    out["pts_adjustment"] = r.bits(33)
    r.bits(8)
    r.bits(12)
    cmd_len = r.bits(12)
    cmd_type = r.bits(8)
    out["command_type"] = cmd_type
    start = r.byte_pos
    if cmd_type == SPLICE_INSERT:
        c = {"event_id": r.bits(32), "cancel": bool(r.bits(1))}
        r.bits(7)
        if not c["cancel"]:
            c["out_of_network"] = bool(r.bits(1))
            program = r.bits(1)
            has_dur = r.bits(1)
            c["immediate"] = bool(r.bits(1))
            r.bits(4)
            if program and not c["immediate"]:
                c["pts_time"] = _splice_time(r)
            if not program:
                for _ in range(r.bits(8)):
                    r.bits(8)
                    if not c["immediate"]:
                        _splice_time(r)
            if has_dur:
                c["auto_return"] = bool(r.bits(1))
                r.bits(6)
                c["duration"] = r.bits(33)
            c["unique_program_id"] = r.bits(16)
            c["avail_num"] = r.bits(8)
            c["avails_expected"] = r.bits(8)
        out["splice_insert"] = c
    elif cmd_type == TIME_SIGNAL:
        out["time_signal"] = {"pts_time": _splice_time(r)}
    if cmd_len != 0xFFF:
        r.pos = (start + cmd_len) * 8
    loop_len = r.bits(16)
    descriptors = []
    end = r.byte_pos + loop_len
    while r.byte_pos + 2 <= end:
        tag, dlen = r.bits(8), r.bits(8)
        body = r.bytes(dlen)
        descriptors.append(_segmentation_descriptor(body) if tag == 0x02 else {"tag": tag})
    out["descriptors"] = descriptors
    return out


def to_bytes(data) -> bytes:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    text = str(data).strip().strip('"')
    if text[:2].lower() == "0x":
        return binascii.unhexlify(text[2:])
    try:
        return base64.b64decode(text, validate=True)
    except binascii.Error as e:
        raise Scte35Error(f"not base64: {e}") from e


def summarize(section: dict, triggers=DEFAULT_AD_TRIGGERS) -> Optional[dict]:
    """What a decoded section means for ad markers:
    {'kind': 'out'|'in', 'event_id', 'duration' (s or None), 'pts' (ticks, adjusted, or None)}
    or None when it is not an ad trigger in `triggers`."""
    adj = section.get("pts_adjustment", 0)

    def adjusted(pts):
        return None if pts is None else (pts + adj) & PTS_MASK

    si = section.get("splice_insert")
    if si is not None:
        if "splice_insert" not in triggers or si.get("cancel"):
            return None
        dur = si.get("duration")
        return {"kind": "out" if si.get("out_of_network") else "in", "event_id": si["event_id"],
                "duration": None if dur is None else dur / 90000.0,
                "pts": adjusted(si.get("pts_time"))}
    if "time_signal" in section:
        allowed = set()
        for t in triggers:
            allowed |= AD_TRIGGERS.get(t) or set()
        for d in section.get("descriptors", []):
            if d.get("tag") != 0x02 or d.get("cancel") or d.get("type_id") not in allowed:
                continue
            _name, starts, ends = SEGMENTATION_TYPES.get(d["type_id"], ("", False, False))
            dur = d.get("duration")
            return {"kind": "out" if starts else "in", "event_id": d.get("event_id"),
                    "duration": None if dur is None else dur / 90000.0,
                    "pts": adjusted(section["time_signal"].get("pts_time")),
                    "type_id": d["type_id"]}
    return None


# -------------------------------------------------------------------------- encode ---
def _section(command_type: int, command: bytes, descriptors: bytes = b"", pts_adjustment: int = 0) -> bytes:
    body = (_Writer()
            .bits(8, 0)                       # protocol_version
            .bits(1, 0).bits(6, 0).bits(33, pts_adjustment)
            .bits(8, 0)                       # cw_index
            .bits(12, 0xFFF)                  # tier
            .bits(12, len(command))
            .bits(8, command_type)
            .done()) + command + len(descriptors).to_bytes(2, "big") + descriptors
    length = len(body) + 4
    head = _Writer().bits(8, 0xFC).bits(1, 0).bits(1, 0).bits(2, 3).bits(12, length).done()
    crc = _crc32_mpeg2(head + body)
    return head + body + crc.to_bytes(4, "big")


def _write_splice_time(w: _Writer, pts: Optional[int]):
    if pts is None:
        w.bits(1, 0).bits(7, 0x7F)
    else:
        w.bits(1, 1).bits(6, 0x3F).bits(33, pts & PTS_MASK)


def splice_insert(event_id: int, out_of_network: bool, pts: Optional[int] = None,
                  duration: Optional[float] = None, auto_return: bool = True,
                  unique_program_id: int = 0, avail_num: int = 0, avails_expected: int = 0) -> bytes:
    """A splice_insert. `pts` None means splice immediately."""
    w = _Writer().bits(32, event_id).bits(1, 0).bits(7, 0x7F)
    has_dur = duration is not None and duration > 0
    immediate = pts is None
    w.bits(1, int(out_of_network)).bits(1, 1).bits(1, int(has_dur)).bits(1, int(immediate)).bits(4, 0xF)
    if not immediate:
        _write_splice_time(w, pts)
    if has_dur:
        w.bits(1, int(auto_return)).bits(6, 0x3F).bits(33, round(duration * 90000))
    w.bits(16, unique_program_id).bits(8, avail_num).bits(8, avails_expected)
    return _section(SPLICE_INSERT, w.done())


def segmentation_descriptor(event_id: int, type_id: int, duration: Optional[float] = None,
                            upid_type: int = 0, upid: bytes = b"", segment_num: int = 0,
                            segments_expected: int = 0) -> bytes:
    has_dur = duration is not None and duration > 0
    w = (_Writer().raw(b"CUEI").bits(32, event_id).bits(1, 0).bits(7, 0x7F)
         .bits(1, 1).bits(1, int(has_dur)).bits(1, 1).bits(5, 0x1F))
    if has_dur:
        w.bits(40, round(duration * 90000))
    w.bits(8, upid_type).bits(8, len(upid)).raw(upid)
    w.bits(8, type_id).bits(8, segment_num).bits(8, segments_expected)
    if type_id in _SUB_SEGMENT_TYPES:
        w.bits(8, 0).bits(8, 0)
    body = w.done()
    return bytes([0x02, len(body)]) + body


def time_signal(pts: Optional[int], descriptors: List[bytes]) -> bytes:
    w = _Writer()
    _write_splice_time(w, pts)
    return _section(TIME_SIGNAL, w.done(), b"".join(descriptors))


def b64(section: bytes) -> str:
    return base64.b64encode(section).decode("ascii")


def hexstr(section: bytes) -> str:
    return "0x" + section.hex().upper()


# ---------------------------------------------------------------- in MPEG-TS packets ---
def ts_packets(section: bytes, pid: int, continuity: int = 0) -> List[bytes]:
    """The section as TS packets on `pid` (payload_unit_start, pointer_field 0, 0xFF stuffing)."""
    payload = b"\x00" + section
    packets, cc = [], continuity
    first = True
    while payload:
        chunk, payload = payload[:184], payload[184:]
        head = bytes([0x47, (0x40 if first else 0x00) | ((pid >> 8) & 0x1F), pid & 0xFF, 0x10 | (cc & 0x0F)])
        packets.append(head + chunk + b"\xff" * (184 - len(chunk)))
        cc, first = cc + 1, False
    return packets


def inject_into_segment(path: str, sections: List[bytes], pid: int = 0x1F4, continuity: int = 0) -> int:
    """Put `sections` into a finished TS segment on `pid`, right after its first PMT, and
    declare the PID in the PMT (ts_pmt). Returns the next continuity counter for the PID.
    A file that is not plain MPEG-TS is left alone."""
    import os
    import ts_pmt
    result = ts_pmt.add_scte35_pid(path, pid)
    if result.startswith("skipped") or not sections:
        return continuity
    with open(path, "rb") as f:
        data = f.read()
    pmt_pid, at = None, None
    for i in range(0, len(data) - 187, 188):
        pkt = data[i:i + 188]
        p = ((pkt[1] & 0x1F) << 8) | pkt[2]
        if p == 0 and pmt_pid is None and pkt[1] & 0x40:
            off = 5 + pkt[4] if (pkt[3] >> 4) & 0x3 == 3 else 4
            sec = pkt[off + 1 + pkt[off]:]
            pmt_pid = ((sec[10] & 0x1F) << 8) | sec[11]
        elif pmt_pid is not None and p == pmt_pid:
            at = i + 188
            break
    if at is None:
        return continuity
    packets = []
    for s in sections:
        pk = ts_packets(s, pid, continuity)
        continuity = (continuity + len(pk)) & 0x0F
        packets.extend(pk)
    tmp = f"{path}.scte.tmp"
    with open(tmp, "wb") as f:
        f.write(data[:at] + b"".join(packets) + data[at:])
    os.replace(tmp, path)
    return continuity


class InbandWriter:
    """Segment hook for the live publisher: declares the SCTE-35 PID in every TS segment's
    PMT and writes the break messages the cue engine decided for that segment (info
    ['scte35']) into it. MediaPackage reads ad markers from this in-band data."""

    def __init__(self, pid: int = 0x1F4):
        self.pid = pid
        self._cc = {}
        self.written = 0

    def __call__(self, info: dict) -> None:
        path = info.get("path") or ""
        if not path.endswith(".ts"):
            return
        sections = info.get("scte35") or []
        key = info.get("variant")
        self._cc[key] = inject_into_segment(path, sections, self.pid, self._cc.get(key, 0))
        self.written += len(sections)
