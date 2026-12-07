"""Process configuration.

Every value the backend needs comes from here, and every value here comes from the
environment, which `backend/.env` fills (git-ignored, mode 600 on a server). No credential
has a default in code.

`TRANSCODER_ENV` picks one row of `ENVIRONMENTS`: the public origin the UI is served from
and the origins CORS accepts. Domains are not secrets, so they live in code; `.env` can
override any of them. An unknown environment name refuses startup.
"""

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional, Tuple

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - python-dotenv is in requirements.txt
    load_dotenv = None

BACKEND_ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Environment:
    """One deployment: the origin its UI is served from and the origins CORS accepts."""

    name: str
    origin: str
    cors_origins: Tuple[str, ...]


ENVIRONMENTS = {
    "local": Environment(
        "local",
        "http://127.0.0.1:5173",
        (
            "http://127.0.0.1:5173",
            "http://localhost:5173",
            "http://127.0.0.1:8090",
            "http://localhost:8090",
        ),
    ),
    "dev": Environment(
        "dev",
        "https://tvplus-self-serve-dev.samsungcloud.tv",
        ("https://tvplus-self-serve-dev.samsungcloud.tv",),
    ),
    # stg and prd host names are pending confirmation from infra; TRANSCODER_PUBLIC_ORIGIN
    # and TRANSCODER_CORS_ORIGINS override them without a code change.
    "stg": Environment(
        "stg",
        "https://tvplus-self-serve-stg.samsungcloud.tv",
        ("https://tvplus-self-serve-stg.samsungcloud.tv",),
    ),
    "prd": Environment(
        "prd",
        "https://tvplus-self-serve.samsungcloud.tv",
        ("https://tvplus-self-serve.samsungcloud.tv",),
    ),
}


def _str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _int(name: str, default: int) -> int:
    raw = _str(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(f"{name}={raw!r} is not an integer") from e


def _bool(name: str, default: bool) -> bool:
    raw = _str(name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name}={raw!r} is not a boolean (true/false)")


def _path(name: str, default: Path) -> Path:
    raw = _str(name)
    p = Path(raw) if raw else default
    return p if p.is_absolute() else (BACKEND_ROOT / p)


def _base_path(raw: str) -> str:
    """'/transcoder', 'transcoder/', '/transcoder/' all mean '/transcoder'; '/' means none."""
    trimmed = raw.strip().strip("/")
    return f"/{trimmed}" if trimmed else ""


@dataclass(frozen=True)
class Settings:
    env: str
    host: str
    port: int
    base_path: str
    public_origin: str
    cors_origins: Tuple[str, ...]

    # Database
    db_engine: str
    db_host: str
    db_port: int
    db_user: str
    db_password: str
    db_name: str
    db_pool_size: int
    db_create_database: bool

    # Directories
    data_dir: Path
    work_dir: Path
    log_dir: Path
    # Empty = output may go anywhere (local development). Set = every LOCAL output path
    # must resolve inside it.
    output_root: Optional[Path]

    # Tools
    ffmpeg_path: str
    ffprobe_path: str

    # Limits
    max_vod_jobs: int
    max_live_channels: int
    resume_live: bool
    min_free_disk_gb: int
    log_retention_days: int
    # Apply pending schema migrations at startup. On for local; deployed environments
    # migrate explicitly during install (deploy/install.sh) and report drift in /api/health.
    auto_migrate: bool

    # Storage
    s3_bucket: str
    s3_prefix: str
    s3_region: str
    s3_endpoint_url: str
    cloudfront_domain: str

    # Inputs
    input_allow_private_hosts: bool
    input_allow_local_files: bool

    @property
    def environment(self) -> Environment:
        return ENVIRONMENTS[self.env]

    @property
    def is_local(self) -> bool:
        return self.env == "local"

    def database_url(self) -> str:
        from urllib.parse import quote_plus

        if self.db_engine == "sqlite":
            return f"sqlite:///{self.data_dir / 'transcoder.db'}"
        return (f"mysql+pymysql://{quote_plus(self.db_user)}:{quote_plus(self.db_password)}"
                f"@{self.db_host}:{self.db_port}/{self.db_name}")

    def server_url(self) -> str:
        """URL of the MySQL server without a database, for CREATE DATABASE (local only)."""
        from urllib.parse import quote_plus

        return (f"mysql+pymysql://{quote_plus(self.db_user)}:{quote_plus(self.db_password)}"
                f"@{self.db_host}:{self.db_port}/")


def load_settings(env_file: Optional[Path] = None) -> Settings:
    """Read settings from the process environment, after loading `backend/.env`.

    Values already in the environment win over the file (systemd's EnvironmentFile, a
    shell export, a test's monkeypatch)."""
    if load_dotenv is not None:
        path = env_file or (BACKEND_ROOT / ".env")
        if path.exists():
            load_dotenv(path, override=False)

    env = _str("TRANSCODER_ENV", "local").lower()
    if env not in ENVIRONMENTS:
        choices = ", ".join(ENVIRONMENTS)
        raise ValueError(f"TRANSCODER_ENV={env!r}; expected one of {choices}.")
    row = ENVIRONMENTS[env]
    local = env == "local"

    cors_raw = _str("TRANSCODER_CORS_ORIGINS")
    cors = tuple(o.strip().rstrip("/") for o in cors_raw.split(",") if o.strip()) \
        if cors_raw else row.cors_origins

    data_dir = _path("TRANSCODER_DATA_DIR", BACKEND_ROOT / "var")
    output_root_raw = _str("TRANSCODER_OUTPUT_ROOT")
    if output_root_raw:
        output_root = _path("TRANSCODER_OUTPUT_ROOT", data_dir / "output")
    else:
        # Deployed environments always confine LOCAL output; a developer's machine does not.
        output_root = None if local else data_dir / "output"

    db_engine = _str("DB_ENGINE", "mysql").lower()
    if db_engine not in ("mysql", "sqlite"):
        raise ValueError(f"DB_ENGINE={db_engine!r}; expected mysql or sqlite.")

    return Settings(
        env=env,
        host=_str("TRANSCODER_HOST", "127.0.0.1"),
        port=_int("TRANSCODER_PORT", 8020),
        base_path=_base_path(_str("TRANSCODER_BASE_PATH", "/transcoder")),
        public_origin=(_str("TRANSCODER_PUBLIC_ORIGIN") or row.origin).rstrip("/"),
        cors_origins=cors,
        db_engine=db_engine,
        db_host=_str("DB_HOST", "localhost"),
        db_port=_int("DB_PORT", 3306),
        db_user=_str("DB_USER"),
        db_password=os.environ.get("DB_PASSWORD") or os.environ.get("DB_PASS") or "",
        db_name=_str("DB_NAME", "transcoder"),
        db_pool_size=_int("DB_POOL_SIZE", 10),
        # Only a developer's own MySQL is created on demand; RDS databases are pre-created
        # and the application user has no CREATE DATABASE privilege.
        db_create_database=_bool("DB_CREATE_DATABASE", local),
        data_dir=data_dir,
        work_dir=_path("TRANSCODER_WORK_DIR", data_dir / "work"),
        log_dir=_path("TRANSCODER_LOG_DIR", BACKEND_ROOT / "logs"),
        output_root=output_root,
        ffmpeg_path=_str("FFMPEG_PATH", "ffmpeg"),
        ffprobe_path=_str("FFPROBE_PATH", "ffprobe"),
        max_vod_jobs=_int("MAX_VOD_JOBS", 4),
        max_live_channels=_int("MAX_LIVE_CHANNELS", 10),
        resume_live=_bool("TRANSCODER_RESUME_LIVE", True),
        min_free_disk_gb=_int("MIN_FREE_DISK_GB", 5),
        log_retention_days=_int("LOG_RETENTION_DAYS", 30),
        auto_migrate=_bool("DB_AUTO_MIGRATE", local),
        s3_bucket=_str("S3_BUCKET"),
        s3_prefix=_str("S3_PREFIX").strip("/"),
        s3_region=_str("S3_REGION") or _str("AWS_REGION") or _str("AWS_DEFAULT_REGION"),
        s3_endpoint_url=_str("S3_ENDPOINT_URL"),
        cloudfront_domain=_str("CLOUDFRONT_DOMAIN").rstrip("/"),
        input_allow_private_hosts=_bool("INPUT_ALLOW_PRIVATE_HOSTS", local),
        input_allow_local_files=_bool("INPUT_ALLOW_LOCAL_FILES", local),
    )


@lru_cache(maxsize=1)
def _cached_settings() -> Settings:
    return load_settings()


def get_settings() -> Settings:
    """The process's settings, read once and cached."""
    return _cached_settings()


def reset_settings() -> None:
    """Forget the cached settings (tests change the environment between cases)."""
    _cached_settings.cache_clear()
