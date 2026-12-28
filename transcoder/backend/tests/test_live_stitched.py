"""Stitched HLS inputs: shows with clocks of their own, breaks cut off the regular grid, and a
subtitle track. Real FFmpeg, from the origin to the published playlists."""
import functools
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hls_ad_tags  # noqa: E402
import live_subtitles as ls  # noqa: E402
import ts_pts  # noqa: E402
from live_cues import CueEngine  # noqa: E402
from live_input_cues import segment_cues  # noqa: E402
from live_timeline import InputTimeline  # noqa: E402
from tests.test_config import env  # noqa: E402,F401

HZ = 90000
SCTE = ("/DBlAAAAAAAAAADAFAUABgAMf+/+yMIXm/4AVVYYAAAAAABAAj5DVUVJAAAAAX/fAABVVhgOKlBST0dSQU1fSUQ9IkZSX1pOYXRp"
        "b25DZW5zb3JlZF9TMDVfRTExX2VuIiIBAW/phbQ=")
F = 1001 / 30000


# ------------------------------------------------------------------------- the clock ---
def test_timeline_follows_joins_and_ffmpegs_offsets():
    t = InputTimeline()
    t.feed_log("[hls @ 0x1] Opening 'https://o/b.ts' for reading")
    t.feed_log("  Duration: N/A, start: 106.000000, bitrate: N/A")
    t.add_segment(1, "https://o/a.ts", 6, False, 7, 100 * HZ)
    t.add_segment(2, "https://o/b.ts", 6, False, 7, 106 * HZ)
    t.add_segment(3, "https://o/c.ts", 6, True, 8, 2 * HZ)
    assert t.segment_out(2) is None                                   # no output yet
    assert t.anchor(10 * HZ)
    assert [t.segment_out(s) for s in (1, 2, 3)] == [4 * HZ, 10 * HZ, 16 * HZ]     # the join is predicted
    t.feed_log("[vist#0:0/h264 @ 0x1] timestamp discontinuity (stream id=0): -1, new offset= 110020000")
    assert t.segment_out(3) == round(16.02 * HZ)                       # and then exact
    assert t.to_output(3, 5 * HZ) == round(19.02 * HZ)
    t.add_segment(4, "https://o/d.ts", 6, False, 8, None)
    t.add_segment(5, "https://o/e.ts", 6, True, 9, 14 * HZ + HZ // 2)  # half a second ahead: FFmpeg leaves it
    assert t.segment_out(5) == round(28.52 * HZ)
    assert t.seq_for(5, 9) == 5 and t.seq_for(905, 8) == 4


def test_timeline_across_the_33_bit_wrap():
    t = InputTimeline()
    top = (1 << 33) - 3 * HZ
    t.feed_log("Opening 'a.ts' for reading")
    t.add_segment(1, "a.ts", 6, False, 0, top)
    t.add_segment(2, "b.ts", 6, False, 0, 3 * HZ)
    t.anchor(1000)
    assert t.segment_out(2) == 1000 + 6 * HZ


# ------------------------------------------------------------------------------ tags ---
def test_tags_are_written_as_the_origin_sent_them():
    origin = [f"#EXT-OATCLS-SCTE35:{SCTE}", '#EXT-X-ASSET:PROGRAM_ID="FR_ZNationCensored_S05_E11_en"',
              "#EXT-X-CUE-OUT:62.139999"]
    ev = segment_cues(origin)[0]
    e = CueEngine({"input": "passthrough"})
    e.add_input_cue("out", 900000, duration=ev["duration"], event_id=ev["event_id"], scte_b64=ev["scte"],
                    source_styles=ev["styles"], cue_out_format=ev["cue_out_format"], asset=ev["asset"], raw_tags=ev["raw"])
    assert e.tags("v", {"pts": 900000, "duration": 4.137466}) == origin
    cont = e.tags("v", {"pts": 900000 + round(4.137455 * HZ), "duration": 6.006})
    assert cont == [f"#EXT-X-CUE-OUT-CONT:ElapsedTime=4.137456,Duration=62.139999,SCTE35={SCTE}"]
    end = 900000 + round(62.14 * HZ)
    e.add_input_cue("in", end, source_styles=["cue"])
    assert e.tags("v", {"pts": end, "duration": 6.006}) == ["#EXT-X-CUE-IN"]
    # The next break may carry the same event id.
    assert e.add_input_cue("out", end + 600 * HZ, duration=30.0, event_id=ev["event_id"], scte_b64=SCTE) is not None


def test_tags_without_input_text_are_unchanged():
    lines = hls_ad_tags.out_lines(["asset", "cue"], event_id=1, duration=30.0, scte_b64="", scte_hex="", asset={"A": 'x"y'})
    assert lines == ["#EXT-X-ASSET:A=x%22y", "#EXT-X-CUE-OUT:DURATION=30.000"]


# ------------------------------------------------------------------------- subtitles ---
def test_webvtt_times_and_the_track_in_the_master():
    zero, cues = ls.parse_vtt("WEBVTT\t#Elemental\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:186006\n\n"
                              "00:19:44.320 --> 00:19:49.000 line:80%\nMate he's\nback\n\nNOTE x\n\n01:00.000 --> 01:02.000\nb\n")
    assert zero == 186006 and cues == [(1184.32, 1189.0, "line:80%", "Mate he's\nback"), (60.0, 62.0, "", "b")]
    m = ls.in_master('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\na.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=2\nb.m3u8\n',
                     {"mode": "input", "language": "en"})
    assert m.count(',SUBTITLES="subs"') == 2 and m.count("#EXT-X-MEDIA:TYPE=SUBTITLES") == 1
    assert 'NAME="English"' in m and 'LANGUAGE="en"' in m and 'URI="live_sub.m3u8"' in m


def test_subtitle_settings_and_track_choice():
    assert ls.problem(None) == "" and ls.problem({"mode": "off"}) == ""
    assert "mode" in ls.problem({"mode": "x"}) and "language" in ls.problem({"mode": "input", "language": "English"})
    tracks = [{"type": "SUBTITLES", "url": u, "language": lang, "default": d}
              for u, lang, d in (("1", "fr", False), ("2", "en-US", False), ("3", "de", True))]
    assert [ls.pick_track(tracks, x)["url"] for x in ("en", "fr", "es")] == ["2", "1", "3"]
    assert ls.pick_track([], "en") is None


class _Never:
    def ready(self, end):
        return False


def test_late_text_never_holds_a_segment_for_long(monkeypatch):
    from live_publisher import Segment
    out, now = {}, [0.0]
    monkeypatch.setattr(ls.time, "monotonic", lambda: now[0])
    t = ls.SubtitleTrack({"mode": "input"}, lambda n, b: out.__setitem__(n, b) or True, out.pop, _Never(), ls.CueStore())
    args = (["#EXTM3U"], [Segment("a.ts", 6.0, [], "#EXTINF:6.0,", 1)], [], {"a.ts": {"pts": 5 * HZ}})
    assert t.follow(*args) is False and not out
    now[0] = 7.0
    assert t.follow(*args) is True and out["sub_en_00001.vtt"].startswith(b"WEBVTT\nX-TIMESTAMP-MAP") and t.out


# ------------------------------------------------------------------ origin to output ---
SHOWS = [("red", 1221.0, 420, [235], [0, 180, 235, 360]), ("green", 2.0667, 300, [], [0, 180]),
         ("blue", 95400.0, 150, [], [0]), ("white", 2.0667, 360, [], [0, 180])]
TAGS = {("red", 235): [f"#EXT-OATCLS-SCTE35:{SCTE}", '#EXT-X-ASSET:PROGRAM_ID="a_b",X="1,2"', "#EXT-X-CUE-OUT:6.172833"],
        ("green", 0): ["#EXT-X-CUE-IN"]}


@pytest.fixture(scope="module")
def origin(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    d = tmp_path_factory.mktemp("origin")

    def stamp(t):
        return f"{int(t // 3600):02d}:{int(t // 60 % 60):02d}:{t % 60:06.3f}"
    video = ["#EXTM3U", "#EXT-X-TARGETDURATION:7", "#EXT-X-MEDIA-SEQUENCE:500", "#EXT-X-DISCONTINUITY-SEQUENCE:40"]
    subs, truth, at = list(video), [], 0
    for i, (colour, clock, n, keys, starts) in enumerate(SHOWS):
        expr = "+".join(["eq(mod(n,60),0)"] + [f"eq(n,{k})" for k in keys])
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color={colour}:s=320x180:r=30000/1001",
                        "-f", "lavfi", "-i", "sine=r=48000", "-t", str(n * F), "-c:v", "libx264", "-preset", "ultrafast",
                        "-force_key_frames", f"expr:{expr}", "-g", "600", "-sc_threshold", "0", "-c:a", "aac",
                        "-output_ts_offset", str(clock), "-muxdelay", "0", "-f", "segment", "-segment_frames",
                        ",".join(map(str, starts[1:])) or "99999", "-segment_format", "mpegts", str(d / f"s{i}_%02d.ts")],
                       check=True)
        cues = [(k * F + 1, k * F + 1.7, f"{colour} {k}") for k in starts]
        if len(starts) > 1:
            cues.append((starts[1] * F - 1, starts[1] * F + 0.8, f"{colour} crossing"))
        truth += [(at * F + a, at * F + b, t) for a, b, t in cues]
        for j, k in enumerate(starts):
            end = (starts + [n])[j + 1]
            for lines in (video, subs):
                lines += ["#EXT-X-DISCONTINUITY"] if i and j == 0 else []
            video += TAGS.get((colour, k), []) + [f"#EXTINF:{(end - k) * F:.3f},", f"/s{i}_{j:02d}.ts"]
            subs += [f"#EXTINF:{(end - k) * F:.3f},", f"/t{i}_{j:02d}.vtt"]
            (d / f"t{i}_{j:02d}.vtt").write_text("WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0\n\n" + "\n".join(
                f"{stamp(a + clock)} --> {stamp(b + clock)}\n{t}\n" for a, b, t in cues if a < end * F and b > k * F))
        at += n
    (d / "v.m3u8").write_text("\n".join(video + ["#EXT-X-ENDLIST", ""]))
    (d / "t.m3u8").write_text("\n".join(subs + ["#EXT-X-ENDLIST", ""]))
    (d / "master.m3u8").write_text(
        '#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="t.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=320x180,SUBTITLES="s"\nv.m3u8\n')

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(d)))
    srv.handle_error = lambda *a: None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", truth
    srv.shutdown()


def _run(env, tmp_path, url, **extra):
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite", INPUT_ALLOW_PRIVATE_HOSTS="true", LOCAL_OUTPUT_ENABLED="true",
        TRANSCODER_OUTPUT_ROOT=str(tmp_path), TRANSCODER_WORK_DIR=str(tmp_path / "work"))
    import live_transcoder as lt
    out, done = tmp_path / "out", threading.Event()
    ladder = [{"name": n, "width": w, "height": h, "resolution": f"{w}x{h}", "framerate": "source",
               "video_bitrate": 200000, "video_codec": "libx264", "video_format": "yuv420p"}
              for n, w, h in (("180p", 320, 180), ("90p", 160, 90))]
    r = lt.start_live_channel(dict({
        "channel_id": f"st-{tmp_path.name}", "name": "stitched", "input_url": url, "input_type": "HLS", "output_type": "HLS",
        "output_destination": "LOCAL", "local_path": str(out), "segment_length": 6, "hls_list_size": 100,
        "preset": "ultrafast", "variants": ladder, "advanced": {"realtime_read": False}}, **extra),
        lambda c, s, p: done.set() if s != "RUNNING" else None)
    if r["success"]:
        assert done.wait(60)
    return r, out


def _picture_changes(out, name):
    lines = (out / f"live_{name}.m3u8").read_text().splitlines()
    data = b"".join((out / x).read_bytes() for x in lines if x.endswith(".ts"))
    raw = subprocess.run(["ffmpeg", "-v", "quiet", "-i", "pipe:0", "-map", "0:v", "-fps_mode", "passthrough", "-vf",
                          "scale=1:1,format=rgb24", "-f", "rawvideo", "-"], input=data, capture_output=True).stdout
    px = [tuple(v // 64 for v in raw[i:i + 3]) for i in range(0, len(raw), 3)]
    return lines, len(px), [i for i in range(1, len(px)) if px[i] != px[i - 1]]


def _shown(out):
    lines = (out / "live_sub.m3u8").read_text().splitlines()
    first = ts_pts.first_pts(str(sorted(out.glob("seg_180p_*.ts"))[0]))
    got = {}
    for v in (x for x in lines if x.endswith(".vtt")):
        zero, cues = ls.parse_vtt((out / v).read_text())
        for a, b, _s, t in cues:
            got.setdefault(t, set()).add((round((zero - first) / HZ + a, 3), round((zero - first) / HZ + b, 3)))
    return lines, got


def test_stitched_channel_keeps_breaks_and_subtitles_in_place(env, tmp_path, origin):
    base, truth = origin
    r, out = _run(env, tmp_path, base + "/master.m3u8", ad_markers={"input": "passthrough"}, subtitles={"mode": "input"})
    assert r["success"], r
    lines, frames, changes = _picture_changes(out, "180p")
    total = sum(s[2] for s in SHOWS)
    assert abs(frames - total) <= 5                       # not hours of repeated frames
    for got, want in zip(changes, (420, 720, 870)):
        assert abs(got - want) <= 4
    # The segment before the break is cut short at it, in every rendition; tags as sent.
    i = lines.index("#EXT-X-CUE-OUT:6.172833")
    assert lines[i - 2:i] == [f"#EXT-OATCLS-SCTE35:{SCTE}", '#EXT-X-ASSET:PROGRAM_ID="a_b",X="1,2"']
    assert [x for x in lines[:i] if x.startswith("#EXTINF")][-1].startswith("#EXTINF:1.835")
    assert lines[i + 1].startswith("#EXTINF:4.17")
    j = lines.index("#EXT-X-CUE-IN")
    before = sum(float(x[8:-1]) for x in lines[:j] if x.startswith("#EXTINF"))
    assert abs(before - 420 * F) < 0.15 and "OATCLS" not in lines[j - 1]
    other = (out / "live_90p.m3u8").read_text()
    assert other.replace("90p", "180p") == "\n".join(lines) + "\n"
    longest = max(float(x[8:-1]) for x in lines if x.startswith("#EXTINF"))
    assert int(longest + 0.5) <= int(re.search(r"TARGETDURATION:(\d+)", "\n".join(lines)).group(1))
    # Subtitles: segment for segment like the video, every line once and at its picture.
    subs, got = _shown(out)
    assert [x for x in subs if x[0] == "#"] == [x for x in lines if x[0] == "#"]
    assert set(got) == {t for *_x, t in truth}
    for a, b, t in truth:
        assert len(got[t]) == 1, (t, got[t])
        (x, y), = got[t]
        assert abs(x - a) < 0.12 and abs(y - b) < 0.12, (t, a, b, x, y)
    master = (out / "live.m3u8").read_text()
    assert master.count("FRAME-RATE=29.970") == 2 and master.count('SUBTITLES="subs"') == 2


def test_subtitles_without_ad_markers_keep_regular_segments(env, tmp_path, origin):
    base, truth = origin
    r, out = _run(env, tmp_path, base + "/master.m3u8", subtitles={"mode": "input"})
    assert r["success"], r
    lines, got = _shown(out)
    assert {x for x in lines if x.startswith("#EXTINF")} >= {"#EXTINF:6.006000,"} and not any("CUE" in x for x in lines)
    assert set(got) == {t for *_x, t in truth} and all(len(v) == 1 for v in got.values())


def test_an_input_without_a_subtitle_track_is_refused(env, tmp_path, origin):
    r, _ = _run(env, tmp_path, origin[0] + "/v.m3u8", subtitles={"mode": "input"})
    assert not r["success"] and "no subtitle track" in r["error"]


def test_an_unreachable_input_is_not_blamed_on_its_subtitles(env, tmp_path, origin):
    r, _ = _run(env, tmp_path, origin[0] + "/gone.m3u8", subtitles={"mode": "input"})
    assert not r["success"] and "could not be read" in r["error"]


def test_command_is_unchanged_without_the_new_options():
    from live_transcoder import build_live_hls_command
    v = [{"name": "360p", "width": 640, "height": 360, "video_bitrate": 1}]
    cmd = " ".join(build_live_hls_command("in.m3u8", "/o", v, 6, "live"))
    assert "-loglevel warning" in cmd and "-hls_time 6 -hls_list_size 6" in cmd
    assert not re.search(r"force_key_frames|nostats|copyts|vcc", cmd)


# --------------------------------------------------------------- captions to subtitles ---
def _pop_on(raw, captions, fps):
    """Add CEA-608 pop-on captions [(on_s, off_s, text)] to an H.264 stream with AUDs."""
    slots = {}

    def put(f, pairs):
        for p in pairs:
            while f in slots:
                f += 1
            slots[f] = p
    for on, off, text in captions:
        b = text.encode() + b"\0" * (len(text) % 2)
        load = [(0x14, 0x20)] * 2 + [(0x14, 0x2E)] * 2 + [(0x14, 0x70)] * 2 + [(b[i], b[i + 1]) for i in range(0, len(b), 2)]
        f = round(on * fps)
        put(f - 1 - len(load), load)
        put(f, [(0x14, 0x2F)] * 2)
        put(round(off * fps), [(0x14, 0x2C)] * 2)

    def odd(x):
        return x | (0 if bin(x).count("1") % 2 else 0x80)
    out, n, pending = bytearray(), 0, False
    for nal in raw.split(b"\0\0\1"):
        nal = nal.rstrip(b"\0")
        if not nal:
            continue
        kind = nal[0] & 31
        pending = pending or kind == 9
        if kind in (1, 5) and pending:
            a, b = slots.get(n, (0, 0))
            n, pending = n + 1, False
            t35 = b"\xb5\x00\x31GA94\x03\x41\xff" + bytes([0xFC, odd(a), odd(b)]) + b"\xff"
            sei, zeros = bytearray(), 0
            for x in bytes([4, len(t35)]) + t35 + b"\x80":
                if zeros >= 2 and x <= 3:
                    sei.append(3)
                    zeros = 0
                sei.append(x)
                zeros = zeros + 1 if x == 0 else 0
            out += b"\0\0\0\1\6" + sei
        out += b"\0\0\0\1" + nal
    return bytes(out)


def test_closed_captions_become_subtitles(env, tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    raw = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25", "-t", "24", "-c:v",
                          "libx264", "-preset", "ultrafast", "-bf", "0", "-x264-params", "aud=1:keyint=50", "-f", "h264", "-"],
                         capture_output=True, check=True).stdout
    caps = [(3, 5, "HELLO WORLD"), (5.5, 7.5, "Crosses the line"), (10, 13, "Third one")]
    (tmp_path / "in.h264").write_bytes(_pop_on(raw, caps, 25))
    subprocess.run(["ffmpeg", "-v", "error", "-r", "25", "-i", str(tmp_path / "in.h264"), "-c", "copy", str(tmp_path / "in.ts")],
                   check=True)
    r, out = _run(env, tmp_path, str(tmp_path / "in.ts"), input_type="FILE", captions={"mode": "off"},
                  subtitles={"mode": "captions", "name": "English"})
    assert r["success"], r
    lines, got = _shown(out)
    for a, b, t in caps:
        (x, y), = got[t]
        assert abs(x - a) < 0.12 and abs(y - b) < 0.12, (t, got[t])
    seg = sorted(out.glob("seg_180p_*.ts"))[0].read_bytes()
    assert b"GA94" not in seg                             # the captions themselves are gone
    assert json.dumps(lines).count(".vtt") == json.dumps((out / "live_180p.m3u8").read_text()).count(".ts")
