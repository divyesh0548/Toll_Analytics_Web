"""Store total runtime on completed exception jobs."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0031_exception_job_runtime"
down_revision = "0030_ihmcl_scrape_cache_files"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "exception_jobs",
        sa.Column("total_runtime_seconds", sa.Integer(), nullable=True),
    )
    op.execute(
        sa.text(
            """
            UPDATE exception_jobs
            SET total_runtime_seconds = GREATEST(
                0,
                FLOOR(EXTRACT(EPOCH FROM (finished_at - started_at)))::INTEGER
            )
            WHERE started_at IS NOT NULL AND finished_at IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    op.drop_column("exception_jobs", "total_runtime_seconds")
