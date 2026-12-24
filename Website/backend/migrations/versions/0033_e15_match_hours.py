"""Save the E15 matching window with individual jobs and pipeline steps."""

import sqlalchemy as sa
from alembic import op


revision = "0033_e15_match_hours"
down_revision = "0032_pipeline_ranges"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("exception_jobs", "exception_pipeline_batch_steps"):
        op.add_column(table, sa.Column("e15_match_max_hours", sa.Float(), nullable=True))
        op.execute(sa.text(f"UPDATE {table} SET e15_match_max_hours = 2 WHERE program_code = 'e15'"))


def downgrade() -> None:
    for table in ("exception_pipeline_batch_steps", "exception_jobs"):
        op.drop_column(table, "e15_match_max_hours")
