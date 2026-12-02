"""Declared ingestion stage contract versions and their registered compatibility decisions.

Release gate (ADR 0011, D4): when a declared version moves away from the last-release baseline
(``tests/fixtures/ingest-stage-baseline.json``, kept apart so one edit cannot move both),
``tests/test_ingest_stage_contracts.py`` fails until ``REGISTRY`` holds a reviewed decision for
that transition. Release automation does not enforce this; see ``docs/runbooks/release.md``.
"""

from __future__ import annotations

from menhir.domain.ingest_compat import CompatibilityDecision, CompatibilityRegistry
from menhir.domain.ingest_manifest import Stage
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.episode_lifecycle import QUEUE_SOURCE_CAPTURE_VERSION
from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION

#: The Graphiti extraction contract production runs. Replay capture is bench-only for now, so
#: production keeps version 1 (stored attributes in prompts, unseeded uuids).
GRAPHITI_EXTRACTION_CONTRACT_VERSION = "1"

#: The contract under replay capture (#469): declared prompt attributes (D9) and uuids seeded
#: from the twin (D5). Recorded on replay receipts; declared for production after the hold lift.
GRAPHITI_REPLAY_CAPTURE_CONTRACT_VERSION = "2"

#: Stages whose contract version is a declared constant. Admission and consolidation have no
#: versioned receipt yet, so the planner keeps them unknown.
DECLARED_STAGE_VERSIONS: dict[Stage, str] = {
    "source": str(QUEUE_SOURCE_CAPTURE_VERSION),
    "graphiti": GRAPHITI_EXTRACTION_CONTRACT_VERSION,
    "embeddings": str(SOURCE_EMBEDDING_INPUT_VERSION),
    "projections": str(SCALAR_STATE_PROJECTION.version),
}

#: Reviewed decisions. Add an entry, with its evidence, whenever a declared version changes.
DECISIONS: tuple[CompatibilityDecision, ...] = (
    CompatibilityDecision(
        subject="graphiti",
        from_version="1",
        to_version="2",
        decision="compatible",
        evidence="tests/test_replay_p2_candidate_capture.py",
        reason=(
            "declared prompt attributes change only the node attributes shown to the model, "
            "and no stored receipt depends on the old text; seeded uuids apply only under capture"
        ),
    ),
)

REGISTRY = CompatibilityRegistry(DECISIONS)
