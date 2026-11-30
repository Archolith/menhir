"""Declared ingestion stage contract versions and their registered compatibility decisions.

Release gate (ADR 0011, D4): when a declared version moves away from the last-release baseline,
``tests/test_ingest_stage_contracts.py`` fails until ``REGISTRY`` holds a reviewed decision for
that transition. Release automation does not enforce this; see ``docs/runbooks/release.md``.
"""

from __future__ import annotations

from menhir.domain.ingest_compat import CompatibilityDecision, CompatibilityRegistry
from menhir.domain.ingest_manifest import Stage
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.episode_lifecycle import QUEUE_SOURCE_CAPTURE_VERSION
from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION

#: Stages whose contract version is a declared constant. Graphiti, admission and consolidation
#: have no versioned receipt yet, so the planner keeps them unknown.
DECLARED_STAGE_VERSIONS: dict[Stage, str] = {
    "source": str(QUEUE_SOURCE_CAPTURE_VERSION),
    "embeddings": str(SOURCE_EMBEDDING_INPUT_VERSION),
    "projections": str(SCALAR_STATE_PROJECTION.version),
}

#: The release the baseline was taken from, and the versions it shipped.
LAST_RELEASE = "0.3.21"
LAST_RELEASE_STAGE_VERSIONS: dict[Stage, str] = {
    "source": "1",
    "embeddings": "1",
    "projections": "1",
}

#: Reviewed decisions. Add an entry, with its evidence, whenever a declared version changes.
DECISIONS: tuple[CompatibilityDecision, ...] = ()

REGISTRY = CompatibilityRegistry(DECISIONS)
