"""Shared constants and replay helpers for the Neo4j backend modules.

Part of menhir.infrastructure.neo4j_backend; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any


# Match the namespace precedence used by merge eligibility and tenancy predicates.
_SUBJECT_EXPORT_NAMESPACE = "coalesce({var}.namespace, {var}.group_id, 'default')"


def _portable_replay_properties(properties: dict[str, Any]) -> dict[str, Any]:
    """Translate typed instants to the portable Python representation for another engine."""
    from neo4j.time import DateTime

    def portable(value: Any) -> Any:
        if isinstance(value, DateTime):
            if value.nanosecond % 1000:
                raise ValueError("Cross-engine replay cannot preserve a timestamp finer than microseconds")
            return value.to_native()
        if isinstance(value, list):
            return [portable(item) for item in value]
        return value

    return {key: portable(value) for key, value in properties.items()}
