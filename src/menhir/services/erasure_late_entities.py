"""Claim locks on entities an erasure only discovers after its PREPARE preview."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from menhir.infrastructure.erasure_late_locks import claim_late_entities
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore

#: Operation kind of an explicit erasure; kept local so this module never imports the coordinator.
ERASURE_KIND = "EXPLICIT_ERASURE"


def claim_late_entities_step(
    *,
    graph_adapter: object,
    subjects: ErasureSubjectStore,
    op_id: str,
    targets: list[str],
    derived: dict[str, Any],
    owned: Callable[[], AbstractContextManager[sqlite3.Connection]],
) -> None:
    """Lock late-found entities in one owned transaction and record the ones held elsewhere.

    The preview is read outside any sidecar transaction; only the claim and the subject rows
    share one. After it commits, ``derived["deletable"]`` absorbs the claimed uuids so the
    delete cascade may remove them, and ``derived["late_held"]`` counts the held rows.
    """
    preview_lookup = getattr(graph_adapter, "erasure_derived_preview", None)
    preview = preview_lookup(list(targets), twin_found=True) if callable(preview_lookup) else {}
    if not isinstance(preview, dict):
        preview = {}
    late = (
        set(preview.get("entities_delete") or ())
        - set(derived.get("deletable") or ())
        - set(targets)
    )
    claimed: set[str] = set()
    if late:
        with owned() as conn:
            claimed, held = claim_late_entities(
                conn, op_id=op_id, operation_kind=ERASURE_KIND, late=late
            )
            rows = [("FLAGGED_UUID", u) for u in sorted(claimed)] + [
                ("HELD_ENTITY", u) for u in sorted(held)
            ]
            if rows:
                subjects.record_subjects(op_id, rows, conn=conn)
    derived["deletable"] = set(derived.get("deletable") or ()) | claimed
    derived["late_held"] = sum(
        1 for row in subjects.fetch_subjects(op_id) if row.get("subject_type") == "HELD_ENTITY"
    )
