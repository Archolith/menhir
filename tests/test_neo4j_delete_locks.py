"""A lock taken before a row's links are read and the row is deleted must write a label.

On the store format Neo4j uses for new databases from 2026.11 ("block"), a transaction that only wrote a
property of a row does not hold off another transaction creating a link to it. A lock-read-delete that
relies on such a lock can miss that link and delete it with the row. Writing a label the row already has
stores nothing, and holds off new links on every version.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1] / "src" / "menhir" / "infrastructure"

#: The SET items of a lock statement, up to the end of its line.
_LOCK_LINE = re.compile(r'SET ([^"\n]*?\b\w+\._\w*_lock\b = [^"\n]*)')
_LOCKED_ROW = re.compile(r"\b(\w+)\.(_\w*_lock) = ")

#: Locks that need no label, as (file, row, property) -> why a link created meanwhile is harmless.
_PROPERTY_IS_ENOUGH = {
    ("artifact_repository.py", "first", "_artifact_supersede_lock"): "deletes nothing",
    ("artifact_repository.py", "second", "_artifact_supersede_lock"): "deletes nothing",
    ("base/work_artifact_base_register.py", "a", "_reconcile_attach_lock"): "deletes nothing",
    ("candidate_repository.py", "n", "_candidate_review_lock"): "reject deletes any links with the row",
    ("candidate_write_repository.py", "c", "_candidate_review_lock"): "deletes nothing",
    ("consolidation_queries_conflict_status.py", "lockm", "_conflict_group_lock"): "deletes nothing",
    ("consolidation_queries_core.py", "locked", "_bridge_lock"): "locks neighbours, which are kept",
    ("consolidation_queries_decay.py", "n", "_decay_compress_lock"): "deletes nothing",
    ("consolidation_queries_session.py", "n", "_conflict_group_lock"): "deletes nothing",
    ("correlation_queries_merge.py", "survivor", "_merge_lock"): "the survivor is kept",
    ("correlation_queries_split.py", "o", "_merge_lock"): "the original is kept",
    ("falkor_backend/todos_and_artifacts_work.py", "s", "_reconcile_unresolved_lock"): "deletes nothing",
    ("neo4j_backend/backend_reads.py", "a", "_correlation_lock"): "deletes nothing",
    ("neo4j_backend/backend_reads.py", "b", "_correlation_lock"): "deletes nothing",
    ("typed_assertion_reconciliation.py", "n", "_merge_lock"): "deletes nothing",
    ("work_artifact_repository.py", "s", "_reconcile_unresolved_lock"): "deletes nothing",
}


def _locks() -> dict[tuple[str, str, str], bool]:
    """Every property lock in the source, with whether each of its statements also writes a label."""
    found: dict[tuple[str, str, str], bool] = {}
    for path in sorted(_ROOT.rglob("*.py")):
        for line in _LOCK_LINE.finditer(path.read_text(encoding="utf-8")):
            for row, prop in _LOCKED_ROW.findall(line[1]):
                key = (path.relative_to(_ROOT).as_posix(), row, prop)
                labelled = re.search(rf"\b{row}:\w+", line[1]) is not None
                found[key] = found.get(key, True) and labelled
    return found


def test_every_lock_writes_a_label_or_says_why_it_need_not() -> None:
    without_label = {key for key, labelled in _locks().items() if not labelled}
    assert without_label == set(_PROPERTY_IS_ENOUGH)


def test_the_locks_before_a_delete_write_a_label() -> None:
    labelled = {key for key, is_labelled in _locks().items() if is_labelled}
    assert labelled == {
        ("consolidation_queries_decay.py", "n", "_decay_delete_lock"),
        ("correlation_queries_merge.py", "absorbed", "_merge_lock"),
        ("correlation_queries_split.py", "low", "_merge_lock"),
        ("correlation_queries_split.py", "high", "_merge_lock"),
    }


def test_the_structure_locks_write_a_label() -> None:
    adopt = (_ROOT / "structure_queries_adopt.py").read_text(encoding="utf-8")
    retire = (_ROOT / "structure_queries_retire.py").read_text(encoding="utf-8")
    assert "SET old:Entity, old.structure_role = old.structure_role" in adopt
    folders = (_ROOT / "structure_queries_folders.py").read_text(encoding="utf-8")
    assert "{match} SET n:Entity, n.structure_role = " in retire
    assert "SET d:Entity, d.folder_digest = null" in folders
