"""`menhir up`: composes setup, compose, wait, preflight report, serve."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from menhir.cli import app
from menhir.cli import up as up_module
from menhir.cli.neo4j_upgrade import StartResult
from menhir.cli.up import (
    UpError,
    compose_neo4j_up,
    neo4j_is_loopback,
    next_step_hint,
    render_report,
    tier_report,
    wait_for_neo4j,
)
from menhir.config import MemorySettings
from menhir.core.runtime_preflight import RuntimeCapabilities

pytestmark = [pytest.mark.unit]


def _caps(**overrides) -> RuntimeCapabilities:
    base = dict(
        venv_ready=True,
        graphiti_dependency_ready=True,
        neo4j_ready=True,
        graphiti_llm_ready=True,
        embedder_ready=True,
        reranker_ready=True,
        failures=(),
    )
    base.update(overrides)
    return RuntimeCapabilities(**base)


def test_neo4j_is_loopback() -> None:
    assert neo4j_is_loopback("bolt://localhost:7687")
    assert neo4j_is_loopback("bolt://127.0.0.1:7687")
    assert not neo4j_is_loopback("bolt://neo4j:7687")
    assert not neo4j_is_loopback("bolt://192.168.1.5:7687")


def test_wait_for_neo4j_probes_immediately_then_polls_until_answer() -> None:
    answers = iter(["unreachable", "unreachable", "ok"])
    slept: list[float] = []
    ticks = iter([0.0, 0.0, 2.0, 2.0, 4.0, 4.0])
    status = wait_for_neo4j(
        uri="bolt://x", user="u", password="p", timeout_s=10.0,
        probe=lambda *a: next(answers), sleep=slept.append, clock=lambda: next(ticks),
    )
    assert status == "ok"
    assert slept == [2.0, 2.0]


def test_wait_for_neo4j_stops_at_once_when_credentials_are_refused() -> None:
    slept: list[float] = []
    status = wait_for_neo4j(
        uri="bolt://x", user="u", password="p", timeout_s=60.0,
        probe=lambda *a: "unauthorized", sleep=slept.append, clock=lambda: 0.0,
    )
    assert status == "unauthorized"
    assert slept == [], "a wrong password never becomes right by waiting"


def test_wait_for_neo4j_gives_up_at_deadline() -> None:
    slept: list[float] = []
    ticks = iter([0.0, 0.0, 3.0, 6.0, 9.0, 12.0])
    status = wait_for_neo4j(
        uri="bolt://x", user="u", password="p", timeout_s=5.0,
        probe=lambda *a: "unreachable", sleep=slept.append, clock=lambda: next(ticks),
    )
    assert status == "unreachable"
    assert len(slept) >= 1


def test_wait_for_neo4j_zero_timeout_is_a_single_probe() -> None:
    calls: list[int] = []

    def _probe(*a) -> str:
        calls.append(1)
        return "unreachable"

    status = wait_for_neo4j(
        uri="bolt://x", user="u", password="p", timeout_s=0.0,
        probe=_probe, sleep=lambda s: None, clock=lambda: 0.0,
    )
    assert status == "unreachable"
    assert calls == [1]


def test_compose_neo4j_up_generates_a_compose_file_when_absent(tmp_path: Path) -> None:
    """Outside a checkout there is no repository compose file; --compose-neo4j must still
    work, so the bundled definition is written next to .env rather than failing."""

    def _ok(cmd, **k):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    compose_neo4j_up(tmp_path, run=_ok)
    written = (tmp_path / "docker-compose.yml").read_text(encoding="utf-8")
    assert "neo4j:2026.11.0-community" in written
    # Credentials must match what setup writes into .env, or the generated stack is unusable.
    assert "NEO4J_AUTH: neo4j/password" in written
    assert '"7687:7687"' in written


def test_compose_neo4j_up_requires_docker(tmp_path: Path) -> None:
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

    def _missing(*a, **k):
        raise FileNotFoundError("docker")

    with pytest.raises(UpError, match="not on PATH"):
        compose_neo4j_up(tmp_path, run=_missing)

    def _fails(cmd, **k):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom\nno such service: neo4j")

    with pytest.raises(UpError, match="no such service"):
        compose_neo4j_up(tmp_path, run=_fails)

    seen: list[list[str]] = []

    def _ok(cmd, **k):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    assert "docker compose up -d neo4j" in compose_neo4j_up(tmp_path, run=_ok)
    assert seen[-1][:3] == ["docker", "compose", "-f"]
    assert seen[-1][-3:] == ["up", "-d", "neo4j"]


@pytest.mark.parametrize(
    ("code", "listed", "want"),
    [
        (0, "85b322d863ef\n", ["up", "-d", "--force-recreate", "neo4j"]),
        (0, "", ["up", "-d", "neo4j"]),
        (1, "", ["up", "-d", "neo4j"]),
    ],
)
def test_compose_neo4j_up_replaces_a_container_that_never_started(
    tmp_path: Path, code: int, listed: str, want: list[str]
) -> None:
    """After a failed first start docker keeps a container with no network; reusing it kills Neo4j."""
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    seen: list[list[str]] = []

    def _run(cmd, **k):
        seen.append(cmd)
        is_ps = "ps" in cmd
        return subprocess.CompletedProcess(cmd, code if is_ps else 0, stdout=listed if is_ps else "", stderr="")

    compose_neo4j_up(tmp_path, run=_run)
    assert seen[0][3:] == [str(tmp_path / "docker-compose.yml"), "ps", "-a", "--status", "created", "-q", "neo4j"]
    assert seen[-1][-len(want):] == want


def test_tier_report_names_the_env_keys_behind_each_miss() -> None:
    settings = MemorySettings(graphiti_provider="openai", chat_provider="openai")
    lines = tier_report(
        _caps(neo4j_ready=False, graphiti_llm_ready=False, embedder_ready=False), settings
    )
    def _line(rows, prefix):
        return next(r for r in rows if r.capability.startswith(prefix))

    assert _line(lines, "neo4j: reachable").ready is False
    assert "NEO4J_PASSWORD" in _line(lines, "neo4j: reachable").hint
    assert "OPENAI_API_KEY" in _line(lines, "llm: graphiti extraction").hint
    assert "OPENAI_EMBED_MODEL" in _line(lines, "llm: embeddings").hint
    assert _line(lines, "python: graphiti_core importable").ready is True

    local = tier_report(_caps(embedder_ready=False), MemorySettings(graphiti_provider="local"))
    assert "LOCAL_LLM_EMBED_MODEL" in _line(local, "llm: embeddings").hint


def test_render_report_marks_misses_and_states_the_mode() -> None:
    settings = MemorySettings(graphiti_provider="local")
    text = render_report(tier_report(_caps(graphiti_llm_ready=False), settings), "degraded_reads_only")
    assert "[MISS] llm: graphiti extraction  <- LOCAL_LLM_BASE_URL" in text
    assert "[ok  ] neo4j: reachable" in text
    assert text.endswith("recall works; new memories queue until the LLM is reachable.")


def _checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "menhir"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "archolith-menhir"\n', encoding="utf-8")
    (repo / ".env.example").write_text(
        "NEO4J_URI=bolt://localhost:7687\nNEO4J_USER=neo4j\nNEO4J_PASSWORD=\n"
        "LLM_CHAT_PROVIDER=local\nGRAPHITI_LLM_PROVIDER=local\n",
        encoding="utf-8",
    )
    return repo


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch):
    for name in ("ENV_FILE", "NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD"):
        monkeypatch.delenv(name, raising=False)


def test_up_check_reports_and_exits_without_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_env
) -> None:
    repo = _checkout(tmp_path)
    served: list[object] = []
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "unreachable")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps(neo4j_ready=False))

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: served.append(kw))

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo), "--compose-neo4j"])

    assert result.exit_code == 1, result.output
    assert served == []
    assert "would run: docker compose up -d neo4j (skipped by --check)" in result.output
    assert "[MISS] neo4j: reachable" in result.output
    assert "startup mode: unavailable" in result.output
    assert not (repo / ".env").exists()


def test_up_starts_compose_waits_and_hands_off_to_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_env
) -> None:
    repo = _checkout(tmp_path)
    (repo / "docker-compose.yml").write_text("services: {neo4j: {}}\n", encoding="utf-8")
    served: list[object] = []
    composed: list[Path] = []
    monkeypatch.setattr(
        up_module,
        "start_compose_neo4j",
        lambda checkout, *, host, port: composed.append(checkout) or StartResult("started", False, None),
    )
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps())

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: served.append(kw))

    result = CliRunner().invoke(app, ["up", "--repo", str(repo), "--compose-neo4j", "--port", "8123"])

    assert result.exit_code == 0, result.output
    assert composed == [repo.resolve()]
    assert served == [{"host": None, "port": 8123}]
    assert "startup mode: full" in result.output


def test_up_after_upgrade_waits_at_least_600s_and_names_the_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_env
) -> None:
    repo = _checkout(tmp_path)
    (repo / "docker-compose.yml").write_text("services: {neo4j: {}}\n", encoding="utf-8")
    backup = tmp_path / "menhir-backup-20261229T000000Z"
    waits: list[float] = []
    monkeypatch.setattr(
        up_module,
        "start_compose_neo4j",
        lambda checkout, *, host, port: StartResult("started", True, backup),
    )
    monkeypatch.setattr(
        up_module, "wait_for_neo4j", lambda **kw: waits.append(kw["timeout_s"]) or "ok"
    )
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps())

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: None)

    result = CliRunner().invoke(
        app, ["up", "--repo", str(repo), "--compose-neo4j", "--wait-timeout", "30"]
    )

    assert result.exit_code == 0, result.output
    assert waits == [600.0]
    assert str(backup) in result.output
    assert "keep it until the memories have been checked" in result.output


def test_up_unsupported_version_points_compose_users_at_the_guided_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_env
) -> None:
    repo = _checkout(tmp_path)
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "unsupported_version")
    monkeypatch.setattr("menhir.core.runtime_preflight.last_neo4j_detail", lambda: "Neo4j 5 is too old")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps())

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: None)

    result = CliRunner().invoke(app, ["up", "--repo", str(repo)])

    assert "[neo4j] Neo4j 5 is too old" in result.output
    assert "`menhir up --compose-neo4j` backs it up and upgrades it" in result.output


def test_up_refuses_compose_when_the_shell_pins_a_remote_neo4j(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_env
) -> None:
    """--compose-neo4j rewrites .env to localhost, but the shell environment outranks .env:
    an exported remote NEO4J_URI must make the compose request refuse rather than start a
    container nobody will connect to."""
    repo = _checkout(tmp_path)
    monkeypatch.setenv("NEO4J_URI", "bolt://db.internal:7687")

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo), "--compose-neo4j"])

    assert result.exit_code == 1
    assert "only applies to a loopback NEO4J_URI" in result.output
    assert not (repo / ".env").exists()


def test_up_refuses_compose_when_the_shell_pins_a_remote_neo4j_without_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_env
) -> None:
    repo = _checkout(tmp_path)
    monkeypatch.setenv("NEO4J_URI", "bolt://db.internal:7687")
    composed: list[Path] = []
    served: list[object] = []
    monkeypatch.setattr(
        up_module,
        "start_compose_neo4j",
        lambda checkout, *, host, port: composed.append(checkout) or StartResult("started", False, None),
    )

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: served.append(kw))

    result = CliRunner().invoke(app, ["up", "--repo", str(repo), "--compose-neo4j"])

    assert result.exit_code == 1
    assert "only applies to a loopback NEO4J_URI" in result.output
    # .env itself was still normalised for the next run
    assert "NEO4J_URI=bolt://localhost:7687" in (repo / ".env").read_text(encoding="utf-8")
    assert composed == []
    assert served == []


def test_up_loads_the_checkout_env_not_the_cwd_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_env
) -> None:
    """A bystander .env in the current directory must not configure the checkout being started."""
    repo = _checkout(tmp_path)
    (repo / ".env").write_text(
        "NEO4J_URI=bolt://from-checkout:7687\nNEO4J_USER=neo4j\nNEO4J_PASSWORD=x\n",
        encoding="utf-8",
    )
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    (cwd / ".env").write_text("NEO4J_URI=bolt://from-cwd:7687\n", encoding="utf-8")
    monkeypatch.chdir(cwd)
    seen: list[str] = []

    def _probe(uri: str, user: str, password: str) -> str:
        seen.append(uri)
        return "unreachable"

    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", _probe)
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps(neo4j_ready=False))

    CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])

    assert seen and all(u == "bolt://from-checkout:7687" for u in seen), seen


@pytest.mark.parametrize(
    "missing", [{"graphiti_llm_ready": False}, {"embedder_ready": False}], ids=["extraction", "embeddings"]
)
def test_up_refuses_to_serve_without_a_working_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_env, missing
) -> None:
    """#688: a missing provider key used to fall through to a foreground serve that could not
    enrich anything. A MISS on extraction or embeddings must stop `up` before serve."""
    repo = _checkout(tmp_path)
    served: list[object] = []
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps(**missing))

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: served.append(kw))

    result = CliRunner().invoke(app, ["up", "--repo", str(repo)])
    assert result.exit_code == 1, result.output
    assert served == []
    assert "--allow-degraded" in result.output

    check = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])
    assert check.exit_code == 1, check.output
    assert "Next: fix the MISS lines above" in check.output


def test_up_allow_degraded_serves_without_a_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_env
) -> None:
    repo = _checkout(tmp_path)
    served: list[object] = []
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr(
        "menhir.core.collect_runtime_capabilities",
        lambda settings: _caps(graphiti_llm_ready=False, embedder_ready=False),
    )

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: served.append(kw))

    result = CliRunner().invoke(app, ["up", "--allow-degraded", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert served == [{"host": None, "port": None}]


def test_allow_degraded_does_not_bypass_neo4j() -> None:
    from menhir.cli.up import cannot_enrich, cannot_start

    caps = _caps(neo4j_ready=False)
    assert cannot_start(caps) is True
    assert cannot_enrich(_caps()) is False
    assert cannot_enrich(_caps(embedder_ready=False)) is True


def test_embeddings_row_says_when_the_model_was_not_listed() -> None:
    """The report must not print a bare [ok] next to a startup log saying the endpoint does
    not list that model. Run #6 hit exactly that and had to read the log to decide it was
    fine."""

    from menhir.cli.up import tier_report

    class _Caps:
        venv_ready = True
        graphiti_dependency_ready = True
        neo4j_ready = True
        graphiti_llm_ready = True
        embedder_ready = True
        reranker_ready = True
        cloud_credential = "n/a"
        neo4j_status = "ok"
        startup_mode = "full"
        unlisted_models = ("openai/text-embedding-3-small",)

    class _Settings:
        neo4j_uri = "bolt://localhost:7687"
        chat_provider = "local"
        graphiti_provider = "local"
        graphiti_embed_provider = "local"
        graphiti_reranker_provider = ""
        local_llm_base_url = "https://openrouter.ai/api/v1"
        local_llm_embed_base_url = ""
        local_llm_api_key = "x"
        local_llm_chat_model = "openai/gpt-4o-mini"
        local_llm_embed_model = "openai/text-embedding-3-small"
        openai_api_key = ""
        openai_chat_model = ""
        openai_embed_model = ""
        langfuse_host = ""
        langfuse_public_key = ""
        langfuse_secret_key = ""

    embeddings = next(
        line for line in tier_report(_Caps(), _Settings())
        if line.capability.startswith("llm: embeddings")
    )
    assert embeddings.ready is True, "readiness itself must not change -- gateways do serve these"
    assert "not listed at /models" in embeddings.capability
    assert "[ok  ]" in embeddings.render()

    _Caps.unlisted_models = ()
    plain = next(
        line for line in tier_report(_Caps(), _Settings())
        if line.capability.startswith("llm: embeddings")
    )
    assert "not listed" not in plain.capability


# --- #1558: `menhir up --check` writes nothing ---


@pytest.fixture
def _isolate_check_env(
    monkeypatch: pytest.MonkeyPatch,
    restore_process_env,
    isolated_env,
) -> None:
    for name in (
        "LLM_CHAT_PROVIDER",
        "GRAPHITI_LLM_PROVIDER",
        "MENHIR_GRAPH_BACKEND",
        "MENHIR_FALKOR_PATH",
    ):
        monkeypatch.delenv(name, raising=False)


def test_up_check_keeps_an_existing_env_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    repo = _checkout(tmp_path)
    env_path = repo / ".env"
    env_path.write_text(
        "NEO4J_URI=bolt://localhost:7687\nNEO4J_USER=neo4j\nNEO4J_PASSWORD=secret\n"
        "LLM_CHAT_PROVIDER=local\nGRAPHITI_LLM_PROVIDER=local\n",
        encoding="utf-8",
    )
    before = env_path.read_bytes()
    served: list[object] = []
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps())

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: served.append(kw))

    result = CliRunner().invoke(
        app, ["up", "--check", "--repo", str(repo), "--provider", "openai", "--compose-neo4j"]
    )

    assert result.exit_code == 0, result.output
    assert env_path.read_bytes() == before
    assert "[env] would change:" in result.output
    assert served == []


def test_up_check_hands_the_planned_provider_to_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    repo = _checkout(tmp_path)
    seen: list[MemorySettings] = []
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr(
        "menhir.core.collect_runtime_capabilities", lambda settings: seen.append(settings) or _caps()
    )

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: None)

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo), "--provider", "openai"])

    assert result.exit_code == 0, result.output
    assert seen and seen[0].chat_provider == "openai"


def test_bare_menhir_in_a_checkout_creates_no_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    repo = _checkout(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps())

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: None)

    result = CliRunner().invoke(app, [])

    assert result.exit_code == 0, result.output
    assert not (repo / ".env").exists()


def test_up_check_leaves_a_missing_falkor_store_uncreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    from menhir.infrastructure.graph_backend import resolve_falkor_db_path

    repo = _checkout(tmp_path)
    store = (tmp_path / "stores" / "x.rdb").resolve()
    (repo / ".env").write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\nMENHIR_FALKOR_PATH={store.as_posix()}\n",
        encoding="utf-8",
    )
    seen: list[MemorySettings] = []
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr(
        "menhir.core.collect_runtime_capabilities", lambda settings: seen.append(settings) or _caps()
    )

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: None)

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])

    assert result.exit_code == 0, result.output
    assert store.is_absolute()
    assert not store.exists()
    assert not store.parent.exists()
    assert "(would be created)" in result.output
    assert seen and resolve_falkor_db_path(seen[0]) != store


@pytest.mark.parametrize("busy", [False, True])
def test_up_check_probes_a_copy_of_an_existing_falkor_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env, busy: bool
) -> None:
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.graph_backend import resolve_falkor_db_path

    repo = _checkout(tmp_path)
    store = (tmp_path / "x.rdb").resolve()
    store.write_bytes(b"stored graph")
    (repo / ".env").write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\nMENHIR_FALKOR_PATH={store.as_posix()}\n",
        encoding="utf-8",
    )
    probed: list[tuple[Path, bytes]] = []

    def _probe(settings: MemorySettings):
        path = resolve_falkor_db_path(settings)
        probed.append((path, path.read_bytes()))
        if not busy:
            path.write_bytes(b"saved again on close")
        return _caps()

    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", _probe)
    owner = FalkorLiteRepository(store)
    if busy:
        owner._acquire_file_lock()
    try:
        result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])
    finally:
        owner._release_file_lock()

    assert result.exit_code == 0, result.output
    assert store.read_bytes() == b"stored graph"
    assert owner.lock_path.exists() is busy
    [(path, content)] = probed
    assert content == b"stored graph"
    # A store in use is probed in place: the real probe stops at the lock and reports it.
    assert (path == store) is busy


def _store_env(repo: Path, store: Path) -> None:
    (repo / ".env").write_text(
        f"MENHIR_GRAPH_BACKEND=falkor\nMENHIR_FALKOR_PATH={store.as_posix()}\n",
        encoding="utf-8",
    )


def _stub_all_ready_probe(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Record the store path each preflight probe was given, and answer all-ready."""
    from menhir.infrastructure.graph_backend import resolve_falkor_db_path

    probed: list[Path] = []

    def _probe(settings: MemorySettings) -> RuntimeCapabilities:
        probed.append(resolve_falkor_db_path(settings))
        return _caps()

    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", _probe)

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: None)
    return probed


def _falkor_row(output: str) -> str:
    return next(line for line in output.splitlines() if "falkor: embedded store ready" in line)


def _tree(directory: Path) -> dict[str, tuple[bytes, int]]:
    """Every file under *directory* with its bytes and mtime: nothing created or modified."""
    return {
        path.relative_to(directory).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def test_up_check_reports_a_store_whose_parent_is_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    repo = _checkout(tmp_path)
    not_a_directory = (tmp_path / "taken.rdb").resolve()
    not_a_directory.write_bytes(b"a regular file, not a directory")
    store = (not_a_directory / "x.rdb").resolve()
    _store_env(repo, store)
    probed = _stub_all_ready_probe(monkeypatch)

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])

    assert result.exit_code == 1, result.output
    assert probed and all(path != store for path in probed)
    assert not store.exists()
    row = _falkor_row(result.output)
    assert row.startswith("[MISS]")
    assert str(store) in row
    assert "not a directory" in row
    assert "[ok  ] llm: graphiti extraction" in result.output
    assert "startup mode: unavailable" in result.output
    assert "(would be created)" not in result.output


@pytest.mark.parametrize("denied", ["store", "parent"], ids=["existing-store", "parent-directory"])
def test_up_check_reports_a_not_writable_falkor_store_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env, denied: str
) -> None:
    repo = _checkout(tmp_path)
    store = (tmp_path / "x.rdb").resolve()
    store.write_bytes(b"stored graph")
    _store_env(repo, store)
    probed = _stub_all_ready_probe(monkeypatch)
    before = _tree(tmp_path)

    real_access = os.access
    denied_path = store if denied == "store" else store.parent

    def _access(path, mode, *args, **kwargs):
        if Path(path).resolve() == denied_path:
            return False
        return real_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "access", _access)

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])

    assert result.exit_code == 1, result.output
    assert probed and all(path != store for path in probed)
    assert store.read_bytes() == b"stored graph"
    assert _tree(tmp_path) == before
    row = _falkor_row(result.output)
    assert row.startswith("[MISS]")
    assert str(store) in row
    assert str(denied_path) in row
    assert ("not readable and writable" if denied == "store" else "not writable") in row
    assert "[ok  ] llm: graphiti extraction" in result.output
    assert "startup mode: unavailable" in result.output


@pytest.mark.parametrize(
    "error",
    [OSError(28, "No space left on device"), PermissionError(13, "Permission denied")],
    ids=["disk-full", "unreadable-lock"],
)
def test_up_check_reports_a_failed_copy_of_the_falkor_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env, error: OSError
) -> None:
    repo = _checkout(tmp_path)
    store = (tmp_path / "x.rdb").resolve()
    store.write_bytes(b"stored graph")
    _store_env(repo, store)
    probed = _stub_all_ready_probe(monkeypatch)
    destinations: list[Path] = []

    def _copyfile(src, dst, *args, **kwargs):
        destinations.append(Path(dst))
        Path(dst).write_bytes(b"half")  # a partial copy is left behind
        raise error

    monkeypatch.setattr(shutil, "copyfile", _copyfile)
    before = _tree(tmp_path)

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])

    assert result.exit_code == 1, result.output
    assert probed and all(path != store for path in probed)
    assert len(destinations) == 1
    assert probed[0].name != destinations[0].name, "a partial copy must not be the probed path"
    assert probed[0].parent != store.parent
    assert store.read_bytes() == b"stored graph"
    assert _tree(tmp_path) == before
    row = _falkor_row(result.output)
    assert row.startswith("[MISS]")
    assert str(store) in row
    assert error.strerror in row
    assert "copying" in row and "temporary directory" in row
    assert "[ok  ] llm: graphiti extraction" in result.output
    assert "startup mode: unavailable" in result.output


def test_up_check_hint_carries_the_options_it_planned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    repo = _checkout(tmp_path)
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps())

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: None)

    result = CliRunner().invoke(
        app, ["up", "--check", "--repo", str(repo), "--provider", "openai", "--compose-neo4j"]
    )

    assert result.exit_code == 0, result.output
    assert "menhir up --provider openai --compose-neo4j" in result.output
    assert next_step_hint(False) == (
        "Next: run 'menhir up' to start the server (add --compose-neo4j for the bundled Neo4j)."
    )
    hint = next_step_hint(False, command="menhir up --provider openai --compose-neo4j")
    assert hint == "Next: run 'menhir up --provider openai --compose-neo4j' to start the server."


def test_up_check_says_it_would_write_a_missing_compose_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    repo = _checkout(tmp_path)
    compose_file = repo / "docker-compose.yml"
    _stub_all_ready_probe(monkeypatch)
    monkeypatch.setattr("menhir.cli.neo4j_upgrade.check_report", lambda *a: None)

    missing = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo), "--compose-neo4j"])

    assert missing.exit_code == 0, missing.output
    assert f"[neo4j] would write: {compose_file}" in missing.output
    assert "[neo4j] would run: docker compose up -d neo4j (skipped by --check)" in missing.output
    assert not compose_file.exists()

    compose_file.write_text("services: {neo4j: {}}\n", encoding="utf-8")
    present = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo), "--compose-neo4j"])

    assert present.exit_code == 0, present.output
    assert "[neo4j] would write:" not in present.output
    assert compose_file.read_text(encoding="utf-8") == "services: {neo4j: {}}\n"


def test_up_check_reports_a_pending_upgrade_and_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    repo = _checkout(tmp_path)
    compose_file = repo / "docker-compose.yml"
    compose_file.write_text("services: {neo4j: {}}\n", encoding="utf-8")
    _stub_all_ready_probe(monkeypatch)
    seen: list[tuple[Path, object]] = []
    monkeypatch.setattr(
        "menhir.cli.neo4j_upgrade.check_report",
        lambda path, run: seen.append((path, run)) or "data from an older Neo4j was found",
    )
    started: list[object] = []
    monkeypatch.setattr(
        up_module, "start_compose_neo4j", lambda checkout, *, host, port: started.append(checkout)
    )

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo), "--compose-neo4j"])

    assert result.exit_code == 1, result.output
    assert "[neo4j] data from an older Neo4j was found" in result.output
    assert "[neo4j] would run: docker compose up -d neo4j (skipped by --check)" in result.output
    assert seen == [(compose_file.resolve(), subprocess.run)]
    assert started == []


def test_up_check_keeps_yesterdays_output_when_docker_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    repo = _checkout(tmp_path)
    (repo / "docker-compose.yml").write_text("services: {neo4j: {}}\n", encoding="utf-8")
    _stub_all_ready_probe(monkeypatch)

    def _no_docker(path: Path, run: object) -> str | None:
        raise UpError("docker is not on PATH")

    monkeypatch.setattr("menhir.cli.neo4j_upgrade.check_report", _no_docker)

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo), "--compose-neo4j"])

    assert result.exit_code == 0, result.output
    assert "[neo4j] would run: docker compose up -d neo4j (skipped by --check)" in result.output
    assert "data from an older Neo4j" not in result.output


def test_up_check_says_it_would_create_a_missing_state_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))
    monkeypatch.chdir(tmp_path)
    _stub_all_ready_probe(monkeypatch)

    result = CliRunner().invoke(app, ["up", "--check"])

    assert result.exit_code == 0, result.output
    assert f"[state] would create directory: {state}" in result.output
    assert not state.exists()


def test_up_check_does_not_announce_an_existing_state_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))
    monkeypatch.chdir(tmp_path)
    _stub_all_ready_probe(monkeypatch)

    result = CliRunner().invoke(app, ["up", "--check"])

    assert result.exit_code == 0, result.output
    assert "[state] would create directory:" not in result.output


def test_up_check_next_command_names_every_option_it_planned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    base = tmp_path / "my checkout"
    base.mkdir()
    repo = _checkout(base)
    _stub_all_ready_probe(monkeypatch)

    result = CliRunner().invoke(
        app,
        [
            "up",
            "--check",
            "--repo",
            str(repo),
            "--provider",
            "openai",
            "--compose-neo4j",
            "--host",
            "127.0.0.1",
            "--port",
            "8123",
            "--allow-degraded",
            "--wait-timeout",
            "30",
        ],
    )

    assert result.exit_code == 0, result.output
    expected = (
        f"Next: run 'menhir up --provider openai --compose-neo4j --repo \"{repo}\""
        " --host 127.0.0.1 --port 8123 --allow-degraded --wait-timeout 30' to start the server."
    )
    assert expected in result.output


def test_up_check_next_command_omits_options_left_at_their_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    repo = _checkout(tmp_path)
    monkeypatch.chdir(repo)
    _stub_all_ready_probe(monkeypatch)

    result = CliRunner().invoke(app, ["up", "--check"])

    assert result.exit_code == 0, result.output
    next_line = next(line for line in result.output.splitlines() if line.startswith("Next:"))
    assert next_line == (
        "Next: run 'menhir up' to start the server (add --compose-neo4j for the bundled Neo4j)."
    )


def test_up_check_on_a_fresh_checkout_logs_no_missing_env_file_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    _isolate_check_env,
) -> None:
    repo = _checkout(tmp_path)
    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", lambda settings: _caps())

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: None)
    caplog.set_level(logging.WARNING, logger="menhir.env_file")

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])

    assert result.exit_code == 0, result.output
    assert not (repo / ".env").exists()
    assert "ENV_FILE target" not in caplog.text


@pytest.mark.parametrize("layout", ["copy", "missing-parent"])
def test_up_check_probe_logs_and_failures_name_the_real_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    _isolate_check_env,
    layout: str,
) -> None:
    from menhir.infrastructure.graph_backend import resolve_falkor_db_path

    repo = _checkout(tmp_path)
    if layout == "copy":
        store = (tmp_path / "x.rdb").resolve()
        store.write_bytes(b"stored graph")
    else:
        taken = (tmp_path / "taken.rdb").resolve()
        taken.write_bytes(b"not a directory")
        store = (taken / "x.rdb").resolve()
    _store_env(repo, store)
    probed: list[Path] = []

    def _probe(settings: MemorySettings) -> RuntimeCapabilities:
        path = resolve_falkor_db_path(settings)
        probed.append(path)
        error = OSError(2, "No such file or directory", str(path))
        logging.getLogger("menhir.core.runtime_preflight").error(
            "Embedded FalkorDBLite probe failed at %s: %s", path, error
        )
        return _caps(
            neo4j_ready=False,
            neo4j_status="unreachable",
            failures=(
                f"Embedded FalkorDBLite store check failed ({error}).",
                f"Embedded FalkorDBLite store check failed at {path}.",
            ),
        )

    monkeypatch.setattr("menhir.core.runtime_preflight.probe_neo4j", lambda *a: "ok")
    monkeypatch.setattr("menhir.core.collect_runtime_capabilities", _probe)
    captured: list[tuple[RuntimeCapabilities, str | None]] = []
    collect = up_module._collect_capabilities

    def _capture(settings: MemorySettings, *, check: bool, backend: str):
        result = collect(settings, check=check, backend=backend)
        captured.append(result)
        return result

    monkeypatch.setattr(up_module, "_collect_capabilities", _capture)

    import menhir.cli as cli_module

    monkeypatch.setattr(cli_module, "serve", lambda **kw: None)
    caplog.set_level(logging.ERROR, logger="menhir.core.runtime_preflight")

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])

    assert result.exit_code == 1, result.output
    assert probed and all(path != store for path in probed)
    [scratch] = probed
    [(capabilities, problem)] = captured
    assert (problem is None) is (layout == "copy")
    scratch_forms = {
        str(scratch),
        str(scratch.resolve()),
        str(scratch).replace("\\", "\\\\"),
        str(scratch.resolve()).replace("\\", "\\\\"),
    }
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "menhir.core.runtime_preflight"
    ]
    assert messages and any(str(store) in message for message in messages), messages
    assert all(form not in message for message in messages for form in scratch_forms)
    failures = "\n".join(capabilities.failures)
    assert str(store) in failures
    assert all(form not in failures for form in scratch_forms)


def test_up_check_recopies_a_store_when_an_owner_starts_during_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = _checkout(tmp_path)
    store = (tmp_path / "x.rdb").resolve()
    store.write_bytes(b"stored graph")
    _store_env(repo, store)
    probed = _stub_all_ready_probe(monkeypatch)
    lock_path = FalkorLiteRepository(store).lock_path
    copies: list[Path] = []
    snapshots: list[Path] = []
    real_copyfile = shutil.copyfile
    real_snapshot = FalkorLiteRepository.frozen_snapshot_copy

    def _copyfile(src, dst, *args, **kwargs):
        written = real_copyfile(src, dst, *args, **kwargs)
        copies.append(Path(dst))
        if len(copies) == 1:
            lock_path.touch()
        return written

    def _snapshot(self, destination):
        snapshots.append(Path(destination))
        return real_snapshot(self, destination)

    monkeypatch.setattr(shutil, "copyfile", _copyfile)
    monkeypatch.setattr(FalkorLiteRepository, "frozen_snapshot_copy", _snapshot)

    result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])

    assert result.exit_code == 0, result.output
    assert len(snapshots) == 1
    assert len(copies) == 2
    assert snapshots[0].resolve() == probed[0]
    assert [path.resolve() for path in copies] == [probed[0], probed[0]]
    assert probed[0] != store
    assert probed[0].name == store.name
    assert probed[0].parent != store.parent
    assert store.read_bytes() == b"stored graph"


def test_up_check_probes_the_real_store_when_a_new_owner_holds_the_recopy_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_check_env
) -> None:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = _checkout(tmp_path)
    store = (tmp_path / "x.rdb").resolve()
    store.write_bytes(b"stored graph")
    _store_env(repo, store)
    probed = _stub_all_ready_probe(monkeypatch)
    copies: list[Path] = []
    real_copyfile = shutil.copyfile
    in_stub = False
    holders = contextlib.ExitStack()

    def _copyfile(src, dst, *args, **kwargs):
        nonlocal in_stub
        if in_stub:
            return real_copyfile(src, dst, *args, **kwargs)
        copies.append(Path(dst))
        written = real_copyfile(src, dst, *args, **kwargs)
        if len(copies) == 1:
            in_stub = True
            try:
                holders.enter_context(
                    FalkorLiteRepository(store).frozen_snapshot_copy(tmp_path / "owner.rdb")
                )
            finally:
                in_stub = False
        return written

    monkeypatch.setattr(shutil, "copyfile", _copyfile)
    try:
        result = CliRunner().invoke(app, ["up", "--check", "--repo", str(repo)])
    finally:
        holders.close()

    assert result.exit_code == 0, result.output
    assert len(copies) == 1
    assert probed == [store]
    assert store.read_bytes() == b"stored graph"
