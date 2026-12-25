"""Live features: ABR input with separate audio, input preview, ad markers, captions, advanced
options. Pure logic plus command-builder checks; FFmpeg is not started here."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hls_input  # noqa: E402
import live_transcoder as lt  # noqa: E402

MASTER_ALT_AUDIO = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",LANGUAGE="en",DEFAULT=YES,AUTOSELECT=YES,URI="audio/en.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="Hindi",LANGUAGE="hi",DEFAULT=NO,AUTOSELECT=YES,URI="audio/hi.m3u8"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",URI="subs/en.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.4d401e",AUDIO="aac",SUBTITLES="subs"
v360.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,CODECS="avc1.640028",AUDIO="aac",SUBTITLES="subs"
v1080.m3u8
"""

MASTER_MUXED = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="main",DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,AUDIO="aud"
v1080.m3u8
"""

LIVE_MEDIA = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\ns1.ts\n"


def _fetcher(pages):
    def fetch(url, timeout=10):
        for suffix, text in pages.items():
            if url.endswith(suffix):
                return text, url
        raise hls_input.HlsInputError(f"404 {url}")
    return fetch


# --------------------------------------------------------------- ABR input (item 6) ---
def test_top_rung_and_its_separate_audio_rendition_are_both_used():
    res = hls_input.resolve_live_input(
        "https://cdn.example.com/live/master.m3u8", "HLS",
        fetch=_fetcher({"master.m3u8": MASTER_ALT_AUDIO, "v1080.m3u8": LIVE_MEDIA}))
    assert res["url"] == "https://cdn.example.com/live/v1080.m3u8"
    assert res["audio_url"] == "https://cdn.example.com/live/audio/en.m3u8"   # DEFAULT=YES wins
    assert res["audio_rendition"]["language"] == "en"
    assert res["finite"] is False


def test_audio_group_without_uri_means_audio_is_in_the_variant():
    res = hls_input.resolve_live_input(
        "https://cdn.example.com/m.m3u8", "HLS",
        fetch=_fetcher({"m.m3u8": MASTER_MUXED, "v1080.m3u8": LIVE_MEDIA}))
    assert res["audio_url"] is None


def test_audio_rendition_url_goes_through_the_guard():
    def guard(u):
        if "audio" in u:
            raise ValueError("internal host")
    res = hls_input.resolve_live_input(
        "https://cdn.example.com/live/master.m3u8", "HLS",
        fetch=_fetcher({"master.m3u8": MASTER_ALT_AUDIO, "v1080.m3u8": LIVE_MEDIA}), guard=guard)
    assert res.get("refused") and "audio rendition" in res["error"]


def test_frame_rate_breaks_ties_before_bandwidth():
    variants = [
        {"url": "a", "width": 1920, "height": 1080, "frame_rate_num": 25.0, "bandwidth": 9_000_000},
        {"url": "b", "width": 1920, "height": 1080, "frame_rate_num": 50.0, "bandwidth": 8_000_000},
    ]
    assert hls_input.select_best_variant(variants)["url"] == "b"


def test_select_audio_prefers_default_then_autoselect_then_first():
    r = lambda n, d=False, a=False: {"type": "AUDIO", "group_id": "g", "name": n, "default": d,  # noqa: E731
                                     "autoselect": a, "url": f"https://x/{n}.m3u8"}
    assert hls_input.select_audio_rendition([r("a"), r("b", a=True)], "g")["name"] == "b"
    assert hls_input.select_audio_rendition([r("a"), r("b", d=True), r("c", a=True)], "g")["name"] == "b"
    assert hls_input.select_audio_rendition([r("a"), r("b")], "g")["name"] == "a"
    assert hls_input.select_audio_rendition([r("a")], None) is None


# ---------------------------------------------------------- command builder (1 + 6) ---
def _resolved(rungs, has_audio=True):
    return {"rungs": rungs, "audio": {"sample_rate": 48000, "channels": 2}, "deinterlace": False,
            "aspect_mode": "pad", "has_audio": has_audio}


RUNG = {"name": "720p", "width": 1280, "height": 720, "video_codec": "libx264", "video_bitrate": 3000000,
        "gop_frames": 50, "fps": 25, "pix_fmt": "yuv420p", "color_range": "tv", "audio_codec": "aac",
        "audio_bitrate": 128000, "resolution": "1280x720"}


def test_separate_audio_is_a_second_input_and_feeds_the_audio_split():
    cmd = lt.build_live_hls_command("https://x/v.m3u8", "/tmp/o", [RUNG], 4, "live",
                                    resolved=_resolved([RUNG], has_audio=False),
                                    audio_url="https://x/a.m3u8")
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == ["https://x/v.m3u8", "https://x/a.m3u8"]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "[1:a]asplit=1" in graph and "[0:a]" not in graph
    assert "-map" in cmd and "[a0out]" in cmd


def test_looping_input_loops_the_audio_rendition_too():
    cmd = lt.build_live_hls_command("v.m3u8", "/tmp/o", [RUNG], 4, "live", resolved=_resolved([RUNG]),
                                    audio_url="a.m3u8", loop_input=True)
    assert cmd.count("-stream_loop") == 2


def test_preview_branches_off_the_input_before_deinterlace():
    res = dict(_resolved([RUNG]), deinterlace=True)
    cmd = lt.build_live_hls_command("in.ts", "/tmp/o", [RUNG], 4, "live", resolved=res,
                                    preview_path="/tmp/w/preview.jpg")
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert graph.startswith("[0:v]split=2[vin][vprev]")
    assert "[vin]yadif" in graph or "[vin]bwdif" in graph or "[vin]" in graph
    assert "[vprev]fps=1/2,scale=-2:270" in graph
    tail = cmd[cmd.index("[vprevout]") - 1:]
    assert tail[:2] == ["-map", "[vprevout]"]
    assert tail[-1] == "/tmp/w/preview.jpg"
    assert "-update" in tail and "-atomic_writing" in tail
    # The preview is its own output after the HLS one: the playlist stays where it was.
    assert cmd.index("/tmp/o/live_%v.m3u8") < cmd.index("/tmp/w/preview.jpg")


def test_preview_without_resolved_ladder_uses_one_split():
    v = {"width": 640, "height": 360, "video_codec": "libx264"}
    cmd = lt.build_live_hls_command("in.mp4", "/tmp/o", [v], 4, "live", preview_path="/tmp/p.jpg")
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert graph.startswith("[0:v]split=2[v0][vprev]")


def test_mediapackage_output_keeps_the_preview():
    cmd = lt.build_live_hls_command("in.ts", "/tmp/o", [RUNG], 4, "live", resolved=_resolved([RUNG]),
                                    remote={"base": "https://mp/in/v2/a/b", "stem": "channel"},
                                    preview_path="/tmp/p.jpg")
    assert cmd[-1] == "/tmp/p.jpg"


def test_rtmp_restream_decodes_only_for_the_preview():
    cmd = lt.build_live_rtmp_passthrough_command("srt://in", "rtmp://out/app/key", preview_path="/tmp/p.jpg")
    assert cmd[cmd.index("-c") + 1] == "copy"
    assert cmd.index("rtmp://out/app/key") < cmd.index("/tmp/p.jpg")
    assert "[0:v]fps=1/2" in cmd[cmd.index("-filter_complex") + 1]


def test_preview_filter_clamps_its_inputs():
    assert lt.preview_filter("[a]", "[b]", 271, 0.1) == "[a]fps=1/0.5,scale=-2:270:flags=fast_bilinear,format=yuvj420p[b]"


# --------------------------------------------------------------- preview endpoint (1) ---
@pytest.fixture()
def live_client(monkeypatch, tmp_path):
    from flask import Flask
    import routes.live_routes as lr
    app = Flask(__name__)
    app.register_blueprint(lr.live_bp)
    return app.test_client(), lr


def test_preview_endpoint_serves_the_latest_frame_uncached(live_client, monkeypatch, tmp_path):
    client, lr = live_client
    jpg = tmp_path / "preview.jpg"
    jpg.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    monkeypatch.setattr(lr, "get_live_preview", lambda cid: {"path": str(jpg), "age": 1.24})
    r = client.get("/api/live/abc/preview.jpg")
    assert r.status_code == 200 and r.mimetype == "image/jpeg"
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["X-Preview-Age"] == "1.2"
    assert r.data.startswith(b"\xff\xd8")


def test_preview_endpoint_404_when_not_running(live_client, monkeypatch):
    client, lr = live_client
    monkeypatch.setattr(lr, "get_live_preview", lambda cid: None)
    assert client.get("/api/live/nope/preview.jpg").status_code == 404


def test_get_live_preview_reports_age(tmp_path, monkeypatch):
    jpg = tmp_path / "preview.jpg"
    jpg.write_bytes(b"x")
    monkeypatch.setitem(lt._live_channels, "cid", {"preview_path": str(jpg)})
    info = lt.get_live_preview("cid")
    assert info["path"] == str(jpg) and 0 <= info["age"] < 5
    assert lt.get_live_preview("missing") is None


# ------------------------------------------------------------ ad markers: API (3 + 4) ---
def test_manual_cue_endpoint(live_client, monkeypatch):
    client, lr = live_client
    calls = []

    def fake(cid, action, duration=None):
        calls.append((cid, action, duration))
        return {"success": True, "message": "ok", "event_id": 5}
    monkeypatch.setattr(lr, "live_cue", fake)
    assert client.post("/api/live/c1/cue", json={"action": "out", "duration": 30}).status_code == 200
    assert client.post("/api/live/c1/cue", json={"action": "in"}).status_code == 200
    assert calls == [("c1", "out", 30.0), ("c1", "in", None)]
    assert client.post("/api/live/c1/cue", json={"action": "out", "duration": 99999}).status_code == 400


def test_live_cue_reports_state_errors(monkeypatch):
    import live_cues
    eng = live_cues.CueEngine({})
    monkeypatch.setitem(lt._live_channels, "cue1", {"cues": eng, "channel_config": {"name": "x"}})
    r = lt.live_cue("cue1", "out", 30)
    assert not r["success"] and r["code"] == 409                 # no output yet
    eng.tags("a", {"pts": 0, "duration": 4.0})
    assert lt.live_cue("cue1", "out", 30)["success"]
    assert lt.live_cue("cue1", "out", 30)["code"] == 409          # already in a break
    assert lt.live_cue("missing", "in")["code"] == 404


def test_start_refuses_bad_ad_marker_settings(monkeypatch):
    import routes.live_routes as lr
    payload = {"name": "x", "input_url": "https://cdn.example.com/a.m3u8", "input_type": "HLS",
               "output_type": "HLS", "output_destination": "S3", "s3_bucket": "b",
               "variants": [{"width": 640, "height": 360, "video_codec": "libx264", "video_bitrate": 800000,
                             "framerate": "25", "gop": 50, "audio_codec": "aac", "audio_bitrate": 96000}],
               "ad_markers": {"insertion": {"enabled": True, "interval": 20, "duration": 25}}}
    monkeypatch.setattr(lr, "check_job_urls", lambda d: None)
    monkeypatch.setattr(lr, "check_s3_destination", lambda d: None)
    monkeypatch.setattr(lr, "ensure_free_space", lambda: None)
    import dataclasses
    settings = dataclasses.replace(lr.get_settings(), allowed_live_destinations=["S3"])
    monkeypatch.setattr(lr, "get_settings", lambda: settings)
    err, code = lr._validate_channel_request(dict(payload))
    assert code == 400 and "shorter" in err
    payload["ad_markers"]["insertion"]["duration"] = 10
    assert lr._validate_channel_request(dict(payload)) == (None, None)
