"""Input ad markers (passthrough): manifest tags, in-band SCTE-35, and the FFmpeg wiring."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import live_cues  # noqa: E402
import live_input_cues as lic  # noqa: E402
import live_transcoder as lt  # noqa: E402
import scte35  # noqa: E402
from ts_pts import PTS_HZ  # noqa: E402

OUT_180 = "/DAgAAAAAAAAAP/wDwUAABFvf//+APcxQAAAAAAAAOjtfxo="
IN_IMMEDIATE = "/DAbAAAAAAAAAP/wCgUAABFwf18AAAAAAADM40vJ"
OUT_TIMED = "/DAlAAAAAAAAAP/wFAUAB+paf+/+aNb+Cf4ApPy4AAAAAAAAhwdblw=="

# The first manifest from the request (a full break).
SAMPLE_1 = f"""#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-VERSION:3
#EXT-X-MEDIA-SEQUENCE:464917
#EXT-X-PROGRAM-DATE-TIME:2026-12-17T06:14:40.680Z
#EXT-OATCLS-SCTE35:{OUT_180}
#EXT-X-CUE-OUT:DURATION=50.000
#EXTINF:6.000,
2026/12/17/06/14/40-06000.ts
#EXT-X-CUE-OUT-CONT:ElapsedTime=6.000,Duration=180.000,SCTE35={OUT_180}
#EXTINF:6.000,
2026/12/17/06/14/46-06000.ts
#EXT-X-CUE-OUT-CONT:ElapsedTime=12.000,Duration=180.000,SCTE35={OUT_180}
#EXTINF:6.000,
2026/12/17/06/14/52-06000.ts
#EXT-X-CUE-OUT-CONT:ElapsedTime=48.000,Duration=180.000,SCTE35={OUT_180}
#EXTINF:2.180,
2026/12/17/06/15/28-02180.ts
#EXT-OATCLS-SCTE35:{IN_IMMEDIATE}
#EXT-X-CUE-IN
#EXTINF:6.000,
2026/12/17/06/15/30-06000.ts
"""

# The second manifest: the player joins in the middle of a break (CONT only).
SAMPLE_2 = f"""#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:1310097
#EXT-X-CUE-OUT-CONT:ElapsedTime=12.012000,Duration=120.139999,SCTE35={OUT_TIMED}
#EXTINF:6.006000,
#EXT-X-PROGRAM-DATE-TIME:2026-12-17T12:38:10.804+00:00
seg_1310097.ts
#EXT-X-CUE-OUT-CONT:ElapsedTime=18.018000,Duration=120.139999,SCTE35={OUT_TIMED}
#EXTINF:6.006000,
seg_1310098.ts
"""


def _pts_bytes(pts):
    """A minimal TS start: PAT, PMT (H.264 on 0x100), a PES with `pts`."""
    def pkt(pid, payload, pusi=True):
        head = bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, 0x10])
        return head + payload + b"\xff" * (184 - len(payload))
    pat = b"\x00" + bytes([0x00, 0xB0, 0x0D, 0, 1, 0xC1, 0, 0, 0, 1, 0xF0, 0x00]) + b"\0\0\0\0"
    pmt = b"\x00" + bytes([0x02, 0xB0, 0x12, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0, 0x1B, 0xE1, 0x00, 0xF0, 0]) + b"\0\0\0\0"
    p = pts
    pes = bytes([0, 0, 1, 0xE0, 0, 0, 0x80, 0x80, 5,
                 0x21 | ((p >> 29) & 0x0E), (p >> 22) & 0xFF, 0x01 | ((p >> 14) & 0xFE), (p >> 7) & 0xFF,
                 0x01 | ((p << 1) & 0xFE)])
    return pkt(0, pat) + pkt(0x1000, pmt) + pkt(0x100, pes)


def test_segment_cues_reads_the_first_sample():
    segs, target = lic.parse_media_segments(SAMPLE_1)
    assert target == 6.0 and segs[0][0] == 464917
    first = lic.segment_cues(segs[0][3])
    assert first == [{"kind": "out", "duration": 50.0, "cue_out_format": "duration", "event_id": 0x116F,
                      "scte": OUT_180, "styles": ["cue", "oatcls"], "asset": {}, "raw": {"duration": "50.000"}}]
    assert lic.segment_cues(segs[1][3])[0]["kind"] == "cont"
    last = lic.segment_cues(segs[-1][3])
    assert last == [{"kind": "in", "scte": IN_IMMEDIATE, "styles": ["cue", "oatcls"]}]


def test_segment_cues_other_tag_families():
    hexmsg = scte35.hexstr(scte35.splice_insert(0x6FFFFFF0, True, 5400000, 60.0))
    dr = lic.segment_cues(['#EXT-X-DATERANGE:ID="splice-6FFFFFF0",START-DATE="2019-01T00:15:00Z",'
                           f'DURATION=60.000,SCTE35-OUT={hexmsg}'])
    assert dr[0]["kind"] == "out" and dr[0]["duration"] == 60.0 and dr[0]["styles"] == ["daterange"]
    sc = lic.segment_cues([f'#EXT-X-SCTE35:CUE="{OUT_180}",CUE-OUT=YES'])
    assert sc[0]["kind"] == "out" and sc[0]["duration"] == 180.0 and sc[0]["event_id"] == 0x116F
    plain = lic.segment_cues(["#EXT-X-CUE-OUT:30.000"])
    assert plain[0]["duration"] == 30.0 and plain[0]["cue_out_format"] == "plain"
    bare = lic.segment_cues(["#EXT-X-CUE-OUT"])
    assert bare[0]["duration"] is None
    sp = lic.segment_cues(["#EXT-X-SPLICEPOINT-SCTE35:/DA9AAAAAAAAAP/wBQb+uYbZqwAnAiVDVUVJAAAKqX//AAEjW4AMEU1EU05CMDAxMTMyMjE5M19ONAAAmXz5JA=="])
    assert sp[0]["kind"] == "out" and sp[0]["styles"] == ["splicepoint"]
    asset = lic.segment_cues(["#EXT-X-ASSET:CAID=12345678,GENRE=CV", "#EXT-X-CUE-OUT:DURATION=30"])
    assert asset[0]["asset"] == {"CAID": "12345678", "GENRE": "CV"} and "asset" in asset[0]["styles"]


def test_messages_that_are_not_ad_triggers_are_ignored():
    ppo = "/DA9AAAAAAAAAP/wBQb+uYbZqwAnAiVDVUVJAAAKqX//AAEjW4AMEU1EU05CMDAxMTMyMjE5M19ONAAAmXz5JA=="
    assert lic.segment_cues([f"#EXT-OATCLS-SCTE35:{ppo}", "#EXT-X-CUE-OUT:DURATION=30"]) == []
    assert lic.segment_cues([f"#EXT-OATCLS-SCTE35:{ppo}", "#EXT-X-CUE-OUT:DURATION=30"],
                            ("provider_po",))[0]["kind"] == "out"


def _watcher(engine, pages, heads):
    w = lic.ManifestCueWatcher("https://origin.example.com/live/index.m3u8", engine,
                               fetch_text=lambda u: pages.pop(0) if len(pages) > 1 else pages[0],
                               fetch_head=lambda u: heads[u.rsplit("/", 1)[-1]], log=lambda m: None)
    return w


def test_watcher_feeds_the_engine_with_segment_times():
    eng = live_cues.CueEngine({"input": "passthrough"})
    base = 900_000_000
    segs, _ = lic.parse_media_segments(SAMPLE_1)
    heads, t = {}, 0.0
    for _seq, uri, dur, _tags in segs:
        heads[uri.rsplit("/", 1)[-1]] = _pts_bytes(base + round(t * PTS_HZ))
        t += dur
    w = _watcher(eng, [SAMPLE_1], heads)
    w.poll_once()
    assert len(eng.breaks) == 1
    b = eng.breaks[0]
    assert b.out_pts == base and b.duration == 50.0 and b.event_id == 0x116F
    assert b.in_pts == base + round(20.18 * PTS_HZ)
    assert b.styles == ["cue", "oatcls"] and scte35.b64(b.scte_out) == OUT_180
    w.poll_once()                                       # same window again: nothing new
    assert len(eng.breaks) == 1


def test_watcher_joins_a_break_in_progress():
    eng = live_cues.CueEngine({"input": "passthrough"})
    base = 1_000_000_000
    heads = {"seg_1310097.ts": _pts_bytes(base), "seg_1310098.ts": _pts_bytes(base + round(6.006 * PTS_HZ))}
    _watcher(eng, [SAMPLE_2], heads).poll_once()
    b = eng.breaks[0]
    assert b.out_pts == base - round(12.012 * PTS_HZ)
    assert b.duration == 120.139999 and b.source == "input"


def test_watcher_estimates_time_when_a_segment_cannot_be_read():
    eng = live_cues.CueEngine({"input": "passthrough"})
    segs, _ = lic.parse_media_segments(SAMPLE_1)
    heads = {segs[0][1].rsplit("/", 1)[-1]: _pts_bytes(5000)}

    def head(u):
        name = u.rsplit("/", 1)[-1]
        if name not in heads:
            raise IOError("403")
        return heads[name]
    w = lic.ManifestCueWatcher("https://o/x/index.m3u8", eng, fetch_text=lambda u: SAMPLE_1,
                               fetch_head=head, log=lambda m: None)
    w.poll_once()
    assert eng.breaks[0].in_pts == 5000 + round(20.18 * PTS_HZ)


def test_block_mode_engine_ignores_the_watcher():
    eng = live_cues.CueEngine({"input": "block"})
    _watcher(eng, [SAMPLE_1], {u: _pts_bytes(0) for u in ("x",)} | {
        s[1].rsplit("/", 1)[-1]: _pts_bytes(0) for s in lic.parse_media_segments(SAMPLE_1)[0]}).poll_once()
    assert eng.breaks == []


def test_inband_reader_parses_a_stream_of_sections(tmp_path):
    eng = live_cues.CueEngine({"input": "passthrough"})
    r = lic.InbandCueReader(str(tmp_path / "s.fifo"), eng, log=lambda m: None)
    try:
        a = scte35.splice_insert(9, True, 90000 * 100, 30.0)
        b = scte35.splice_insert(9, False, 90000 * 130, None)
        noise = scte35.time_signal(5, [scte35.segmentation_descriptor(1, 0x10)])     # program start
        rest = r.feed(b"\x00\x01" + a + noise + b[:7])
        assert rest == b[:7]
        r.feed(rest + b[7:])
        assert len(eng.breaks) == 1
        br = eng.breaks[0]
        assert br.out_pts == 90000 * 100 and br.in_pts == 90000 * 130 and br.duration == 30.0
    finally:
        r.stop()


def test_builder_keeps_input_time_and_writes_the_scte35_stream():
    rung = {"name": "720p", "width": 1280, "height": 720, "video_codec": "libx264", "video_bitrate": 3000000,
            "gop_frames": 50, "fps": 25, "pix_fmt": "yuv420p", "color_range": "tv", "audio_codec": "aac",
            "audio_bitrate": 128000, "resolution": "1280x720"}
    res = {"rungs": [rung], "audio": {}, "deinterlace": False, "aspect_mode": "pad", "has_audio": True}
    cmd = lt.build_live_hls_command("srt://in:9000", "/tmp/o", [rung], 4, "live", resolved=res,
                                    copy_ts=True, scte35_out="/tmp/w/scte35.fifo")
    assert cmd.index("-copyts") < cmd.index("-i")
    hls = cmd.index("hls")
    assert cmd[cmd.index("-muxdelay") + 1] == "0" and cmd.index("-muxdelay") < hls
    assert cmd[-8:] == ["-map", "0:d:0", "-c:d", "copy", "-f", "data", "/tmp/w/scte35.fifo"][-8:] or \
        cmd[-7:] == ["-map", "0:d:0", "-c:d", "copy", "-f", "data", "/tmp/w/scte35.fifo"]
    plain = lt.build_live_hls_command("srt://in:9000", "/tmp/o", [rung], 4, "live", resolved=res)
    assert "-copyts" not in plain and "-muxdelay" not in plain


def test_which_inputs_carry_in_band_scte35():
    assert lt._carries_ts("srt://h:9000?mode=caller", "SRT")
    assert lt._carries_ts("udp://239.1.1.1:5000", "UDP")
    assert lt._carries_ts("https://h/feed.ts", "FILE")
    assert not lt._carries_ts("rtmp://h/app/key", "RTMP")
    assert not lt._carries_ts("https://h/live.m3u8", "HLS")
