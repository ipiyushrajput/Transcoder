import logging
from sqlalchemy import create_engine, text, inspect
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, Enum, ForeignKey
from sqlalchemy.dialects.mysql import LONGTEXT
from datetime import datetime

# MySQL gets LONGTEXT (ESAM XML payloads exceed TEXT's 64 KB limit); other
# dialects fall back to plain TEXT so the models stay portable for tests.
_XML_TEXT = Text().with_variant(LONGTEXT, "mysql")

# Connection settings come only from config.get_settings() (backend/.env). There are no
# credential defaults in code.


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String(36), unique=True, nullable=False, index=True)
    type = Column(Enum("VOD", "LIVE"), nullable=False, index=True)
    status = Column(
        Enum("PENDING", "RUNNING", "COMPLETED", "FAILED", "STOPPED", "CANCELLED"),
        default="PENDING",
        nullable=False,
        index=True,
    )
    name = Column(String(255))
    input_url = Column(Text)
    input_type = Column(String(50))
    output_type = Column(String(50))
    output_destination = Column(String(50))
    s3_bucket = Column(String(255))
    s3_path = Column(String(500))
    s3_cloudfront_domain = Column(String(500))
    local_path = Column(String(500))
    mediapackage_url = Column(String(500))
    mediapackage_user = Column(String(255))
    mediapackage_password = Column(String(255))
    rtmp_output_url = Column(String(500))
    master_filename = Column(String(255))
    segment_length = Column(Integer)
    hls_playlist_type = Column(String(50))
    hls_flags = Column(String(100))
    hls_list_size = Column(Integer)
    preset = Column(String(50))
    loop_input = Column(Boolean, default=False)  # restart finite sources on end (LIVE)
    subtitle_url = Column(Text)
    subtitle_language = Column(String(10), default="en")
    esam_enabled = Column(Boolean, default=False)
    esam_scc_xml = Column(_XML_TEXT)
    esam_mcc_xml = Column(_XML_TEXT)
    playback_url = Column(Text)
    process_pid = Column(Integer)
    error_message = Column(Text)
    # VOD pipeline (migration 0003)
    stage = Column(String(32))
    error_stage = Column(String(32))
    progress_pct = Column(Integer)
    config_json = Column(_XML_TEXT)      # the job as submitted (re-queue, Clone)
    options_json = Column(Text)          # job-level encode options
    resolved_json = Column(_XML_TEXT)    # what "follow source" resolved to
    idempotency_key = Column(String(128), unique=True, index=True)
    request_hash = Column(String(64))
    retained_path = Column(String(500))  # package kept after a failed upload
    started_at = Column(DateTime)
    completed_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class JobVariant(Base):
    __tablename__ = "job_variants"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String(36), ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False, index=True)
    width = Column(Integer)
    height = Column(Integer)
    video_codec = Column(String(50))
    video_bitrate = Column(Integer)
    framerate = Column(String(20))
    gop = Column(Integer)
    reference_frames = Column(Integer)
    profile = Column(String(50))
    level = Column(String(20))
    audio_codec = Column(String(50))
    audio_bitrate = Column(Integer)
    sample_rate = Column(Integer)
    bandwidth = Column(Integer)
    av1_preset = Column(Integer)  # AV1 speed knob (svtav1 0-13 / aom 0-8 / rav1e 0-10)
    av1_segment_ext = Column(String(8))  # AV1 fMP4 media segment extension: m4s | mp4
    options_json = Column(Text)  # per-rung options: rate control, crf, threads, format, ...
    created_at = Column(DateTime, default=datetime.utcnow)


class JobClip(Base):
    __tablename__ = "job_clips"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String(36), ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False, index=True)
    start_timecode = Column(String(20))
    end_timecode = Column(String(20))
    clip_order = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


engine = None
SessionLocal = None


def init_db(settings=None):
    """Connect, create tables, and apply pending column additions.

    Deployed environments connect to a pre-created database with a least-privilege user.
    Only a developer's own MySQL (DB_CREATE_DATABASE, on by default for TRANSCODER_ENV=local)
    gets CREATE DATABASE. Returns False instead of raising, so the API still serves its
    health endpoint and reports the database as down."""
    global engine, SessionLocal
    from config import get_settings
    s = settings or get_settings()

    if s.db_engine == "mysql":
        missing = [k for k, v in (("DB_HOST", s.db_host), ("DB_USER", s.db_user),
                                  ("DB_PASSWORD", s.db_password), ("DB_NAME", s.db_name)) if not v]
        if missing:
            logging.error(f"Database not configured: set {', '.join(missing)} in backend/.env")
            return False

    try:
        if s.db_engine == "mysql" and s.db_create_database:
            server = create_engine(s.server_url(), echo=False)
            with server.connect() as conn:
                conn.execute(text(
                    f"CREATE DATABASE IF NOT EXISTS `{s.db_name}` "
                    f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"))
                conn.commit()
            server.dispose()

        if s.db_engine == "sqlite":
            s.data_dir.mkdir(parents=True, exist_ok=True)
            engine = create_engine(s.database_url(), echo=False,
                                   connect_args={"check_same_thread": False})
        else:
            engine = create_engine(s.database_url(), echo=False, pool_pre_ping=True,
                                   pool_recycle=3600, pool_size=s.db_pool_size,
                                   max_overflow=s.db_pool_size)
        # Schema is owned by Alembic. Locally it is applied on startup; deployed
        # environments migrate during install (python -m migrations upgrade) and any
        # drift shows in /api/health rather than as a surprise schema change at boot.
        if s.auto_migrate:
            import migrations
            migrations.upgrade(engine)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        where = s.db_name if s.db_engine == "mysql" else s.database_url()
        logging.info(f"Database initialized: {s.db_engine} {where}")
        return True
    except Exception as e:
        # The driver's own message (e.g. "Access denied for user ...") never contains the
        # password; the connection URL, which does, is never logged.
        detail = getattr(e, "orig", None) or e
        logging.error(f"Database initialization failed: {type(e).__name__}: {detail}")
        return False


def _run_light_migrations(engine):
    """Add columns introduced after a table was first created. create_all()
    never ALTERs existing tables, so new columns (e.g. av1_preset) need this.
    Uses the SQLAlchemy inspector, so it works on MySQL and sqlite alike."""
    migrations = [
        ("job_variants", "av1_preset", "ALTER TABLE job_variants ADD COLUMN av1_preset INT"),
        ("job_variants", "av1_segment_ext", "ALTER TABLE job_variants ADD COLUMN av1_segment_ext VARCHAR(8)"),
        ("jobs", "loop_input", "ALTER TABLE jobs ADD COLUMN loop_input BOOLEAN DEFAULT 0"),
    ]
    insp = inspect(engine)
    with engine.connect() as conn:
        for table, column, ddl in migrations:
            try:
                existing = {c["name"] for c in insp.get_columns(table)}
                if column not in existing:
                    conn.execute(text(ddl))
                    conn.commit()
                    logging.info(f"Migration: added {table}.{column}")
            except Exception as e:
                logging.warning(f"Migration for {table}.{column} skipped: {e}")


def get_db():
    if SessionLocal is None:
        return None
    db = SessionLocal()
    try:
        return db
    except Exception:
        db.close()
        return None


def close_db(db):
    if db:
        db.close()
