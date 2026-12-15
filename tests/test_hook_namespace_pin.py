"""Claude Code hooks honor the client's namespace pin (#1187). Offline."""

from __future__ import annotations

import dataclasses
import io
import sys
from types import SimpleNamespace

import pytest

from menhir.cli import hook as hook_module
from menhir.cli import turn_capture
from menhir.config import MemorySettings
from menhir.core.tenancy import pinned_namespace_for


def _settings_with_pin(pinned: bool) -> MemorySettings:
    client_namespaces = {"claude-code": "proj"} if pinned else {}
    return dataclasses.replace(
        MemorySettings.from_env(),
        client_namespaces=client_namespaces,
        mcp_client_name="claude-code",
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("client_name", "expected"),
    [
        ("claude-code", "proj"),
        (" Claude-Code ", "proj"),
        ("other-client", ""),
        (None, ""),
        ("", ""),
    ],
)
def test_pinned_namespace_for_resolves_configured_client(
    client_name, expected
):
    # Regression: namespace pins must resolve by normalized client name.
    settings = dataclasses.replace(
        MemorySettings.from_env(), client_namespaces={"claude-code": "proj"}
    )

    assert pinned_namespace_for(client_name, settings) == expected


@pytest.mark.unit
@pytest.mark.parametrize(("pinned", "expected"), [(True, "proj"), (False, "ws")])
def test_open_recorder_writes_pinned_namespace(monkeypatch, pinned, expected):
    # Regression: turn capture writes to the client's pin, else to the namespace it was given.
    settings = _settings_with_pin(pinned=pinned)
    recorded = []

    def record_turn_evidence(**kwargs):
        recorded.append(kwargs)
        return True

    adapter = SimpleNamespace(record_turn_evidence=record_turn_evidence)
    monkeypatch.setattr("menhir.cli.hook._load_env", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setattr("menhir.infrastructure.graph_backend.open_graph_store",
                        lambda settings: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("menhir.core.bootstrap.resolve_graph_extensions", lambda _: None)
    monkeypatch.setattr("menhir.core.bootstrap.build_graph_adapter",
                        lambda store, settings, extensions=None: adapter)

    record, close = turn_capture._open_recorder()
    try:
        record(namespace="ws", text="t")
    finally:
        close()

    assert recorded == [{"namespace": expected, "text": "t"}]


class _FakeStdin(io.StringIO):
    def isatty(self) -> bool:
        return False


class _RecordingBuilder:
    def __init__(self):
        self.calls = []

    async def build_context(self, query, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(context="[Memory 1] m: parser note")


class _Adapter:
    def __init__(self):
        self.calls = []

    def fetch_flagged_memories(self, limit=10, workspace=None, *, namespace=None):
        self.calls.append(("flagged", (workspace, namespace)))
        return []

    def list_todos(self, status="open", limit=5, namespace=None):
        self.calls.append(("todos", namespace))
        return []

    def list_temporal_in_window(self, window_days=30, namespace=None, limit=5):
        self.calls.append(("temporal", namespace))
        return []


@pytest.mark.unit
@pytest.mark.parametrize("event", ["prompt", "postcompact"])
@pytest.mark.parametrize("pinned", [True, False])
def test_hook_reads_pinned_namespace(
    monkeypatch, capsys, event, pinned
):
    # Regression: a pinned client's hooks read todos, reminders, context and flagged pins from the pin.
    settings = _settings_with_pin(pinned=pinned)
    adapter = _Adapter()
    builder = _RecordingBuilder()
    svc = SimpleNamespace(graph_adapter=adapter, context_builder=builder)
    monkeypatch.setattr("menhir.cli.hook._load_env", lambda: None)
    monkeypatch.setattr(
        MemorySettings, "from_env", classmethod(lambda cls: settings)
    )
    monkeypatch.setattr(
        "menhir.cli.bootstrap.build_hook_services", lambda settings=None: svc
    )
    monkeypatch.delenv("MENHIR_SECRET_POLICY", raising=False)
    monkeypatch.setattr(
        sys,
        "stdin",
        _FakeStdin('{"source": "compact"}' if event == "postcompact" else "{}"),
    )

    if event == "postcompact":
        hook_module._run_postcompact_impl(max_tokens=1500, workspace="ws")
    else:
        hook_module._run_prompt_impl(
            query="a sufficiently long prompt about the parser",
            max_tokens=1500,
            frequency=0,
            workspace="ws",
        )
    capsys.readouterr()

    expected_namespace = "proj" if pinned else "ws"
    assert [namespace for kind, namespace in adapter.calls if kind == "todos"] == [
        expected_namespace
    ]
    assert [
        namespace for kind, namespace in adapter.calls if kind == "temporal"
    ] == [expected_namespace]
    assert builder.calls[0]["namespace"] == expected_namespace
    # The pin scopes flagged reads too; --workspace still picks their bootstrap scope.
    assert [args for kind, args in adapter.calls if kind == "flagged"] == [
        ("ws", "proj" if pinned else None)
    ]


@pytest.mark.unit
def test_capture_pin_from_environment_overrides_turn_namespace(monkeypatch):
    # Regression: the pin parsed from MENHIR_CLIENT_NAMESPACES beats --workspace and
    # MENHIR_TURN_NAMESPACE on the real capture entry point.
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "Claude-Code=proj,other=elsewhere")
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "claude-code")
    monkeypatch.setenv("MENHIR_TURN_NAMESPACE", "turn-ns")
    recorded = []
    adapter = SimpleNamespace(record_turn_evidence=lambda **kw: recorded.append(kw) or {"turn_id": "turn-1"})
    monkeypatch.setattr("menhir.cli.hook._load_env", lambda: None)
    monkeypatch.setattr("menhir.infrastructure.graph_backend.open_graph_store",
                        lambda settings: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("menhir.core.bootstrap.resolve_graph_extensions", lambda _: None)
    monkeypatch.setattr("menhir.core.bootstrap.build_graph_adapter",
                        lambda store, settings, extensions=None: adapter)
    stdin = _FakeStdin('{"prompt": "I have 3 bikes now and we decided to sell one"}')

    assert turn_capture.run_capture(stdin, namespace="ws") is True
    assert [kw["namespace"] for kw in recorded] == ["proj"]
