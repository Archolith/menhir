"""Shared real-sidecar builder for erasure tests (#895).

Moved out of ``tests/test_sidecar_erasure_inventory.py`` so the erase-grid sidecar planters
and the inventory guard build the exact same schema from the same stores.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.merge_pair_decisions import MergePairDecisionStore
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.infrastructure.split_suggestion_decisions import SplitSuggestionDecisionStore
from menhir.infrastructure.telemetry.store import McpTelemetryStore


def ensure_sidecar_tables(db_path: Path) -> None:
    """Create every sidecar table the stores own in the shared file (idempotent)."""
    store = McpTelemetryStore(db_path=db_path)
    store._ensure_ready()
    # Every store that creates tables in the same sidecar file (#475): the saga journal and
    # the erasure subject inventory were invisible to this guard.
    GraphOperationsJournal(db_path=db_path)._ensure_ready()
    ErasureSubjectStore(db_path=db_path)._ensure_ready()
    # R2 CF-329: pending_actions is classified now, so its table must exist here too.
    PendingActionStore(db_path=db_path)._ensure_ready()
    # merge_pair_decisions is classified (NON_CONTENT), so its table must exist too.
    MergePairDecisionStore(db_path=db_path)._ensure_ready()
    SplitSuggestionDecisionStore(db_path=db_path)._ensure_ready()


def build_sidecar(tmp_path: Path) -> sqlite3.Connection:
    """Create a real sidecar under ``tmp_path`` and return a read connection to it."""
    db_path = Path(tmp_path) / "t.db"
    ensure_sidecar_tables(db_path)
    return sqlite3.connect(db_path)
