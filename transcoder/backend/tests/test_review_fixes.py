"""Regression tests for the pre-launch code review: each test pins one finding."""
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SERVER_DATA_DIR", tmp_path / "none")
    for k in ("ALLOWED_VOD_DESTINATIONS", "ALLOWED_LIVE_DESTINATIONS", "AUTH_REQUIRED",
              "TRANSCODER_OUTPUT_ROOT", "DB_USER", "DB_PASSWORD", "INPUT_ALLOW_PRIVATE_HOSTS",
              "S3_PREFIX", "MAX_LIVE_CHANNELS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TRANSCODER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CPU_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("MIN_FREE_DISK_GB", "0")

    def load(**values):
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        config.reset_settings()
        return config.get_settings()
    yield load
    config.reset_settings()


@pytest.fixture()
def api(env, monkeypatch):
    import ipaddress
    # No DNS in the test container: every host name resolves to a public address.
    monkeypatch.setattr("safety._resolve", lambda host: {ipaddress.ip_address("93.184.216.34")})
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite", DB_AUTO_MIGRATE="true", AUTH_REQUIRED="false",
        INPUT_ALLOW_LOCAL_FILES="true", S3_BUCKET="out", S3_PREFIX="prd")
    from app import create_app
    return create_app().test_client()


def _vod(**over):
    body = {"name": "t", "input_url": "/nonexistent.mp4", "output_destination": "S3",
            "variants": [{"width": 640, "height": 360, "video_bitrate": 500000}]}
    body.update(over)
    return body


# ------------------------------------------------------------- S3 path and cleanup ---
@pytest.mark.parametrize("path", ["a//b", "../x", "a/../b", "x y", "a/./b"])
def test_dangerous_s3_paths_are_refused(api, path):
    r = api.post("/api/vod/start", json=_vod(s3_path=path))
    assert r.status_code == 400, path


def test_slash_only_s3_path_falls_back_to_the_job_folder(api, monkeypatch):
    import routes.vod_routes as vr
    monkeypatch.setattr(vr, "submit_vod_job", lambda cfg, update=None: {"playback_url": "x"})
    assert api.post("/api/vod/start", json=_vod(s3_path="/")).status_code in (200, 202)


def test_job_folder_is_never_the_environment_prefix(env):
    from s3_uploader import effective_s3_location
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite", S3_PREFIX="prd", S3_BUCKET="b")
    assert effective_s3_location({"s3_path": "/"}, "")[1] == "prd/untitled"
    assert effective_s3_location({"s3_path": ""}, "My Show!")[1] == "prd/My_Show"


def test_stale_cleanup_touches_only_this_packages_files():
    from s3_uploader import _is_package_object
    p = "prd/show"
    assert _is_package_object(p, "prd/show/segment_720p_ab12cd34_00001.ts")
    assert _is_package_object(p, "prd/show/thumbnails/thumb_0001.jpg")
    assert not _is_package_object(p, "prd/show/ep2/master.m3u8")      # another job's folder
    assert not _is_package_object(p, "prd/show/notes.txt")


# --------------------------------------------------------------------- VOD runner ---
def _run(job):
    import vod_transcoder as vt
    vt._run_job(job)
    return job


def test_disk_reservation_is_released_when_a_job_fails(env, tmp_path):
    import vod_transcoder as vt
    import disk_budget
    s = env(TRANSCODER_ENV="local", DB_ENGINE="sqlite")
    src = tmp_path / "in.mp4"
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25",
                    "-t", "1", "-c:v", "libx264", str(src)], check=True)
    states = []
    job = vt.VodJob("aaaaaaaa-res", {"name": "r", "input_url": str(src),
                                     "clips": [{"start_timecode": "00:00:09:00", "end_timecode": "00:00:10:00"}],
                                     "variants": [{"width": 160, "height": 90, "video_bitrate": 100000}]},
                    lambda jid, **f: states.append(f))
    _run(job)
    assert states[-1]["status"] == "FAILED"
    ledger = Path(s.work_dir) / ".disk-ledger"
    assert disk_budget._live_reservations(ledger) == []


def test_a_failure_before_the_pipeline_still_ends_the_job(env, monkeypatch):
    import tempfile
    import vod_transcoder as vt
    env(TRANSCODER_ENV="local", DB_ENGINE="sqlite")
    monkeypatch.setattr(tempfile, "mkdtemp", lambda **kw: (_ for _ in ()).throw(OSError("No space")))
    states = []
    job = vt.VodJob("bbbbbbbb-pre", {"name": "p", "input_url": "/x", "variants": [{}]},
                    lambda jid, **f: states.append(f))
    with vt._jobs_lock:
        vt._jobs[job.job_id] = job
    _run(job)
    assert states[-1]["status"] == "FAILED" and "No space" in states[-1]["error_message"]
    assert vt.get_vod_job_status(job.job_id)["status"] == "NOT_FOUND"


def test_cancel_during_upload_is_cancelled_not_failed(env, monkeypatch):
    import vod_transcoder as vt
    from s3_uploader import S3UploadError
    env(TRANSCODER_ENV="local", DB_ENGINE="sqlite")

    def pipeline(job, ctx):
        job.cancel_event.set()
        Path(ctx["output_dir"], "master.m3u8").write_text("#EXTM3U\n")
        raise S3UploadError("Upload cancelled")
    monkeypatch.setattr(vt, "_pipeline", pipeline)
    states = []
    job = vt.VodJob("cccccccc-cu", {"name": "c", "variants": [{}]}, lambda jid, **f: states.append(f))
    _run(job)
    assert states[-1]["status"] == "CANCELLED" and "retained_path" not in states[-1]


def test_secrets_are_scrubbed_from_job_errors():
    from vod_transcoder import scrub_secrets
    msg = scrub_secrets("Failed to open https://user:hunter2@cdn.x/a.mp4?X-Amz-Signature=abc&t=1")
    assert "hunter2" not in msg and "Signature" not in msg and "https://user:***@cdn.x/a.mp4?…" in msg


# --------------------------------------------------------------- package validator ---
def test_validator_flags_renditions_split_differently(tmp_path):
    from package_validator import PackageInvalid, validate_package
    (tmp_path / "master.m3u8").write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant_a.m3u8\n"
                                          "#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant_b.m3u8\n")
    for name, durs in (("a", [6.006, 6.006, 6.006]), ("b", [6.0, 12.018])):
        lines = ["#EXTM3U"]
        for i, d in enumerate(durs):
            seg = f"segment_{name}_{i}.ts"
            (tmp_path / seg).write_bytes(b"x")
            lines += [f"#EXTINF:{d},", seg]
        (tmp_path / f"variant_{name}.m3u8").write_text("\n".join(lines + ["#EXT-X-ENDLIST"]) + "\n")
    with pytest.raises(PackageInvalid, match="split differently"):
        validate_package(tmp_path, "master.m3u8", ["a", "b"])


# ------------------------------------------------------------------ request checks ---
@pytest.mark.parametrize("body", [
    _vod(variants=[{"width": 640, "height": 360, "video_bitrate": "1e999"}]),
    _vod(variants=[{"width": 640, "height": 360, "video_bitrate": 500000, "threads": "1.5"}]),
    _vod(clips=["x"]),
    _vod(master_filename="../../../../tmp/pwned"),
    _vod(master_filename="/abs"),
    _vod(name="n" * 300),
    _vod(variants=[{"width": 640, "height": 360, "video_bitrate": 500000}] * 13),
])
def test_bad_requests_are_400_not_500(api, body):
    assert api.post("/api/vod/start", json=body).status_code == 400


def test_non_object_bodies_and_bad_query_args(api):
    assert api.post("/api/vod/start", json=[1, 2]).status_code == 400
    assert api.post("/api/live/start", json=["x"]).status_code == 400
    assert api.post("/api/live/update", json=["x"]).status_code == 400
    r = api.get("/api/jobs?per_page=abc&page=-5")
    assert r.status_code == 200 and r.get_json()["per_page"] == 20 and r.get_json()["page"] == 1
    assert api.get("/api/jobs?per_page=100000").get_json()["per_page"] == 200
    assert api.get("/api/jobs/x/logs?tail=0").status_code == 200


def test_live_segment_length_and_master_name_are_checked(api):
    base = {"name": "l", "input_url": "rtmp://in.example.com/app/k", "output_type": "HLS",
            "output_destination": "S3", "variants": [{"width": 640, "height": 360, "video_bitrate": 5e5}]}
    assert api.post("/api/live/start", json={**base, "segment_length": "abc"}).status_code == 400
    assert api.post("/api/live/start", json={**base, "segment_length": 0}).status_code == 400
    assert api.post("/api/live/start", json={**base, "master_filename": "../x"}).status_code == 400


def test_same_idempotency_key_at_once_returns_one_job(api, monkeypatch):
    import routes.vod_routes as vr
    monkeypatch.setattr(vr, "submit_vod_job", lambda cfg, update=None: {"playback_url": "x"})
    results = []

    def post():
        r = api.post("/api/vod/start", json=_vod(), headers={"Idempotency-Key": "same"})
        results.append((r.status_code, r.get_json().get("job_id")))
    threads = [threading.Thread(target=post) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(code in (200, 202) for code, _ in results), results
    assert len({jid for _, jid in results}) == 1


# -------------------------------------------------------------------------- SSRF ---
def test_probe_checks_each_redirect_before_following_it(env, monkeypatch):
    import requests
    import input_validator
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite")
    monkeypatch.setattr("safety._resolve", lambda host: {__import__("ipaddress").ip_address("93.184.216.34")})
    asked = []

    class R:
        def __init__(self, code, loc=None):
            self.status_code, self.headers = code, ({"Location": loc} if loc else {})

        def close(self):
            pass

    def get(url, **kw):
        asked.append(url)
        assert kw.get("allow_redirects") is False
        return R(302, "http://169.254.169.254/latest/meta-data/")
    monkeypatch.setattr(requests, "get", get)
    result = input_validator.validate_input_url("http://cdn.example.com/a.mp4")
    assert result["valid"] is False and "not allowed" in result["message"]
    assert asked == ["http://cdn.example.com/a.mp4"]          # the metadata host was never asked


def test_carrier_grade_nat_and_metadata_names_are_blocked(env, monkeypatch):
    import ipaddress
    from safety import UnsafeRequest, check_input_url
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite")
    with pytest.raises(UnsafeRequest):
        check_input_url("http://100.64.1.2/a.mp4")
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite", INPUT_ALLOW_PRIVATE_HOSTS="true")
    monkeypatch.setattr("safety._resolve", lambda host: {ipaddress.ip_address("169.254.169.254")})
    with pytest.raises(UnsafeRequest, match="not allowed"):
        check_input_url("http://metadata.evil.example/latest")


# -------------------------------------------------------------------------- auth ---
def test_junk_cookies_never_reach_the_portal_and_cannot_evict_users(env, monkeypatch):
    import auth
    from tests.test_auth_esam import jwt
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite")
    auth.clear_cache()
    calls = []
    monkeypatch.setattr(auth, "_ask_portal", lambda t: calls.append(t) or (
        auth.Verdict(auth.ALLOWED, user="u") if t.endswith("good") else auth.Verdict(auth.REFUSED)))
    good = jwt()[:-len("signature")] + "good"
    assert auth.verify(good).allowed
    assert not auth.verify("not-a-jwt").allowed and len(calls) == 1
    monkeypatch.setattr(auth, "CACHE_LIMIT", 50)
    for i in range(200):
        auth.verify(jwt(n=i))                        # well-formed junk, refused by the portal
    n = len(calls)
    assert auth.verify(good).allowed and len(calls) == n     # still cached
    assert auth.token_expiry("a." + __import__("base64").urlsafe_b64encode(b'{"exp": NaN}').decode().rstrip("=") + ".c") is None
    auth.clear_cache()


# -------------------------------------------------------------------------- live ---
def test_live_log_is_read_from_the_end_without_nul_and_redacted(env, tmp_path, monkeypatch):
    import live_transcoder as lt
    env(TRANSCODER_ENV="local", DB_ENGINE="sqlite")
    log = tmp_path / "ch_abcdef12_live.log"
    log.write_bytes(b"\x00" * 600000 + b"Failed to open 'http://u:S3cretPW@mp.example/in/x.ts'\n")
    monkeypatch.setitem(lt._channel_log_paths, "abcdef12-xx", str(log))
    text = lt.get_live_channel_logs("abcdef12-xx", tail=10)
    assert "S3cretPW" not in text and "\x00" not in text and "u:***@" in text
    monkeypatch.setattr(lt, "_LOGS_DIR", str(tmp_path))
    lt._channel_log_paths.pop("abcdef12-xx")
    assert "u:***@" in lt.get_live_channel_logs("abcdef12-zz", tail=10)   # found by id after restart


def test_live_stop_of_a_stale_row_marks_it_stopped(api):
    import database
    from database import Job
    db = database.SessionLocal()
    db.add(Job(job_id="dddddddd-stale", type="LIVE", status="RUNNING", name="ghost"))
    db.commit()
    db.close()
    r = api.post("/api/live/stop", json={"channel_id": "dddddddd-stale"})
    assert r.status_code == 200
    assert api.get("/api/jobs/dddddddd-stale").get_json()["status"] == "STOPPED"


def test_live_update_respects_the_channel_cap_and_marks_failed_restarts(api, monkeypatch):
    import database
    import routes.live_routes as lr
    from database import Job
    db = database.SessionLocal()
    db.add(Job(job_id="eeeeeeee-upd", type="LIVE", status="STOPPED", name="c"))
    db.commit()
    db.close()
    body = {"channel_id": "eeeeeeee-upd", "name": "c", "input_url": "rtmp://in.example.com/a/k",
            "output_type": "HLS", "output_destination": "S3",
            "variants": [{"width": 640, "height": 360, "video_bitrate": 500000}]}
    monkeypatch.setattr(lr, "list_active_live_channels",
                        lambda: [{"channel_id": f"x{i}"} for i in range(10)])
    assert api.post("/api/live/update", json=body).status_code == 429
    monkeypatch.setattr(lr, "list_active_live_channels", lambda: [])
    monkeypatch.setattr(lr, "start_live_channel", lambda cfg, **k: {"success": False, "error": "no input"})
    assert api.post("/api/live/update", json=body).status_code == 500
    job = api.get("/api/jobs/eeeeeeee-upd").get_json()
    assert job["status"] == "FAILED" and "no input" in job["error_message"]


def test_live_command_builds_from_a_row_restored_after_restart():
    """A rung restored from the database has None for values never set (QA: resume crashed)."""
    from live_transcoder import build_live_hls_command
    rung = {"width": 640, "height": 360, "video_codec": "libx264", "video_bitrate": 600000,
            "framerate": None, "gop": None, "reference_frames": None, "profile": None,
            "level": None, "audio_codec": None, "audio_bitrate": None, "sample_rate": None}
    cmd = build_live_hls_command("in.mp4", "/tmp/out", [rung], 2, "live")
    assert "-x264-params:v:0" in cmd
