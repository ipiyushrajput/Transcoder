"""Embedded CEA-608/708 captions on live channels: settings, command, and a real FFmpeg run."""
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import live_captions  # noqa: E402
import live_transcoder as lt  # noqa: E402

RUNG = {"name": "360p", "width": 640, "height": 360, "video_codec": "libx264", "video_bitrate": 600000,
        "gop_frames": 50, "fps": 25, "pix_fmt": "yuv420p", "color_range": "tv", "audio_codec": "aac",
        "audio_bitrate": 96000, "resolution": "640x360"}


def _res(rungs, captions):
    return {"rungs": rungs, "audio": {}, "deinterlace": False, "aspect_mode": "pad", "has_audio": False,
            "captions": captions}


def test_settings():
    assert live_captions.problem({}) == ""
    assert live_captions.problem({"mode": "passthrough", "channel": "CC3", "language": "es"}) == ""
    assert live_captions.problem({"mode": "loud"})
    assert live_captions.problem({"channel": "CC9"})
    assert live_captions.problem({"language": "english"})
    assert live_captions.plan({"mode": "auto"}, True)["signal"] is True
    assert live_captions.plan({"mode": "auto"}, False)["signal"] is False
    assert live_captions.plan({"mode": "auto"}, None)["keep"] is True
    off = live_captions.plan({"mode": "off"}, True)
    assert off["keep"] is False and off["signal"] is False
    assert live_captions.cc_stream_map(live_captions.plan({"mode": "passthrough", "name": "English CC"}, None)) == \
        "ccgroup:cc,instreamid:CC1,language:en"
    master = '#EXTM3U\n#EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS,GROUP-ID="cc",NAME="CC1",LANGUAGE="en",INSTREAM-ID="CC1"\nv.m3u8\n'
    assert 'NAME="English CC"' in live_captions.name_in_master(master, "English CC")
    assert live_captions.name_in_master(master, "") == master
    assert live_captions.plan({"mode": "auto"}, False)["repack"] is False


def test_command_for_passthrough_and_off():
    plan = live_captions.plan({"mode": "passthrough"}, None)
    cmd = lt.build_live_hls_command("in.ts", "/tmp/o", [RUNG], 4, "live", resolved=_res([RUNG], plan), captions=plan)
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert ",ccrepack[v0out]" in graph
    assert cmd[cmd.index("-a53cc:v:0") + 1] == "1"
    assert "ccgroup:cc" in cmd[cmd.index("-var_stream_map") + 1]
    assert cmd[cmd.index("-cc_stream_map") + 1].startswith("ccgroup:cc,instreamid:CC1")
    off = live_captions.plan({"mode": "off"}, None)
    cmd = lt.build_live_hls_command("in.ts", "/tmp/o", [RUNG], 4, "live", resolved=_res([RUNG], off), captions=off)
    assert cmd[cmd.index("-a53cc:v:0") + 1] == "0" and "-cc_stream_map" not in cmd
    assert "ccrepack" not in cmd[cmd.index("-filter_complex") + 1]


def _add_608(raw: bytes) -> bytes:
    """Insert an A/53 SEI with two 608 bytes before the first slice of each access unit."""
    def sei(n):
        cc = bytes([0xFC, 0xC8, 0xC5, 0xFD, 0x80, 0x80])          # "HE" with odd parity
        t35 = bytes([0xB5, 0x00, 0x31]) + b"GA94" + bytes([0x03, 0x42, 0xFF]) + cc + b"\xff"
        return b"\x00\x00\x00\x01\x06" + bytes([4, len(t35)]) + t35 + b"\x80"
    parts = [x.rstrip(b"\x00") for x in raw.split(b"\x00\x00\x01")]
    out, pending, n = bytearray(), False, 0
    for p in parts:
        if not p:
            continue
        t = p[0] & 0x1F
        if t == 9:
            pending = True
        if t in (1, 5) and pending:
            out += sei(n)
            n, pending = n + 1, False
        out += b"\x00\x00\x00\x01" + p
    return bytes(out)


def _a53_frames(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-read_intervals", "%+#20",
                        "-show_entries", "frame=side_data_list:side_data=side_data_type", "-of", "json", path], capture_output=True, text=True)
    return r.stdout.count("Closed Captions")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize("mode", ["passthrough", "off"])
def test_real_run_keeps_or_drops_captions(tmp_path, mode, monkeypatch):
    raw = tmp_path / "raw.h264"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30000/1001", "-t", "4",
                    "-c:v", "libx264", "-preset", "ultrafast", "-x264-params", "aud=1", "-bsf:v", "h264_mp4toannexb",
                    "-f", "h264", str(raw)], check=True)
    cc = tmp_path / "cc.h264"
    cc.write_bytes(_add_608(raw.read_bytes()))
    src = tmp_path / "cc.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-r", "30000/1001", "-i", str(cc), "-c:v", "libx264", "-preset",
                    "ultrafast", str(src)], check=True)
    assert _a53_frames(str(src)) > 0
    import media
    assert media.detect_closed_captions(str(src)) is True
    out = tmp_path / "out"
    out.mkdir()
    plan = live_captions.plan({"mode": mode, "name": "English CC"}, True)
    rung = dict(RUNG, width=320, height=180, fps=25, resolution="320x180")      # 29.97 -> 25 fps
    cmd = lt.build_live_hls_command(str(src), str(out), [rung], 2, "live", resolved=_res([rung], plan), captions=plan)
    cmd.remove("-re")
    subprocess.run(cmd, check=True, timeout=120)
    seg = sorted(out.glob("seg_*.ts"))[0]
    master = (out / "live.m3u8").read_text()
    if mode == "passthrough":
        assert _a53_frames(str(seg)) > 0
        assert 'TYPE=CLOSED-CAPTIONS' in master and 'CLOSED-CAPTIONS="cc"' in master
    else:
        assert _a53_frames(str(seg)) == 0
        assert "CLOSED-CAPTIONS" not in master
