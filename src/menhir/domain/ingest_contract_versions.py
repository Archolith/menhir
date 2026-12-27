"""Declared Graphiti contract versions, kept in a leaf module so importers need no service layer.

Both constants are re-exported by ``menhir.services.ingest_stage_contracts``, which registers the
compatibility decisions for them.
"""

from __future__ import annotations

#: The Graphiti extraction contract production runs. Replay capture is bench-only for now, so
#: production keeps version 1 (stored attributes in prompts, unseeded uuids).
GRAPHITI_EXTRACTION_CONTRACT_VERSION = "1"

#: The contract under replay capture (#469): declared prompt attributes (D9) and uuids seeded
#: from the twin (D5). Recorded on replay receipts; declared for production after the hold lift.
GRAPHITI_REPLAY_CAPTURE_CONTRACT_VERSION = "2"

__all__ = [
    "GRAPHITI_EXTRACTION_CONTRACT_VERSION",
    "GRAPHITI_REPLAY_CAPTURE_CONTRACT_VERSION",
]
