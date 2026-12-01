"""Offline tests for the ``menhir ingest-apply`` command surface (review F9).

The graph, settings and embedder are faked; the service logic has its own tests. These pin the
flag checks, the refusals that happen before any write, and the exit codes.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

import menhir.infrastructure.neo4j as neo4j_module
from menhir.cli import app
from menhir.config import MemorySettings
from menhir.infrastructure.providers import ProviderConfig
from menhir.services import ingest_apply as service
from menhir.services.ingest_stage_contracts import DECLARED_STAGE_VERSIONS

pytestmark = [pytest.mark.unit]

MODEL = "text-embedding-3-small"
DIMENSION = 1536
URI = "bolt://127.0.0.1:7687"
NAMESPACES = ["pilot-a", "pilot-b"]
_REAL_DRY_RUN = service.dry_run
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _stage(version: str, inputs: str = "b" * 64) -> dict[str, Any]:
    return {"version": version, "inputs_sha256": inputs}


def _manifests(*, embed_inputs: str | None = None, store_id: str | None = None):
    source: dict[str, Any] = {
        "manifest_schema_version": 1,
        "generation": "source",
        "dataset_sha256": "a" * 64,
        "namespaces": NAMESPACES,
        "menhir_version": "local",
        "graphiti_version": "0.32.1",
        "graph_schema_version": "1",
        "stages": {
            "embeddings": _stage(DECLARED_STAGE_VERSIONS["embeddings"]),
            "projections": _stage(DECLARED_STAGE_VERSIONS["projections"]),
        },
    }
    if store_id is not None:
        source["store_id"] = store_id
    target = copy.deepcopy(source)
    target.pop("store_id", None)
    target["generation"] = "target"
    if embed_inputs is not None:
        target["stages"]["embeddings"]["inputs_sha256"] = embed_inputs
    return source, target


def _approved_inputs() -> str:
    return service.embeddings_inputs_sha256(model=MODEL, dimension=DIMENSION)


class _Graph:
    """Stands in for Neo4jRepository; the class attributes decide what queries return or raise."""

    opened = 0
    store = "store-1"
    raise_on_query: Exception | None = None
    raise_on_open: Exception | None = None

    def __init__(self, **_: Any) -> None:
        if _Graph.raise_on_open is not None:
            raise _Graph.raise_on_open
        _Graph.opened += 1

    def __enter__(self) -> _Graph:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, query: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        if "db.info()" in query:
            return [{"id": _Graph.store, "created": "2026-01-01"}]
        if _Graph.raise_on_query is not None:
            raise _Graph.raise_on_query
        return []


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    _Graph.opened, _Graph.store = 0, "store-1"
    _Graph.raise_on_query = _Graph.raise_on_open = None
    settings = SimpleNamespace(neo4j_database="neo4j", neo4j_user="u", neo4j_password="p")
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: settings))
    monkeypatch.setattr(
        ProviderConfig, "for_graphiti_embedder",
        staticmethod(lambda _s: SimpleNamespace(embed_model=MODEL)),
    )
    monkeypatch.setattr(neo4j_module, "Neo4jRepository", _Graph)
    seen: dict[str, Any] = {}

    def dry_run(repo: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"dry_run": True, "manifest_sha256": "f" * 64}

    monkeypatch.setattr(service, "dry_run", dry_run)
    return SimpleNamespace(tmp=tmp_path, seen=seen)


def _invoke(env: SimpleNamespace, source: dict, target: dict, *extra: str):
    src, tgt = env.tmp / "source.json", env.tmp / "target.json"
    src.write_text(json.dumps(source), encoding="utf-8")
    tgt.write_text(json.dumps(target), encoding="utf-8")
    args = ["ingest-apply", str(src), str(tgt), URI, "--namespace", NAMESPACES[0], *extra]
    if "--stage" not in extra:
        args += ["--stage", "embeddings"]
    # CI forces rich colour, which splits flag names with escape codes; a wide plain terminal
    # keeps each message on one line.
    result = CliRunner().invoke(
        app, args, env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "400"}
    )
    return SimpleNamespace(
        exit_code=result.exit_code,
        output=_ANSI.sub("", result.output),
        stdout=_ANSI.sub("", result.stdout),
    )


def test_apply_without_its_flags_is_refused_before_opening_the_graph(env) -> None:
    result = _invoke(env, *_manifests(embed_inputs=_approved_inputs()), "--apply")
    assert result.exit_code == 2
    for flag in ("--approval-sha", "--max-embed-calls", "--offline-snapshot"):
        assert flag in result.output
    assert _Graph.opened == 0


def test_projections_need_as_of(env) -> None:
    result = _invoke(env, *_manifests(), "--stage", "projections")
    assert result.exit_code == 2 and "--as-of" in result.output
    assert _Graph.opened == 0


def test_a_target_that_does_not_approve_this_embedder_is_refused(env) -> None:
    result = _invoke(env, *_manifests())
    assert result.exit_code == 2
    assert "Refused:" in result.output and _approved_inputs() in result.output
    assert _Graph.opened == 0


def test_a_source_manifest_from_another_store_is_refused(env) -> None:
    source, target = _manifests(embed_inputs=_approved_inputs(), store_id="store-0")
    result = _invoke(env, source, target)
    assert result.exit_code == 2
    assert "store-0" in result.output and "store-1" in result.output
    assert env.seen == {}  # refused before the dry run listed anything


def test_the_dry_run_prints_json_and_binds_the_dimension(env) -> None:
    source, target = _manifests(embed_inputs=_approved_inputs(), store_id="store-1")
    result = _invoke(env, source, target)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["manifest_sha256"] == "f" * 64
    assert env.seen["dimension"] == DIMENSION and env.seen["model"] == MODEL


def test_an_embedder_setup_error_is_a_refusal(env, monkeypatch: pytest.MonkeyPatch) -> None:
    import menhir.services.source_embedding_write as write

    def broken(_settings: Any) -> Any:
        raise RuntimeError("Graphiti embed provider is not OpenAI-compatible: local")

    monkeypatch.setattr(write, "resolve_openai_embedder", broken)
    result = _invoke(
        env, *_manifests(embed_inputs=_approved_inputs()), "--apply",
        "--approval-sha", "f" * 64, "--max-embed-calls", "10", "--offline-snapshot",
        "--journal-db", str(env.tmp / "journal.db"),
    )
    assert result.exit_code == 2
    assert "Refused:" in result.output and "not OpenAI-compatible" in result.output


def test_a_failed_query_is_not_reported_as_unreachable(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from neo4j.exceptions import ClientError

    _Graph.raise_on_query = ClientError("bad query")
    # Run the real listing so the fake graph's query error surfaces.
    monkeypatch.setattr(service, "dry_run", _REAL_DRY_RUN)
    result = _invoke(env, *_manifests(embed_inputs=_approved_inputs()))
    assert result.exit_code == 1
    assert "Snapshot query failed" in result.output


def test_an_unreachable_graph_says_so(env) -> None:
    from neo4j.exceptions import ServiceUnavailable

    _Graph.raise_on_open = ServiceUnavailable("down")
    result = _invoke(env, *_manifests(embed_inputs=_approved_inputs()))
    assert result.exit_code == 1 and "Could not reach the snapshot" in result.output
