"""Shared constants and replay helpers for the Falkor backend modules.

Part of menhir.infrastructure.falkor_backend; re-exported by the facade.
"""

from __future__ import annotations

from typing import Any


_SUBJECT_EXPORT_NAMESPACE = "coalesce({var}.namespace, {var}.group_id, 'default')"


# Only schema-owned instant fields are typed when carrying to a different engine.
_EPISODE_REPLAY_INSTANTS = frozenset({
    "valid_at", "created_at", "queued_at", "reference_time", "erased_at",
    "content_embedding_at", "ingest_embedding_input_at", "source_embedding_last_failed_at",
    "processing_started_at", "processing_completed_at", "processing_substage_started_at",
    "processing_heartbeat_at", "processing_lease_expires_at", "processing_llm_last_task_at",
    "processing_llm_tasks_at", "publish_protocol_claimed_at", "retry_after", "retry_parked_at",
    "memory_retired_at", "memory_restored_at", "ttl_expires",
})


def _typed_replay_instants(properties: dict[str, Any], *, fields: frozenset[str]) -> dict[str, Any]:
    from menhir.infrastructure.falkor import decode_instant

    return {
        key: decode_instant(value) if key in fields and isinstance(value, str) else value
        for key, value in properties.items()
    }


def _encode_replay_seed_instant(value: Any) -> str:
    from menhir.infrastructure.falkor import encode_instant

    # A graph driver may expose its own datetime wrapper. Check its precision before converting
    # to a Python datetime, which cannot represent sub-microsecond values.
    to_native = getattr(value, "to_native", None)
    if callable(to_native):
        if getattr(value, "nanosecond", 0) % 1000:
            raise ValueError("Cross-engine replay cannot preserve a timestamp finer than microseconds")
        value = to_native()
    return encode_instant(value)
