"""PRD readiness: nothing heavy kept on the server, nothing large in the database, few calls
through the shared ALB or to the Self Serve portal, and an hourly (cached) health check."""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SERVER_DATA_DIR", tmp_path / "none")
    for k in ("ALLOWED_VOD_DESTINATIONS", "ALLOWED_LIVE_DESTINATIONS", "AUTH_REQUIRED",
              "LOG_RETENTION_DAYS", "TRANSCODER_OUTPUT_ROOT", "DB_USER", "DB_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TRANSCODER_DATA_DIR", str(tmp_path / "data"))

    def load(**values):
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        config.reset_settings()
        return config.get_settings()
    yield load
    config.reset_settings()


# ----------------------------------------------------------------- destinations ---
def test_server_directory_output_only_on_a_developer_machine(env):
    assert env(TRANSCODER_ENV="local").allowed_vod_destinations == ("LOCAL", "S3")
    for name in ("dev", "stg", "prd"):
        s = env(TRANSCODER_ENV=name, DB_ENGINE="sqlite")
        assert s.allowed_vod_destinations == ("S3",)
        assert s.allowed_live_destinations == ("S3", "MEDIAPACKAGE")
        assert s.log_retention_days == 14 and s.retained_package_hours == 72


@pytest.fixture()
def api(env, monkeypatch):
    """The real app on sqlite, without the login (tested in test_auth_esam)."""
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite", DB_AUTO_MIGRATE="true", AUTH_REQUIRED="false",
        MIN_FREE_DISK_GB="0", INPUT_ALLOW_LOCAL_FILES="true", S3_BUCKET="out")
    from app import create_app
    from routes.health_routes import clear_cache
    clear_cache()
    return create_app().test_client()


def _vod(**over):
    body = {"name": "t", "input_url": "/nonexistent.mp4", "output_destination": "S3",
            "variants": [{"width": 640, "height": 360, "video_bitrate": 500000}]}
    body.update(over)
    return body


def test_local_destinations_are_refused_outside_local(api):
    r = api.post("/api/vod/start", json=_vod(output_destination="LOCAL"))
    assert r.status_code == 400 and "S3" in r.get_json()["error"]
    r = api.post("/api/live/start", json={"name": "l", "input_url": "rtmp://in/app/k",
                                          "output_type": "HLS", "output_destination": "LOCAL",
                                          "variants": [{"width": 640, "height": 360,
                                                        "video_bitrate": 500000}]})
    assert r.status_code == 400 and "MEDIAPACKAGE" in r.get_json()["error"]
    ui = api.get("/api/health").get_json()["ui"]
    assert ui == {"vod_destinations": ["S3"], "live_destinations": ["S3", "MEDIAPACKAGE"]}


# --------------------------------------------------------------------- database ---
def test_esam_xml_size_is_capped_and_bodies_are_limited(api):
    big = "<a>" + "x" * (600 * 1024) + "</a>"
    r = api.post("/api/vod/start", json=_vod(esam_enabled=True, esam_scc_xml=big))
    assert r.status_code == 400 and "512 KB" in r.get_json()["error"]
    huge = json.dumps(_vod(esam_scc_xml="x" * (3 * 1024 * 1024)))
    r = api.post("/api/vod/start", data=huge, content_type="application/json")
    assert r.status_code == 413


def test_list_rows_stay_small_and_esam_is_stored_once(api, monkeypatch):
    import database
    from database import Job
    import vod_transcoder
    monkeypatch.setattr(vod_transcoder, "submit_vod_job",
                        lambda cfg, update=None: {"success": True, "playback_url": "x"})
    import routes.vod_routes as vr
    monkeypatch.setattr(vr, "submit_vod_job", lambda cfg, update=None: {"playback_url": "x"})
    from tests.test_auth_esam import _clean_scc
    scc = _clean_scc()
    r = api.post("/api/vod/start", json=_vod(esam_enabled=True, esam_scc_xml=scc))
    assert r.status_code in (200, 202), r.get_json()
    jid = r.get_json()["job_id"]
    db = database.SessionLocal()
    try:
        job = db.query(Job).filter(Job.job_id == jid).one()
        assert job.esam_scc_xml.startswith("<?xml")
        assert "SignalProcessingNotification" not in job.config_json      # stored once
    finally:
        db.close()
    row = api.get("/api/jobs").get_json()["jobs"][0]
    assert "esam_scc_xml" not in row and "options" not in row and "resolved" not in row
    assert len(json.dumps(row)) < 2000
    detail = api.get(f"/api/jobs/{jid}").get_json()
    assert detail["esam_scc_xml"].startswith("<?xml")
    assert detail["config"]["esam_scc_xml"].startswith("<?xml")            # Clone still works


def test_jobs_summary_is_one_small_call(api):
    r = api.get("/api/jobs/summary")
    assert r.status_code == 200
    body = r.get_json()
    assert set(body) == {"by_status", "by_type", "vod_running", "vod_queued", "live_running"}
    assert set(body["by_type"]) == {"VOD", "LIVE"}
    total = sum(n for counts in body["by_type"].values() for n in counts.values())
    assert total == sum(body["by_status"].values())


# ----------------------------------------------------------------------- health ---
def test_health_is_computed_once_per_interval(api, monkeypatch):
    import routes.health_routes as hr
    calls = {"n": 0}
    real = hr._compute_checks

    def counting(s):
        calls["n"] += 1
        return real(s)
    monkeypatch.setattr(hr, "_compute_checks", counting)
    hr.clear_cache()
    for _ in range(10):
        assert api.get("/api/health").status_code == 200
    assert calls["n"] == 1
    body = api.get("/api/health").get_json()
    assert "checked_at" in body
    hr.mark_degraded("ffmpeg", "ffmpeg was not found when a job ran.")
    body = api.get("/api/health").get_json()
    assert "ffmpeg" in body["degraded"] and calls["n"] == 1


# ------------------------------------------------------------------- retention ---
def _age(path, days):
    t = time.time() - days * 86400
    os.utime(path, (t, t))
    for root, dirs, files in os.walk(path) if os.path.isdir(path) else []:
        for n in dirs + files:
            os.utime(os.path.join(root, n), (t, t))


def test_housekeeping_prunes_logs_kept_packages_and_orphans(env):
    import lifecycle
    s = env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite")
    logs, retained, work = s.log_dir, s.retained_dir, s.work_dir
    for d in (logs / "vod" / "old", logs / "vod" / "new", retained / "oldpkg", retained / "newpkg",
              work / "vod_aaaaaaaa_x", work / "vod_bbbbbbbb_x", work / "live_cccccccc_x"):
        d.mkdir(parents=True)
        (d / "f.log").write_text("x")
    (logs / "ch_live.log").write_text("x")
    (logs / "ch_live.log-20260101.gz").write_text("x")
    _age(logs / "vod" / "old", 20)
    _age(logs / "ch_live.log-20260101.gz", 20)
    _age(retained / "oldpkg", 4)
    for d in ("vod_aaaaaaaa_x", "live_cccccccc_x"):
        _age(work / d, 1)
    counts = {"logs": lifecycle.prune_logs(s), "retained": lifecycle.prune_retained(s),
              "work": lifecycle.prune_orphan_work(s, active_prefixes={"cccccccc"})}
    assert not (logs / "vod" / "old").exists() and (logs / "vod" / "new").exists()
    assert not (logs / "ch_live.log-20260101.gz").exists() and (logs / "ch_live.log").exists()
    assert not (retained / "oldpkg").exists() and (retained / "newpkg").exists()
    assert not (work / "vod_aaaaaaaa_x").exists()          # orphan, idle a day
    assert (work / "vod_bbbbbbbb_x").exists()              # recent: may be in use
    assert (work / "live_cccccccc_x").exists()             # owned by a running channel
    assert counts == {"logs": 2, "retained": 1, "work": 1}


def test_ffmpeg_job_log_keeps_one_progress_line_in_30s_and_is_capped(env, tmp_path):
    import ffmpeg_runner
    env(TRANSCODER_ENV="local", JOB_LOG_MAX_MB="1")
    script = tmp_path / "fake.py"
    script.write_text(
        "import sys\n"
        "for i in range(2000): sys.stdout.write(f'frame={i} fps=25 time=00:00:{i % 60:02d}.00 speed=1x\\n')\n"
        "for i in range(30000): sys.stdout.write('warning: ' + 'x' * 60 + '\\n')\n"
        "sys.stdout.write('the end\\n')\n")
    log = tmp_path / "ffmpeg.log"
    ffmpeg_runner.run([sys.executable, str(script)], label="fake", ffmpeg_log=str(log), watchdog=False)
    text = log.read_text()
    assert text.count("frame=") <= 2                       # progress throttled
    assert len(text.encode()) < 1.1 * 1024 * 1024          # capped near JOB_LOG_MAX_MB
    assert "log limit of 1 MB reached" in text and "the end" in text


# ------------------------------------------------------------------------ portal ---
def test_valid_portal_token_is_rechecked_at_most_every_4h(env, monkeypatch):
    import auth
    env(TRANSCODER_ENV="dev", DB_ENGINE="sqlite")
    from tests.test_auth_esam import jwt
    auth.clear_cache()
    token = jwt(exp_offset=365 * 86400)             # a portal token valid for a year
    auth._remember(auth._digest(token), auth.Verdict(auth.ALLOWED, user="u"), token)
    _, until = auth._cache[auth._digest(token)]
    assert until - time.time() <= 4 * 3600 + 5
    auth.clear_cache()


def test_migrations_cli_creates_a_missing_sqlite_data_dir(env, tmp_path):
    """CI runs `python -m migrations upgrade` with a data dir that does not exist yet."""
    import migrations
    data = tmp_path / "missing" / "transcoder"
    env(DB_ENGINE="sqlite", TRANSCODER_DATA_DIR=str(data))
    assert migrations.main(["upgrade"]) == 0
    assert (data / "transcoder.db").is_file()
    assert migrations.main(["status"]) == 0
