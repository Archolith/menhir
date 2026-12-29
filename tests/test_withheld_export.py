"""Withheld export: an unfinished erase refuses the bundle instead of mixing content.

The export is the one reader that claims to be a complete record, so it cannot degrade around an
in-flight erase the way a paged read can. These tests pin the two fence readings that bracket every
graph and sidecar read, and that a refusal leaves no directory behind.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import GraphBackend
from menhir.services.subject_export import ExportRefused, export_subject_data


class _FakeBackend(GraphBackend):
    """Scripted fence readings around one node; records every subject read."""

    def __init__(self, fences):
        self._fences = deque(fences)
        self.fence_calls = 0
        self.node_calls = 0
        self.rel_calls = 0

    @property
    def name(self) -> str:
        return "fake"

    @property
    def store(self) -> Any:
        return None

    def subject_export_nodes(self, namespace: str | None) -> list[dict[str, Any]]:
        self.node_calls += 1
        return [
            {
                "uuid": "node-1",
                "labels": ["Entity"],
                "namespace": "default" if namespace is None else namespace,
                "structural": False,
                "properties": {"uuid": "node-1", "content": "content of node-1"},
            }
        ]

    def subject_export_relationships(self, namespace: str | None) -> list[dict[str, Any]]:
        self.rel_calls += 1
        return []

    def erasure_fence_states(self) -> list[dict[str, Any]]:
        self.fence_calls += 1
        if not self._fences:
            return []
        outcome = self._fences.popleft()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def telemetry_db(tmp_path) -> Path:
    """A private telemetry DB under tmp_path; never the real one under ~/.menhir."""
    from menhir.infrastructure.erasure_subjects import ErasureSubjectStore

    db_path = tmp_path / "telemetry.db"
    ErasureSubjectStore(db_path).ensure_ready()
    return db_path


def _fence(key: str, epoch: int = 0, *, erasing: bool = False) -> dict[str, Any]:
    return {"namespace_key": key, "erasure_epoch": epoch, "erasing": erasing}


def _refusal(backend, tmp_path, telemetry_db, *, namespace=None):
    out = tmp_path / "bundle"
    with pytest.raises(ExportRefused) as excinfo:
        export_subject_data(
            backend, output_dir=out, telemetry_db_path=telemetry_db, namespace=namespace
        )
    assert not out.exists(), "a refused export left a bundle on disk"
    return excinfo


def test_an_active_fence_before_the_export_refuses_without_any_graph_read(tmp_path, telemetry_db):
    backend = _FakeBackend([[_fence("yawn", 3, erasing=True)]])
    excinfo = _refusal(backend, tmp_path, telemetry_db)

    assert backend.node_calls == 0
    assert backend.rel_calls == 0
    assert backend.fence_calls == 1
    message = str(excinfo.value)
    assert "erase is in progress" in message
    assert "try again once it has finished" in message
    assert "yawn" not in message, "an unfiltered refusal must not name the erasing namespace"


def test_an_erase_finishing_during_the_suppression_read_refuses(tmp_path, telemetry_db, monkeypatch):
    """The first fence reading precedes the suppression read, so that erase moves the epoch."""
    from menhir.services import subject_export

    fences = [_fence("yawn", 1)]

    class _Backend(_FakeBackend):
        def erasure_fence_states(self) -> list[dict[str, Any]]:
            self.fence_calls += 1
            return [dict(row) for row in fences]

    real_read = subject_export._read_suppression_state

    def read_while_an_erase_finishes(db_path):
        state = real_read(db_path)
        fences[0] = _fence("yawn", 3)
        return state

    monkeypatch.setattr(subject_export, "_read_suppression_state", read_while_an_erase_finishes)
    _refusal(_Backend([]), tmp_path, telemetry_db)


def test_an_active_fence_after_the_reads_refuses(tmp_path, telemetry_db):
    backend = _FakeBackend(
        [
            [_fence("yawn", 1)],
            [_fence("yawn", 1, erasing=True)],
        ]
    )
    _refusal(backend, tmp_path, telemetry_db)

    assert backend.node_calls == 1
    assert backend.rel_calls == 1
    assert backend.fence_calls == 2


def test_an_epoch_that_moved_while_idle_refuses(tmp_path, telemetry_db):
    backend = _FakeBackend(
        [
            [_fence("yawn", 2)],
            [_fence("yawn", 3)],
        ]
    )
    excinfo = _refusal(backend, tmp_path, telemetry_db)

    assert "erase is in progress" in str(excinfo.value)
    assert backend.node_calls == 1


def test_a_new_fence_row_with_a_later_epoch_refuses(tmp_path, telemetry_db):
    backend = _FakeBackend([[], [_fence("yawn", 1)]])
    _refusal(backend, tmp_path, telemetry_db)

    assert backend.fence_calls == 2


def test_another_namespace_erasing_refuses_without_a_filter(tmp_path, telemetry_db):
    backend = _FakeBackend(
        [
            [_fence("doomed", 1, erasing=True)],
            [_fence("doomed", 1, erasing=True)],
        ]
    )
    excinfo = _refusal(backend, tmp_path, telemetry_db)

    assert backend.node_calls == 0
    assert "doomed" not in str(excinfo.value)


def test_a_filter_on_another_namespace_succeeds_while_that_one_erases(tmp_path, telemetry_db):
    backend = _FakeBackend(
        [
            [_fence("doomed", 1, erasing=True), _fence("yawn", 2)],
            [_fence("doomed", 1, erasing=True), _fence("yawn", 2)],
        ]
    )
    out = tmp_path / "bundle"
    manifest = export_subject_data(
        backend, output_dir=out, telemetry_db_path=telemetry_db, namespace="yawn"
    )

    assert (out / "manifest.json").exists()
    assert manifest["graph_nodes"] == 1
    assert backend.node_calls == 1


def test_an_empty_filter_matches_the_default_fence_key(tmp_path, telemetry_db):
    backend = _FakeBackend(
        [
            [_fence("default", 1)],
            [_fence("default", 2)],
        ]
    )
    _refusal(backend, tmp_path, telemetry_db, namespace="")


@pytest.mark.parametrize("blank", ["", "  "], ids=["empty", "spaces"])
def test_a_blank_filter_reads_only_the_default_namespace(tmp_path, telemetry_db, blank):
    """The graph reads treat a blank filter as no filter, so it must never reach them."""
    asked: list[str | None] = []

    class _Recording(_FakeBackend):
        def subject_export_nodes(self, namespace):
            asked.append(namespace)
            return super().subject_export_nodes(namespace)

        def subject_export_relationships(self, namespace):
            asked.append(namespace)
            return super().subject_export_relationships(namespace)

    erasing_elsewhere = [_fence("proj", 1, erasing=True)]
    manifest = export_subject_data(
        _Recording([erasing_elsewhere, erasing_elsewhere]),
        output_dir=tmp_path / "bundle",
        telemetry_db_path=telemetry_db,
        namespace=blank,
    )

    assert asked == ["default", "default"]
    assert manifest["coverage"]["namespace_filter"] == "default"


def test_a_late_refusal_leaves_an_existing_folder_as_it_was(tmp_path, telemetry_db):
    out = tmp_path / "bundle"
    out.mkdir()
    (out / "manifest.json").write_text("earlier", encoding="utf-8")
    (out / "notes.txt").write_text("mine", encoding="utf-8")
    backend = _FakeBackend([[_fence("yawn", 1)], [_fence("yawn", 2, erasing=True)]])

    with pytest.raises(ExportRefused):
        export_subject_data(backend, output_dir=out, telemetry_db_path=telemetry_db)

    assert {p.name: p.read_text(encoding="utf-8") for p in out.iterdir()} == {
        "manifest.json": "earlier",
        "notes.txt": "mine",
    }
    assert not list(tmp_path.glob(".bundle.partial-*"))


def test_existing_export_folder_is_refused_before_reads_and_left_intact(
    tmp_path: Path, telemetry_db: Path
) -> None:
    out = tmp_path / "bundle"
    out.mkdir()
    (out / "manifest.json").write_text("earlier", encoding="utf-8")
    (out / "notes.txt").write_text("mine", encoding="utf-8")

    backend = _FakeBackend([[], []])
    with pytest.raises(ExportRefused, match="requires a new output directory"):
        export_subject_data(backend, output_dir=out, telemetry_db_path=telemetry_db)

    assert backend.fence_calls == backend.node_calls == backend.rel_calls == 0
    assert {file.name for file in out.iterdir()} == {"manifest.json", "notes.txt"}
    assert (out / "notes.txt").read_text(encoding="utf-8") == "mine"
    assert (out / "manifest.json").read_text(encoding="utf-8") == "earlier"
    assert not list(tmp_path.glob(".bundle.partial-*"))


def test_an_idle_fence_with_an_unchanged_epoch_succeeds(tmp_path, telemetry_db):
    backend = _FakeBackend(
        [
            [_fence("yawn", 4)],
            [_fence("yawn", 4)],
        ]
    )
    out = tmp_path / "bundle"
    manifest = export_subject_data(backend, output_dir=out, telemetry_db_path=telemetry_db)

    assert (out / "manifest.json").exists()
    assert manifest["graph_nodes"] == 1
    assert backend.fence_calls == 2


@pytest.mark.parametrize(
    "fences",
    [
        pytest.param([RuntimeError("fence read failed")], id="first-reading"),
        pytest.param(
            [[_fence("yawn", 1)], RuntimeError("fence read failed")], id="second-reading"
        ),
    ],
)
def test_a_failed_fence_read_refuses_and_chains_the_cause(tmp_path, telemetry_db, fences):
    backend = _FakeBackend(fences)
    excinfo = _refusal(backend, tmp_path, telemetry_db)

    assert isinstance(excinfo.value.__cause__, RuntimeError)
    message = str(excinfo.value)
    assert "RuntimeError" in message and "fence read failed" not in message


def test_a_filtered_refusal_names_only_the_filter_not_other_namespaces(tmp_path, telemetry_db):
    backend = _FakeBackend(
        [
            [_fence("other-project", 1), _fence("yawn", 1)],
            [_fence("other-project", 1), _fence("yawn", 2)],
        ]
    )
    message = str(_refusal(backend, tmp_path, telemetry_db, namespace="yawn").value)

    assert "yawn" in message
    assert "other-project" not in message
