"""Store reusable File Upload inputs by plaza and month range."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import op


revision = "0032_exception_pipeline_input_ranges"
down_revision = "0031_exception_job_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "exception_pipeline_input_sets",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("input_set_uuid", sa.String(36), nullable=False),
        sa.Column(
            "plaza_identifier",
            sa.String(36),
            sa.ForeignKey("plazas.plaza_identifier", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("start_year", sa.SmallInteger(), nullable=False),
        sa.Column("start_month", sa.SmallInteger(), nullable=False),
        sa.Column("end_year", sa.SmallInteger(), nullable=False),
        sa.Column("end_month", sa.SmallInteger(), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=True),
        sa.Column(
            "created_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.UniqueConstraint("input_set_uuid", name="uq_exception_pipeline_input_sets_uuid"),
        sa.CheckConstraint(
            "start_year >= 1990 AND start_year <= 2100",
            name="ck_pipeline_input_sets_start_year",
        ),
        sa.CheckConstraint(
            "end_year >= 1990 AND end_year <= 2100",
            name="ck_pipeline_input_sets_end_year",
        ),
        sa.CheckConstraint(
            "start_month >= 1 AND start_month <= 12",
            name="ck_pipeline_input_sets_start_month",
        ),
        sa.CheckConstraint(
            "end_month >= 1 AND end_month <= 12",
            name="ck_pipeline_input_sets_end_month",
        ),
    )
    op.create_index(
        "ix_exception_pipeline_input_sets_input_set_uuid",
        "exception_pipeline_input_sets",
        ["input_set_uuid"],
    )
    op.create_index(
        "ix_exception_pipeline_input_sets_plaza_identifier",
        "exception_pipeline_input_sets",
        ["plaza_identifier"],
    )

    op.add_column(
        "plaza_monthly_exception_inputs",
        sa.Column("input_set_id", sa.BigInteger(), nullable=True),
    )
    op.create_foreign_key(
        "fk_pmei_input_set_id",
        "plaza_monthly_exception_inputs",
        "exception_pipeline_input_sets",
        ["input_set_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_plaza_monthly_exception_inputs_input_set_id",
        "plaza_monthly_exception_inputs",
        ["input_set_id"],
    )

    # Preserve existing monthly uploads as selectable one-month input ranges.
    bind = op.get_bind()
    legacy_periods = bind.execute(
        sa.text(
            """
            SELECT plaza_identifier, year, month
            FROM plaza_monthly_exception_inputs
            GROUP BY plaza_identifier, year, month
            ORDER BY plaza_identifier, year, month
            """
        )
    ).all()
    for plaza_identifier, year, month in legacy_periods:
        input_set_uuid = str(uuid.uuid4())
        input_set_id = bind.execute(
            sa.text(
                """
                INSERT INTO exception_pipeline_input_sets (
                    input_set_uuid, plaza_identifier,
                    start_year, start_month, end_year, end_month
                ) VALUES (
                    :input_set_uuid, :plaza_identifier,
                    :year, :month, :year, :month
                ) RETURNING id
                """
            ),
            {
                "input_set_uuid": input_set_uuid,
                "plaza_identifier": plaza_identifier,
                "year": year,
                "month": month,
            },
        ).scalar_one()
        bind.execute(
            sa.text(
                """
                UPDATE plaza_monthly_exception_inputs
                SET input_set_id = :input_set_id
                WHERE plaza_identifier = :plaza_identifier
                  AND year = :year AND month = :month
                  AND input_set_id IS NULL
                """
            ),
            {
                "input_set_id": input_set_id,
                "plaza_identifier": plaza_identifier,
                "year": year,
                "month": month,
            },
        )

    # An IDR document may be reused in overlapping, separately named ranges.
    op.drop_constraint(
        "uq_pmei_idr_document",
        "plaza_monthly_exception_inputs",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_pmei_idr_document",
        "plaza_monthly_exception_inputs",
        ["input_set_id", "idr_document_id"],
    )

    op.add_column(
        "exception_pipeline_batches",
        sa.Column("input_set_id", sa.BigInteger(), nullable=True),
    )
    op.create_foreign_key(
        "fk_exception_pipeline_batches_input_set_id",
        "exception_pipeline_batches",
        "exception_pipeline_input_sets",
        ["input_set_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_exception_pipeline_batches_input_set_id",
        "exception_pipeline_batches",
        ["input_set_id"],
    )

    # Keep historical monthly runs visible when their one-month input range is
    # selected in the File Upload page.
    bind.execute(
        sa.text(
            """
            UPDATE exception_pipeline_batches AS batch
            SET input_set_id = input_set.id
            FROM exception_pipeline_input_sets AS input_set
            WHERE batch.input_set_id IS NULL
              AND batch.plaza_identifier = input_set.plaza_identifier
              AND batch.year = input_set.start_year
              AND batch.month = input_set.start_month
              AND input_set.start_year = input_set.end_year
              AND input_set.start_month = input_set.end_month
            """
        )
    )


def downgrade() -> None:
    op.drop_index(
        "ix_exception_pipeline_batches_input_set_id",
        table_name="exception_pipeline_batches",
    )
    op.drop_constraint(
        "fk_exception_pipeline_batches_input_set_id",
        "exception_pipeline_batches",
        type_="foreignkey",
    )
    op.drop_column("exception_pipeline_batches", "input_set_id")

    op.drop_constraint(
        "uq_pmei_idr_document",
        "plaza_monthly_exception_inputs",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_pmei_idr_document",
        "plaza_monthly_exception_inputs",
        ["plaza_identifier", "year", "month", "idr_document_id"],
    )
    op.drop_index(
        "ix_plaza_monthly_exception_inputs_input_set_id",
        table_name="plaza_monthly_exception_inputs",
    )
    op.drop_constraint(
        "fk_pmei_input_set_id",
        "plaza_monthly_exception_inputs",
        type_="foreignkey",
    )
    op.drop_column("plaza_monthly_exception_inputs", "input_set_id")
    op.drop_index(
        "ix_exception_pipeline_input_sets_plaza_identifier",
        table_name="exception_pipeline_input_sets",
    )
    op.drop_index(
        "ix_exception_pipeline_input_sets_input_set_uuid",
        table_name="exception_pipeline_input_sets",
    )
    op.drop_table("exception_pipeline_input_sets")
