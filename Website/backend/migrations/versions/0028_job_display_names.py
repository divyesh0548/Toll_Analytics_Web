"""Add user-facing job names and preserve E15 source-job labels.

Revision ID: 0028_job_display_names
Revises: 0027_idr_import_idempotency
Create Date: 2026-11-27
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0028_job_display_names"
down_revision = "0027_idr_import_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "exception_jobs",
        sa.Column("display_name", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "exception_job_files",
        sa.Column("source_job_uuid", sa.String(length=36), nullable=True),
    )
    op.add_column(
        "exception_job_files",
        sa.Column("source_job_display_name", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "plaza_monthly_exception_inputs",
        sa.Column("source_job_uuid", sa.String(length=36), nullable=True),
    )
    op.add_column(
        "plaza_monthly_exception_inputs",
        sa.Column("source_job_display_name", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "exception_pipeline_batches",
        sa.Column("display_name", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("exception_pipeline_batches", "display_name")
    op.drop_column("plaza_monthly_exception_inputs", "source_job_display_name")
    op.drop_column("plaza_monthly_exception_inputs", "source_job_uuid")
    op.drop_column("exception_job_files", "source_job_display_name")
    op.drop_column("exception_job_files", "source_job_uuid")
    op.drop_column("exception_jobs", "display_name")
