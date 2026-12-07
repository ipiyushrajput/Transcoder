"""Baseline: the schema as it stood when Alembic was introduced.

A database created earlier by create_all() is not re-created: migrations.py adds any
column it is missing and stamps it at this revision.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-07
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

_XML = sa.Text().with_variant(mysql.LONGTEXT(), "mysql")


def upgrade() -> None:
    op.create_table(
        "jobs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("type", sa.Enum("VOD", "LIVE"), nullable=False),
        sa.Column("status", sa.Enum("PENDING", "RUNNING", "COMPLETED", "FAILED", "STOPPED"),
                  nullable=False),
        sa.Column("name", sa.String(255)),
        sa.Column("input_url", sa.Text()),
        sa.Column("input_type", sa.String(50)),
        sa.Column("output_type", sa.String(50)),
        sa.Column("output_destination", sa.String(50)),
        sa.Column("s3_bucket", sa.String(255)),
        sa.Column("s3_path", sa.String(500)),
        sa.Column("s3_cloudfront_domain", sa.String(500)),
        sa.Column("local_path", sa.String(500)),
        sa.Column("mediapackage_url", sa.String(500)),
        sa.Column("mediapackage_user", sa.String(255)),
        sa.Column("mediapackage_password", sa.String(255)),
        sa.Column("rtmp_output_url", sa.String(500)),
        sa.Column("master_filename", sa.String(255)),
        sa.Column("segment_length", sa.Integer()),
        sa.Column("hls_playlist_type", sa.String(50)),
        sa.Column("hls_flags", sa.String(100)),
        sa.Column("hls_list_size", sa.Integer()),
        sa.Column("preset", sa.String(50)),
        sa.Column("loop_input", sa.Boolean()),
        sa.Column("subtitle_url", sa.Text()),
        sa.Column("subtitle_language", sa.String(10)),
        sa.Column("esam_enabled", sa.Boolean()),
        sa.Column("esam_scc_xml", _XML),
        sa.Column("esam_mcc_xml", _XML),
        sa.Column("playback_url", sa.Text()),
        sa.Column("process_pid", sa.Integer()),
        sa.Column("error_message", sa.Text()),
        sa.Column("started_at", sa.DateTime()),
        sa.Column("completed_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_jobs_job_id", "jobs", ["job_id"], unique=True)

    op.create_table(
        "job_variants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.String(36),
                  sa.ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False),
        sa.Column("width", sa.Integer()),
        sa.Column("height", sa.Integer()),
        sa.Column("video_codec", sa.String(50)),
        sa.Column("video_bitrate", sa.Integer()),
        sa.Column("framerate", sa.String(20)),
        sa.Column("gop", sa.Integer()),
        sa.Column("reference_frames", sa.Integer()),
        sa.Column("profile", sa.String(50)),
        sa.Column("level", sa.String(20)),
        sa.Column("audio_codec", sa.String(50)),
        sa.Column("audio_bitrate", sa.Integer()),
        sa.Column("sample_rate", sa.Integer()),
        sa.Column("bandwidth", sa.Integer()),
        sa.Column("av1_preset", sa.Integer()),
        sa.Column("av1_segment_ext", sa.String(8)),
        sa.Column("created_at", sa.DateTime()),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_job_variants_job_id", "job_variants", ["job_id"])

    op.create_table(
        "job_clips",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.String(36),
                  sa.ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False),
        sa.Column("start_timecode", sa.String(20)),
        sa.Column("end_timecode", sa.String(20)),
        sa.Column("clip_order", sa.Integer()),
        sa.Column("created_at", sa.DateTime()),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_job_clips_job_id", "job_clips", ["job_id"])


def downgrade() -> None:
    op.drop_table("job_clips")
    op.drop_table("job_variants")
    op.drop_table("jobs")
