"""First presentation timestamp of an MPEG-TS segment, read straight from its packets.

The live publisher uses it to place ad markers: with -copyts the output keeps the input's
timestamps, so an input cue at PTS X belongs to the output segment whose first PTS is the
nearest at or after X. Only the start of the file is read (PAT, PMT, the first PES with a PTS
on the video PID, else on any PID), so this is cheap on every segment.
"""
from typing import Optional

TS = 188
PTS_WRAP = 1 << 33
PTS_HZ = 90000
PTS_MASK = PTS_WRAP - 1
_VIDEO_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24, 0x42, 0xEA}


def _pid(p: bytes) -> int:
    return ((p[1] & 0x1F) << 8) | p[2]


def _payload(p: bytes) -> Optional[bytes]:
    afc = (p[3] >> 4) & 0x3
    if afc in (0, 2):
        return None
    start = 4
    if afc == 3:
        start = 5 + p[4]
    return p[start:] if start < TS else None


def _section(payload: bytes) -> bytes:
    pointer = payload[0]
    return payload[1 + pointer:]


def _pes_pts(payload: bytes) -> Optional[int]:
    if len(payload) < 14 or payload[:3] != b"\x00\x00\x01":
        return None
    flags = payload[7]
    if not flags & 0x80:
        return None
    b = payload[9:14]
    return (((b[0] >> 1) & 0x07) << 30) | (b[1] << 22) | ((b[2] >> 1) << 15) | (b[3] << 7) | (b[4] >> 1)


def first_pts(path: str, max_bytes: int = 512 * 1024) -> Optional[int]:
    """The first PTS (90 kHz ticks) of the video stream in a TS file, or of any stream when
    there is no video; None when the file is not MPEG-TS or has none in its first part."""
    try:
        with open(path, "rb") as f:
            data = f.read(max_bytes)
    except OSError:
        return None
    return first_pts_bytes(data)


def first_pts_bytes(data: bytes) -> Optional[int]:
    if len(data) < TS or data[0] != 0x47:
        return None
    pmt_pid, video_pid, any_pts = None, None, None
    for off in range(0, len(data) - TS + 1, TS):
        p = data[off:off + TS]
        if p[0] != 0x47:
            return any_pts
        pid, pusi = _pid(p), bool(p[1] & 0x40)
        payload = _payload(p)
        if payload is None or not pusi:
            continue
        if pid == 0 and pmt_pid is None:
            sec = _section(payload)
            if len(sec) >= 12:
                pmt_pid = ((sec[10] & 0x1F) << 8) | sec[11]
        elif pid == pmt_pid and video_pid is None:
            sec = _section(payload)
            if len(sec) < 12:
                continue
            length = ((sec[1] & 0x0F) << 8) | sec[2]
            info_len = ((sec[10] & 0x0F) << 8) | sec[11]
            i, end = 12 + info_len, min(3 + length - 4, len(sec))
            while i + 5 <= end:
                stype, epid = sec[i], ((sec[i + 1] & 0x1F) << 8) | sec[i + 2]
                es_len = ((sec[i + 3] & 0x0F) << 8) | sec[i + 4]
                if stype in _VIDEO_TYPES:
                    video_pid = epid
                    break
                i += 5 + es_len
        else:
            pts = _pes_pts(payload)
            if pts is None:
                continue
            if video_pid is not None and pid == video_pid:
                return pts
            if any_pts is None:
                any_pts = pts
    return any_pts


def pts_diff(a: int, b: int) -> int:
    """a - b in ticks, across the 33-bit wrap (the shortest way round)."""
    d = (a - b) % PTS_WRAP
    return d - PTS_WRAP if d > PTS_WRAP // 2 else d
