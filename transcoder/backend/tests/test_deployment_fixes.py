"""Deployment fixes: safe default directories, local without a database, the config check,
and output that never stays on the server for S3 / MediaPackage destinations."""
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

_KEYS = ["TRANSCODER_ENV", "TRANSCODER_DATA_DIR", "TRANSCODER_LOG_DIR", "TRANSCODER_WORK_DIR",
         "TRANSCODER_OUTPUT_ROOT", "DB_ENGINE", "DB_HOST", "DB_USER", "DB_PASSWORD", "DB_PASS",
         "DB_NAME"]


@pytest.fixture()
def env(monkeypatch, tmp_path):
    for k in _KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(config, "SERVER_DATA_DIR", tmp_path / "no-server-dir")

    def load(env_text=None, **values):
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        path = tmp_path / "test.env"
        if env_text is not None:
            path.write_bytes(env_text.encode())
        return config.load_settings(env_file=path if env_text is not None else tmp_path / "absent.env")

    yield load
    config.reset_settings()


# ------------------------------------------------------------ writable defaults ---
def test_server_data_dir_is_the_default_when_it_exists(env, monkeypatch, tmp_path):
    """The reported crash: no directory keys in .env made the service try to create
    /opt/transcoder/backend/logs, which it may not write. With the server data tree present,
    every writable path defaults inside it."""
    server = tmp_path / "var-lib-transcoder"
    server.mkdir()
    monkeypatch.setattr(config, "SERVER_DATA_DIR", server)
    s = env(TRANSCODER_ENV="dev")
    assert s.data_dir == server
    assert s.log_dir == server / "logs"
    assert s.work_dir == server / "work"
    assert s.output_root == server / "output"


def test_log_dir_follows_data_dir(env, tmp_path):
    s = env(TRANSCODER_DATA_DIR=str(tmp_path / "data"))
    assert s.log_dir == tmp_path / "data" / "logs"


def test_unwritable_log_dir_does_not_stop_logging_setup(env, tmp_path, monkeypatch):
    import logging_setup
    monkeypatch.setattr(logging_setup, "_CONFIGURED", False)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    s = env(TRANSCODER_LOG_DIR=str(blocker / "logs"))  # a path that can never be created
    logging_setup.configure_logging(s)                    # must not raise


# ------------------------------------------------------ local without a database ---
def test_local_without_credentials_uses_sqlite(env):
    s = env(TRANSCODER_ENV="local")
    assert s.db_engine == "sqlite"
    assert "sqlite" in s.db_note
    assert config.config_problems(s) == []


def test_local_with_explicit_sqlite(env):
    assert env(TRANSCODER_ENV="local", DB_ENGINE="sqlite").db_engine == "sqlite"


def test_local_with_credentials_keeps_mysql(env):
    s = env(TRANSCODER_ENV="local", DB_USER="u", DB_PASSWORD="p")
    assert s.db_engine == "mysql"


def test_dev_never_falls_back_and_reports_what_is_missing(env):
    s = env(TRANSCODER_ENV="dev")
    assert s.db_engine == "mysql"
    problems = config.config_problems(s)
    assert any("DB_USER" in p and "DB_PASSWORD" in p for p in problems)


def test_windows_line_endings_and_quotes_in_env_file(env):
    s = env(env_text='TRANSCODER_ENV=local\r\nDB_ENGINE="sqlite"\r\n')
    assert s.env == "local"
    assert s.db_engine == "sqlite"


def test_unwritable_directory_is_a_problem(env, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    s = env(TRANSCODER_ENV="local", TRANSCODER_WORK_DIR=str(blocker / "work"))
    assert any("TRANSCODER_WORK_DIR" in p for p in config.config_problems(s))


def test_config_check_cli(env, monkeypatch, capsys):
    ok = env(TRANSCODER_ENV="local", DB_ENGINE="sqlite")
    bad = env(TRANSCODER_ENV="dev", DB_ENGINE="mysql")
    monkeypatch.setattr(config, "load_settings", lambda *a, **k: ok)
    assert config._cli(["check"]) == 0
    assert "sqlite" in capsys.readouterr().out
    monkeypatch.setattr(config, "load_settings", lambda *a, **k: bad)
    assert config._cli(["check"]) == 1
    assert "needs MySQL" in capsys.readouterr().out


# ------------------------------------------------------------------- S3 uploads ---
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


def _keys(client):
    return {o["Key"] for o in client.list_objects_v2(Bucket="out").get("Contents", [])}


def test_live_segment_uploaded_on_rename_then_deleted_locally(s3, tmp_path):
    """FFmpeg (hls_flags temp_file) writes name.tmp then renames: the complete segment is
    uploaded with the right type and removed from the server; playlists stay locally."""
    from s3_uploader import start_live_upload_watcher
    from live_transcoder import _stop_watchers
    observer, handler, periodic = start_live_upload_watcher(str(tmp_path), "out", "dev/ch1", s3)
    try:
        seg_tmp = tmp_path / "seg_720p_00001.ts.tmp"
        seg_tmp.write_bytes(b"\x47" * 188 * 50)
        seg_tmp.rename(tmp_path / "seg_720p_00001.ts")
        pl_tmp = tmp_path / "live_720p.m3u8.tmp"
        pl_tmp.write_text("#EXTM3U\n#EXTINF:4,\nseg_720p_00001.ts\n")
        pl_tmp.rename(tmp_path / "live_720p.m3u8")
        deadline = time.time() + 10
        while time.time() < deadline and "dev/ch1/live_720p.m3u8" not in _keys(s3):
            time.sleep(0.1)
    finally:
        _stop_watchers({"observer": observer, "handler": handler, "periodic": periodic})

    assert {"dev/ch1/seg_720p_00001.ts", "dev/ch1/live_720p.m3u8"} <= _keys(s3)
    assert not (tmp_path / "seg_720p_00001.ts").exists(), "segment must not stay on the server"
    assert (tmp_path / "live_720p.m3u8").exists()
    head = s3.head_object(Bucket="out", Key="dev/ch1/seg_720p_00001.ts")
    assert head["ContentLength"] == 188 * 50, "the complete segment, not a partial one"
    assert head["ContentType"] == "video/mp2t"
    pl = s3.head_object(Bucket="out", Key="dev/ch1/live_720p.m3u8")
    assert pl["ContentType"] == "application/vnd.apple.mpegurl"
    assert pl["CacheControl"] == "max-age=1"


def test_temp_files_are_never_uploaded(s3, tmp_path):
    from s3_uploader import S3UploadHandler, PeriodicUploader
    (tmp_path / "seg_1.ts.tmp").write_bytes(b"partial")
    PeriodicUploader(S3UploadHandler(s3, "out", "p", str(tmp_path)), settle=0).scan_once()
    assert _keys(s3) == set()


def test_periodic_sweep_waits_until_a_file_settles(s3, tmp_path):
    from s3_uploader import S3UploadHandler, PeriodicUploader
    (tmp_path / "seg_1.ts").write_bytes(b"being written")
    sweep = PeriodicUploader(S3UploadHandler(s3, "out", "p", str(tmp_path)), settle=30)
    sweep.scan_once()
    assert _keys(s3) == set()
    sweep.settle = 0
    sweep.scan_once()
    assert _keys(s3) == {"p/seg_1.ts"}


def test_vod_directory_upload_reports_failures(tmp_path):
    from s3_uploader import S3UploadError, upload_directory_to_s3

    class Flaky:
        def upload_file(self, path, bucket, key, ExtraArgs=None):
            if path.endswith(".ts"):
                raise IOError("connection reset")

    (tmp_path / "master.m3u8").write_text("#EXTM3U\n")
    (tmp_path / "segment_1.ts").write_bytes(b"x")
    with pytest.raises(S3UploadError, match="did not reach"):
        upload_directory_to_s3(str(tmp_path), "out", "vod/a", Flaky(), retries=1)


def test_vod_directory_upload_sets_types_and_uploads_playlists_last(s3, tmp_path):
    from s3_uploader import upload_directory_to_s3
    (tmp_path / "master.m3u8").write_text("#EXTM3U\n")
    (tmp_path / "init_720p.mp4").write_bytes(b"i")
    (tmp_path / "segment_720p_00001.m4s").write_bytes(b"s")
    assert upload_directory_to_s3(str(tmp_path), "out", "vod/a", s3) == 3
    assert s3.head_object(Bucket="out", Key="vod/a/segment_720p_00001.m4s")["ContentType"] == "video/iso.segment"
    assert s3.head_object(Bucket="out", Key="vod/a/master.m3u8")["CacheControl"] == "max-age=60"


def test_vod_upload_without_bucket_fails(tmp_path):
    from s3_uploader import S3UploadError, upload_directory_to_s3
    with pytest.raises(S3UploadError):
        upload_directory_to_s3(str(tmp_path), "", "x", object())


# --------------------------------------------------------------- MediaPackage ---
def test_mediapackage_target_splits_url_and_escapes_credentials():
    from live_transcoder import mediapackage_target
    t = mediapackage_target("https://abc.mediapackage.us-west-2.amazonaws.com/in/v2/111/222/channel",
                            "ingest", "p@ss:w/rd")
    assert t["stem"] == "channel"
    assert t["base"] == "https://ingest:p%40ss%3Aw%2Frd@abc.mediapackage.us-west-2.amazonaws.com/in/v2/111/222"


@pytest.mark.parametrize("bad", ["", "ftp://x/y/channel", "https://host/"])
def test_mediapackage_target_rejects_bad_urls(bad):
    from live_transcoder import mediapackage_target
    with pytest.raises(ValueError):
        mediapackage_target(bad)


def test_mediapackage_command_pushes_everything_and_writes_nothing_locally():
    from live_transcoder import build_live_hls_command, mediapackage_target
    target = mediapackage_target("https://mp.example.com/in/v2/1/2/channel", "u", "pw")
    variants = [{"width": 1280, "height": 720, "video_codec": "libx264", "video_bitrate": 2000000,
                 "framerate": "25", "gop": 50, "audio_codec": "aac", "audio_bitrate": 128000,
                 "sample_rate": 48000}]
    cmd = build_live_hls_command("rtmp://in/app/key", "/var/lib/transcoder/work/x", variants, 4,
                                 "live", hls_flags="append_list", input_type="RTMP", remote=target)
    joined = " ".join(cmd)
    assert "-method PUT" in joined
    assert cmd[-1] == "https://u:pw@mp.example.com/in/v2/1/2/channel_%v.m3u8"
    assert "-master_pl_name channel.m3u8" in joined
    assert "https://u:pw@mp.example.com/in/v2/1/2/channel_%v_%05d.ts" in joined
    assert "/var/lib/transcoder" not in joined, "no output path on this server"


def test_credentials_are_redacted_from_logged_commands():
    from live_transcoder import redact
    line = "ffmpeg ... https://ingest:p%40ss@mp.example.com/in/v2/1/2/channel_%v.m3u8"
    assert "p%40ss" not in redact(line)
    assert "https://ingest:***@mp.example.com" in redact(line)


def test_s3_staging_flags_use_temp_files_and_leave_deletion_to_the_uploader():
    from live_transcoder import staged_hls_flags
    assert staged_hls_flags("delete_segments+append_list") == "append_list+temp_file"
    assert staged_hls_flags("") == "temp_file"
    assert staged_hls_flags("temp_file") == "temp_file"


def test_unused_paths_are_reported_by_health(tmp_path, monkeypatch):
    import dataclasses
    from routes.health_routes import _directories
    s = dataclasses.replace(config.load_settings(env_file=tmp_path / "absent.env"),
                            data_dir=tmp_path, work_dir=tmp_path / "w", log_dir=Path("/proc/nope"),
                            output_root=None)
    d = _directories(s)
    assert d["ok"] is False and "logs=/proc/nope" in d["detail"]
