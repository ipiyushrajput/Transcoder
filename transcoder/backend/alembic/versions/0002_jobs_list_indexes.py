"""Index the columns the Jobs page filters and sorts on.

GET /api/jobs filters by type and status and orders by created_at; without these
indexes every page of the Jobs table scans the whole table.

Revision ID: 0002_jobs_list_indexes
Revises: 0001_baseline
Create Date: 2026-12-07
"""
from alembic import op

revision = "0002_jobs_list_indexes"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_jobs_created_at", "jobs", ["created_at"])
    op.create_index("ix_jobs_status", "jobs", ["status"])
    op.create_index("ix_jobs_type", "jobs", ["type"])


def downgrade() -> None:
    op.drop_index("ix_jobs_type", table_name="jobs")
    op.drop_index("ix_jobs_status", table_name="jobs")
    op.drop_index("ix_jobs_created_at", table_name="jobs")
