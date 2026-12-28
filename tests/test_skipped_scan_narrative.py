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


def _ingest(backend: _Backend, path: Path) -> Any:
    tool = IngestProjectTool()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    return asyncio.run(tool.execute(path=str(path), name="sample"))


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


@pytest.mark.parametrize("reason", ["retry_key_erased", "source_marked", "erasing_ops"])
def test_a_skipped_scan_never_brings_back_erased_text(tmp_path, reason) -> None:
    backend = _Backend()
    backend.scanned = True
    backend.queue_error = erased_write_refusal(reason)

    assert text_of(_ingest(backend, tmp_path)) == PLAIN_SKIP
    # A forced scan may store erased text again under a derived key; a skipped one may not.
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


def test_sibling_projects_are_listed_in_a_fixed_order(tmp_path, monkeypatch) -> None:
    """They reach the narrative, whose text is the key that stops a second episode."""
    for name in ("c", "a", "b", "root"):
        (tmp_path / name).mkdir()
    entries = [tmp_path / name for name in ("c", "root", "a", "b")]
    monkeypatch.setattr(Path, "iterdir", lambda self: iter(entries))

    assert _find_sibling_projects(tmp_path / "root") == ["a", "b", "c"]
