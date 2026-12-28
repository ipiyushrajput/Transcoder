"""Robustness: output confinement, the input-URL guard, migrations, restart reconcile,
health and metrics."""
import dataclasses
import os
import sys

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import safety  # noqa: E402
from safety import UnsafeRequest, check_input_url, confine_output_path  # noqa: E402


def make_settings(tmp_path, **over):
    base = config.load_settings(env_file=tmp_path / "absent.env")
    fields = dict(data_dir=tmp_path, work_dir=tmp_path / "work", log_dir=tmp_path / "logs")
    fields.update(over)
    return dataclasses.replace(base, **fields)


# ----------------------------------------------------------------- output confinement ---
def test_relative_path_lands_under_output_root(tmp_path):
    s = make_settings(tmp_path, output_root=tmp_path / "out")
    assert confine_output_path("news/ch1", settings=s) == str((tmp_path / "out/news/ch1").resolve())


def test_blank_path_uses_job_name(tmp_path):
    s = make_settings(tmp_path, output_root=tmp_path / "out")
    assert confine_output_path("", "My Channel!", settings=s).endswith("out/My_Channel_")


@pytest.mark.parametrize("bad", ["../../etc", "/etc/cron.d", "a/../../.."])
def test_escapes_are_refused(tmp_path, bad):
    s = make_settings(tmp_path, output_root=tmp_path / "out")
    with pytest.raises(UnsafeRequest, match="must be inside"):
        confine_output_path(bad, settings=s)


def test_symlink_escape_is_refused(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "link").symlink_to("/etc")
    s = make_settings(tmp_path, output_root=root)
    with pytest.raises(UnsafeRequest):
        confine_output_path("link/x", settings=s)


def test_absolute_path_inside_root_is_allowed(tmp_path):
    s = make_settings(tmp_path, output_root=tmp_path / "out")
    target = tmp_path / "out" / "x"
    assert confine_output_path(str(target), settings=s) == str(target.resolve())


def test_local_env_without_root_keeps_any_path(tmp_path):
    s = make_settings(tmp_path, output_root=None)
    assert confine_output_path(r"C:\Users\me\out", settings=s) == r"C:\Users\me\out"


# ----------------------------------------------------------------------- input guard ---
@pytest.fixture()
def deployed(tmp_path):
    return make_settings(tmp_path, input_allow_private_hosts=False, input_allow_local_files=False)


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/admin", "http://127.0.0.1:8020/api/jobs", "https://[::1]/x",
    "http://192.168.1.10/stream.m3u8",
])
def test_internal_addresses_are_refused_when_deployed(deployed, url):
    with pytest.raises(UnsafeRequest):
        check_input_url(url, settings=deployed)


def test_hostname_resolving_to_private_ip_is_refused(deployed, monkeypatch):
    import ipaddress
    monkeypatch.setattr(safety, "_resolve", lambda host: {ipaddress.ip_address("10.1.2.3")})
    with pytest.raises(UnsafeRequest, match="private or internal"):
        check_input_url("https://internal.corp.example/master.m3u8", settings=deployed)


def test_public_hostname_is_allowed(deployed, monkeypatch):
    import ipaddress
    monkeypatch.setattr(safety, "_resolve", lambda host: {ipaddress.ip_address("93.184.216.34")})
    check_input_url("https://cdn.example.com/live/master.m3u8", settings=deployed)
    check_input_url("rtmp://cdn.example.com/app/key", settings=deployed)


@pytest.mark.parametrize("url", ["/etc/passwd", "file:///etc/passwd", r"C:\videos\a.mp4"])
def test_local_files_refused_when_deployed(deployed, url):
    with pytest.raises(UnsafeRequest, match="local file"):
        check_input_url(url, settings=deployed)


def test_unsupported_scheme_refused(deployed):
    with pytest.raises(UnsafeRequest, match="scheme"):
        check_input_url("gopher://example.com/", settings=deployed)


def test_metadata_service_refused_even_on_local(tmp_path):
    s = make_settings(tmp_path)  # local: private hosts and files allowed
    check_input_url("http://192.168.1.10/a.m3u8", settings=s)
    check_input_url("/videos/a.mp4", settings=s)
    with pytest.raises(UnsafeRequest):
        check_input_url("http://169.254.169.254/latest/", settings=s)


def test_hls_resolver_refuses_internal_variant(monkeypatch):
    from hls_input import resolve_live_input
    master = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1920x1080\n"
              "http://169.254.169.254/latest/meta-data/\n")
    res = resolve_live_input("https://cdn.example.com/master.m3u8", "HLS",
                             fetch=lambda u, timeout=10: (master, u),
                             guard=lambda u: check_input_url(u))
    assert res["url"] == "https://cdn.example.com/master.m3u8"
    assert "refused" in res["error"]


# ------------------------------------------------------------------------ migrations ---
def test_upgrade_builds_the_same_schema_as_the_models(tmp_path):
    import migrations
    from database import Base
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    migrations.upgrade(engine)
    insp = inspect(engine)
    for table in Base.metadata.sorted_tables:
        model_cols = {c.name for c in table.columns}
        db_cols = {c["name"] for c in insp.get_columns(table.name)}
        assert model_cols == db_cols, f"{table.name}: {model_cols ^ db_cols}"
    assert migrations.schema_status(engine)["ok"] is True


def test_pre_alembic_database_is_adopted_not_recreated(tmp_path):
    """A database made by the old create_all(), missing later columns and holding data."""
    import migrations
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE jobs (id INTEGER PRIMARY KEY, job_id VARCHAR(36), "
                          "type VARCHAR(4), status VARCHAR(10), name VARCHAR(255), "
                          "created_at DATETIME)"))
        conn.execute(text("CREATE TABLE job_variants (id INTEGER PRIMARY KEY, job_id VARCHAR(36))"))
        conn.execute(text("CREATE TABLE job_clips (id INTEGER PRIMARY KEY, job_id VARCHAR(36))"))
        conn.execute(text("INSERT INTO jobs (job_id, type, status, name) "
                          "VALUES ('keep-me', 'LIVE', 'STOPPED', 'old')"))
    migrations.upgrade(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("jobs")}
    assert "loop_input" in cols
    assert {c["name"] for c in inspect(engine).get_columns("job_variants")} >= {"av1_preset", "av1_segment_ext"}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT name FROM jobs WHERE job_id='keep-me'")).scalar() == "old"
    assert migrations.schema_status(engine)["ok"] is True


def test_drift_is_reported(tmp_path):
    import migrations
    engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    st = migrations.schema_status(engine)
    assert st["ok"] is False and "migrations upgrade" in st["detail"]


# ------------------------------------------------------------------- restart reconcile ---
@pytest.fixture()
def db(tmp_path):
    from database import Base
    engine = create_engine(f"sqlite:///{tmp_path / 'r.db'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _add(Session, **kw):
    from database import Job, JobVariant
    s = Session()
    job = Job(**{"name": kw.get("job_id"), "input_url": "https://cdn.example.com/a.m3u8",
                 "input_type": "HLS", "output_type": "HLS", "output_destination": "LOCAL",
                 "local_path": "/tmp/x", **kw})
    s.add(job)
    s.add(JobVariant(job_id=kw["job_id"], width=1280, height=720, video_codec="libx264",
                     video_bitrate=2000000, framerate="25", gop=50, audio_codec="aac",
                     audio_bitrate=128000, sample_rate=48000))
    s.commit()
    s.close()


def _status(Session, job_id):
    from database import Job
    s = Session()
    try:
        j = s.query(Job).filter(Job.job_id == job_id).first()
        return j.status, j.error_message
    finally:
        s.close()


def test_reconcile_fails_vod_and_resumes_live_under_same_id(tmp_path, db, monkeypatch):
    import lifecycle
    import routes.live_routes as lr
    monkeypatch.setattr(lr, "_update_live_status_in_db", lambda *a, **k: None)
    _add(db, job_id="vod-1", type="VOD", status="RUNNING")
    _add(db, job_id="live-1", type="LIVE", status="RUNNING", loop_input=True)
    _add(db, job_id="done-1", type="VOD", status="COMPLETED")
    started = []

    def fake_start(cfg, db_update_callback=None):
        started.append(cfg)
        return {"success": True}

    s = make_settings(tmp_path, resume_live=True)
    counts = lifecycle.reconcile_jobs(s, db, start_live=fake_start)
    assert counts["vod_failed"] == 1 and counts["live_resumed"] == 1
    assert _status(db, "vod-1") == ("FAILED", lifecycle.INTERRUPTED)
    assert _status(db, "done-1")[0] == "COMPLETED"
    assert started[0]["channel_id"] == "live-1"          # same job, no duplicate
    assert started[0]["loop_input"] is True
    assert started[0]["variants"][0]["height"] == 720


def test_reconcile_stops_live_when_resume_disabled(tmp_path, db):
    import lifecycle
    _add(db, job_id="live-2", type="LIVE", status="RUNNING")
    s = make_settings(tmp_path, resume_live=False)
    counts = lifecycle.reconcile_jobs(s, db, start_live=lambda *a, **k: pytest.fail("must not start"))
    assert counts["live_stopped"] == 1
    assert _status(db, "live-2")[0] == "STOPPED"


def test_a_channel_that_was_starting_is_started_again(tmp_path, db, monkeypatch):
    import lifecycle
    import routes.live_routes as lr
    monkeypatch.setattr(lr, "_update_live_status_in_db", lambda *a, **k: None)
    _add(db, job_id="live-4", type="LIVE", status="PENDING")
    started = []
    s = make_settings(tmp_path, resume_live=True)
    counts = lifecycle.reconcile_jobs(s, db, start_live=lambda cfg, **k: started.append(cfg) or {"success": True})
    assert counts["live_resumed"] == 1 and started[0]["channel_id"] == "live-4"


def test_failed_resume_marks_channel_failed(tmp_path, db, monkeypatch):
    import lifecycle
    import routes.live_routes as lr
    calls = []
    monkeypatch.setattr(lr, "_update_live_status_in_db", lambda *a: calls.append(a))
    _add(db, job_id="live-3", type="LIVE", status="RUNNING")
    s = make_settings(tmp_path, resume_live=True)
    counts = lifecycle.reconcile_jobs(s, db, start_live=lambda *a, **k: {"success": False, "error": "boom"})
    assert counts["live_failed"] == 1
    assert calls[0][0] == "live-3" and calls[0][1] == "FAILED"


def test_startup_removes_orphaned_work_dirs_and_old_logs(tmp_path):
    import time
    import lifecycle
    s = make_settings(tmp_path, log_retention_days=30)
    (s.work_dir / "vod_abcd_1").mkdir(parents=True)
    (s.work_dir / "keep_me").mkdir()
    s.log_dir.mkdir()
    old = s.log_dir / "Old_Channel.log"
    old.write_text("x")
    os.utime(old, (time.time() - 40 * 86400,) * 2)
    fresh = s.log_dir / "New_Channel.log"
    fresh.write_text("y")
    assert lifecycle.cleanup_work_dir(s) == 1
    assert (s.work_dir / "keep_me").exists()
    assert lifecycle.prune_logs(s) == 1
    assert not old.exists() and fresh.exists()


def test_channel_log_rotation_keeps_previous_runs(tmp_path):
    from logging_setup import rotate_channel_log
    log = tmp_path / "Ch.log"
    for run in range(5):
        rotate_channel_log(log)
        log.write_text(f"run{run}")
    assert log.read_text() == "run4"
    assert (tmp_path / "Ch.log.1").read_text() == "run3"
    assert (tmp_path / "Ch.log.3").read_text() == "run1"
    assert not (tmp_path / "Ch.log.4").exists()


# --------------------------------------------------------------------- health/metrics ---
@pytest.fixture()
def client(tmp_path, monkeypatch):
    import database
    import migrations
    from flask import Flask
    from routes.health_routes import health_bp
    engine = create_engine(f"sqlite:///{tmp_path / 'h.db'}", connect_args={"check_same_thread": False})
    migrations.upgrade(engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    s = make_settings(tmp_path, ffmpeg_path="definitely-not-ffmpeg", ffprobe_path="definitely-not-ffprobe")
    monkeypatch.setattr(config, "get_settings", lambda: s)
    import routes.health_routes as hr
    monkeypatch.setattr(hr, "get_settings", lambda: s)
    app = Flask(__name__)
    app.register_blueprint(health_bp)
    return app.test_client()


def test_health_reports_degraded_tools_but_answers_200(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.get_json()
    assert body["checks"]["database"]["ok"] is True
    assert body["checks"]["schema"]["ok"] is True
    assert body["status"] == "degraded"
    assert "ffmpeg" in body["degraded"] and "database" not in body["degraded"]


def test_metrics_exposes_prometheus_text(client):
    r = client.get("/api/metrics")
    assert r.status_code == 200
    text_body = r.get_data(as_text=True)
    assert "transcoder_up{env=\"local\"} 1" in text_body
    assert "transcoder_database_up{env=\"local\"} 1" in text_body
    assert "# TYPE transcoder_live_channels_running gauge" in text_body


def test_s3_destination_needs_a_bucket_from_job_or_environment(tmp_path):
    from safety import check_s3_destination
    none = make_settings(tmp_path, s3_bucket="")
    env_default = make_settings(tmp_path, s3_bucket="tvplus-transcoder-dev")
    job = {"output_destination": "S3", "output_type": "HLS"}
    assert "S3 bucket is required" in check_s3_destination(job, none)
    assert check_s3_destination(job, env_default) is None
    assert check_s3_destination({**job, "s3_bucket": "own"}, none) is None
    assert check_s3_destination({"output_destination": "LOCAL"}, none) is None
