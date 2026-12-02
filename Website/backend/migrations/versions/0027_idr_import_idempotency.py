"""Track IDR source document ids to make imports idempotent.

Revision ID: 0027_idr_import_idempotency
Revises: 0026_plaza_reference_files
Create Date: 2026-11-27
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0027_idr_import_idempotency"
down_revision = "0026_plaza_reference_files"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("plaza_monthly_exception_inputs") as batch_op:
        batch_op.add_column(sa.Column("idr_document_id", sa.BigInteger(), nullable=True))
        batch_op.create_unique_constraint(
            "uq_pmei_idr_document",
            ["plaza_identifier", "year", "month", "idr_document_id"],
        )
    with op.batch_alter_table("exception_job_files") as batch_op:
        batch_op.add_column(sa.Column("idr_document_id", sa.BigInteger(), nullable=True))
        batch_op.create_unique_constraint(
            "uq_job_file_idr_document",
            ["job_id", "idr_document_id"],
        )


def downgrade() -> None:
    with op.batch_alter_table("exception_job_files") as batch_op:
        batch_op.drop_constraint("uq_job_file_idr_document", type_="unique")
        batch_op.drop_column("idr_document_id")
    with op.batch_alter_table("plaza_monthly_exception_inputs") as batch_op:
        batch_op.drop_constraint("uq_pmei_idr_document", type_="unique")
        batch_op.drop_column("idr_document_id")
