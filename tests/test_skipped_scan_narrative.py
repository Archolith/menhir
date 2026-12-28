"""#1810: re-running a scan whose reply was lost still queues the project's narrative.

The structure was written, so the re-run finds an unchanged fingerprint and is skipped. The
narrative was never queued, because that step starts only after the scan's reply arrives.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from menhir.domain.erased_write import erased_write_refusal
from menhir.infrastructure.project_scanner_edges import _find_sibling_projects
from menhir.mcp.tools.ingest.ingest_project import IngestProjectTool
from tests.mcp.error_contract import error_of, text_of

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "menhir.mcp.tools.ingest.ingest_project.get_mcp_session",
        lambda: SimpleNamespace(session_id="s", user_id="u"),
    )


NARRATIVE = "a narrative"
KEY = "project-scan:" + hashlib.sha256(NARRATIVE.encode("utf-8")).hexdigest()
PLAIN_SKIP = "Skipped sample: fingerprint unchanged. Use force=True to re-scan."


class _Backend:
    """A server that keeps the fingerprint and the queued episodes between calls."""

    def __init__(self) -> None:
        self.scanned = False
        self.lose_scan_reply = False
        self.queue_error: Exception | None = None
        self.replay_state = "READY"
        self.narrative = NARRATIVE
        self.stored: dict[str, str] = {}
        self.keys: list[str] = []

    async def scan_and_write_project(self, path: str, **_: Any) -> dict[str, Any]:
        skipped, self.scanned = self.scanned, True
        if self.lose_scan_reply:
            self.lose_scan_reply = False
            raise httpx.ReadTimeout("")
        return {"counts": {}, "meta": {}, "narrative": self.narrative, "skipped": skipped}

    async def queue_episode(self, text: str, *, idempotency_key: str, **_: Any) -> dict[str, Any]:
        self.keys.append(idempotency_key)
        if self.queue_error is not None:
            raise self.queue_error
        if idempotency_key in self.stored:
            return {
                "episode_id": self.stored[idempotency_key],
                "idempotent_replay": True,
                "processing_state": self.replay_state,
            }
        self.stored[idempotency_key] = f"ep-{len(self.stored) + 1}"
        return {"episode_id": self.stored[idempotency_key]}


def _ingest(backend: _Backend, path: Path, **more: Any) -> Any:
    tool = IngestProjectTool()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    return asyncio.run(tool.execute(path=str(path), name="sample", **more))


def test_a_rerun_after_a_lost_reply_queues_the_narrative_once(tmp_path) -> None:
    backend = _Backend()
    backend.lose_scan_reply = True

    error_of(_ingest(backend, tmp_path), code="timeout", tool="ingest_project")
    assert backend.stored == {}

    second = text_of(_ingest(backend, tmp_path))
    assert second.startswith(PLAIN_SKIP)
    assert "episode_id=ep-1" in second
    assert backend.stored == {KEY: "ep-1"}

    assert text_of(_ingest(backend, tmp_path)) == PLAIN_SKIP
    assert backend.stored == {KEY: "ep-1"}


@pytest.mark.parametrize("reason", ["retry_key_erased", "source_marked"])
def test_a_skipped_scan_never_brings_back_erased_text(tmp_path, reason) -> None:
    backend = _Backend()
    backend.scanned = True
    backend.queue_error = erased_write_refusal(reason)

    assert text_of(_ingest(backend, tmp_path)) == PLAIN_SKIP
    # A forced scan may store erased text again under a derived key; a skipped one may not.
    assert backend.keys == [KEY]


def test_a_skipped_scan_during_an_erase_asks_to_run_it_again(tmp_path) -> None:
    backend = _Backend()
    backend.scanned = True
    backend.queue_error = erased_write_refusal("erasing_ops")

    text = text_of(_ingest(backend, tmp_path))
    assert text.startswith(PLAIN_SKIP)
    assert "an erase is in progress" in text and "Run the scan again later" in text
    assert backend.keys == [KEY]


def test_a_skipped_scan_reports_an_earlier_episode_that_failed(tmp_path) -> None:
    backend = _Backend()
    backend.scanned = True
    backend.stored[KEY] = "ep-1"
    backend.replay_state = "FAILED"

    text = text_of(_ingest(backend, tmp_path))
    assert text.startswith(PLAIN_SKIP)
    assert "force_reenrich(episode_uuid=ep-1)" in text


@pytest.mark.parametrize(
    ("error", "note"),
    [(httpx.ReadError(""), "outcome unknown"), (RuntimeError("no room"), "queue error: no room")],
    ids=["reply-lost", "error"],
)
def test_a_skipped_scan_says_when_the_narrative_may_be_missing(tmp_path, error, note) -> None:
    backend = _Backend()
    backend.scanned = True
    backend.queue_error = error

    text = text_of(_ingest(backend, tmp_path))
    assert text.startswith(PLAIN_SKIP)
    assert note in text


def test_a_server_that_sends_no_narrative_is_a_plain_skip(tmp_path) -> None:
    backend = _Backend()
    backend.scanned = True
    backend.narrative = ""

    assert text_of(_ingest(backend, tmp_path)) == PLAIN_SKIP
    assert backend.keys == []


class _RealScans(_Backend):
    """The server's own scan over a graph that keeps what the last scan recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        super().__init__()
        from menhir.core import backend_runtime_data_ops_ingest as ops_module
        from menhir.core import ingest_guard
        from menhir.core.backend_runtime_data_ops import RuntimeProviderDataOpsMixin
        from menhir.infrastructure.project_identity_binding import root_key_for
        from menhir.infrastructure.structure_write_fence import IdentityClaim
        from menhir.services import project_identity_service

        claim = IdentityClaim(
            project_id="p-1", root_key=root_key_for(str(root)), generation=1, host="h"
        )
        monkeypatch.setattr(ingest_guard, "allowed_ingest_roots", lambda: [root.parent])
        monkeypatch.setattr(ops_module, "get_request_tier", lambda: "operator")
        monkeypatch.setattr(
            project_identity_service, "settle_project_identity", lambda *a, **k: (claim, None)
        )
        self.erased: set[str] = set()
        self.last: Any = None
        self.ops = RuntimeProviderDataOpsMixin()

        async def _off_loop(fn: Any, *args: Any, **kwargs: Any) -> Any:
            return fn(*args, **kwargs)

        def _write(scan: Any, *_: Any, **__: Any) -> dict[str, int]:
            self.last = scan
            return {}

        self.ops._off_loop = _off_loop
        self.ops.built = SimpleNamespace(graph_adapter=SimpleNamespace(
            begin_structure_scan=lambda claim: 1,
            get_scan_folders=lambda project_id: {},
            remote_structure_project_names=lambda: set(),
            get_scan_fingerprint=lambda name, **_: self.last and self.last.scan_fingerprint,
            get_scan_narrative_marker=lambda name, **_: self.last and self.last.narrative_marker,
            get_project_root_path=lambda name: str(root) if self.last else None,
            get_structure_existing_names=lambda name, project_id: [],
            nested_links_wrong=lambda *_: False,
            refresh_indexed_binding=lambda *_, **__: True,
            write_project_structure=_write,
        ))

    async def scan_and_write_project(self, path: str, **kwargs: Any) -> dict[str, Any]:
        result = await self.ops.scan_and_write_project(path, **kwargs)
        others = [t for t in asyncio.all_tasks() if t.get_name().startswith("menhir-ingest-")]
        await asyncio.gather(*others)
        if self.lose_scan_reply:
            self.lose_scan_reply = False
            raise httpx.ReadTimeout("")
        return result

    async def queue_episode(self, text: str, *, idempotency_key: str, **more: Any) -> dict[str, Any]:
        key = f"{more.get('namespace')}|{idempotency_key}"
        if key in self.erased:
            raise erased_write_refusal("retry_key_erased")
        return await super().queue_episode(text, idempotency_key=key, **more)

    def erase_all(self) -> None:
        self.erased |= set(self.stored)
        self.stored.clear()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[_RealScans, Path]:
    root = tmp_path / "work" / "sample"
    root.mkdir(parents=True)
    (root / "app.py").write_text("import neighbour\n", encoding="utf-8")
    return _RealScans(monkeypatch, root), root


def test_a_real_scan_whose_reply_was_lost_is_queued_once_by_a_rerun(project) -> None:
    backend, root = project
    backend.lose_scan_reply = True
    error_of(_ingest(backend, root), code="timeout", tool="ingest_project")
    assert backend.last is not None and backend.stored == {}

    assert "episode_id=ep-1" in text_of(_ingest(backend, root))
    assert "Semantic episode" not in text_of(_ingest(backend, root))
    assert len(backend.stored) == 1


@pytest.mark.parametrize("change", ["none", "wording", "namespace"])
def test_a_rerun_never_brings_back_an_erased_summary(project, change) -> None:
    """New wording and another namespace both make a retry key that the erase never saw."""
    backend, root = project
    assert "episode_id=ep-1" in text_of(_ingest(backend, root))
    backend.erase_all()
    if change == "wording":
        (root.parent / "neighbour").mkdir()

    more = {"namespace": "other"} if change == "namespace" else {}
    text = text_of(_ingest(backend, root, **more))
    assert text.startswith("Skipped sample") and "Semantic episode" not in text
    assert backend.stored == {}


def test_sibling_projects_are_listed_in_a_fixed_order(tmp_path, monkeypatch) -> None:
    """They reach the narrative, whose text is the key that stops a second episode."""
    for name in ("c", "a", "b", "root"):
        (tmp_path / name).mkdir()
    entries = [tmp_path / name for name in ("c", "root", "a", "b")]
    monkeypatch.setattr(Path, "iterdir", lambda self: iter(entries))

    assert _find_sibling_projects(tmp_path / "root") == ["a", "b", "c"]
