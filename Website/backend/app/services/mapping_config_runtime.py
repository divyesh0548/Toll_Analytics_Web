"""Runtime access to editable mapping values stored in the Website database."""

from __future__ import annotations

from sqlalchemy.orm import selectinload

from app.models.mapping_config import MappingCanonical, MappingDomain


def valid_invalid_header_mapping() -> dict[str, list[str]] | None:
    """Return the active Valid/Invalid canonical headers and aliases.

    ``None`` means the domain has not been seeded, allowing the query runner
    to use its bundled defaults. An empty alias list is preserved as an
    intentional Website configuration.
    """
    domain = (
        MappingDomain.query.options(
            selectinload(MappingDomain.canonicals).selectinload(
                MappingCanonical.aliases
            )
        )
        .filter_by(code="valid_invalid_lookup")
        .first()
    )
    if domain is None:
        return None

    mapping: dict[str, list[str]] = {}
    canonicals = sorted(
        (row for row in domain.canonicals if row.is_active),
        key=lambda row: (row.sort_order, row.canonical_key),
    )
    for canonical in canonicals:
        mapping[canonical.canonical_key] = sorted(
            (alias.alias for alias in canonical.aliases if alias.is_active),
            key=str.casefold,
        )
    return mapping


def exempt_vrn_normalization_groups() -> dict[str, list[str]] | None:
    """Return editable Full Exempt VRN normalization aliases from the DB.

    ``None`` means the domain has not been seeded yet, so existing standalone
    runs can continue using their local JSON fallback.
    """
    domain = (
        MappingDomain.query.options(
            selectinload(MappingDomain.canonicals).selectinload(
                MappingCanonical.aliases
            )
        )
        .filter_by(code="exempt_vrn_normalization")
        .first()
    )
    if domain is None:
        return None

    mapping: dict[str, list[str]] = {}
    canonicals = sorted(
        (row for row in domain.canonicals if row.is_active),
        key=lambda row: (row.sort_order, row.canonical_key),
    )
    for canonical in canonicals:
        mapping[canonical.canonical_key] = sorted(
            (alias.alias for alias in canonical.aliases if alias.is_active),
            key=str.casefold,
        )
    return mapping
