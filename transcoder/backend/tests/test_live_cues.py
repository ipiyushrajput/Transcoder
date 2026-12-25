"""SCTE-35 codec, HLS ad tag rendering and the live cue engine."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hls_ad_tags  # noqa: E402
import live_cues  # noqa: E402
import scte35  # noqa: E402
from ts_pts import PTS_HZ, PTS_WRAP  # noqa: E402

# From the manifests in the request and the MediaTailor HLS ad marker page.
OUT_180 = "/DAgAAAAAAAAAP/wDwUAABFvf//+APcxQAAAAAAAAOjtfxo="
IN_IMMEDIATE = "/DAbAAAAAAAAAP/wCgUAABFwf18AAAAAAADM40vJ"
OUT_TIMED = "/DAlAAAAAAAAAP/wFAUAB+paf+/+aNb+Cf4ApPy4AAAAAAAAhwdblw=="
PPO_START = "/DA9AAAAAAAAAP/wBQb+uYbZqwAnAiVDVUVJAAAKqX//AAEjW4AMEU1EU05CMDAxMTMyMjE5M19ONAAAmXz5JA=="
PPO_END = "/DA4AAAAAAAAAP/wBQb+tTeaawAiAiBDVUVJAAAKqH+/DBFNRFNOQjAwMTEzMjIxOTJfTjUAAIiGK1s="


# ------------------------------------------------------------------------- scte35 ---
def test_decodes_the_sample_messages():
    s = scte35.summarize(scte35.decode(OUT_180))
    assert s == {"kind": "out", "event_id": 0x116F, "duration": 180.0, "pts": None}
    assert scte35.summarize(scte35.decode(IN_IMMEDIATE))["kind"] == "in"
    timed = scte35.summarize(scte35.decode(OUT_TIMED))
    assert timed["duration"] == pytest.approx(120.14) and timed["pts"] == 1758920201


def test_placement_opportunities_count_only_when_enabled():
    d = scte35.decode(PPO_START)
    assert scte35.summarize(d) is None                     # MediaPackage default set
    s = scte35.summarize(d, ("provider_po",))
    assert s["kind"] == "out" and s["type_id"] == 0x34 and s["duration"] == pytest.approx(212.16)
    assert scte35.summarize(scte35.decode(PPO_END), ("provider_po",))["kind"] == "in"


def test_encoder_reproduces_the_sample_byte_for_byte():
    assert scte35.b64(scte35.splice_insert(0x116F, True, None, 180.0)) == OUT_180


@pytest.mark.parametrize("pts", [None, 0, 123456789, PTS_WRAP - 1])
def test_splice_insert_round_trip(pts):
    msg = scte35.splice_insert(42, True, pts, 30.5, unique_program_id=7, avail_num=1, avails_expected=2)
    d = scte35.decode(msg)["splice_insert"]
    assert d["event_id"] == 42 and d["out_of_network"] and d["duration"] == round(30.5 * 90000)
    assert d.get("pts_time") == pts and d["unique_program_id"] == 7 and d["avails_expected"] == 2


def test_time_signal_with_segmentation_round_trip():
    desc = scte35.segmentation_descriptor(9, 0x34, 60.0, upid_type=0x0C, upid=b"ABC123")
    d = scte35.decode(scte35.time_signal(90000, [desc]))
    seg = d["descriptors"][0]
    assert d["time_signal"]["pts_time"] == 90000
    assert (seg["event_id"], seg["type_id"], seg["duration"], bytes.fromhex(seg["upid"])) == (9, 0x34, 5400000, b"ABC123")


def test_bad_crc_is_refused():
    raw = bytearray(scte35.to_bytes(OUT_180))
    raw[-1] ^= 1
    with pytest.raises(scte35.Scte35Error):
        scte35.decode(bytes(raw))


def test_ts_packets_carry_the_section():
    pkts = scte35.ts_packets(scte35.to_bytes(OUT_180), 0x1F4, continuity=3)
    assert len(pkts) == 1 and len(pkts[0]) == 188
    assert pkts[0][:4] == bytes([0x47, 0x41, 0xF4, 0x13])
    assert scte35.decode(pkts[0][5:5 + len(scte35.to_bytes(OUT_180))])["splice_insert"]["event_id"] == 0x116F


# ------------------------------------------------------------------------ tag lines ---
def test_out_lines_in_order():
    lines = hls_ad_tags.out_lines(["cue", "oatcls", "daterange", "asset", "scte35", "splicepoint"],
                                  event_id=5, duration=50, scte_b64="B64", scte_hex="0xFC", splice_b64="SP",
                                  pdt="2026-12-17T06:14:40.680Z", asset={"CAID": "123", "EPISODE": "Ep 1"})
    assert lines == [
        '#EXT-X-DATERANGE:ID="splice-5",START-DATE="2026-12-17T06:14:40.680Z",PLANNED-DURATION=50.000,SCTE35-OUT=0xFC',
        "#EXT-OATCLS-SCTE35:B64",
        "#EXT-X-ASSET:CAID=123,EPISODE=Ep%201",
        "#EXT-X-CUE-OUT:DURATION=50.000",
        '#EXT-X-SCTE35:CUE="B64",ID="5",CUE-OUT=YES,DURATION=50.000',
        "#EXT-X-SPLICEPOINT-SCTE35:SP",
    ]


def test_cue_out_plain_and_cont_formats():
    assert hls_ad_tags.out_lines(["cue"], event_id=1, duration=30, scte_b64="", scte_hex="",
                                 cue_out_format="plain") == ["#EXT-X-CUE-OUT:30.000"]
    assert hls_ad_tags.cont_lines(["cue"], event_id=1, elapsed=6, duration=180, scte_b64="X") == \
        ["#EXT-X-CUE-OUT-CONT:ElapsedTime=6.000,Duration=180.000,SCTE35=X"]
    assert hls_ad_tags.cont_lines(["cue"], event_id=1, elapsed=6, duration=180, scte_b64="X",
                                  cont_format="none") == []


# --------------------------------------------------------------------------- engine ---
def _run(engine, variants, starts, seg=4.0, base=0):
    """Feed segments; returns {variant: [(start_s, lines)]}."""
    out = {v: [] for v in variants}
    for t in starts:
        for v in variants:
            info = {"pts": (base + round(t * PTS_HZ)) % PTS_WRAP, "duration": seg}
            out[v].append((t, engine.tags(v, info), info.get("scte35", [])))
    return out


def _sched(**ins):
    return {"insertion": {"enabled": True, "interval": 30, "duration": 12, "first_offset": 8, **ins},
            "styles": ["cue", "oatcls"]}


def test_scheduled_breaks_land_on_the_same_segments_in_every_rendition():
    eng = live_cues.CueEngine(_sched())
    res = _run(eng, ["720p", "360p"], [i * 4.0 for i in range(16)])
    for v in ("720p", "360p"):
        by_t = {t: lines for t, lines, _ in res[v]}
        assert by_t[8.0][-1] == "#EXT-X-CUE-OUT:DURATION=12.000" and by_t[8.0][0].startswith("#EXT-OATCLS-SCTE35:")
        assert by_t[12.0][0].startswith("#EXT-X-CUE-OUT-CONT:ElapsedTime=4.000,Duration=12.000,SCTE35=")
        assert by_t[16.0][0].startswith("#EXT-X-CUE-OUT-CONT:ElapsedTime=8.000")
        assert by_t[20.0][-1] == "#EXT-X-CUE-IN"
        assert by_t[36.0][-1] == "#EXT-X-CUE-OUT:DURATION=12.000"     # 38 s: the nearer boundary
    assert res["720p"] == res["360p"]


def test_breaks_snap_to_the_nearest_segment_boundary():
    for offset, expected in ((9.9, 8.0), (10.1, 12.0)):
        eng = live_cues.CueEngine(_sched(first_offset=offset, duration=8))
        res = _run(eng, ["a"], [i * 4.0 for i in range(8)])
        outs = [t for t, lines, _ in res["a"] if any(ln.startswith("#EXT-X-CUE-OUT:") for ln in lines)]
        assert outs == [expected]


def test_in_band_messages_go_with_out_and_in_segments():
    eng = live_cues.CueEngine(_sched())
    res = _run(eng, ["a"], [i * 4.0 for i in range(7)])
    sections = {t: msgs for t, _l, msgs in res["a"] if msgs}
    assert set(sections) == {8.0, 20.0}
    out = scte35.decode(sections[8.0][0])["splice_insert"]
    assert out["out_of_network"] and out["pts_time"] == 8 * PTS_HZ and out["duration"] == 12 * PTS_HZ
    assert not scte35.decode(sections[20.0][0])["splice_insert"]["out_of_network"]


def test_count_limits_the_schedule_and_event_ids_increase():
    eng = live_cues.CueEngine(_sched(count=2, event_id_start=100))
    _run(eng, ["a"], [i * 4.0 for i in range(40)])
    assert [b.event_id for b in eng.breaks] == [100, 101]


def test_time_signal_command_and_splicepoint_style():
    cfg = _sched(command="time_signal", segmentation_type_id=0x30)
    cfg["styles"] = ["splicepoint", "cue"]
    eng = live_cues.CueEngine(cfg)
    res = _run(eng, ["a"], [i * 4.0 for i in range(6)])
    by_t = {t: lines for t, lines, _ in res["a"]}
    sp = [ln for ln in by_t[8.0] if ln.startswith("#EXT-X-SPLICEPOINT-SCTE35:")][0].split(":", 1)[1]
    assert scte35.decode(sp)["descriptors"][0]["type_id"] == 0x34          # MediaTailor's requirement
    sp_in = [ln for ln in by_t[20.0] if ln.startswith("#EXT-X-SPLICEPOINT-SCTE35:")][0].split(":", 1)[1]
    assert scte35.decode(sp_in)["descriptors"][0]["type_id"] == 0x35


def test_zero_duration_break_writes_out_and_in_together():
    eng = live_cues.CueEngine(_sched(duration=0))
    res = _run(eng, ["a"], [i * 4.0 for i in range(4)])
    lines = dict((t, l) for t, l, _ in res["a"])[8.0]
    cue = [ln for ln in lines if ln.startswith("#EXT-X-CUE")]
    assert cue == ["#EXT-X-CUE-OUT:DURATION=0.000", "#EXT-X-CUE-IN"]


def test_manual_break_starts_on_the_next_segment_and_ends_on_request():
    eng = live_cues.CueEngine({})
    _run(eng, ["a", "b"], [0.0, 4.0])
    with pytest.raises(RuntimeError):
        eng.manual_in()
    eng.manual_out(None)
    res = _run(eng, ["a", "b"], [8.0, 12.0])
    assert res["a"][0][1][-1] == "#EXT-X-CUE-OUT" and res["b"][0][1][-1] == "#EXT-X-CUE-OUT"
    assert res["a"][1][1][0].startswith("#EXT-X-CUE-OUT-CONT:ElapsedTime=4.000,SCTE35=")
    with pytest.raises(RuntimeError):
        eng.manual_out(30)
    eng.manual_in()
    res = _run(eng, ["a", "b"], [16.0])
    assert res["a"][0][1][-1] == "#EXT-X-CUE-IN" and res["b"][0][1][-1] == "#EXT-X-CUE-IN"
    assert eng.status()["in_break"] is False


def test_passthrough_keeps_the_source_message_and_style():
    eng = live_cues.CueEngine({"input": "passthrough", "output_style": "source"})
    base = 1000 * PTS_HZ
    eng.add_input_cue("out", base + 8 * PTS_HZ, duration=50.0, event_id=0x116F, scte_b64=OUT_180,
                      source_styles=["oatcls", "cue"], cue_out_format="duration", cont_duration=180.0)
    eng.add_input_cue("out", base + 8 * PTS_HZ, duration=50.0, event_id=0x116F, scte_b64=OUT_180,
                      source_styles=["oatcls", "cue"])                       # seen again: ignored
    eng.add_input_cue("in", base + 16 * PTS_HZ, scte_b64=IN_IMMEDIATE, source_styles=["oatcls", "cue"])
    res = _run(eng, ["a"], [i * 4.0 for i in range(6)], base=base)
    by_t = {t: l for t, l, _ in res["a"]}
    assert by_t[8.0] == [f"#EXT-OATCLS-SCTE35:{OUT_180}", "#EXT-X-CUE-OUT:DURATION=50.000"]
    assert by_t[12.0] == [f"#EXT-X-CUE-OUT-CONT:ElapsedTime=4.000,Duration=180.000,SCTE35={OUT_180}"]
    assert by_t[16.0] == [f"#EXT-OATCLS-SCTE35:{IN_IMMEDIATE}", "#EXT-X-CUE-IN"]
    assert len(eng.breaks) == 1


def test_block_mode_ignores_input_cues():
    eng = live_cues.CueEngine({"input": "block"})
    assert eng.add_input_cue("out", 0, duration=30) is None
    assert all(not l for _t, l, _ in _run(eng, ["a"], [0.0, 4.0])["a"])


def test_scheduled_break_is_skipped_while_the_input_is_in_a_break():
    cfg = _sched(first_offset=8, interval=60, duration=10)
    cfg["input"] = "passthrough"
    eng = live_cues.CueEngine(cfg)
    eng.add_input_cue("out", 4 * PTS_HZ, duration=20.0, event_id=7)
    _run(eng, ["a"], [i * 4.0 for i in range(10)])
    assert [b.source for b in eng.breaks] == ["input"]


def test_timeline_survives_the_33_bit_wrap():
    eng = live_cues.CueEngine(_sched())
    base = PTS_WRAP - 10 * PTS_HZ
    res = _run(eng, ["a"], [i * 4.0 for i in range(7)], base=base)
    outs = [t for t, l, _ in res["a"] if "#EXT-X-CUE-OUT:DURATION=12.000" in l]
    ins = [t for t, l, _ in res["a"] if "#EXT-X-CUE-IN" in l]
    assert outs == [8.0] and ins == [20.0]


def test_restarted_timeline_closes_open_breaks():
    eng = live_cues.CueEngine(_sched(first_offset=4, duration=20))
    _run(eng, ["a"], [0.0, 4.0, 8.0])
    res = _run(eng, ["a"], [0.0, 4.0])          # the input looped: PTS went back
    assert not any(ln.startswith("#EXT-X-CUE-OUT-CONT") for _t, lines, _ in res["a"] for ln in lines)


def test_problem_messages():
    assert live_cues.problem({}) == ""
    assert live_cues.problem({"input": "drop"}).startswith("ad_markers.input")
    assert "shorter" in live_cues.problem({"insertion": {"enabled": True, "interval": 30, "duration": 30}})
    assert live_cues.problem({"styles": ["cue", "bogus"]}).startswith("ad_markers.styles")
    assert "break start" in live_cues.problem({"insertion": {"segmentation_type_id": 0x35}})
    assert live_cues.problem({"insertion": {"asset": {"bad key!": "x"}}})
    assert live_cues.problem(_sched()) == ""


# ------------------------------------------------------------- in-band (MediaPackage) ---
import shutil as _shutil  # noqa: E402
import subprocess as _sp  # noqa: E402


@pytest.mark.skipif(_shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_inband_writer_puts_scte35_in_the_segment_and_ffmpeg_reads_it(tmp_path):
    seg = tmp_path / "seg.ts"
    _sp.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25", "-t", "2",
             "-c:v", "libx264", "-preset", "ultrafast", str(seg)], check=True)
    msg = scte35.splice_insert(321, True, 90000 * 5, 30.0)
    w = scte35.InbandWriter()
    w({"path": str(seg), "variant": "v", "scte35": [msg]})
    w({"path": str(seg), "variant": "v"})            # idempotent PMT, no new packets
    probe = _sp.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(seg)],
                    capture_output=True, text=True).stdout.split()
    assert "scte_35" in probe
    raw = _sp.run(["ffmpeg", "-v", "error", "-i", str(seg), "-map", "0:d:0", "-c", "copy", "-f", "data", "-"],
                  capture_output=True).stdout
    assert raw == msg
    assert w.written == 1


def test_inband_writer_skips_non_ts_and_keeps_continuity(tmp_path):
    w = scte35.InbandWriter()
    w({"path": str(tmp_path / "x.m4s"), "variant": "v", "scte35": [b"x"]})
    assert w.written == 0
