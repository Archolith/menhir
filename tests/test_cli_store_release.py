"""The operator commands that build services release the graph store exactly once.

Command layer only: the service builder, the dispatcher and the graph store are fakes, so no
database is opened. The store counts its closes, and can be made to fail one.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from menhir.config import MemorySettings
from menhir.services import saga_operator

pytestmark = [pytest.mark.unit]


class _FakeStore:
    """The graph store the built runtime holds. Counts its closes, and can fail one."""

    def __init__(self, error: Exception | None = None) -> None:
        self.closes = 0
        self.error = error

    def close(self) -> None:
        self.closes += 1
        if self.error is not None:
            raise self.error


def _built(store: _FakeStore) -> SimpleNamespace:
    return SimpleNamespace(graph_adapter=Mock(), neo4j=store)


def _saga(*args: str):
    from menhir.cli import app

    return CliRunner().invoke(app, ["saga", *args])


def _command(*args: str):
    from menhir.cli import app

    return CliRunner().invoke(app, list(args))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _FakeStore:
    """A built runtime whose graph store records releases; nothing is opened."""
    fake = _FakeStore()
    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda: None)
    monkeypatch.setattr("menhir.infrastructure.logging_config.configure_logging", lambda: None)
    monkeypatch.setattr("menhir.cli.configure_logging", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: object()))
    monkeypatch.setattr("menhir.core.build_memory_services", lambda _settings: _built(fake))
    return fake


@pytest.fixture
def saga_wiring(store: _FakeStore, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The dispatcher ``_wiring`` builds on top of the services."""
    dispatcher = SimpleNamespace(journal=Mock(), handlers={"EXPLICIT_ERASURE": Mock()})
    monkeypatch.setattr(
        "menhir.services.saga_preflight.build_default_dispatcher",
        lambda _adapter: dispatcher,
    )
    monkeypatch.setattr("menhir.services.saga_reconcile_gate.ReconciliationGate", Mock)
    return dispatcher


@pytest.fixture
def backfill_report(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The sidecar connection and the report ``erasure-backfill`` prints."""
    report = SimpleNamespace(render=lambda: "backfill report", as_dict=lambda: {"ok": True})
    monkeypatch.setattr(
        "menhir.infrastructure.graph_operations.GraphOperationsJournal",
        lambda: SimpleNamespace(db_path="sidecar.db"),
    )
    monkeypatch.setattr(
        "menhir.infrastructure.telemetry.connect_telemetry_db",
        lambda _path: SimpleNamespace(close=Mock()),
    )
    monkeypatch.setattr("menhir.services.erasure_backfill.run_backfill", lambda *_a, **_kw: report)
    return report


@pytest.fixture
def preflight_report(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The dispatcher and the clean verdict ``saga-preflight`` prints."""
    report = SimpleNamespace(clean=True, render=lambda: "clean", as_dict=lambda: {"clean": True})
    monkeypatch.setattr(
        "menhir.services.saga_preflight.build_default_dispatcher",
        lambda _adapter: SimpleNamespace(journal=Mock(), handlers={}),
    )
    monkeypatch.setattr("menhir.services.saga_preflight.run_preflight", lambda _dispatcher: report)
    return report


def test_show_releases_store_once(store: _FakeStore, saga_wiring: SimpleNamespace, monkeypatch):
    monkeypatch.setattr(saga_operator, "show_operation", lambda *_a: {"ok": True})

    result = _saga("show", "op-1")

    assert result.exit_code == 0
    assert store.closes == 1


def test_show_releases_store_when_the_command_fails(
    store: _FakeStore, saga_wiring: SimpleNamespace, monkeypatch
):
    def boom(*_a):
        raise RuntimeError("operator refused")

    monkeypatch.setattr(saga_operator, "show_operation", boom)

    result = _saga("show", "op-1")

    assert result.exit_code != 0
    assert store.closes == 1


def test_show_releases_store_when_the_dispatcher_build_fails(
    store: _FakeStore, saga_wiring: SimpleNamespace, monkeypatch
):
    def boom(_adapter):
        raise RuntimeError("dispatcher refused")

    monkeypatch.setattr("menhir.services.saga_preflight.build_default_dispatcher", boom)

    result = _saga("show", "op-1")

    assert result.exit_code != 0
    assert store.closes == 1


def test_resolve_releases_store_once(store: _FakeStore, saga_wiring: SimpleNamespace, monkeypatch):
    monkeypatch.setattr(saga_operator, "resolve", lambda *_a, **_kw: {"ok": True})

    result = _saga("resolve", "op-1", "--by", "alice")

    assert result.exit_code == 0
    assert store.closes == 1


def test_resolve_releases_store_when_the_command_fails(
    store: _FakeStore, saga_wiring: SimpleNamespace, monkeypatch
):
    def boom(*_a, **_kw):
        raise RuntimeError("operator refused")

    monkeypatch.setattr(saga_operator, "resolve", boom)

    result = _saga("resolve", "op-1", "--by", "alice")

    assert result.exit_code != 0
    assert store.closes == 1


def test_resolve_apply_exits_non_zero_when_the_release_fails(
    store: _FakeStore, saga_wiring: SimpleNamespace, monkeypatch
):
    store.error = OSError("store stayed open")
    monkeypatch.setattr(saga_operator, "resolve", lambda *_a, **_kw: {"ok": True})

    result = _saga("resolve", "op-1", "--by", "alice", "--apply")

    assert result.exit_code != 0
    assert store.closes == 1


def test_complete_erasure_releases_store_once(
    store: _FakeStore, saga_wiring: SimpleNamespace, monkeypatch
):
    monkeypatch.setattr(saga_operator, "complete_erasure", lambda *_a, **_kw: {"ok": True})

    result = _saga("complete-erasure", "op-1", "--by", "alice")

    assert result.exit_code == 0
    assert store.closes == 1


def test_complete_erasure_releases_store_when_the_command_fails(
    store: _FakeStore, saga_wiring: SimpleNamespace, monkeypatch
):
    def boom(*_a, **_kw):
        raise RuntimeError("operator refused")

    monkeypatch.setattr(saga_operator, "complete_erasure", boom)

    result = _saga("complete-erasure", "op-1", "--by", "alice")

    assert result.exit_code != 0
    assert store.closes == 1


def test_erasure_backfill_releases_store_once(
    store: _FakeStore, backfill_report: SimpleNamespace
):
    result = _command("erasure-backfill")

    assert result.exit_code == 0
    assert store.closes == 1


def test_erasure_backfill_releases_store_when_the_command_fails(
    store: _FakeStore, backfill_report: SimpleNamespace, monkeypatch
):
    def boom(*_a, **_kw):
        raise RuntimeError("backfill refused")

    monkeypatch.setattr("menhir.services.erasure_backfill.run_backfill", boom)

    result = _command("erasure-backfill")

    assert result.exit_code != 0
    assert store.closes == 1


def test_saga_preflight_releases_store_once(
    store: _FakeStore, preflight_report: SimpleNamespace
):
    result = _command("saga-preflight")

    assert result.exit_code == 0
    assert store.closes == 1


def test_saga_preflight_releases_store_when_the_command_fails(
    store: _FakeStore, preflight_report: SimpleNamespace, monkeypatch
):
    def boom(_dispatcher):
        raise RuntimeError("preflight refused")

    monkeypatch.setattr("menhir.services.saga_preflight.run_preflight", boom)

    result = _command("saga-preflight")

    assert result.exit_code != 0
    assert store.closes == 1


@pytest.mark.parametrize(
    ("args", "printed"),
    [(("erasure-backfill", "--apply"), "backfill report"), (("saga-preflight",), "clean")],
)
def test_report_is_printed_even_when_the_release_fails(
    store: _FakeStore, request: pytest.FixtureRequest, args: tuple[str, ...], printed: str
):
    request.getfixturevalue("backfill_report" if "backfill" in args[0] else "preflight_report")
    store.error = OSError("store stayed open")

    result = _command(*args)

    assert printed in result.output
    assert result.exit_code != 0
    assert store.closes == 1
