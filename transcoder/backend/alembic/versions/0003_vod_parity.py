"""VOD parity with AI-Transcoder: job stages, queue, retry upload, follow-source options.

- jobs.status gains CANCELLED (a stopped VOD job; live channels keep STOPPED);
- jobs.stage / error_stage: the pipeline stage a job is in, and the one it failed in;
- jobs.progress_pct: persisted progress, so the Jobs page survives a restart;
- jobs.config_json: the job exactly as submitted (re-queue after a restart, Clone);
- jobs.options_json: job-level encode options (deinterlace, aspect, colour, loudnorm, ...);
- jobs.resolved_json: what "follow source" resolved to, from the probe;
- jobs.idempotency_key / request_hash: Idempotency-Key support on POST /api/vod/start;
- jobs.retained_path: a package kept after a failed upload, for "Retry upload";
- job_variants.options_json: per-rung options (rate control, CRF, threads, format, ...).

Revision ID: 0003_vod_parity
Revises: 0002_jobs_list_indexes
Create Date: 2026-12-08
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import LONGTEXT

revision = "0003_vod_parity"
down_revision = "0002_jobs_list_indexes"
branch_labels = None
depends_on = None

_OLD = ("PENDING", "RUNNING", "COMPLETED", "FAILED", "STOPPED")
_NEW = _OLD + ("CANCELLED",)
_LONG = sa.Text().with_variant(LONGTEXT, "mysql")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        op.alter_column("jobs", "status", existing_type=sa.Enum(*_OLD), type_=sa.Enum(*_NEW),
                        existing_nullable=False)
    with op.batch_alter_table("jobs") as b:
        b.add_column(sa.Column("stage", sa.String(32)))
        b.add_column(sa.Column("error_stage", sa.String(32)))
        b.add_column(sa.Column("progress_pct", sa.Integer))
        b.add_column(sa.Column("config_json", _LONG))
        b.add_column(sa.Column("options_json", sa.Text))
        b.add_column(sa.Column("resolved_json", _LONG))
        b.add_column(sa.Column("idempotency_key", sa.String(128)))
        b.add_column(sa.Column("request_hash", sa.String(64)))
        b.add_column(sa.Column("retained_path", sa.String(500)))
    op.create_index("ix_jobs_idempotency_key", "jobs", ["idempotency_key"], unique=True)
    with op.batch_alter_table("job_variants") as b:
        b.add_column(sa.Column("options_json", sa.Text))


def downgrade() -> None:
    with op.batch_alter_table("job_variants") as b:
        b.drop_column("options_json")
    op.drop_index("ix_jobs_idempotency_key", table_name="jobs")
    with op.batch_alter_table("jobs") as b:
        for c in ("retained_path", "request_hash", "idempotency_key", "resolved_json",
                  "options_json", "config_json", "progress_pct", "error_stage", "stage"):
            b.drop_column(c)
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        op.execute("UPDATE jobs SET status='STOPPED' WHERE status='CANCELLED'")
        op.alter_column("jobs", "status", existing_type=sa.Enum(*_NEW), type_=sa.Enum(*_OLD),
                        existing_nullable=False)
