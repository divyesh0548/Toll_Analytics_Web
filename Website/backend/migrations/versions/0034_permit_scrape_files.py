"""Index shared E06 permit scrape cache workbooks."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0034_permit_scrape_files"
down_revision = "0033_e15_match_hours"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "permit_scrape_cache_files",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("source_job_uuid", sa.String(length=36), nullable=True),
        sa.Column("original_file_name", sa.String(length=512), nullable=False),
        sa.Column("s3_key", sa.String(length=1024), nullable=False),
        sa.Column("file_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("s3_key", name="uq_permit_scrape_cache_files_s3_key"),
    )
    op.create_index(
        "ix_permit_scrape_cache_files_source_job_uuid",
        "permit_scrape_cache_files",
        ["source_job_uuid"],
    )
    op.create_index(
        "ix_permit_scrape_cache_files_created_at",
        "permit_scrape_cache_files",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_permit_scrape_cache_files_created_at",
        table_name="permit_scrape_cache_files",
    )
    op.drop_index(
        "ix_permit_scrape_cache_files_source_job_uuid",
        table_name="permit_scrape_cache_files",
    )
    op.drop_table("permit_scrape_cache_files")
