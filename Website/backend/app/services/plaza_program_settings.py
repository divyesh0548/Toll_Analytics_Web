"""Resolve exception-program entity names from the plaza master record."""

from __future__ import annotations


def load_plaza_program_settings() -> dict[str, str]:
    from app.models.plaza import Plaza

    return {
        str(row.plaza_identifier).strip(): str(row.entity_name).strip()
        for row in Plaza.query.filter(Plaza.entity_name.isnot(None)).all()
        if str(row.entity_name or "").strip()
    }


def resolve_entity_name(plaza_identifier: str) -> str | None:
    key = str(plaza_identifier or "").strip()
    if not key:
        return None
    return load_plaza_program_settings().get(key)


def require_entity_name(plaza_identifier: str) -> str:
    entity = resolve_entity_name(plaza_identifier)
    if entity:
        return entity
    raise RuntimeError(
        f"No exception entity name is configured for plaza_identifier={plaza_identifier!r}. "
        "Edit the plaza and set its Exception entity name."
    )

