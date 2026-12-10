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

# The data tree deploy/install.sh creates and the systemd unit lets the service write
# (ReadWritePaths). When it exists, it is the default for every writable path, so a server
# whose .env names no directories still writes only where it is allowed to — whatever
# TRANSCODER_ENV says. A laptop without it keeps backend/var.
SERVER_DATA_DIR = Path("/var/lib/transcoder")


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


def _float(name: str, default: float) -> float:
    raw = _str(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not a number.")


def _list(name: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
    raw = _str(name)
    if not raw:
        return default
    return tuple(x.strip().upper() for x in raw.split(",") if x.strip())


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
    # Why the engine differs from DB_ENGINE (e.g. local without credentials -> sqlite).
    db_note: str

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

    # VOD engine (AI-Transcoder parity). Defaults match AI-Transcoder.
    cpu_budget: int              # cores shared by every encode on this server (0 = cpu_count)
    cpu_slot_dir: Path           # flock'd slot files backing the budget
    ffmpeg_stall_seconds: int    # stop an FFmpeg whose time= does not advance for this long
    ffmpeg_max_seconds: int      # hard limit per FFmpeg command (0 = none)
    ffprobe_timeout_seconds: int
    disk_space_factor: float     # scratch reserved per VOD job = estimated source size x this
    disk_wait_seconds: int       # how long a job waits for other jobs to free scratch space
    max_queued_vod_jobs: int     # PENDING jobs accepted beyond MAX_VOD_JOBS (then 429)
    s3_upload_threads: int
    alert_webhook_url: str       # receives a JSON POST for every FAILED VOD job
    retained_dir: Path           # packages kept after a failed upload, for "Retry upload"

    # PRD readiness: what may stay on the server, and for how long.
    allowed_vod_destinations: Tuple[str, ...]   # LOCAL only for TRANSCODER_ENV=local
    allowed_live_destinations: Tuple[str, ...]
    retained_package_hours: int   # a package kept after a failed upload is deleted after this
    job_log_max_mb: int           # cap on one VOD job's ffmpeg.log
    housekeeping_interval_s: int  # how often logs / kept packages / orphan work dirs are pruned
    health_interval_s: int        # how often the full health check runs (cached between runs)
    esam_xml_max_kb: int          # largest SCC / MCC XML accepted (each)
    max_request_mb: int           # largest API request body

    # Self Serve login (auth.py). Every environment but local requires one.
    login_required: bool
    selfserve_base_url: str      # the portal; default: this environment's public origin
    selfserve_verify_path: str
    selfserve_cookie_name: str
    selfserve_token_header: str
    selfserve_menu: str
    selfserve_timeout_s: float
    selfserve_auth_refused_cache_s: int
    selfserve_auth_fallback_s: int
    selfserve_auth_max_cache_s: int   # re-ask the portal about a valid token at most this often

    @property
    def environment(self) -> Environment:
        return ENVIRONMENTS[self.env]

    @property
    def is_local(self) -> bool:
        return self.env == "local"

    @property
    def selfserve_origin(self) -> str:
        return (self.selfserve_base_url or self.public_origin).rstrip("/")

    @property
    def login_url(self) -> str:
        """Where a visitor without a valid Self Serve login is sent: the portal's home page."""
        return f"{self.selfserve_origin}/"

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


def writable_dir(path: Path) -> bool:
    """Create `path` if needed and report whether this process can write in it."""
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
        return os.access(path, os.W_OK | os.X_OK)
    except OSError:
        return False


def config_problems(s: "Settings") -> list:
    """What stops this configuration from working, in plain words. Empty = ready."""
    problems = []
    if s.db_engine == "mysql":
        missing = [k for k, v in (("DB_HOST", s.db_host), ("DB_USER", s.db_user),
                                  ("DB_PASSWORD", s.db_password), ("DB_NAME", s.db_name)) if not v]
        if missing:
            problems.append(f"TRANSCODER_ENV={s.env} needs MySQL: set {', '.join(missing)} in backend/.env "
                            f"(only TRANSCODER_ENV=local may run without a database server).")
    dirs = [("TRANSCODER_DATA_DIR", s.data_dir), ("TRANSCODER_WORK_DIR", s.work_dir),
            ("TRANSCODER_LOG_DIR", s.log_dir)]
    if s.output_root is not None:
        dirs.append(("TRANSCODER_OUTPUT_ROOT", s.output_root))
    for key, path in dirs:
        if not writable_dir(path):
            problems.append(f"{key}={path} is not writable by this user. On a server it must be "
                            f"under {SERVER_DATA_DIR} (the service may write nowhere else).")
    return problems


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

    default_data = SERVER_DATA_DIR if SERVER_DATA_DIR.is_dir() else BACKEND_ROOT / "var"
    data_dir = _path("TRANSCODER_DATA_DIR", default_data)
    output_root_raw = _str("TRANSCODER_OUTPUT_ROOT")
    if output_root_raw:
        output_root = _path("TRANSCODER_OUTPUT_ROOT", data_dir / "output")
    else:
        # Deployed environments always confine LOCAL output; a developer's machine does not.
        output_root = None if local else data_dir / "output"

    db_engine = _str("DB_ENGINE", "mysql").lower().strip("\"'")
    if db_engine not in ("mysql", "sqlite"):
        raise ValueError(f"DB_ENGINE={db_engine!r}; expected mysql or sqlite.")
    db_note = ""
    has_mysql_credentials = bool(_str("DB_USER")) and bool(os.environ.get("DB_PASSWORD") or os.environ.get("DB_PASS"))
    if db_engine == "mysql" and local and not has_mysql_credentials:
        # A local run needs no database server: without MySQL credentials it uses a sqlite
        # file in the data directory. dev/stg/prd never fall back — they must reach MySQL.
        db_engine = "sqlite"
        db_note = "TRANSCODER_ENV=local without DB_USER/DB_PASSWORD: using sqlite in the data directory."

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
        db_note=db_note,
        data_dir=data_dir,
        work_dir=_path("TRANSCODER_WORK_DIR", data_dir / "work"),
        log_dir=_path("TRANSCODER_LOG_DIR", data_dir / "logs"),
        output_root=output_root,
        ffmpeg_path=_str("FFMPEG_PATH", "ffmpeg"),
        ffprobe_path=_str("FFPROBE_PATH", "ffprobe"),
        max_vod_jobs=_int("MAX_VOD_JOBS", 4),
        max_live_channels=_int("MAX_LIVE_CHANNELS", 10),
        resume_live=_bool("TRANSCODER_RESUME_LIVE", True),
        min_free_disk_gb=_int("MIN_FREE_DISK_GB", 5),
        log_retention_days=_int("LOG_RETENTION_DAYS", 14),
        auto_migrate=_bool("DB_AUTO_MIGRATE", local),
        s3_bucket=_str("S3_BUCKET"),
        s3_prefix=_str("S3_PREFIX").strip("/"),
        s3_region=_str("S3_REGION") or _str("AWS_REGION") or _str("AWS_DEFAULT_REGION"),
        s3_endpoint_url=_str("S3_ENDPOINT_URL"),
        cloudfront_domain=_str("CLOUDFRONT_DOMAIN").rstrip("/"),
        input_allow_private_hosts=_bool("INPUT_ALLOW_PRIVATE_HOSTS", local),
        input_allow_local_files=_bool("INPUT_ALLOW_LOCAL_FILES", local),
        cpu_budget=_int("CPU_BUDGET", 0),
        cpu_slot_dir=_path("CPU_SLOT_DIR", data_dir / "cpu-slots"),
        ffmpeg_stall_seconds=_int("FFMPEG_STALL_SECONDS", 600),
        ffmpeg_max_seconds=_int("FFMPEG_MAX_SECONDS", 0),
        ffprobe_timeout_seconds=_int("FFPROBE_TIMEOUT_SECONDS", 120),
        disk_space_factor=_float("DISK_SPACE_FACTOR", 3.0),
        disk_wait_seconds=_int("DISK_WAIT_SECONDS", 1800),
        max_queued_vod_jobs=_int("MAX_QUEUED_VOD_JOBS", 100),
        s3_upload_threads=max(1, min(64, _int("S3_UPLOAD_THREADS", 16))),
        alert_webhook_url=_str("ALERT_WEBHOOK_URL"),
        retained_dir=_path("TRANSCODER_RETAINED_DIR", data_dir / "retained"),
        allowed_vod_destinations=_list("ALLOWED_VOD_DESTINATIONS",
                                       ("LOCAL", "S3") if local else ("S3",)),
        allowed_live_destinations=_list("ALLOWED_LIVE_DESTINATIONS",
                                        ("LOCAL", "S3", "MEDIAPACKAGE") if local else ("S3", "MEDIAPACKAGE")),
        retained_package_hours=_int("RETAINED_PACKAGE_HOURS", 72),
        job_log_max_mb=_int("JOB_LOG_MAX_MB", 20),
        housekeeping_interval_s=_int("HOUSEKEEPING_INTERVAL_S", 3600),
        health_interval_s=_int("HEALTH_INTERVAL_S", 3600),
        esam_xml_max_kb=_int("ESAM_XML_MAX_KB", 512),
        max_request_mb=_int("MAX_REQUEST_MB", 2),
        login_required=_bool("AUTH_REQUIRED", not local),
        selfserve_base_url=_str("SELFSERVE_BASE_URL").rstrip("/"),
        selfserve_verify_path=_str("SELFSERVE_VERIFY_PATH", "/selfserve/v1/auth/isAuthenticated"),
        selfserve_cookie_name=_str("SELFSERVE_COOKIE_NAME", "cnamet"),
        selfserve_token_header=_str("SELFSERVE_TOKEN_HEADER", "X-Access-Token"),
        selfserve_menu=_str("SELFSERVE_MENU", "Login"),
        selfserve_timeout_s=_float("SELFSERVE_TIMEOUT_S", 10.0),
        selfserve_auth_refused_cache_s=_int("SELFSERVE_AUTH_REFUSED_CACHE_S", 60),
        selfserve_auth_fallback_s=_int("SELFSERVE_AUTH_FALLBACK_S", 14400),
        selfserve_auth_max_cache_s=_int("SELFSERVE_AUTH_MAX_CACHE_S", 14400),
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


def _cli(argv=None) -> int:
    """`python -m config check` — the effective configuration (no secrets) and its problems.
    deploy/install.sh runs it to decide whether the service can start."""
    import sys
    args = argv if argv is not None else sys.argv[1:]
    if (args[:1] or ["check"])[0] != "check":
        print("usage: python -m config check", file=sys.stderr)
        return 2
    try:
        s = load_settings()
    except ValueError as e:
        print(f"error: {e}")
        return 1
    print(f"environment : {s.env}  ({s.public_origin}{s.base_path}/)")
    db = (f"mysql {s.db_user or '?'}@{s.db_host}:{s.db_port}/{s.db_name}" if s.db_engine == "mysql"
          else f"sqlite {s.data_dir / 'transcoder.db'}")
    print(f"database    : {db}")
    if s.db_note:
        print(f"              note: {s.db_note}")
    print(f"directories : data={s.data_dir} work={s.work_dir} logs={s.log_dir} "
          f"output={s.output_root or '(any path)'}")
    print("login       : " + (f"Self Serve ({s.selfserve_origin}{s.selfserve_verify_path})"
                               if s.login_required else "off (local)"))
    print(f"s3          : bucket={s.s3_bucket or '(none)'} prefix={s.s3_prefix or '(none)'} "
          f"cloudfront={s.cloudfront_domain or '(none)'}")
    problems = config_problems(s)
    for p in problems:
        print(f"problem     : {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(_cli())
