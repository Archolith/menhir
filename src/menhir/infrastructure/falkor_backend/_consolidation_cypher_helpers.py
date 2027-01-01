"""Shared scalar/date helpers for the consolidation queries.

Part of menhir.infrastructure.falkor_backend._consolidation_cypher; re-exported by that facade.
"""

from __future__ import annotations

from datetime import UTC, datetime
from menhir.domain.recall_visibility import memory_removed_cypher, memory_retired_cypher
from menhir.domain.retention import destructive_retention_allowed_cypher
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.falkor import encode_instant

def _reTAINING_view_optional(var: str, rv: str = "_rv") -> str:
    return (
        f"OPTIONAL MATCH ({var})-[:MENTIONS]->({rv}:Entity) "
        f"WHERE coalesce({rv}.is_view, false) "
        f"AND coalesce({rv}.view_current, {rv}.qs_current, true) "
        f"AND NOT coalesce({rv}.retired, false)"
    )


def _erasure_marker_optional(var: str, em: str = "_em") -> str:
    return f"OPTIONAL MATCH ({em}:ErasureMarker) WHERE {em}.subject_uuid = {var}.uuid"


def _harmful_allowed_scalar(var: str) -> str:
    return (
        f"{non_derived_view_cypher(var)} "
        f"AND {destructive_retention_allowed_cypher(var, native=True)} "
        f"AND NOT {memory_retired_cypher(var, native=True)}"
    )


def _lifecycle_mutation_protection_scalar(var: str) -> str:
    return f"{non_derived_view_cypher(var)} AND NOT {memory_retired_cypher(var, native=True)}"


def _conflict_member_in_use_scalar(var: str) -> str:
    """Neither removed by a resolve (GONE) nor retired; project it, FalkorDB rejects it in WHERE."""
    return f"(NOT {memory_removed_cypher(var)} AND NOT {memory_retired_cypher(var, native=True)})"


def _today_iso() -> str:
    return datetime.now(UTC).date().isoformat()


def _normalize_dt(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return encode_instant(value)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
        return encode_instant(dt)
    except ValueError:
        return raw
