"""The capture and admission scripts against the real routes and auth middleware (#1784, #1194).

Each script's own HTTP request is replayed into the app, so its headers and body are what is tested,
not a copy of them.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from menhir.api.auth import BearerAuthMiddleware
from menhir.api.routes import router
from menhir.domain.namespace import stamped_namespace
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

_HOOKS = Path(__file__).resolve().parents[1] / "scripts" / "hooks"
_PRODUCERS = ["menhir_turn_evidence", "menhir_codex_turn_evidence", "menhir_opencode_turn_evidence"]
_EPISODE = "a843bc52-f2a2-464d-8a70-e180c47732a0"


class Scripts:
    """Runs the scripts as a host would: an event on stdin, one request out."""

    def __init__(self, monkeypatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._log = tmp_path / "hook.log"
        self.headers: list[dict[str, str]] = []
        self.reply: bytes | None = None
        self.client: TestClient | None = None
        for name in ("MENHIR_CLIENT_NAME", "MENHIR_TURN_NAMESPACE", "MENHIR_AGENT_KEY", "MENHIR_TURNS_URL",
                     "MENHIR_ADMISSION_URL", "MENHIR_TURN_EVIDENCE_ENABLED", "MENHIR_TURN_EVIDENCE_DRY_RUN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("MENHIR_TURN_STASH_DIR", str(tmp_path / "stash"))
        monkeypatch.setenv("MENHIR_TURN_HOOK_LOG", str(self._log))
        monkeypatch.syspath_prepend(str(_HOOKS))
        monkeypatch.delitem(sys.modules, "menhir_turn_evidence_common", raising=False)
        monkeypatch.setattr("urllib.request.urlopen", self._send)

    def _send(self, request, timeout=None):
        headers = {key.lower(): value for key, value in request.header_items()}
        self.headers.append(headers)
        if self.reply is not None:
            return io.BytesIO(self.reply)
        assert self.client is not None
        response = self.client.post(request.selector, content=request.data, headers=headers)
        if response.status_code >= 400:
            raise urllib.error.HTTPError(request.full_url, response.status_code, response.text, {}, None)
        return io.BytesIO(response.content)

    def _run(self, name: str, event: dict) -> None:
        spec = importlib.util.spec_from_file_location(name, _HOOKS / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self._monkeypatch.setattr(sys, "argv", [name])
        self._monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
        assert module.main() == 0, "a hook must never fail its host"

    def capture(self, producer: str = _PRODUCERS[0]) -> None:
        self._run(producer, {"prompt": "I have 25 postcards", "session_id": "session-a",
                             "cwd": "/home/u/some-project"})

    def admit(self, episode_uuid: str = _EPISODE) -> None:
        self._run("menhir_memory_admission", {
            "tool_name": "mcp__memory__add_memory", "session_id": "session-a",
            "tool_response": f"Queued. episode_id={episode_uuid}, state=PENDING"})

    def log(self) -> list[dict]:
        if not self._log.exists():
            return []
        return [json.loads(line) for line in self._log.read_text(encoding="utf-8").splitlines()]


def _serve(adapter, agent_key: str = "") -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.runtime_ctx = SimpleNamespace(
        built=SimpleNamespace(
            graph_adapter=adapter,
            ingest_service=SimpleNamespace(
                enqueue_pending_episode=AsyncMock(return_value=True), enrichment_enabled=lambda: True),
        ),
        session=SimpleNamespace(session_id="s", user_id="u"),
        capabilities=SimpleNamespace(startup_mode="full", failures=[]),
    )
    return TestClient(BearerAuthMiddleware(app, agent_key=agent_key), base_url="http://127.0.0.1")


@pytest.fixture
def scripts(monkeypatch, tmp_path) -> Scripts:
    return Scripts(monkeypatch, tmp_path)


@pytest.fixture
def adapter(scripts) -> MagicMock:
    mock = MagicMock()
    mock.record_turn_evidence.return_value = {"turn_id": "turn-1", "created": True, "recorded_at": "now"}
    mock.link_episode_admission.return_value = True
    mock.create_evidence_projection.return_value = None
    mock.find_pending_evidence_projection_uuid.return_value = None
    scripts.client = _serve(mock)
    return mock


def _namespaces(adapter: MagicMock) -> tuple[str | None, str | None]:
    return (adapter.record_turn_evidence.call_args.kwargs["namespace"],
            adapter.link_episode_admission.call_args.kwargs["namespace"])


@pytest.mark.unit
@pytest.mark.parametrize("producer", _PRODUCERS)
def test_unconfigured_capture_leaves_the_namespace_to_the_server(scripts, adapter, producer):
    scripts.capture(producer)
    scripts.admit()
    assert _namespaces(adapter) == (None, None)
    assert all("x-menhir-client-name" not in headers for headers in scripts.headers)
    assert scripts.log() == []


@pytest.mark.unit
def test_configured_namespace_is_trimmed_and_sent(scripts, adapter, monkeypatch):
    monkeypatch.setenv("MENHIR_TURN_NAMESPACE", " team ")
    scripts.capture()
    assert adapter.record_turn_evidence.call_args.kwargs["namespace"] == "team"


@pytest.mark.unit
@pytest.mark.parametrize("producer", _PRODUCERS)
def test_client_pin_applies_to_both_scripts_and_beats_the_script_namespace(
    scripts, adapter, monkeypatch, producer
):
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "my-agent=pinned")
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "my-agent")
    monkeypatch.setenv("MENHIR_TURN_NAMESPACE", "other")
    scripts.capture(producer)
    scripts.admit()
    assert _namespaces(adapter) == ("pinned", "pinned")


@pytest.mark.unit
def test_scripts_authenticate_to_a_server_with_a_key(scripts, adapter, monkeypatch):
    scripts.client = _serve(adapter, agent_key="test-agent-key")
    monkeypatch.setenv("MENHIR_AGENT_KEY", "test-agent-key")
    scripts.capture()
    scripts.admit()
    assert _namespaces(adapter) == (None, None)
    assert scripts.log() == []


@pytest.mark.unit
def test_a_tool_restricted_agent_needs_a_separate_name_for_its_hooks(scripts, adapter, monkeypatch):
    monkeypatch.setenv("MENHIR_CLIENT_TOOLS", "my-agent=add_memory")
    monkeypatch.setenv("MENHIR_KNOWN_CLIENTS", "my-hooks")
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "my-agent")
    scripts.capture()
    adapter.record_turn_evidence.assert_not_called()
    assert [line["status"] for line in scripts.log()] == [403]

    monkeypatch.setenv("MENHIR_CLIENT_NAME", "my-hooks")
    scripts.capture()
    scripts.admit()
    assert _namespaces(adapter) == (None, None)
    assert len(scripts.log()) == 1


@pytest.mark.unit
def test_a_refused_link_is_logged_without_identifiers(scripts, adapter):
    adapter.link_episode_admission.return_value = False
    scripts.capture()
    scripts.admit()
    assert scripts.log() == [{"error": "EpisodeNotLinked", "status": None,
                              "source_client": "memory_admission", "prompt_len": 0}]


@pytest.mark.unit
@pytest.mark.parametrize("reply", [b"", b"not json", b"\xff", b"null", b"[]", b"{}", b'{"linked": null}'])
def test_an_unreadable_admission_reply_is_not_a_refusal(scripts, adapter, reply):
    scripts.capture()
    scripts.reply = reply
    scripts.admit()
    assert len(scripts.headers) == 2, "the admission was never sent"
    assert scripts.log() == []


@pytest.mark.unit
def test_an_unusable_url_never_reaches_the_host(scripts, adapter, monkeypatch):
    scripts.capture()
    monkeypatch.setenv("MENHIR_TURNS_URL", "not a url")
    scripts.admit()
    scripts.capture()
    assert [line["error"] for line in scripts.log()] == ["ValueError", "ValueError"]


@pytest.fixture(params=["neo4j", "falkor"])
def store(request, tmp_path):
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "hook-scripts.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.mark.online
def test_an_unconfigured_message_and_memory_end_up_linked(scripts, store):
    graph = MemoryGraphAdapter(neo4j=store)
    scripts.client = _serve(graph)
    episode = str(uuid4())
    # What add_memory stores when no namespace is given (services/ingest_intake.py).
    graph.create_pending_episode(
        episode_uuid=episode, name="memory", content="User owns 25 postcards", session_id="s", user_id="u",
        source="claude-code", source_confidence=0.7, namespace=stamped_namespace(None))

    scripts.capture()
    scripts.admit(episode)

    rows = store.execute(
        "MATCH (:Episodic {uuid: $e})-[:ADMITTED_ON]->(t:TurnEvidence) RETURN t.text AS text", {"e": episode})
    assert [row["text"] for row in rows] == ["I have 25 postcards"]
    assert scripts.log() == []
