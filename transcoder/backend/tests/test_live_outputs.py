"""Input validation against real-world origins, and the published live master."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import input_validator  # noqa: E402
import live_master  # noqa: E402

MASTER = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MEDIA:LANGUAGE="en",AUTOSELECT=YES,FORCED=NO,TYPE=SUBTITLES,URI="master/sub_1.m3u8",GROUP-ID="subs",DEFAULT=YES,NAME="English"
#EXT-X-STREAM-INF:CODECS="avc1.640028,mp4a.40.2",RESOLUTION=1920x1080,SUBTITLES="subs",FRAME-RATE=29.97,BANDWIDTH=7875841
master/1.m3u8
#EXT-X-STREAM-INF:CODECS="avc1.4d401f,mp4a.40.2",RESOLUTION=1280x720,SUBTITLES="subs",FRAME-RATE=29.97,BANDWIDTH=4058245
master/2.m3u8
"""


@pytest.fixture()
def origin(monkeypatch):
    """An origin like the reported one: HEAD is always 404, GET works."""
    import requests
    pages, asked = {}, []

    class R:
        def __init__(self, status, body=b""):
            self.status_code, self.body, self.headers = status, body, {}

        def iter_content(self, n):
            for i in range(0, len(self.body), n):
                asked.append("read")
                yield self.body[i:i + n]

        def close(self):
            pass
    monkeypatch.setattr(requests, "head", lambda *a, **k: R(404))
    monkeypatch.setattr(requests, "get", lambda u, **k: asked.append(u) or R(*pages.get(u, (404,))))
    monkeypatch.setattr("safety.check_input_url", lambda *a, **k: None)
    monkeypatch.setattr(input_validator, "run_ffprobe", lambda u: None)
    return pages, asked


def test_an_origin_that_refuses_head_is_valid(origin):
    pages, _ = origin
    pages["https://o/ch/master.m3u8"] = (200, MASTER.encode())
    pages["https://o/ch/master/1.m3u8"] = (200, b"#EXTM3U\n#EXTINF:6,\nhttps://o/abs/seg1.ts\n")
    r = input_validator.validate_input_url("https://o/ch/master.m3u8")
    assert r["valid"] and r["tracks"]["subtitles"] == [{"language": "en", "name": "English", "default": True}]


def test_a_master_whose_top_variant_is_gone_says_so(origin):
    pages, _ = origin
    pages["https://o/ch/master.m3u8"] = (200, MASTER.encode())
    r = input_validator.validate_input_url("https://o/ch/master.m3u8")
    assert not r["valid"] and "top variant" in r["message"] and "404" in r["message"]


def test_a_big_file_is_not_downloaded_to_check_it(origin):
    pages, asked = origin
    pages["https://o/movie.mp4"] = (200, b"\0" * 5_000_000)
    assert input_validator.validate_input_url("https://o/movie.mp4")["valid"]
    assert asked.count("read") == 1


def test_unreachable_input_is_an_answer_not_a_bad_request(origin):
    from flask import Flask
    from routes.live_routes import live_bp
    from routes.vod_routes import vod_bp
    app = Flask(__name__)
    app.register_blueprint(live_bp)
    app.register_blueprint(vod_bp)
    for kind in ("live", "vod"):
        r = app.test_client().post(f"/api/{kind}/validate-input", json={"url": "https://o/none.m3u8"})
        assert r.status_code == 200 and r.get_json()["valid"] is False and "404" in r.get_json()["message"]
        assert app.test_client().post(f"/api/{kind}/validate-input", json={}).status_code == 400


def test_frame_rate_is_added_to_every_variant():
    ffmpeg = ('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS,GROUP-ID="cc",NAME="CC1",INSTREAM-ID="CC1"\n'
              '#EXT-X-STREAM-INF:BANDWIDTH=5640800,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",CLOSED-CAPTIONS="cc"\n'
              'live_1080p.m3u8\n\n#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360\nlive_360p.m3u8\n\n')
    out = live_master.complete(ffmpeg, {"live_1080p.m3u8": 30000 / 1001, "live_360p.m3u8": 12.5}, "English CC")
    infs = [ln for ln in out.splitlines() if ln.startswith("#EXT-X-STREAM-INF")]
    assert infs[0].endswith('CLOSED-CAPTIONS="cc",FRAME-RATE=29.970') and infs[1].endswith(",FRAME-RATE=12.500")
    assert 'NAME="English CC"' in out
    assert live_master.complete(out, {"live_1080p.m3u8": 25.0}).count("FRAME-RATE") == 2      # never twice
