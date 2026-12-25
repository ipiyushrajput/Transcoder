"""Advanced configuration: schema, validation, and that the defaults change nothing."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import advanced_options as ao  # noqa: E402
import live_transcoder as lt  # noqa: E402
import vod_transcoder as vt  # noqa: E402
from tests.test_live_features import RUNG, _resolved  # noqa: E402


def test_schema_per_kind_and_defaults():
    vod = {e["key"]: e for e in ao.schema("vod")}
    live = {e["key"]: e for e in ao.schema("live")}
    assert vod["rc_lookahead"]["default"] == 32 and live["rc_lookahead"]["default"] == 16
    assert vod["bframes"]["default"] == 3 and live["bframes"]["default"] == 2
    assert "live_start_index" in live and "live_start_index" not in vod
    assert "hls_segment_type" not in vod


def test_validation():
    assert ao.problem({}, "vod") == ""
    assert ao.problem({"bframes": 4, "tune": "film", "open_gop": True}, "vod") == ""
    assert "0 to 16" in ao.problem({"bframes": 40}, "live")
    assert "whole number" in ao.problem({"bframes": 2.5}, "live")
    assert ao.problem({"tune": "loud"}, "vod").startswith("Tune must be one of")
    assert ao.problem({"live_start_index": -2}, "vod") == "advanced.live_start_index is not a VOD setting"
    assert ao.problem({"nope": 1}, "live")
    assert ao.problem({"open_gop": "yes"}, "vod")
    assert ao.problem({"audio_language": "english"}, "vod")
    assert ao.problem({"aq_strength": float("nan")}, "vod")
    assert ao.problem([1], "vod")


def test_live_command_uses_the_settings():
    adv = ao.resolve({"rc_lookahead": 8, "bframes": 0, "tune": "zerolatency", "aq_mode": "2", "scenecut": 40,
                      "open_gop": True, "audio_gain_db": -3, "audio_delay_ms": 120, "audio_language": "hi",
                      "program_date_time": True, "independent_segments": True, "start_number": 100,
                      "live_start_index": -6, "reconnect": True, "rw_timeout": 15, "realtime_read": False}, "live")
    cmd = lt.build_live_hls_command("https://cdn.example.com/v.m3u8", "/tmp/o", [RUNG], 4, "live",
                                    resolved=_resolved([RUNG]), advanced=adv)
    params = cmd[cmd.index("-x264-params:v:0") + 1]
    assert params.startswith("rc-lookahead=8:bframes=0:")
    assert "scenecut=40" in params and "open-gop=1" in params and "aq-mode=2" in params
    assert cmd[cmd.index("-tune:v:0") + 1] == "zerolatency"
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "[0:a]adelay=120:all=1,volume=-3dB,asplit=1" in graph
    assert cmd[cmd.index("-metadata:s:a:0") + 1] == "language=hi"
    assert "program_date_time" in cmd[cmd.index("-hls_flags") + 1]
    assert "independent_segments" in cmd[cmd.index("-hls_flags") + 1]
    assert cmd[cmd.index("-start_number") + 1] == "100"
    assert "-re" not in cmd
    i = cmd.index("-i")
    assert cmd[cmd.index("-live_start_index") + 1] == "-6" and cmd.index("-live_start_index") < i
    assert cmd[cmd.index("-reconnect") + 1] == "1" and cmd[cmd.index("-rw_timeout") + 1] == "15000000"


def test_live_loudnorm_replaces_gain_and_fmp4_container():
    adv = ao.resolve({"live_loudnorm": True, "live_loudnorm_i": -24, "audio_gain_db": 6,
                      "hls_segment_type": "fmp4"}, "live")
    cmd = lt.build_live_hls_command("in.ts", "/tmp/o", [RUNG], 4, "live", resolved=_resolved([RUNG]), advanced=adv)
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "loudnorm=I=-24:LRA=7:TP=-2,asplit" in graph and "volume" not in graph
    assert cmd[cmd.index("-hls_segment_type") + 1] == "fmp4" and "seg_%v_%05d.m4s" in cmd


def test_vod_video_args_use_the_settings_and_rung_overrides():
    r = {"name": "720p", "video_codec": "libx264", "video_bitrate": 3000000, "gop_frames": 48, "pix_fmt": "yuv420p",
         "color_range": "tv", "rate_control": "cbr",
         "advanced": ao.resolve({"bframes": 1, "tune": "film", "psy_rd": 1.2, "min_keyint": 24}, "vod")}
    args = vt._video_output_args(dict(r), "medium", "", None)
    params = args[args.index("-x264-params") + 1]
    assert "bframes=1" in params and "min-keyint=24" in params and "psy-rd=1.2" in params
    assert args[args.index("-tune:v") + 1] == "film"
    args = vt._video_output_args(dict(r, bframes=0), "medium", "", None)
    assert "bframes=0" in args[args.index("-x264-params") + 1]


def test_vod_audio_command_applies_delay_gain_and_language():
    from fractions import Fraction
    adv = ao.resolve({"audio_delay_ms": 200, "audio_gain_db": 2.5, "audio_language": "en"}, "vod")
    cmd, _ = vt._audio_clip_cmd("in.mp4", 0, (0, 10), True, [128000], "aac", {"advanced": adv}, None, "/tmp",
                                Fraction(25))
    assert cmd[cmd.index("-af") + 1] == "adelay=200:all=1,volume=2.5dB"
    assert cmd[cmd.index("-metadata:s:a:0") + 1] == "language=en"
    cmd, _ = vt._audio_clip_cmd("in.mp4", 0, (0, 10), True, [128000], "aac", {"advanced": adv}, "loudnorm=I=-23",
                                "/tmp", Fraction(25))
    assert cmd[cmd.index("-af") + 1] == "adelay=200:all=1,loudnorm=I=-23"


def test_api_lists_and_validates(monkeypatch):
    from flask import Flask
    import routes.common_routes as cr
    app = Flask(__name__)
    app.register_blueprint(cr.common_bp)
    r = app.test_client().get("/api/options/advanced")
    assert r.status_code == 200 and {"vod", "live"} <= set(r.get_json())
    from routes.vod_routes import validate_job_options
    assert "0 to 16" in validate_job_options({"advanced": {"bframes": 99}})
    assert validate_job_options({"advanced": {"live_start_index": -5}}, vod=False) is None
