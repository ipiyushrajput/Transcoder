"""Tests for editing a Live channel in place.

The core guarantee: editing a live channel UPDATES the existing job record and
never creates a duplicate, keeping the same job_id, for both running and
stopped channels.

Runs against an in-memory sqlite DB with the real Flask blueprint; the
transcoder process layer is stubbed so no FFmpeg is spawned.
"""
import json
import os
import sys
import time
import threading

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
def app_client(monkeypatch, tmp_path):
    """Flask test client wired to sqlite, with the process layer stubbed."""
    engine = create_engine(f"sqlite:///{tmp_path}/jobs.db")      # a file: starts save from their own thread
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", Session)

    import routes.live_routes as lr
    monkeypatch.setattr(lr, "get_db", lambda: Session())

    started, stopped = [], []

    def fake_start(config, db_update_callback=None, cancelled=None):
        started.append(config)
        if client.behave:
            return client.behave(config, cancelled)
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
    client.started, client.stopped, client.Session, client.behave = started, stopped, Session, None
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


# ------------------------------------------------------- Start button and slow inputs ---
def _status(client, cid):
    return next(j for j in _jobs(client) if j.job_id == cid)


def _until(check, seconds=5):
    end = time.time() + seconds
    while not check():
        assert time.time() < end, "did not happen in time"
        time.sleep(0.02)


@pytest.fixture()
def slow(app_client, monkeypatch):
    """Starts hang on the input until `release` is set, then give `outcome`."""
    import routes.live_routes as lr
    monkeypatch.setattr(lr, "START_WAIT_SECONDS", 0.1)
    app_client.release = threading.Event()
    app_client.outcome = {"success": True, "playback_url": "file:///x.m3u8", "pid": 77}

    def hang(config, cancelled):
        app_client.release.wait(5)
        if cancelled is not None and cancelled.is_set():
            return {"success": False, "cancelled": True, "error": "Stopped"}
        return app_client.outcome
    app_client.hang = hang
    yield app_client
    app_client.release.set()
    _until(lambda: not lr._starting)


@pytest.mark.parametrize("status", ["STOPPED", "FAILED", "COMPLETED"])
def test_start_button_runs_the_saved_settings_again(app_client, status):
    cid = _start_channel(app_client, segment_length=7, output_destination="MEDIAPACKAGE", mediapackage_user="u",
                         mediapackage_url="https://mp.example.com/x", mediapackage_password="hunter2",
                         ad_markers={"input": "passthrough"})
    s = app_client.Session()
    s.query(Job).update({"status": status, "error_message": "old"})
    s.commit()
    s.close()
    r = app_client.post(f"/api/live/{cid}/start", json={})
    assert r.status_code == 200 and r.get_json()["channel_id"] == cid, r.get_json()
    first, again = app_client.started
    assert again["mediapackage_password"] == "hunter2" and again["segment_length"] == 7
    assert again["ad_markers"] == {"input": "passthrough"} and again["variants"][0]["width"] == first["variants"][0]["width"]
    (job,) = _jobs(app_client)
    assert (job.status, job.error_message, job.completed_at, job.process_pid) == ("RUNNING", None, None, 4242)


def test_start_button_refusals(app_client, monkeypatch):
    import routes.live_routes as lr
    assert app_client.post("/api/live/nope/start", json={}).status_code == 404
    cid = _start_channel(app_client)
    monkeypatch.setattr(lr, "list_active_live_channels", lambda: [{"channel_id": cid}])
    r = app_client.post(f"/api/live/{cid}/start", json={})
    assert r.status_code == 200 and "already running" in r.get_json()["message"] and len(app_client.started) == 1
    s = app_client.Session()
    s.add(Job(job_id="vod-1", type="VOD", status="COMPLETED", name="v"))
    s.commit()
    s.close()
    assert app_client.post("/api/live/vod-1/start", json={}).status_code == 400


def test_a_slow_input_answers_starting_and_the_row_tells_the_rest(slow):
    cid = _start_channel(slow)
    slow.behave = slow.hang
    r = slow.post("/api/live/update", json={**BASE_PAYLOAD, "channel_id": cid, "name": "Edited"})
    assert r.status_code == 202 and r.get_json()["status"] == "PENDING"
    assert (_status(slow, cid).status, _status(slow, cid).name) == ("PENDING", "Edited")
    # Pressing again says why, instead of a puzzling conflict.
    for path, body in (("/api/live/update", {**BASE_PAYLOAD, "channel_id": cid}), (f"/api/live/{cid}/start", {})):
        again = slow.post(path, json=body)
        assert again.status_code == 409 and "still starting" in again.get_json()["error"]
    slow.release.set()
    _until(lambda: _status(slow, cid).status == "RUNNING")
    assert _status(slow, cid).process_pid == 77 and len(_jobs(slow)) == 1


def test_edits_survive_a_start_that_fails(slow):
    cid = _start_channel(slow)
    slow.behave, slow.outcome = slow.hang, {"success": False, "error": "The input did not answer within 30 s"}
    assert slow.post("/api/live/update", json={**BASE_PAYLOAD, "channel_id": cid, "segment_length": 9}).status_code == 202
    slow.release.set()
    _until(lambda: _status(slow, cid).status == "FAILED")
    job = _status(slow, cid)
    assert "did not answer" in job.error_message and job.segment_length == 9
    assert job.started_at is None                      # never on air: no "on air for" from the last run
    slow.behave = None
    assert slow.post(f"/api/live/{cid}/start", json={}).status_code == 200
    assert slow.started[-1]["segment_length"] == 9


def test_stop_cancels_a_channel_that_is_starting(slow, monkeypatch):
    import routes.live_routes as lr
    slow.behave = slow.hang
    r = slow.post("/api/live/start", json=BASE_PAYLOAD)
    cid = r.get_json()["channel_id"]
    assert r.status_code == 202 and _status(slow, cid).status == "PENDING"      # saved before it runs
    monkeypatch.setattr(lr, "stop_live_channel", lambda c, **k: {"success": False, "error": "Channel not found"})
    assert slow.post("/api/live/stop", json={"channel_id": cid}).status_code == 200
    assert _status(slow, cid).status == "STOPPED"
    slow.release.set()
    time.sleep(0.2)
    assert _status(slow, cid).status == "STOPPED"
    slow.behave = None
    assert slow.post(f"/api/live/{cid}/start", json={}).status_code == 200      # not blocked by the old start


def test_starting_channels_count_for_the_limit(slow, monkeypatch):
    import routes.live_routes as lr
    monkeypatch.setattr(lr, "list_active_live_channels", lambda: [{"channel_id": f"x{i}"} for i in range(9)])
    slow.behave = slow.hang
    assert slow.post("/api/live/start", json=BASE_PAYLOAD).status_code == 202
    assert slow.post("/api/live/start", json=BASE_PAYLOAD).status_code == 429


def test_a_new_channel_that_fails_at_once_leaves_no_row(app_client):
    app_client.behave = lambda cfg, cancelled: {"success": False, "error": "RTMP output URL required"}
    r = app_client.post("/api/live/start", json=BASE_PAYLOAD)
    assert r.status_code == 500 and "RTMP" in r.get_json()["error"] and _jobs(app_client) == []


def test_probe_limit_is_for_this_thread_and_block_only():
    import media
    usual = media._probe_timeout()
    with media.probe_limit(3):
        assert media._probe_timeout() == 3
        seen = []
        t = threading.Thread(target=lambda: seen.append(media._probe_timeout()))
        t.start()
        t.join()
    assert seen == [usual] and media._probe_timeout() == usual


# ------------------------------------------------------------------------ several inputs ---
CAMS = {"inputs": [{"id": "a", "name": "Camera 1", "url": "https://1.1.1.1/a.m3u8", "type": "HLS"},
                   {"id": "b", "name": "Camera 2", "url": "srt://1.1.1.1:9000", "type": "SRT"}], "default_input": "b"}


def _options(client, cid):
    return json.loads(_status(client, cid).options_json)


def test_inputs_are_saved_and_the_default_is_the_jobs_input(app_client):
    cid = _start_channel(app_client, **CAMS)
    job = _status(app_client, cid)
    assert (job.input_url, job.input_type) == ("srt://1.1.1.1:9000", "SRT")
    assert [i["name"] for i in _options(app_client, cid)["inputs"]] == ["Camera 1", "Camera 2"]
    r = app_client.post("/api/live/start", json={**BASE_PAYLOAD, "inputs": [dict(CAMS["inputs"][0], name="")]})
    assert r.status_code == 400 and "name" in r.get_json()["error"]


def test_start_uses_the_default_and_a_resume_the_input_that_was_on_air(app_client):
    import live_inputs
    import routes.live_routes as lr
    from lifecycle import _live_config_from_job
    cid = _start_channel(app_client, **CAMS)
    lr.save_live_options(cid, {"active_input": "a"})
    s = app_client.Session()
    resumed = _live_config_from_job(s.query(Job).first(), s.query(JobVariant).all())
    s.close()
    assert live_inputs.starting_input(resumed)["id"] == "a"
    assert app_client.post(f"/api/live/{cid}/start", json={}).status_code == 200
    assert live_inputs.starting_input(app_client.started[-1])["id"] == "b"
    assert "active_input" not in _options(app_client, cid)
    # An edit that sends one input again leaves a channel like any other.
    app_client.post("/api/live/update", json={**BASE_PAYLOAD, "channel_id": cid})
    assert "inputs" not in _options(app_client, cid)


def test_inputs_of_a_running_channel(app_client, monkeypatch):
    import live_transcoder as lt
    cid = _start_channel(app_client, **CAMS)
    assert app_client.get(f"/api/live/{cid}/inputs").status_code == 404                # not running here
    cfg = dict(app_client.started[-1])
    monkeypatch.setitem(lt._live_channels, cid, {"channel_config": cfg, "output_type": "HLS", "active_input": "b",
                                                 "switch": None, "publisher": None, "loop": False})
    monkeypatch.setitem(lt._live_locks, cid, threading.Lock())
    now = app_client.get(f"/api/live/{cid}/inputs").get_json()
    assert (now["active"], now["default_input"], now["switching"]) == ("b", "b", None)
    more = now["items"] + [{"id": "c", "name": "Stadium", "url": "rtmp://1.1.1.1/live/x", "type": "RTMP", "loop": False}]
    r = app_client.put(f"/api/live/{cid}/inputs", json={"inputs": more, "default_input": "c", "auto_switch": True})
    assert r.status_code == 200 and r.get_json()["auto_switch"] is True, r.get_json()
    assert _status(app_client, cid).input_url == "rtmp://1.1.1.1/live/x" and len(_options(app_client, cid)["inputs"]) == 3
    for changed in ([more[0], more[2]], [more[0], dict(more[1], url="srt://1.1.1.1:1"), more[2]]):
        r = app_client.put(f"/api/live/{cid}/inputs", json={"inputs": changed})
        assert r.status_code == 400 and "on air" in r.get_json()["error"]
    assert app_client.post(f"/api/live/{cid}/inputs/switch", json={"input": "zz"}).status_code == 404
    assert app_client.post(f"/api/live/{cid}/inputs/switch", json={"cancel": True}).status_code == 409
    assert app_client.post(f"/api/live/{cid}/inputs/switch", json={"input": "b"}).get_json()["message"].endswith("already on air.")
    assert app_client.post("/api/live/inputs/check", json={"url": "http://169.254.169.254/x", "type": "HTTP"}).status_code == 400
