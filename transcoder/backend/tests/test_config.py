"""Configuration: environment table, no credential defaults, write-only secrets, S3 layout."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

_KEYS = [
    "TRANSCODER_ENV", "TRANSCODER_PUBLIC_ORIGIN", "TRANSCODER_CORS_ORIGINS", "TRANSCODER_HOST",
    "TRANSCODER_PORT", "TRANSCODER_BASE_PATH", "DB_ENGINE", "DB_HOST", "DB_PORT", "DB_USER",
    "DB_PASSWORD", "DB_PASS", "DB_NAME", "DB_CREATE_DATABASE", "TRANSCODER_DATA_DIR",
    "TRANSCODER_OUTPUT_ROOT", "S3_BUCKET", "S3_PREFIX", "S3_REGION", "CLOUDFRONT_DOMAIN",
    "INPUT_ALLOW_PRIVATE_HOSTS", "INPUT_ALLOW_LOCAL_FILES", "MAX_VOD_JOBS",
]


@pytest.fixture()
def env(monkeypatch, tmp_path):
    """A clean environment with no .env file, so only what a test sets is visible."""
    for k in _KEYS:
        monkeypatch.delenv(k, raising=False)
    missing = tmp_path / "absent.env"

    def load(**values):
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        return config.load_settings(env_file=missing)

    yield load
    config.reset_settings()


def test_defaults_to_local(env):
    s = env()
    assert s.env == "local"
    assert s.host == "127.0.0.1" and s.port == 8020
    assert s.base_path == "/transcoder"
    assert "http://localhost:5173" in s.cors_origins


@pytest.mark.parametrize("name,origin", [
    ("dev", "https://tvplus-self-serve-dev.samsungcloud.tv"),
    ("stg", "https://tvplus-self-serve-stg.samsungcloud.tv"),
    ("prd", "https://tvplus-self-serve.samsungcloud.tv"),
])
def test_each_environment_has_its_own_origin_and_cors(env, name, origin):
    s = env(TRANSCODER_ENV=name)
    assert s.public_origin == origin
    assert s.cors_origins == (origin,)
    assert "*" not in s.cors_origins


def test_unknown_environment_refuses_startup(env):
    with pytest.raises(ValueError, match="TRANSCODER_ENV"):
        env(TRANSCODER_ENV="production")


def test_overrides_win_over_the_table(env):
    s = env(TRANSCODER_ENV="stg", TRANSCODER_PUBLIC_ORIGIN="https://stg.example.com/",
            TRANSCODER_CORS_ORIGINS="https://a.example.com, https://b.example.com/")
    assert s.public_origin == "https://stg.example.com"
    assert s.cors_origins == ("https://a.example.com", "https://b.example.com")


@pytest.mark.parametrize("raw,expected", [
    ("/transcoder", "/transcoder"), ("transcoder/", "/transcoder"), ("/", ""),
])
def test_base_path_normalised(env, raw, expected):
    assert env(TRANSCODER_BASE_PATH=raw).base_path == expected


def test_no_credential_defaults(env):
    s = env()
    assert s.db_user == ""
    assert s.db_password == ""


def test_no_password_literal_left_in_backend_source():
    root = Path(config.BACKEND_ROOT)
    for py in root.rglob("*.py"):
        if "tests" in py.parts or ".venv" in py.parts:
            continue
        assert "Piyush@23" not in py.read_text(errors="ignore"), py


def test_legacy_db_pass_name_still_read(env):
    assert env(DB_PASS="s3cret").db_password == "s3cret"


def test_create_database_only_on_local_by_default(env):
    assert env().db_create_database is True
    assert env(TRANSCODER_ENV="dev").db_create_database is False


def test_deployed_envs_confine_output_and_block_private_hosts(env):
    local = env()
    assert local.output_root is None
    assert local.input_allow_private_hosts is True
    dev = env(TRANSCODER_ENV="dev", TRANSCODER_DATA_DIR="/var/lib/transcoder")
    assert dev.output_root == Path("/var/lib/transcoder/output")
    assert dev.input_allow_private_hosts is False
    assert dev.input_allow_local_files is False


def test_bad_integer_is_reported(env):
    with pytest.raises(ValueError, match="MAX_VOD_JOBS"):
        env(MAX_VOD_JOBS="many")


def test_sqlite_url_lives_in_data_dir(env, tmp_path):
    s = env(DB_ENGINE="sqlite", TRANSCODER_DATA_DIR=str(tmp_path))
    assert s.database_url() == f"sqlite:///{tmp_path / 'transcoder.db'}"


def test_mysql_url_escapes_special_characters(env):
    s = env(DB_HOST="db", DB_USER="u", DB_PASSWORD="p@ss:w/rd", DB_NAME="transcoder")
    assert s.database_url() == "mysql+pymysql://u:p%40ss%3Aw%2Frd@db:3306/transcoder"


# ------------------------------------------------------------------ S3 layout ---
def test_s3_location_puts_job_path_under_environment_prefix(env, monkeypatch):
    env(S3_BUCKET="tvplus-transcoder-dev", S3_PREFIX="/dev/")
    monkeypatch.setattr(config, "get_settings", lambda: config.load_settings(Path("/nonexistent")))
    import s3_uploader
    bucket, prefix = s3_uploader.effective_s3_location({"s3_path": "/news/ch1/"}, "fallback")
    assert (bucket, prefix) == ("tvplus-transcoder-dev", "dev/news/ch1")
    # a job-level bucket wins; the job name is used when no path is given
    bucket, prefix = s3_uploader.effective_s3_location({"s3_bucket": "other"}, "My-Job")
    assert (bucket, prefix) == ("other", "dev/My-Job")


def test_playback_url_prefers_cloudfront(env, monkeypatch):
    env(S3_BUCKET="b", S3_PREFIX="dev", S3_REGION="us-west-2",
        CLOUDFRONT_DOMAIN="d1abcd.cloudfront.net")
    monkeypatch.setattr(config, "get_settings", lambda: config.load_settings(Path("/nonexistent")))
    import s3_uploader
    url = s3_uploader.s3_playback_url({"s3_path": "ch1"}, "master")
    assert url == "https://d1abcd.cloudfront.net/dev/ch1/master.m3u8"
    monkeypatch.delenv("CLOUDFRONT_DOMAIN")
    url = s3_uploader.s3_playback_url({"s3_path": "ch1"}, "master")
    assert url == "https://b.s3.us-west-2.amazonaws.com/dev/ch1/master.m3u8"


def test_s3_client_never_takes_access_keys():
    import inspect
    import s3_uploader
    assert list(inspect.signature(s3_uploader.build_s3_client).parameters) == []
