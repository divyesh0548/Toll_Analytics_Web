"""Track shared IHMCL scrape cache files."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "0030_ihmcl_scrape_cache_files"
down_revision = "0029_plaza_program_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ihmcl_scrape_cache_files",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("source_job_uuid", sa.String(length=36), nullable=True),
        sa.Column("original_file_name", sa.String(length=512), nullable=False),
        sa.Column("s3_key", sa.String(length=1024), nullable=False),
        sa.Column("file_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("s3_key", name="uq_ihmcl_scrape_cache_files_s3_key"),
    )
    op.create_index(
        "ix_ihmcl_scrape_cache_files_source_job_uuid",
        "ihmcl_scrape_cache_files",
        ["source_job_uuid"],
    )
    op.create_index(
        "ix_ihmcl_scrape_cache_files_created_at",
        "ihmcl_scrape_cache_files",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_ihmcl_scrape_cache_files_created_at",
        table_name="ihmcl_scrape_cache_files",
    )
    op.drop_index(
        "ix_ihmcl_scrape_cache_files_source_job_uuid",
        table_name="ihmcl_scrape_cache_files",
    )
    op.drop_table("ihmcl_scrape_cache_files")
