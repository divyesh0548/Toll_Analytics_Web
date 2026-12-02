"""Store exception-program plaza identifiers on the plaza record.

Revision ID: 0029_plaza_program_keys
Revises: 0028_job_display_names
"""

from __future__ import annotations

import json
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0029_plaza_program_keys"
down_revision = "0028_job_display_names"
branch_labels = None
depends_on = None


def _read_mapping(path: Path, section: str) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        value = payload.get(section) or {}
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def upgrade() -> None:
    op.add_column("plazas", sa.Column("entity_name", sa.String(100), nullable=True))
    op.add_column("plazas", sa.Column("pipeline_plaza_key", sa.String(100), nullable=True))
    op.create_index("ix_plazas_entity_name", "plazas", ["entity_name"])
    op.create_index("ix_plazas_pipeline_plaza_key", "plazas", ["pipeline_plaza_key"])

    repo_root = Path(__file__).resolve().parents[4]
    entity_map = _read_mapping(
        repo_root / "Exeption Programs" / "common" / "plaza_entity_map.json",
        "plaza_identifier_to_entity_name",
    )
    annexure = repo_root / "Exeption Programs" / "Exemptio query E1-2-3-13-14" / "Scripts" / "Excempy_Query" / "Final_7_scripts" / "annexure_plaza_config.json"
    pipeline_map = {
        str(identifier).strip(): str(key).strip().upper()
        for key, identifier in _read_mapping(annexure, "plaza_identifiers").items()
        if str(identifier or "").strip() and str(key or "").strip()
    }
    connection = op.get_bind()
    identifiers = set(map(str, entity_map)) | set(pipeline_map)
    for plaza_identifier in identifiers:
        values = {}
        entity_name = entity_map.get(plaza_identifier)
        if entity_name and str(entity_name).strip():
            values["entity_name"] = str(entity_name).strip()
        pipeline_key = pipeline_map.get(plaza_identifier)
        if pipeline_key:
            values["pipeline_plaza_key"] = pipeline_key
        if values:
            connection.execute(
                sa.text(
                    "UPDATE plazas SET "
                    + ", ".join(f"{column} = :{column}" for column in values)
                    + " WHERE plaza_identifier = :plaza_identifier"
                ),
                {**values, "plaza_identifier": plaza_identifier},
            )


def downgrade() -> None:
    op.drop_index("ix_plazas_pipeline_plaza_key", table_name="plazas")
    op.drop_index("ix_plazas_entity_name", table_name="plazas")
    op.drop_column("plazas", "pipeline_plaza_key")
    op.drop_column("plazas", "entity_name")
