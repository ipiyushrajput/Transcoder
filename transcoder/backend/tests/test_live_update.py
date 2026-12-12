"""Tests for editing a Live channel in place.

The core guarantee: editing a live channel UPDATES the existing job record and
never creates a duplicate, keeping the same job_id, for both running and
stopped channels.

Runs against an in-memory sqlite DB with the real Flask blueprint; the
transcoder process layer is stubbed so no FFmpeg is spawned.
"""
import os
import sys

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402
from database import Base, Job, JobVariant  # noqa: E402


BASE_PAYLOAD = {
    "name": "My-Live-Channel",
    "input_url": "https://cdn.example.com/live/master.m3u8",
    "input_type": "HLS",
    "output_type": "HLS",
    "output_destination": "LOCAL",
    "local_path": "/tmp/live-out",
    "master_filename": "live",
    "segment_length": 4,
    "hls_list_size": 6,
    "preset": "veryfast",
    "variants": [{
        "width": 1280, "height": 720, "video_codec": "libx264",
        "video_bitrate": 2000000, "framerate": "25", "gop": 50,
        "audio_codec": "aac", "audio_bitrate": 128000, "sample_rate": 48000,
    }],
}


@pytest.fixture()
def app_client(monkeypatch):
    """Flask test client wired to sqlite, with the process layer stubbed."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", Session)

    import routes.live_routes as lr
    monkeypatch.setattr(lr, "get_db", lambda: Session())

    started, stopped = [], []

    def fake_start(config, db_update_callback=None):
        started.append(config)
        return {"success": True, "channel_id": config["channel_id"],
                "status": "RUNNING", "playback_url": "file:///tmp/live-out/live.m3u8",
                "pid": 4242}

    def fake_stop(channel_id, db_update_callback=None):
        stopped.append(channel_id)
        return {"success": True, "message": "Channel stopped"}

    monkeypatch.setattr(lr, "start_live_channel", fake_start)
    monkeypatch.setattr(lr, "stop_live_channel", fake_stop)
    monkeypatch.setattr(lr, "validate_av1_variants", lambda v: None)

    app = Flask(__name__)
    app.register_blueprint(lr.live_bp)
    client = app.test_client()
    client.started, client.stopped, client.Session = started, stopped, Session
    return client


def _start_channel(client, **overrides):
    payload = {**BASE_PAYLOAD, **overrides}
    resp = client.post("/api/live/start", json=payload)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["channel_id"]


def _jobs(client):
    s = client.Session()
    try:
        return s.query(Job).all()
    finally:
        s.close()


# ------------------------------------------------------- start & persistence ---
def test_start_creates_one_job_and_persists_loop_flag(app_client):
    cid = _start_channel(app_client, loop_input=True)
    jobs = _jobs(app_client)
    assert len(jobs) == 1
    assert jobs[0].job_id == cid
    assert bool(jobs[0].loop_input) is True


def test_loop_input_defaults_to_false(app_client):
    _start_channel(app_client)
    assert bool(_jobs(app_client)[0].loop_input) is False


# --------------------------------------------------------------- editing ---
def test_editing_running_channel_updates_in_place_without_duplicating(app_client):
    cid = _start_channel(app_client)

    resp = app_client.post("/api/live/update", json={
        **BASE_PAYLOAD, "channel_id": cid,
        "name": "Renamed-Channel", "segment_length": 8, "loop_input": True,
    })
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()

    jobs = _jobs(app_client)
    assert len(jobs) == 1, "editing must not create a second job"
    assert jobs[0].job_id == cid, "job_id must be preserved across an edit"
    assert jobs[0].name == "Renamed-Channel"
    assert jobs[0].segment_length == 8
    assert bool(jobs[0].loop_input) is True
    assert body["was_running"] is True
    assert body["status"] == "RUNNING"


def test_running_channel_is_stopped_before_restart(app_client):
    cid = _start_channel(app_client)
    app_client.post("/api/live/update", json={**BASE_PAYLOAD, "channel_id": cid})
    # existing process torn down first, then restarted under the same id
    assert app_client.stopped == [cid]
    assert [c["channel_id"] for c in app_client.started] == [cid, cid]


def test_editing_stopped_channel_updates_and_starts_same_id(app_client):
    cid = _start_channel(app_client)
    s = app_client.Session()
    s.query(Job).filter(Job.job_id == cid).update({"status": "STOPPED"})
    s.commit()
    s.close()

    resp = app_client.post("/api/live/update", json={
        **BASE_PAYLOAD, "channel_id": cid, "preset": "ultrafast"})
    assert resp.status_code == 200
    assert resp.get_json()["was_running"] is False

    jobs = _jobs(app_client)
    assert len(jobs) == 1 and jobs[0].job_id == cid
    assert jobs[0].preset == "ultrafast"
    assert jobs[0].status == "RUNNING"
    # a stopped channel has no live process, so no stop call is issued
    assert app_client.stopped == []


def test_edit_can_save_config_without_starting(app_client):
    cid = _start_channel(app_client)
    app_client.started.clear()
    resp = app_client.post("/api/live/update", json={
        **BASE_PAYLOAD, "channel_id": cid, "preset": "fast", "auto_start": False})
    assert resp.status_code == 200
    assert app_client.started == [], "auto_start=false must not launch the channel"
    assert _jobs(app_client)[0].preset == "fast"


def test_edit_replaces_the_variant_ladder(app_client):
    cid = _start_channel(app_client)
    new_variants = [
        {"width": 1920, "height": 1080, "video_codec": "libx264", "video_bitrate": 5000000,
         "framerate": "25", "gop": 50, "audio_codec": "aac", "audio_bitrate": 128000,
         "sample_rate": 48000},
        {"width": 640, "height": 360, "video_codec": "libx264", "video_bitrate": 800000,
         "framerate": "25", "gop": 50, "audio_codec": "aac", "audio_bitrate": 96000,
         "sample_rate": 48000},
    ]
    app_client.post("/api/live/update", json={
        **BASE_PAYLOAD, "channel_id": cid, "variants": new_variants})

    s = app_client.Session()
    try:
        rows = s.query(JobVariant).filter(JobVariant.job_id == cid).all()
    finally:
        s.close()
    assert sorted(r.height for r in rows) == [360, 1080], "old rungs must be replaced, not appended"


def test_update_unknown_channel_returns_404(app_client):
    resp = app_client.post("/api/live/update", json={**BASE_PAYLOAD, "channel_id": "does-not-exist"})
    assert resp.status_code == 404


def test_update_requires_channel_id(app_client):
    resp = app_client.post("/api/live/update", json=BASE_PAYLOAD)
    assert resp.status_code == 400


def test_update_rejects_editing_a_vod_job(app_client):
    cid = _start_channel(app_client)
    s = app_client.Session()
    s.query(Job).filter(Job.job_id == cid).update({"type": "VOD"})
    s.commit()
    s.close()
    resp = app_client.post("/api/live/update", json={**BASE_PAYLOAD, "channel_id": cid})
    assert resp.status_code == 400
    assert "LIVE" in resp.get_json()["error"]


def test_update_validates_required_fields(app_client):
    cid = _start_channel(app_client)
    resp = app_client.post("/api/live/update", json={"channel_id": cid, "variants": []})
    assert resp.status_code == 400


def test_live_jobs_never_report_a_progress_percentage(app_client, monkeypatch):
    """Live has no known end, so the jobs list must not hand the UI a
    percentage — the UI renders "In Progress" instead of a progress bar."""
    cid = _start_channel(app_client)

    import routes.common_routes as cr
    monkeypatch.setattr(cr, "get_db", lambda: app_client.Session())
    monkeypatch.setattr(cr, "get_live_channel_status",
                        lambda _id: {"status": "RUNNING", "progress_pct": None,
                                     "loop": True, "restart_count": 2})

    app = Flask(__name__)
    app.register_blueprint(cr.common_bp)
    resp = app.test_client().get("/api/jobs")
    assert resp.status_code == 200

    jobs = resp.get_json()["jobs"]
    live = next(j for j in jobs if j["job_id"] == cid)
    assert live["type"] == "LIVE"
    assert live["status"] == "RUNNING"
    assert live["progress_pct"] is None
    assert live["loop_active"] is True
    assert live["restart_count"] == 2


def test_repeated_edits_never_accumulate_jobs(app_client):
    cid = _start_channel(app_client)
    for i in range(4):
        r = app_client.post("/api/live/update", json={
            **BASE_PAYLOAD, "channel_id": cid, "segment_length": 2 + i})
        assert r.status_code == 200
    jobs = _jobs(app_client)
    assert len(jobs) == 1
    assert jobs[0].segment_length == 5


# ------------------------------------------------- write-only MediaPackage password ---
def test_api_never_returns_mediapackage_password(app_client, monkeypatch):
    cid = _start_channel(app_client, output_destination="MEDIAPACKAGE",
                         mediapackage_url="https://mp.example.com/in/v2/x/channel",
                         mediapackage_user="user", mediapackage_password="hunter2")
    import routes.common_routes as cr
    monkeypatch.setattr(cr, "get_db", lambda: app_client.Session())
    app = Flask(__name__)
    app.register_blueprint(cr.common_bp)
    body = app.test_client().get(f"/api/jobs/{cid}").get_json()
    assert "mediapackage_password" not in body
    assert body["mediapackage_password_set"] is True
    assert "hunter2" not in str(body)
    listing = app.test_client().get("/api/jobs").get_json()
    assert "hunter2" not in str(listing)


def test_edit_with_blank_password_keeps_the_stored_one(app_client):
    cid = _start_channel(app_client, output_destination="MEDIAPACKAGE",
                         mediapackage_url="https://mp.example.com/x", mediapackage_user="u",
                         mediapackage_password="hunter2")
    r = app_client.post("/api/live/update", json={
        **BASE_PAYLOAD, "channel_id": cid, "output_destination": "MEDIAPACKAGE",
        "mediapackage_url": "https://mp.example.com/x", "mediapackage_user": "u",
        "mediapackage_password": ""})
    assert r.status_code == 200
    assert _jobs(app_client)[0].mediapackage_password == "hunter2"
    # and the restarted process got it too
    assert app_client.started[-1]["mediapackage_password"] == "hunter2"


def test_live_start_refused_when_channel_cap_reached(app_client, monkeypatch):
    import routes.live_routes as lr
    monkeypatch.setattr(lr, "list_active_live_channels", lambda: [{}] * 10)
    resp = app_client.post("/api/live/start", json=BASE_PAYLOAD)
    assert resp.status_code == 429
    assert _jobs(app_client) == []


def test_start_and_edit_record_the_ffmpeg_pid(app_client):
    """The startup reconcile needs the PID to stop an FFmpeg a crash left running."""
    cid = _start_channel(app_client)
    assert _jobs(app_client)[0].process_pid == 4242
    app_client.post("/api/live/update", json={**BASE_PAYLOAD, "channel_id": cid, "auto_start": False})
    assert _jobs(app_client)[0].process_pid is None
