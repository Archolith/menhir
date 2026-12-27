"""EnrichmentContext, pipeline error type, shared logger, and capture flag.

Part of menhir.services.enrichment_steps; re-exported by that facade.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
)

from menhir.services.scheduler_protocols import LifecycleServiceProtocol
from menhir.infrastructure import (
    GraphitiClient,
    MemoryGraphAdapter,
)
from menhir.infrastructure.evidence_publication_intents import (
    EvidencePublicationIntentRepository,
)
from menhir.config.settings_helpers import parse_bool_env
from menhir.infrastructure.publish_fence import (
    ClaimFence,
    GateFence,
)
from menhir.services.ingest_gate import IngestGate


# Kept under the original logger name after the split into step modules.
logger = logging.getLogger("menhir.services.enrichment_steps")


class CombinedExtractionCollapsedError(RuntimeError):
    """Raised when combined extraction produced a non-empty payload but persisted nothing.

    Distinguishes a genuine empty extraction ("ok thanks" — no memorable content) from
    a collapse where the LLM DID extract entities/edges but Graphiti's resolution dropped
    them all (dangling endpoints, orphan pruning, malformed rows). The message carries the
    substring ``combined_extraction_collapsed`` so ``classify_enrichment_failure`` routes
    it to the retryable path instead of masking it as an empty-extraction success.
    """


# ---------------------------------------------------------------------------
# Context object — carries per-episode state + adapters into step functions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EnrichmentContext:
    """Immutable bag of per-episode state and adapters passed to pipeline steps."""

    # Per-episode state
    episode_uuid: str
    claimed: dict[str, object]
    started: float
    processing_attempts: int
    # Identity
    worker_id: str
    # Adapters
    graph_adapter: MemoryGraphAdapter
    graphiti_client: GraphitiClient
    lifecycle_service: LifecycleServiceProtocol | None
    llm: Any | None
    # Synchronization — bounded concurrency + per-namespace serialization
    ingest_gate: IngestGate
    # Config
    processing_steps_total: int
    settings_record_revisions: bool
    ready_warning_ms: int
    graphiti_add_episode_timeout_s: float
    graphiti_episode_max_estimated_tokens: int
    # Callback
    get_queue_depth: Callable[[], int]
    # Optional, activation-gated publication protocol.  No runtime/bootstrap path constructs this
    # repository yet because the managed tombstone HMAC key ring and created-only Graphiti artifact
    # manifest do not exist.  Tests and a future explicit activation hook can inject it without
    # changing the extraction API; absence preserves the currently deployed path.
    evidence_publication_intents: EvidencePublicationIntentRepository | None = None
    #: Canonical-self binding rollout: "off" (default), "observe" or "enforce". Defaulted so every
    #: construction site predating this field keeps pre-change behavior.
    canonical_self_binding_mode: str = "off"
    #: Two-tier self identity rollout (agent-inferred node): "off" (default), "observe" or "enforce".
    inferred_self_mode: str = "off"
    #: Source-memory lane: embed the episode content at ingest. On by default since #168 freeze;
    #: kept as a per-context knob.
    source_memories_enabled: bool = True
    #: The claim this worker holds (owner, claim instant, fence key, reserved twin uuid). None only for
    #: callers that predate publish protocol 2 (legacy ingest paths, tests); no fence runs then.
    claim_fence: ClaimFence | None = None
    #: The namespace erasure epoch read right after gate entry; set by the gate-entering step.
    gate_fence: GateFence | None = None
    #: The erasure epoch read before any step loaded content, stored with a failure's text. None
    #: when it could not be read or an erase was open: an erase then never keeps that text.
    failure_text_epoch: int | None = None
    #: #469 replay capture. ``None`` reads ``MENHIR_GRAPHITI_REPLAY_CAPTURE`` (default off).
    graphiti_replay_capture: bool | None = None
    #: #469 migration: fingerprint of the result-affecting settings (``config.result_settings``);
    #: empty when the caller did not configure one.
    result_settings_sha256: str = ""


def replay_capture_enabled(ctx: EnrichmentContext) -> bool:
    """Whether this episode's replay unit runs under a candidate-universe capture."""
    if ctx.graphiti_replay_capture is not None:
        return bool(ctx.graphiti_replay_capture)
    return parse_bool_env(os.getenv("MENHIR_GRAPHITI_REPLAY_CAPTURE", "false"))
