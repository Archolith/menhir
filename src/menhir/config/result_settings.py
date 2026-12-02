"""Fingerprint of the settings that can change ingest results (#469 version migration, Phase 3).

A migration compares the source observation's fingerprint with the current one. A difference
means the code changed, so it is a reason to look harder, not a refusal: the run continues and
the request digests still decide what is reused.

This is an allow-list on purpose. A deny-list would pick up secrets (keys, passwords) and would
silently miss a new result-affecting field. A field left off the list can only make a real
change look unchanged; what saves the run then is the request digests and the causal checks,
which still compare every request. Add a field here when it changes what ingest extracts,
merges or deletes. Never add a secret, a URL with credentials, or a pure transport setting.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

__all__ = ["RESULT_SETTINGS_FIELDS", "RESULT_SETTINGS_VERSION", "result_settings_sha256"]

#: Bump when the list changes, so old and new fingerprints never compare equal by accident.
RESULT_SETTINGS_VERSION = "1"

RESULT_SETTINGS_FIELDS: tuple[str, ...] = (
    "anchored_time_resolver_enabled",
    "auto_delete_mode",
    "auto_merge_mode",
    "benchmark_mode",
    "canonical_self_binding_mode",
    "conflict_cooldown_days",
    "embed_version_override",
    "graphiti_episode_max_estimated_tokens",
    "graphiti_request_max_estimated_tokens",
    "inferred_self_mode",
    "llm_max_tokens",
    "max_llm_calls_per_enrichment_job",
)


def result_settings_sha256(settings: Any) -> str:
    """sha256 over the allow-listed fields of ``settings``; a missing field hashes as absent."""
    values = {
        name: getattr(settings, name) if hasattr(settings, name) else {"absent": True}
        for name in RESULT_SETTINGS_FIELDS
    }
    body = json.dumps(
        {"v": RESULT_SETTINGS_VERSION, "settings": values},
        sort_keys=True, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
