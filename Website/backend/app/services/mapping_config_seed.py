"""Load Exeption Programs/common/shared_config JSON into mapping_* tables.

Not called on startup. Run explicitly:

    flask --app run:app seed-shared-config
    flask --app run:app seed-shared-config --replace
    flask --app run:app seed-analytics-plaza-mappings
"""

from __future__ import annotations

import json
import re
import runpy
from datetime import datetime, timezone
from pathlib import Path

from app.extensions import db
from app.models.mapping_config import (
    MappingAlias,
    MappingCanonical,
    MappingDomain,
    MappingListItem,
    MappingSetting,
)
from app.services.repo_paths import exception_programs_root

DOMAINS: list[tuple[str, str, int]] = [
    ("vehicle_class", "Vehicle class", 10),
    ("mop", "Mode of payment", 20),
    ("column_alias", "Column aliases", 30),
    ("header_keyword", "Header keywords", 40),
    ("tc_index", "TC class index", 50),
    ("journey_type", "Journey type", 60),
    ("pass_type", "Pass type values", 70),
    ("valid_invalid_lookup", "Valid/Invalid Lookup", 80),
    ("lane", "Lane labels", 90),
    ("exempt_vrn_normalization", "Exempt VRN normalization", 100),
]

# filename, domain code, list keys that are not canonical buckets
_LIST_FILES: list[tuple[str, str, frozenset[str]]] = [
    ("vehicle_class.json", "vehicle_class", frozenset({"exclude"})),
    ("mop.json", "mop", frozenset({"ignore"})),
]

_ALIAS_FILES: list[tuple[str, str]] = [
    ("column_aliases.json", "column_alias"),
    ("header_keywords.json", "header_keyword"),
    ("tc_class_index_map.json", "tc_index"),
    ("journey_type_map.json", "journey_type"),
    ("pass_type_values.json", "pass_type"),
]


def normalize_alias(value: str) -> str:
    """Casefold and collapse separators so BUS and bus cannot both be stored."""
    text = str(value or "").casefold().strip().replace("\\", "/")
    text = re.sub(r"[\s\-_/]+", " ", text)
    return " ".join(text.split())


def shared_config_dir() -> Path:
    return exception_programs_root() / "common" / "shared_config"


def valid_invalid_header_mapping_path() -> Path:
    return (
        exception_programs_root()
        / "Exemptio query E1-2-3-13-14"
        / "Header_Mapping"
        / "header_mapping.py"
    )


def exempt_vrn_normalization_config_path() -> Path:
    return (
        exception_programs_root()
        / "Exemptio query E1-2-3-13-14"
        / "Scripts"
        / "Excempy_Query"
        / "vrn_normalization_config.py"
    )


def _load_exempt_vrn_normalization_groups() -> tuple[Path, dict[str, list[str]]]:
    path = exempt_vrn_normalization_config_path()
    if not path.is_file():
        raise FileNotFoundError(f"Exempt VRN normalization config not found: {path}")
    namespace = runpy.run_path(str(path))
    loader = namespace.get("get_normalization_groups")
    if not callable(loader):
        raise RuntimeError(
            f"{path.name} must define get_normalization_groups()"
        )
    groups = loader()
    if not isinstance(groups, dict):
        raise RuntimeError("Exempt VRN normalization groups must be an object")
    normalized: dict[str, list[str]] = {}
    for canonical, aliases in groups.items():
        if not isinstance(aliases, list):
            raise RuntimeError(
                f"Exempt VRN aliases for {canonical!r} must be a list"
            )
        normalized[str(canonical)] = [str(alias) for alias in aliases]
    return path, normalized


def _load_valid_invalid_header_mapping() -> dict[str, list[str]]:
    path = valid_invalid_header_mapping_path()
    if not path.is_file():
        raise FileNotFoundError(f"Valid/Invalid header mapping not found: {path}")
    namespace = runpy.run_path(str(path))
    mapping = namespace.get("VALID_INVALID_LOOKUP_HEADER_MAPPING")
    if not isinstance(mapping, dict):
        raise RuntimeError(
            f"{path.name} must define VALID_INVALID_LOOKUP_HEADER_MAPPING"
        )
    result: dict[str, list[str]] = {}
    for canonical, aliases in mapping.items():
        if not isinstance(aliases, list):
            raise RuntimeError(f"Header aliases for {canonical!r} must be a list")
        result[str(canonical)] = [str(alias) for alias in aliases]
    return result


def _load_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise RuntimeError(f"Expected object in {path}")
    return data


def _ensure_domains() -> dict[str, MappingDomain]:
    by_code: dict[str, MappingDomain] = {}
    for code, label, order in DOMAINS:
        row = MappingDomain.query.filter_by(code=code).first()
        if row is None:
            row = MappingDomain(code=code, label=label, sort_order=order)
            db.session.add(row)
            db.session.flush()
        else:
            row.label = label
            row.sort_order = order
        by_code[code] = row
    return by_code


def _add_alias(
    *,
    domain: MappingDomain,
    canonical: MappingCanonical,
    alias: str,
    seen: set[str],
    skipped: list[str],
) -> None:
    raw = str(alias or "").strip()
    if not raw:
        return
    norm = normalize_alias(raw)
    if not norm or norm in seen:
        if norm in seen:
            skipped.append(f"{domain.code}: duplicate alias {raw!r}")
        return
    seen.add(norm)
    db.session.add(
        MappingAlias(
            domain_id=domain.id,
            canonical_id=canonical.id,
            alias=raw,
            alias_normalized=norm,
            is_active=True,
        )
    )


def _seed_bucket_file(
    path: Path,
    domain: MappingDomain,
    *,
    list_keys: frozenset[str],
    seen: set[str],
    skipped: list[str],
    counts: dict[str, int],
) -> None:
    data = _load_json(path)
    sort_order = 0
    for key, value in data.items():
        if str(key).startswith("_"):
            continue
        if key in list_keys:
            if not isinstance(value, list):
                raise RuntimeError(f"{path.name}: {key} must be a list")
            list_seen: set[str] = set()
            for item in value:
                raw = str(item or "").strip()
                norm = normalize_alias(raw)
                if not raw or not norm or norm in list_seen:
                    continue
                list_seen.add(norm)
                db.session.add(
                    MappingListItem(
                        domain_id=domain.id,
                        list_key=str(key),
                        value=raw,
                        value_normalized=norm,
                        is_active=True,
                    )
                )
                counts["list_items"] += 1
            continue
        if not isinstance(value, dict):
            raise RuntimeError(f"{path.name}: {key} must be an object with aliases")
        sort_order += 1
        canonical = MappingCanonical(
            domain_id=domain.id,
            canonical_key=str(key),
            db_column=(str(value.get("db_column")).strip() or None)
            if value.get("db_column")
            else None,
            sort_order=sort_order,
            is_active=True,
            notes=(str(value.get("_note")).strip() or None) if value.get("_note") else None,
        )
        db.session.add(canonical)
        db.session.flush()
        counts["canonicals"] += 1
        aliases = value.get("aliases") or []
        if not isinstance(aliases, list):
            raise RuntimeError(f"{path.name}: {key}.aliases must be a list")
        for alias in aliases:
            before = len(seen)
            _add_alias(
                domain=domain,
                canonical=canonical,
                alias=str(alias),
                seen=seen,
                skipped=skipped,
            )
            if len(seen) > before:
                counts["aliases"] += 1


def _seed_alias_list_file(
    path: Path,
    domain: MappingDomain,
    *,
    seen: set[str],
    skipped: list[str],
    counts: dict[str, int],
) -> None:
    data = _load_json(path)
    sort_order = 0
    for key, value in data.items():
        if str(key).startswith("_"):
            continue
        if not isinstance(value, list):
            raise RuntimeError(f"{path.name}: {key} must be a list of aliases")
        sort_order += 1
        canonical = MappingCanonical(
            domain_id=domain.id,
            canonical_key=str(key),
            db_column=None,
            sort_order=sort_order,
            is_active=True,
        )
        db.session.add(canonical)
        db.session.flush()
        counts["canonicals"] += 1
        for alias in value:
            before = len(seen)
            _add_alias(
                domain=domain,
                canonical=canonical,
                alias=str(alias),
                seen=seen,
                skipped=skipped,
            )
            if len(seen) > before:
                counts["aliases"] += 1


def _seed_valid_invalid_header_mapping(
    domain: MappingDomain,
    *,
    counts: dict[str, int],
    skipped: list[str],
) -> None:
    """Seed canonical Valid/Invalid input columns and their source aliases."""
    seen: set[str] = set()
    for sort_order, (key, aliases) in enumerate(
        _load_valid_invalid_header_mapping().items(), start=1
    ):
        canonical = MappingCanonical.query.filter_by(
            domain_id=domain.id,
            canonical_key=key,
        ).first()
        if canonical is None:
            canonical = MappingCanonical(
                domain_id=domain.id,
                canonical_key=key,
                db_column=None,
                sort_order=sort_order,
                is_active=True,
            )
            db.session.add(canonical)
            db.session.flush()
            counts["canonicals"] += 1
        else:
            canonical.is_active = True
            canonical.sort_order = sort_order

        for alias in aliases:
            raw = str(alias or "").strip()
            normalized = normalize_alias(raw)
            if not raw or not normalized:
                continue
            if normalized in seen:
                skipped.append(f"{domain.code}: duplicate alias {raw!r}")
                continue
            seen.add(normalized)
            existing = MappingAlias.query.filter_by(
                domain_id=domain.id,
                alias_normalized=normalized,
            ).first()
            if existing is not None:
                if existing.canonical_id != canonical.id:
                    skipped.append(
                        f"{domain.code}: alias {raw!r} already belongs to "
                        f"{existing.canonical.canonical_key!r}"
                    )
                continue
            db.session.add(
                MappingAlias(
                    domain_id=domain.id,
                    canonical_id=canonical.id,
                    alias=raw,
                    alias_normalized=normalized,
                    is_active=True,
                )
            )
            counts["aliases"] += 1


def _seed_settings(path: Path, counts: dict[str, int]) -> None:
    data = _load_json(path)
    now = datetime.now(timezone.utc)
    for key, value in data.items():
        if str(key).startswith("_"):
            continue
        db.session.add(
            MappingSetting(key=str(key), value_json=value, updated_at=now)
        )
        counts["settings"] += 1


def _has_seed_data() -> bool:
    return (
        MappingCanonical.query.count() > 0
        or MappingListItem.query.count() > 0
        or MappingSetting.query.count() > 0
    )


def _clear_seed_data() -> None:
    MappingAlias.query.delete()
    MappingListItem.query.delete()
    MappingCanonical.query.delete()
    MappingSetting.query.delete()
    MappingDomain.query.delete()
    db.session.commit()


def seed_shared_config(*, replace: bool = False) -> dict:
    """
    Insert shared_config JSON into mapping_* tables.

    Refuses when rows already exist unless replace=True (wipe then reseed).
    """
    root = shared_config_dir()
    if not root.is_dir():
        raise FileNotFoundError(f"Shared config folder not found: {root}")

    if _has_seed_data():
        if not replace:
            raise RuntimeError(
                "Mapping tables already contain data. "
                "Re-run with --replace to wipe and reseed."
            )
        _clear_seed_data()

    domains = _ensure_domains()
    counts = {"canonicals": 0, "aliases": 0, "list_items": 0, "settings": 0}
    skipped: list[str] = []

    for filename, code, list_keys in _LIST_FILES:
        seen: set[str] = set()
        _seed_bucket_file(
            root / filename,
            domains[code],
            list_keys=list_keys,
            seen=seen,
            skipped=skipped,
            counts=counts,
        )

    for filename, code in _ALIAS_FILES:
        seen = set()
        _seed_alias_list_file(
            root / filename,
            domains[code],
            seen=seen,
            skipped=skipped,
            counts=counts,
        )

    _seed_valid_invalid_header_mapping(
        domains["valid_invalid_lookup"],
        counts=counts,
        skipped=skipped,
    )

    _seed_settings(root / "detection_defaults.json", counts)
    db.session.commit()
    vrn_seed = seed_exempt_vrn_normalization_config()
    counts["canonicals"] += vrn_seed["counts"]["canonicals"]
    counts["aliases"] += vrn_seed["counts"]["aliases"]
    skipped.extend(vrn_seed.get("skipped") or [])
    return {"root": str(root), "counts": counts, "skipped": skipped}


def seed_valid_invalid_header_mapping() -> dict:
    """Add the Valid/Invalid header aliases without replacing other mappings."""
    domain = MappingDomain.query.filter_by(code="valid_invalid_lookup").first()
    if domain is None:
        domain = MappingDomain(
            code="valid_invalid_lookup",
            label="Valid/Invalid Lookup",
            sort_order=80,
        )
        db.session.add(domain)
        db.session.flush()
    else:
        domain.label = "Valid/Invalid Lookup"
        domain.sort_order = 80

    counts = {"canonicals": 0, "aliases": 0}
    skipped: list[str] = []
    _seed_valid_invalid_header_mapping(domain, counts=counts, skipped=skipped)
    db.session.commit()
    return {
        "source": str(valid_invalid_header_mapping_path()),
        "counts": counts,
        "skipped": skipped,
    }


def seed_exempt_vrn_normalization_config() -> dict:
    """Add Full Exempt VRN normalization aliases to editable mapping tables."""
    source, groups = _load_exempt_vrn_normalization_groups()
    domain = MappingDomain.query.filter_by(code="exempt_vrn_normalization").first()
    created_domain = domain is None
    if domain is None:
        domain = MappingDomain(
            code="exempt_vrn_normalization",
            label="Exempt VRN normalization",
            sort_order=100,
        )
        db.session.add(domain)
        db.session.flush()
    else:
        domain.label = "Exempt VRN normalization"
        domain.sort_order = 100

    counts = {"domains": int(created_domain), "canonicals": 0, "aliases": 0}
    skipped: list[str] = []
    for sort_order, (canonical_key, aliases) in enumerate(groups.items(), start=1):
        canonical = MappingCanonical.query.filter_by(
            domain_id=domain.id,
            canonical_key=canonical_key,
        ).first()
        if canonical is None:
            canonical = MappingCanonical(
                domain_id=domain.id,
                canonical_key=canonical_key,
                db_column=None,
                sort_order=sort_order,
                is_active=True,
            )
            db.session.add(canonical)
            db.session.flush()
            counts["canonicals"] += 1
        else:
            canonical.sort_order = sort_order
            canonical.is_active = True

        for alias in aliases:
            raw = str(alias or "").strip()
            normalized = normalize_alias(raw)
            if not raw or not normalized:
                continue
            existing = MappingAlias.query.filter_by(
                domain_id=domain.id,
                alias_normalized=normalized,
            ).first()
            if existing is not None:
                if existing.canonical_id != canonical.id:
                    skipped.append(
                        f"{canonical_key}: alias {raw!r} already belongs to "
                        f"{existing.canonical.canonical_key!r}"
                    )
                elif not existing.is_active:
                    existing.is_active = True
                continue
            db.session.add(
                MappingAlias(
                    domain_id=domain.id,
                    canonical_id=canonical.id,
                    alias=raw,
                    alias_normalized=normalized,
                    is_active=True,
                )
            )
            counts["aliases"] += 1

    db.session.commit()
    return {"source": str(source), "counts": counts, "skipped": skipped}


def seed_analytics_plaza_mappings() -> dict:
    """Idempotently add the reported Plaza Analytical source aliases."""
    source = shared_config_dir() / "analytics_plaza_mappings.json"
    data = _load_json(source)
    counts = {"domains": 0, "canonicals": 0, "aliases": 0, "list_items": 0}

    def ensure_domain(code: str, label: str, sort_order: int) -> MappingDomain:
        domain = MappingDomain.query.filter_by(code=code).first()
        if domain is None:
            domain = MappingDomain(code=code, label=label, sort_order=sort_order)
            db.session.add(domain)
            db.session.flush()
            counts["domains"] += 1
        else:
            domain.label = label
            domain.sort_order = sort_order
        return domain

    def ensure_group(
        domain: MappingDomain,
        key: str,
        db_column: str,
        aliases: list,
        sort_order: int,
    ) -> None:
        canonical = MappingCanonical.query.filter_by(
            domain_id=domain.id,
            canonical_key=key,
        ).first()
        if canonical is None:
            canonical = MappingCanonical(
                domain_id=domain.id,
                canonical_key=key,
                db_column=db_column,
                sort_order=sort_order,
                is_active=True,
            )
            db.session.add(canonical)
            db.session.flush()
            counts["canonicals"] += 1
        else:
            if canonical.db_column and canonical.db_column != db_column:
                raise RuntimeError(
                    f"{domain.code}.{key} already uses database column "
                    f"{canonical.db_column!r}, expected {db_column!r}"
                )
            canonical.db_column = db_column
            canonical.sort_order = sort_order
            canonical.is_active = True

        for raw in aliases:
            alias = str(raw or "").strip()
            normalized = normalize_alias(alias)
            if not alias or not normalized:
                continue
            existing = MappingAlias.query.filter_by(
                domain_id=domain.id,
                alias_normalized=normalized,
            ).first()
            if existing is not None:
                if existing.canonical_id != canonical.id:
                    raise RuntimeError(
                        f"Alias {alias!r} in {domain.code} is already assigned "
                        f"to {existing.canonical.canonical_key!r}; cannot assign "
                        f"it to {key!r}"
                    )
                existing.is_active = True
                continue
            db.session.add(
                MappingAlias(
                    domain_id=domain.id,
                    canonical_id=canonical.id,
                    alias=alias,
                    alias_normalized=normalized,
                    is_active=True,
                )
            )
            counts["aliases"] += 1

    def ensure_list_values(
        domain: MappingDomain,
        list_key: str,
        values: list,
    ) -> None:
        for raw in values:
            value = str(raw or "").strip()
            normalized = normalize_alias(value)
            if not value or not normalized:
                continue
            item = MappingListItem.query.filter_by(
                domain_id=domain.id,
                list_key=list_key,
                value_normalized=normalized,
            ).first()
            if item is not None:
                item.is_active = True
                continue
            db.session.add(
                MappingListItem(
                    domain_id=domain.id,
                    list_key=list_key,
                    value=value,
                    value_normalized=normalized,
                    is_active=True,
                )
            )
            counts["list_items"] += 1

    try:
        vehicle = data.get("vehicle_class") or {}
        vehicle_domain = ensure_domain("vehicle_class", "Vehicle class", 10)
        for index, (key, config) in enumerate(
            (vehicle.get("groups") or {}).items(), start=1
        ):
            ensure_group(
                vehicle_domain,
                str(key),
                str(config.get("db_column") or ""),
                config.get("aliases") or [],
                index,
            )
        ensure_list_values(
            vehicle_domain,
            "exclude",
            vehicle.get("exclude") or [],
        )

        mop = data.get("mop") or {}
        mop_domain = ensure_domain("mop", "Mode of payment", 20)
        for index, (key, config) in enumerate(
            (mop.get("groups") or {}).items(), start=1
        ):
            ensure_group(
                mop_domain,
                str(key),
                str(config.get("db_column") or ""),
                config.get("aliases") or [],
                index,
            )

        lane = data.get("lane") or {}
        lane_domain = ensure_domain("lane", "Lane labels", 90)
        for index, (key, config) in enumerate(
            (lane.get("groups") or {}).items(), start=1
        ):
            ensure_group(
                lane_domain,
                str(key),
                str(config.get("db_column") or ""),
                config.get("aliases") or [],
                index,
            )

        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return {"source": str(source), "counts": counts}


def seed_e05_charged_vehicle_class_aliases() -> dict:
    """Add E05 charged-class header aliases without replacing existing mappings."""
    alias_path = shared_config_dir() / "column_aliases.json"
    data = _load_json(alias_path)
    aliases = data.get("charged_vehicle_class")
    if not isinstance(aliases, list):
        raise RuntimeError(
            "column_aliases.json must define charged_vehicle_class as a list"
        )

    domain = MappingDomain.query.filter_by(code="column_alias").first()
    if domain is None:
        domain = MappingDomain(
            code="column_alias",
            label="Column aliases",
            sort_order=30,
        )
        db.session.add(domain)
        db.session.flush()

    canonical = MappingCanonical.query.filter_by(
        domain_id=domain.id,
        canonical_key="charged_vehicle_class",
    ).first()
    if canonical is None:
        tc_class = MappingCanonical.query.filter_by(
            domain_id=domain.id,
            canonical_key="tc_class",
        ).first()
        canonical = MappingCanonical(
            domain_id=domain.id,
            canonical_key="charged_vehicle_class",
            db_column=None,
            sort_order=(tc_class.sort_order + 1) if tc_class else 1,
            is_active=True,
        )
        db.session.add(canonical)
        db.session.flush()
        canonical_count = 1
    else:
        canonical.is_active = True
        canonical_count = 0

    added = 0
    for raw_alias in aliases:
        alias = str(raw_alias or "").strip()
        normalized = normalize_alias(alias)
        if not alias or not normalized:
            continue
        existing = MappingAlias.query.filter_by(
            canonical_id=canonical.id,
            alias_normalized=normalized,
        ).first()
        if existing is not None:
            continue
        db.session.add(
            MappingAlias(
                domain_id=domain.id,
                canonical_id=canonical.id,
                alias=alias,
                alias_normalized=normalized,
                is_active=True,
            )
        )
        added += 1

    db.session.commit()
    return {
        "source": str(alias_path),
        "counts": {"canonicals": canonical_count, "aliases": added},
    }


def seed_e05_tc_class_index_aliases() -> dict:
    """Add E05 NPCI vehicle-class aliases to their existing TC rate buckets."""
    alias_path = shared_config_dir() / "tc_class_index_map.json"
    data = _load_json(alias_path)
    requested = {
        "1": {"lmv", "vc4", "vc 4", "vc20", "vc 20"},
        "2": {"vc5", "vc 5", "vc9", "vc 9"},
        "3": {"vc7", "vc 7", "vc10", "vc 10"},
        "4": {"vc8", "vc 8", "vc11", "vc 11"},
        "6": {"vc16", "vc 16"},
    }
    additions: dict[str, list[str]] = {}
    for canonical_key, wanted in requested.items():
        aliases = data.get(canonical_key)
        if not isinstance(aliases, list):
            raise RuntimeError(
                f"{alias_path.name} must define index {canonical_key} as a list"
            )
        selected = [
            str(alias).strip()
            for alias in aliases
            if normalize_alias(str(alias)) in wanted
        ]
        found = {normalize_alias(alias) for alias in selected}
        missing = wanted - found
        if missing:
            raise RuntimeError(
                f"{alias_path.name} is missing E05 aliases for index "
                f"{canonical_key}: {sorted(missing)}"
            )
        additions[canonical_key] = selected

    domain = MappingDomain.query.filter_by(code="tc_index").first()
    if domain is None:
        domain = MappingDomain(code="tc_index", label="TC class index", sort_order=50)
        db.session.add(domain)
        db.session.flush()

    counts = {"canonicals": 0, "aliases": 0}
    conflicts: list[str] = []
    for canonical_key, aliases in additions.items():
        canonical = MappingCanonical.query.filter_by(
            domain_id=domain.id,
            canonical_key=canonical_key,
        ).first()
        if canonical is None:
            canonical = MappingCanonical(
                domain_id=domain.id,
                canonical_key=canonical_key,
                db_column=None,
                sort_order=int(canonical_key),
                is_active=True,
            )
            db.session.add(canonical)
            db.session.flush()
            counts["canonicals"] += 1
        else:
            canonical.is_active = True

        for alias in aliases:
            normalized = normalize_alias(alias)
            existing = MappingAlias.query.filter_by(
                domain_id=domain.id,
                alias_normalized=normalized,
            ).first()
            if existing is not None:
                if existing.canonical_id != canonical.id:
                    conflicts.append(
                        f"{alias!r} belongs to TC index "
                        f"{existing.canonical.canonical_key}, expected {canonical_key}"
                    )
                else:
                    existing.is_active = True
                continue
            db.session.add(
                MappingAlias(
                    domain_id=domain.id,
                    canonical_id=canonical.id,
                    alias=alias,
                    alias_normalized=normalized,
                    is_active=True,
                )
            )
            counts["aliases"] += 1

    db.session.commit()
    return {
        "source": str(alias_path),
        "counts": counts,
        "conflicts": conflicts,
    }
