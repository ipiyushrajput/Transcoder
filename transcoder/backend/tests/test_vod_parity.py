"""VOD parity with AI-Transcoder: frame-exact cuts, follow-source resolution, keyframe and
segment grids, ESAM rules, SCTE-35 PID in the PMT, package validation, safe S3 publish,
and the job API (queue, idempotency, cancel, stages, retry upload)."""
import os
import shutil
import subprocess
import sys
import time
from fractions import Fraction

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import media  # noqa: E402
import time_utils  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg/ffprobe not installed")
NTSC = Fraction(30000, 1001)


# ------------------------------------------------------------- frame-exact cuts ---
def test_clip_cut_args_are_frame_exact():
    # Clip 1 of AI-Transcoder's reference: starts at frame 18070 at 29.97.
    s = Fraction(18070) / NTSC
    e = Fraction(18070 + 17981) / NTSC
    v = media.clip_cut_args(s, e, NTSC, "video")
    a = media.clip_cut_args(s, e, NTSC, "audio")
    assert v["frames"] == 17981
    assert v["ss"] == f"{float((18070 - Fraction(1, 4)) / NTSC):.6f}"
    assert v["t"] == f"{float((17981 + Fraction(1, 2)) / NTSC):.6f}"
    assert a["ss"] == f"{float(s):.6f}" and a["t"] == f"{float(Fraction(17981) / NTSC):.6f}"
    assert a["frames"] is None
    assert media.clip_cut_args(0, 1, 25, "video")["ss"] == "0.000000"


@pytest.mark.parametrize("raw,expected", [
    ("2997002997/100000000", NTSC), ("359640/12000", NTSC), ("989/33", NTSC), ("2997/100", NTSC), ("12/1", Fraction(12)), ("25/1", Fraction(25)), ("24000/1001", Fraction(24000, 1001)),
    ("0/0", Fraction(25)), ("abc", Fraction(25)),
])
def test_encoder_framerate_normalisation(raw, expected):
    assert media.normalize_encoder_framerate(raw) == expected


# -------------------------------------------------------------------- timecodes ---
def test_timecode_rules_from_sdk():
    assert time_utils.timecode_to_frame("00:01:00;02", NTSC) == 1800
    assert time_utils.timecode_to_frame("00:01:00:02", NTSC) == 1800   # colon read as DF
    with pytest.raises(ValueError, match="does not exist"):
        time_utils.timecode_to_frame("00:01:00;00", NTSC)
    with pytest.raises(ValueError, match="Drop-frame"):
        time_utils.timecode_to_frame("00:00:01;00", "25")
    with pytest.raises(ValueError, match="frames"):
        time_utils.timecode_to_frame("00:00:01:25", "25")


# --------------------------------------------------------------- follow source ---
PROBE = {"has_video": True, "has_audio": True, "fps": NTSC, "display_width": 1920,
         "display_height": 1080, "bit_depth": 10, "color_range": "tv",
         "color_primaries": "bt2020", "color_transfer": "smpte2084", "color_space": "bt2020nc",
         "audio_sample_rate": 44100, "is_interlaced": False}


def test_source_values_resolve_from_the_probe():
    rungs = media.resolve_variants(
        [{"resolution": "source", "video_codec": "libx265", "framerate": "source",
          "video_format": "source"},
         {"width": 640, "height": 360, "framerate": "half", "gop_seconds": 2,
          "video_format": "yuv420p"}],
        {"color": "source"}, PROBE, segment_length=6)
    top, low = rungs
    assert (top["width"], top["height"], top["fps"]) == (1920, 1080, NTSC)
    assert top["pix_fmt"] == "yuv420p10le" and top["gop_frames"] == 180
    assert top["color_tags"] == ("bt2020", "smpte2084", "bt2020nc")
    assert low["fps"] == Fraction(15000, 1001) and low["gop_frames"] == 30
    assert low["pix_fmt"] == "yuv420p"
    assert media.resolve_audio({"audio_sample_rate": "source"}, PROBE, []) == \
        {"sample_rate": 44100, "channels": None}
    assert media.resolve_audio({"audio_channels": 2, "audio_sample_rate": 48000}, PROBE, []) == \
        {"sample_rate": 48000, "channels": 2}


def test_output_aspect_recomputes_the_width():
    r = media.resolve_variants([{"width": 1920, "height": 1080}], {"output_aspect": "4:3"},
                               PROBE, 6)[0]
    assert (r["width"], r["height"]) == (1440, 1080)
    probe = dict(PROBE, display_width=1440, display_height=1080)
    r = media.resolve_variants([{"width": 1280, "height": 720}], {"output_aspect": "source"},
                               probe, 6)[0]
    assert r["width"] == 960


def test_follow_source_without_probe_data_fails_clearly():
    with pytest.raises(media.ResolveError, match="frame rate"):
        media.resolve_variants([{"width": 640, "height": 360}], {}, dict(PROBE, fps=None), 6)


def test_deinterlace_modes():
    assert media.should_deinterlace("auto", {"is_interlaced": True})
    assert media.should_deinterlace("auto", {"is_interlaced": None})
    assert not media.should_deinterlace("auto", {"is_interlaced": False})
    assert media.should_deinterlace("always", {"is_interlaced": False})
    assert not media.should_deinterlace("never", {"is_interlaced": True})


def test_aspect_modes_build_the_right_filters():
    r = {"width": 640, "height": 360, "fps": Fraction(25)}
    assert "pad=640:360" in media.filter_for_rung(r, "pad")
    assert "crop=640:360" in media.filter_for_rung(r, "crop")
    f = media.filter_for_rung(r, "stretch")
    assert "pad" not in f and "crop" not in f and f.endswith("fps=25/1")


# -------------------------------------------------- keyframes and segment grid ---
def test_keyframes_follow_the_source_absolute_grid_and_cue_points():
    import vod_transcoder as vt
    r = {"fps": NTSC, "gop_frames": 180}
    expr = vt._keyframe_expr(r, Fraction(18070) / NTSC, 0.0, 600.0, 6.006, [12.0])
    # offset (180 - 18070 % 180) % 180 = 110 frames to the first grid keyframe
    assert "eq(mod(n+70,180),0)" in expr
    assert f"eq(n,{-(-12 * 30000 // 1001)})" in expr or "eq(n,360)" in expr


def test_segment_times_include_clip_joins_and_force_times():
    import vod_transcoder as vt
    ref = {"fps": Fraction(25)}
    clips = [(Fraction(2), Fraction(15)), (Fraction(20), Fraction(33))]
    times = vt._segment_times(clips, ref, 6, [17.5], False, 26.0)
    assert 13.0 in times                    # the clip join
    assert 17.5 in times                    # an ad cue
    assert times == sorted(times) and all(0 < t < 26 for t in times)


def test_video_args_for_x264_x265_and_10bit():
    import vod_transcoder as vt
    base = {"name": "1080p", "width": 1920, "height": 1080, "fps": Fraction(25),
            "gop_frames": 150, "pix_fmt": "yuv420p", "color_range": "tv", "color_tags": None}
    a = vt._video_output_args(dict(base, video_codec="libx264", video_bitrate=3000000),
                              "slower", "expr:1", 100)
    p = a[a.index("-x264-params") + 1]
    assert "nal-hrd=cbr" in p and "vbv-maxrate=3000" in p and "vbv-bufsize=6000" in p
    assert "keyint=150" in p and "scenecut=0" in p and "-a53cc" in a and "-frames:v" in a
    a = vt._video_output_args(dict(base, video_codec="libx265", rate_control="crf", crf=28,
                                   maxrate=1760000, profile="main", pix_fmt="yuv420p10le"),
                              "medium", "expr:1", None)
    p = a[a.index("-x265-params") + 1]
    assert a[a.index("-crf") + 1] == "28" and "vbv-maxrate=1760" in p and "hrd" not in p
    assert a[a.index("-profile:v") + 1] == "main10"       # 10-bit source lifts the profile
    assert a[a.index("-tag:v") + 1] == "hvc1"


# ------------------------------------------------------------------------- ESAM ---
def test_esam_prepare_dedupes_and_snaps_to_clip_ends():
    from esam_processor import prepare_esam_events
    evs = [{"npt": 15.2}, {"npt": 15.2}, {"npt": 40.0}]
    out = prepare_esam_events(evs, [(2.0, 15.0), (20.0, 33.0)], Fraction(25))
    assert [round(e["npt"], 3) for e in out] == [15.0, 40.0]


def test_esam_remap_follows_playback_order():
    from esam_processor import remap_esam_events_for_merged_clips
    # Clips played B then A: an event inside A lands after B.
    out = remap_esam_events_for_merged_clips([{"npt": 12.0}], [(20.0, 30.0), (10.0, 15.0)])
    assert out[0]["npt"] == 12.0


def test_esam_force_times_debounce():
    from esam_processor import esam_force_times
    t = esam_force_times([{"npt": 10.0}, {"npt": 10.1}, {"npt": 20.0}], [], Fraction(25), 60)
    assert t == [10.0, 20.0]


def _playlist(tmp_path, durs):
    lines = ["#EXTM3U\n", "#EXT-X-TARGETDURATION:6\n"]
    for i, d in enumerate(durs, 1):
        lines += [f"#EXTINF:{d:.6f},\n", f"seg{i}.ts\n"]
    lines.append("#EXT-X-ENDLIST\n")
    p = tmp_path / "v.m3u8"
    p.write_text("".join(lines))
    return p


def test_esam_marker_snaps_onto_a_nearby_boundary(tmp_path):
    from esam_processor import inject_markers_into_variant
    p = _playlist(tmp_path, [6, 6, 6])
    inject_markers_into_variant(p, [{"npt": 11.7, "duration": 0}])
    lines = p.read_text().splitlines()
    assert lines[lines.index("seg2.ts") + 1] == "#EXT-X-CUE-OUT:0"   # before seg3 (12 s)


def test_esam_past_the_end_is_placed_once_before_endlist(tmp_path):
    from esam_processor import inject_markers_into_variant
    p = _playlist(tmp_path, [6, 6])
    inject_markers_into_variant(p, [{"npt": 30.0, "duration": 30}, {"npt": 31.0, "duration": 30}])
    text = p.read_text()
    assert text.count("#EXT-X-CUE-OUT:30.000") == 1
    assert text.index("#EXT-X-CUE-OUT") < text.index("#EXT-X-ENDLIST")


# ------------------------------------------------------------------ subtitles ---
def test_subtitles_merge_contiguous_and_accept_comma_times(tmp_path):
    from subtitle_processor import (convert_subtitle_to_vtt, language_name,
                                    merge_contiguous_cues, parse_vtt_cues)
    src = tmp_path / "s.vtt"
    src.write_text("WEBVTT\n\n1\n00:00:01.000 --> 00:00:02.000\nA\n\n2\n"
                   "00:00:02.020 --> 00:00:03,500\nB\n\n3\n00:00:09.000 --> 00:00:10.000\nC\n")
    out = tmp_path / "o.vtt"
    assert convert_subtitle_to_vtt("ffmpeg", str(src), str(out))
    cues = merge_contiguous_cues(parse_vtt_cues(out))
    assert cues == [(1.0, 3.5, "A\nB"), (9.0, 10.0, "C")]
    assert language_name("fr") == "French" and language_name("xx") == "xx"


# ------------------------------------------------------------------ TS / package ---
@needs_ffmpeg
def test_scte35_pid_is_declared_in_the_pmt(tmp_path):
    from ts_pmt import add_scte35_pid, declares_scte35
    seg = tmp_path / "a.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25",
                    "-t", "1", "-c:v", "libx264", "-f", "mpegts", str(seg)], check=True)
    size = seg.stat().st_size
    assert not declares_scte35(seg)
    assert add_scte35_pid(seg) == "added"
    assert declares_scte35(seg) and seg.stat().st_size == size
    assert add_scte35_pid(seg) == "present"
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name",
                            "-of", "csv=p=0", str(seg)], capture_output=True, text=True).stdout
    assert "scte_35" in probe


def test_package_validator_names_every_problem(tmp_path):
    from package_validator import PackageInvalid, validate_package
    (tmp_path / "master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant_720p.m3u8\n")
    (tmp_path / "variant_720p.m3u8").write_text(
        "#EXTM3U\n#EXTINF:6.0,\nsegment_720p_00001.ts\n#EXTINF:6.0,\nsegment_720p_00002.ts\n")
    (tmp_path / "segment_720p_00001.ts").write_bytes(b"x")
    with pytest.raises(PackageInvalid) as e:
        validate_package(tmp_path, "master.m3u8", ["720p", "360p"], expected_duration=20)
    msg = str(e.value)
    assert "no #EXT-X-ENDLIST" in msg and "missing" in msg and "360p" in msg and "runs 12.000s" in msg


# ------------------------------------------------------------------- S3 publish ---
@pytest.fixture()
def s3():
    import boto3
    from moto import mock_aws
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="out")
        yield client


def _package(tmp_path):
    d = tmp_path / "pkg"
    d.mkdir()
    (d / "master.m3u8").write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant_1.m3u8\n")
    (d / "variant_1.m3u8").write_text("#EXTM3U\n#EXTINF:1,\ns1.ts\n#EXT-X-ENDLIST\n")
    (d / "s1.ts").write_bytes(b"\x47" * 188)
    return d


def test_publish_puts_master_last_and_removes_stale_objects(s3, tmp_path):
    from s3_uploader import publish_vod_package
    s3.put_object(Bucket="out", Key="show/segment_720p_oldrun00_00001.ts", Body=b"old")
    s3.put_object(Bucket="out", Key="show/ep2/master.m3u8", Body=b"another job")  # never touched
    order = []
    real = s3.upload_file

    def spy(path, bucket, key, **kw):
        order.append(key)
        return real(path, bucket, key, **kw)
    s3.upload_file = spy
    res = publish_vod_package(str(_package(tmp_path)), "out", "show", s3, threads=4)
    assert order[-1] == "show/master.m3u8" and order[0] == "show/s1.ts"
    keys = {o["Key"] for o in s3.list_objects_v2(Bucket="out")["Contents"]}
    assert keys == {"show/master.m3u8", "show/variant_1.m3u8", "show/s1.ts", "show/ep2/master.m3u8"}
    assert res["stale_removed"] == 1
    head = s3.head_object(Bucket="out", Key="show/master.m3u8")
    assert head["ContentType"] == "application/vnd.apple.mpegurl"


def test_publish_stops_before_the_master_when_media_fails(s3, tmp_path):
    from s3_uploader import S3UploadError, publish_vod_package
    real = s3.upload_file

    def flaky(path, bucket, key, **kw):
        if key.endswith(".ts"):
            raise RuntimeError("boom")
        return real(path, bucket, key, **kw)
    s3.upload_file = flaky
    with pytest.raises(S3UploadError, match="master playlist were not uploaded"):
        publish_vod_package(str(_package(tmp_path)), "out", "show", s3, threads=2)
    assert "Contents" not in s3.list_objects_v2(Bucket="out")


def test_describe_exit_explains_oom():
    from ffmpeg_runner import describe_exit
    assert "out-of-memory" in describe_exit(-9)
    assert describe_exit(1) == "exit code 1"


# -------------------------------------------------------- the API, end to end ---
@pytest.fixture()
def api(tmp_path, monkeypatch):
    for k in ("TRANSCODER_OUTPUT_ROOT", "DB_USER", "DB_PASSWORD", "DB_PASS", "S3_BUCKET"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(config, "SERVER_DATA_DIR", tmp_path / "no-server-dir")
    monkeypatch.setenv("TRANSCODER_ENV", "local")
    monkeypatch.setenv("TRANSCODER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MIN_FREE_DISK_GB", "0")
    monkeypatch.setenv("CPU_SLOT_DIR", str(tmp_path / "slots"))
    config.reset_settings()
    import cpu_budget
    cpu_budget.reset_shared_budget()
    from app import create_app
    app = create_app()
    yield app.test_client(), tmp_path
    config.reset_settings()
    cpu_budget.reset_shared_budget()


def _wait(client, job_id, timeout=180):
    end = time.time() + timeout
    while time.time() < end:
        j = client.get(f"/api/jobs/{job_id}").get_json()
        if j["status"] in ("COMPLETED", "FAILED", "CANCELLED", "STOPPED"):
            return j
        time.sleep(0.5)
    raise AssertionError(f"job {job_id} did not finish: {j}")


def _source(tmp_path, seconds=7, rate="25"):
    src = tmp_path / "src.mp4"
    if not src.exists():
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"testsrc2=size=320x180:rate={rate}", "-f", "lavfi", "-i",
                        "sine=frequency=500:sample_rate=48000", "-t", str(seconds),
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(src)],
                       check=True)
    return src


def _job(src, out, **extra):
    body = {"name": "parity", "input_url": str(src), "output_type": "HLS",
            "output_destination": "LOCAL", "local_path": str(out), "segment_length": 2,
            "preset": "ultrafast",
            "variants": [{"resolution": "source", "video_codec": "libx264",
                          "video_bitrate": 400000, "audio_bitrate": 96000},
                         {"width": 160, "height": 90, "video_codec": "libx264",
                          "video_bitrate": 150000, "audio_bitrate": 64000}]}
    body.update(extra)
    return body


@needs_ffmpeg
def test_api_runs_a_job_through_every_stage(api):
    client, tmp = api
    src = _source(tmp)
    r = client.post("/api/vod/start", json=_job(src, tmp / "out", clips=[
        {"start_timecode": "00:00:00:10", "end_timecode": "00:00:03:00"},
        {"start_timecode": "00:00:04:00", "end_timecode": "00:00:06:15"}]),
        headers={"Idempotency-Key": "k1"})
    assert r.status_code in (200, 202), r.get_json()
    jid = r.get_json()["job_id"]
    again = client.post("/api/vod/start", json=_job(src, tmp / "out", clips=[
        {"start_timecode": "00:00:00:10", "end_timecode": "00:00:03:00"},
        {"start_timecode": "00:00:04:00", "end_timecode": "00:00:06:15"}]),
        headers={"Idempotency-Key": "k1"})
    assert again.status_code == 200 and again.get_json()["job_id"] == jid
    assert client.post("/api/vod/start", json=_job(src, tmp / "other"),
                       headers={"Idempotency-Key": "k1"}).status_code == 422

    job = _wait(client, jid)
    assert job["status"] == "COMPLETED", job.get("error_message")
    assert job["stage"] == "DONE" and job["progress_pct"] == 100
    assert job["resolved"]["rungs"][0]["width"] == 320
    assert job["config"]["variants"][0]["resolution"] == "source"   # kept for Clone
    assert job["variants"][0]["resolution"] == "source"
    master = (tmp / "out" / "master.m3u8").read_text()
    assert 'CODECS="avc1.' in master and "AVERAGE-BANDWIDTH=" in master
    total = sum(float(line.split(":")[1].rstrip(","))
                for line in (tmp / "out" / "variant_180p.m3u8").read_text().splitlines()
                if line.startswith("#EXTINF"))
    assert abs(total - (65 / 25 + 65 / 25)) < 0.05        # 65 + 65 frames, frame exact
    logs = client.get(f"/api/jobs/{jid}/logs?type=ffmpeg&tail=5000").get_json()["logs"]
    assert "-frames:v" in logs and "-force_key_frames" in logs
    assert "Stage: VALIDATING_OUTPUT" in client.get(f"/api/jobs/{jid}/logs?tail=500").get_json()["logs"]


@needs_ffmpeg
def test_api_validation_errors(api):
    client, tmp = api
    src = _source(tmp)
    bad = [
        _job(src, tmp / "o", variants=[{"width": 321, "height": 180, "video_bitrate": 1}]),
        _job(src, tmp / "o", variants=[{"width": 320, "height": 180, "rate_control": "crf"}]),
        _job(src, tmp / "o", deinterlace="sometimes"),
        _job(src, tmp / "o", clips=[{"start_timecode": "1:2", "end_timecode": "00:00:01:00"}]),
        _job(src, tmp / "o", output_destination="MEDIAPACKAGE"),
        _job(src, tmp / "o", scte35_pid="0x10"),
        _job(src, tmp / "o", variants=[{"width": 320, "height": 180, "video_bitrate": 1000,
                                        "video_format": "yuv420p10le", "profile": "main"}]),
    ]
    for body in bad:
        r = client.post("/api/vod/start", json=body)
        assert r.status_code == 400, (body, r.get_json())


@needs_ffmpeg
def test_api_s3_failure_keeps_the_package_and_retry_upload_publishes_it(api, s3, monkeypatch):
    client, tmp = api
    src = _source(tmp)
    import s3_uploader
    import vod_transcoder
    calls = {"n": 0}
    real = s3.upload_file

    def fail_first_publish(path, bucket, key, **kw):
        if calls["n"] == 0:
            raise RuntimeError("network down")
        return real(path, bucket, key, **kw)
    s3.upload_file = fail_first_publish
    monkeypatch.setattr(vod_transcoder, "build_s3_client", lambda: s3)
    monkeypatch.setattr(s3_uploader, "build_s3_client", lambda: s3)
    body = _job(src, tmp / "o", output_destination="S3", s3_bucket="out", s3_path="shows/x")
    jid = client.post("/api/vod/start", json=body).get_json()["job_id"]
    job = _wait(client, jid)
    assert job["status"] == "FAILED" and job["error_stage"] == "UPLOADING"
    assert job["upload_retryable"] is True
    calls["n"] = 1
    assert client.post(f"/api/vod/{jid}/retry-upload").status_code == 200
    job = _wait(client, jid)
    assert job["status"] == "COMPLETED", job.get("error_message")
    keys = {o["Key"] for o in s3.list_objects_v2(Bucket="out")["Contents"]}
    assert "shows/x/master.m3u8" in keys and any(k.endswith(".ts") for k in keys)


@needs_ffmpeg
def test_api_cancel_a_queued_job(api, monkeypatch):
    client, tmp = api
    src = _source(tmp)
    import vod_transcoder
    from concurrent.futures import ThreadPoolExecutor
    gate = ThreadPoolExecutor(max_workers=1)
    gate.submit(time.sleep, 3)                      # occupy the only worker
    monkeypatch.setattr(vod_transcoder, "_executor", gate)
    jid = client.post("/api/vod/start", json=_job(src, tmp / "o")).get_json()["job_id"]
    assert client.post(f"/api/vod/{jid}/cancel").status_code == 200
    job = _wait(client, jid)
    assert job["status"] == "CANCELLED"
    assert not (tmp / "o" / "master.m3u8").exists()


@needs_ffmpeg
def test_api_esam_escaped_xml_is_accepted_and_garbage_is_refused(api):
    from tests.test_auth_esam import _clean_scc, _escaped
    client, tmp = api
    src = _source(tmp)
    bad = client.post("/api/vod/start", json=_job(src, tmp / "o", esam_enabled=True,
                                                  esam_scc_xml="<SignalProcessingNotification"))
    assert bad.status_code == 400 and "cannot be read" in bad.get_json()["error"]
    ok = client.post("/api/vod/start", json=_job(src, tmp / "o2", esam_enabled=True,
                                                 esam_scc_xml=_escaped(_clean_scc())))
    assert ok.status_code in (200, 202), ok.get_json()
    job = _wait(client, ok.get_json()["job_id"])
    assert job["esam_scc_xml"].startswith("<?xml") and '\\"' not in job["esam_scc_xml"]
