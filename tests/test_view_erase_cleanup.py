"""Offline tests for the erasure-blank-views operator cleanup (#901).

Uses an in-memory fake store and monkeypatched environment/settings/graph opening: no database
and no environment file from the machine are touched.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from menhir.cli import app
from menhir.config import MemorySettings
from menhir.infrastructure import graph_backend, logging_config
from menhir.infrastructure.view_erase_cleanup import clear_old_receipts
from menhir.services.view_erase_cleanup import run_view_erase_cleanup

pytestmark = pytest.mark.unit

SENTINEL = "sentinel-do-not-print"


class FakeStore:
    """Answers the cleanup statements from small in-memory sets and records every call."""

    def __init__(
        self,
        *,
        heads: list[str] | None = None,
        edges: list[tuple[str, str]] | None = None,
        targets: dict[str, str] | None = None,
        receipts: list[str] | None = None,
        skip_views: set[str] | None = None,
        skip_receipts: set[str] | None = None,
    ) -> None:
        self.heads = sorted(heads or [])
        self.edges = sorted(edges or [])
        self.targets = dict(targets or {})
        self.receipts = sorted(receipts or [])
        self.skip_views = set(skip_views or ())
        self.skip_receipts = set(skip_receipts or ())
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.write_queries: list[str] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
    ) -> list[dict[str, Any]]:
        values = dict(params or {})
        self.calls.append((query, values))
        if "view_erase_cleanup:list_heads" in query:
            after = str(values["after"])
            limit = int(values["limit"])
            return [{"uuid": uuid} for uuid in self.heads if uuid > after][:limit]
        if "view_erase_cleanup:walk_supersedes" in query:
            parents = set(values["uuids"])
            return [
                {"parent": parent, "uuid": child}
                for parent, child in self.edges
                if parent in parents
            ]
        if "view_erase_cleanup:list_target_views" in query:
            heads = set(values["head_uuids"])
            return [
                {
                    "uuid": uuid,
                    "view_kind": self.targets[uuid],
                    "is_head": uuid in heads,
                }
                for uuid in sorted(values["uuids"])
                if uuid in self.targets
            ]
        if "view_erase_cleanup:blank_views" in query:
            self.write_queries.append(query)
            written: list[dict[str, str]] = []
            for row in sorted(values["rows"], key=lambda item: item["uuid"]):
                uuid = str(row["uuid"])
                if uuid in self.skip_views:
                    continue
                self.targets.pop(uuid, None)
                written.append({"uuid": uuid})
            return written
        if "view_erase_cleanup:list_receipts" in query:
            after = str(values["after"])
            limit = int(values["limit"])
            return [{"repair_key": key} for key in self.receipts if key > after][:limit]
        if "view_erase_cleanup:clear_receipts" in query:
            self.write_queries.append(query)
            written_keys: list[dict[str, str]] = []
            for key in sorted(values["repair_keys"]):
                if key in self.skip_receipts:
                    continue
                if key in self.receipts:
                    self.receipts.remove(key)
                    written_keys.append({"repair_key": key})
            return written_keys
        raise AssertionError(query)


def _patch_cli(
    monkeypatch: pytest.MonkeyPatch,
    store: FakeStore,
    *,
    open_error: BaseException | None = None,
) -> None:
    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda *_a, **_k: None)
    monkeypatch.setattr(logging_config, "configure_logging", lambda *_a, **_k: None)
    monkeypatch.setattr(
        MemorySettings, "from_env", classmethod(lambda cls: SimpleNamespace())
    )

    @contextmanager
    def fake_open(_settings: Any) -> Iterator[FakeStore]:
        if open_error is not None:
            raise open_error
        yield store

    monkeypatch.setattr(graph_backend, "open_graph_store", fake_open)


def _simple_store(**overrides: Any) -> FakeStore:
    values: dict[str, Any] = {
        "heads": ["h1"],
        "edges": [],
        "targets": {"h1": "counter"},
        "receipts": [],
    }
    values.update(overrides)
    return FakeStore(**values)


def test_preview_executes_no_write_statement_and_keeps_targets() -> None:
    store = FakeStore(
        heads=["h1"],
        edges=[("h1", "v1")],
        targets={"h1": "counter", "v1": "timeline"},
        receipts=["r1"],
    )
    report = run_view_erase_cleanup(store, apply=False)

    assert store.write_queries == []
    assert all("SET v.uuid = v.uuid" not in query for query, _ in store.calls)
    assert all("SET r.repair_key = r.repair_key" not in query for query, _ in store.calls)
    assert store.targets == {"h1": "counter", "v1": "timeline"}
    assert store.receipts == ["r1"]
    assert report.applied is False
    assert report.ok is True
    assert report.views == 2
    assert report.by_view_kind == {"counter": 1, "timeline": 1}
    assert report.older_versions == 1
    assert report.receipts == 1
    assert report.blanked == {"views": 0, "receipts": 0}
    assert report.view_uuids == ("h1", "v1")


def test_walk_handles_a_supersedes_cycle() -> None:
    store = FakeStore(
        heads=["h1"],
        edges=[("h1", "h2"), ("h2", "h1")],
        targets={"h1": "counter", "h2": "counter"},
    )

    report = run_view_erase_cleanup(store, apply=True, page_size=1)

    assert report.views == 2
    assert report.older_versions == 1
    assert sorted(store.targets) == []
    assert report.blanked["views"] == 2
    assert report.remaining == {"views": 0, "receipts": 0}
    assert report.ok is True


def test_paging_with_page_size_smaller_than_heads_and_receipts() -> None:
    store = FakeStore(
        heads=["h1", "h2", "h3"],
        edges=[("h1", "old1")],
        targets={"h1": "counter", "h2": "timeline", "h3": "counter", "old1": "timeline"},
        receipts=["r1", "r2", "r3"],
    )

    report = run_view_erase_cleanup(store, apply=True, page_size=1)

    head_pages = [
        query for query, _ in store.calls if "view_erase_cleanup:list_heads" in query
    ]
    receipt_pages = [
        query for query, _ in store.calls if "view_erase_cleanup:list_receipts" in query
    ]
    assert len(head_pages) > 2
    assert len(receipt_pages) > 2
    assert len(store.write_queries) == 7  # 4 view pages + 3 receipt pages
    assert report.views == 4
    assert report.receipts == 3
    assert report.by_view_kind == {"counter": 2, "timeline": 2}
    assert report.blanked == {"views": 4, "receipts": 3}
    assert report.remaining == {"views": 0, "receipts": 0}
    assert report.ok is True


def test_view_write_statement_rechecks_not_current_and_retired_reason() -> None:
    store = _simple_store()
    run_view_erase_cleanup(store, apply=True)

    writes = [query for query in store.write_queries if "blank_views" in query]
    assert len(writes) == 1
    write = writes[0]
    assert "SET v.uuid = v.uuid" in write
    assert "NOT coalesce(v.view_current, v.qs_current, true)" in write
    assert "h.retired_reason IN" in write
    assert "contributing_evidence_erased" in write
    assert "contributing_namespace_erased" in write
    assert "WITH DISTINCT v" in write
    assert "SET v = {" in write


def test_apply_exits_zero_when_every_page_writes_and_nothing_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _simple_store()
    _patch_cli(monkeypatch, store)

    result = CliRunner().invoke(app, ["erasure-blank-views", "--apply"])

    assert result.exit_code == 0
    assert store.write_queries
    assert store.targets == {}


def test_apply_exits_one_when_a_page_writes_fewer_rows_than_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore(
        heads=["h1"],
        targets={"h1": "counter"},
        receipts=[],
        skip_views={"h1"},
    )
    _patch_cli(monkeypatch, store)

    result = CliRunner().invoke(app, ["erasure-blank-views", "--apply"])

    assert result.exit_code == 1
    assert "INCOMPLETE" in result.output


def test_cli_failure_prints_only_the_exception_type_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _simple_store()
    _patch_cli(
        monkeypatch,
        store,
        open_error=RuntimeError(f"bolt://user:{SENTINEL}@host unreachable"),
    )

    result = CliRunner().invoke(app, ["erasure-blank-views"])

    assert result.exit_code == 3
    assert result.output.strip() == "RuntimeError"
    assert SENTINEL not in result.output


@pytest.mark.parametrize("json_flag", [[], ["--json"]], ids=["text", "json"])
def test_output_never_contains_planted_sentinel(
    monkeypatch: pytest.MonkeyPatch, json_flag: list[str]
) -> None:
    store = FakeStore(
        heads=["h1"],
        targets={"h1": "counter"},
        receipts=[f"repair-{SENTINEL}"],
    )
    _patch_cli(monkeypatch, store)

    result = CliRunner().invoke(app, ["erasure-blank-views", *json_flag])

    assert result.exit_code == 0
    assert SENTINEL not in result.output
    if json_flag:
        assert '"view_uuids": [' in result.output


@pytest.mark.parametrize("json_flag", [[], ["--json"]], ids=["text", "json"])
def test_applied_output_never_contains_planted_sentinel(
    monkeypatch: pytest.MonkeyPatch, json_flag: list[str]
) -> None:
    store = FakeStore(
        heads=["h1"],
        targets={"h1": "counter"},
        receipts=[f"repair-{SENTINEL}"],
    )
    _patch_cli(monkeypatch, store)

    result = CliRunner().invoke(app, ["erasure-blank-views", "--apply", *json_flag])

    assert result.exit_code == 0
    assert SENTINEL not in result.output


def test_clear_old_receipts_pages_through_receipts_and_leaves_views() -> None:
    store = FakeStore(heads=["h1"], targets={"h1": "counter"}, receipts=["r1", "r2", "r3"])

    assert clear_old_receipts(store, page_size=2) == 3
    assert store.receipts == []
    assert store.targets == {"h1": "counter"}
    assert clear_old_receipts(store, page_size=2) == 0
    with pytest.raises(ValueError):
        clear_old_receipts(store, page_size=0)
