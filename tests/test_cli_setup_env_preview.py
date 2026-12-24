"""Preview of the `.env` that `menhir setup` would write (issue #1558, part 1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from menhir.cli.cli_setup_apply import preview_env_setup
from menhir.cli.setup import SetupError, apply_setup

_EXAMPLE = (
    "NEO4J_URI=bolt://localhost:7687\n"
    "NEO4J_PASSWORD=\n"
    "LLM_CHAT_PROVIDER=local\n"
    "GRAPHITI_LLM_PROVIDER=local\n"
    "# OPENAI_API_KEY=\n"
)

_EXISTING = (
    "# operator configuration\n"
    "MENHIR_VERIFIER_SYNC_ENABLED=false\n"
    "NEO4J_URI=bolt://localhost:7687\n"
    "NEO4J_PASSWORD=operator-secret\n"
    "LLM_CHAT_PROVIDER=local\n"
    "# OPENAI_API_KEY=\n"
    "CUSTOM_FLAG=keep-me\n"
)
_OPTIONS = [
    pytest.param(None, False, id="no-options"),
    pytest.param("openai", False, id="provider"),
    pytest.param(None, True, id="compose-neo4j"),
    pytest.param("openai", True, id="both"),
]


@pytest.fixture(autouse=True)
def _isolate_setup_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ENV_FILE", "MENHIR_GRAPH_BACKEND", "MENHIR_FALKOR_PATH"):
        monkeypatch.delenv(name, raising=False)


def _prepare_home(tmp_path: Path, scenario: str) -> Path:
    """Build the home directory for *scenario* under *tmp_path*."""

    home = tmp_path / ("menhir" if scenario != "no-checkout" else "state")
    home.mkdir()
    if scenario == "no-checkout":
        return home
    (home / "pyproject.toml").write_text(
        '[project]\nname = "archolith-menhir"\n', encoding="utf-8"
    )
    (home / ".env.example").write_text(_EXAMPLE, encoding="utf-8", newline="\n")
    if scenario == "missing-env":
        return home
    newline = "\r\n" if scenario == "existing-env-crlf" else "\n"
    (home / ".env").write_bytes(_EXISTING.replace("\n", newline).encode("utf-8"))
    return home


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else b""
        for path in sorted(root.rglob("*"))
    }


@pytest.mark.unit
@pytest.mark.parametrize("provider,compose_neo4j", _OPTIONS)
@pytest.mark.parametrize(
    "scenario", ["missing-env", "existing-env", "existing-env-crlf", "no-checkout"]
)
def test_preview_matches_the_env_apply_setup_writes(
    tmp_path: Path, scenario: str, provider: str | None, compose_neo4j: bool,
) -> None:
    home = _prepare_home(tmp_path, scenario)
    env_path = home / ".env"
    before_tree = _tree(tmp_path)
    before_bytes = env_path.read_bytes() if env_path.exists() else None

    preview_text, preview_changes = preview_env_setup(
        home, provider=provider, compose_neo4j=compose_neo4j
    )

    assert _tree(tmp_path) == before_tree, "preview must not write or create anything"
    applied = apply_setup(
        home,
        create_env=True,
        configure_git_hooks=False,
        provider=provider,
        compose_neo4j=compose_neo4j,
    )
    # Compared the way apply_setup reads the file back, so CRLF is not a false mismatch.
    assert preview_text == env_path.read_text(encoding="utf-8")
    assert all(change in applied for change in preview_changes)
    if env_path.read_bytes() != before_bytes:
        # Rewritten (or created) with newline="\n": the bytes must be the preview's bytes.
        assert env_path.read_bytes() == preview_text.encode("utf-8")
    if before_bytes is None:
        assert preview_changes[0] == f"created {env_path}"


@pytest.mark.unit
def test_preview_creates_nothing_for_a_nested_missing_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _prepare_home(tmp_path, "missing-env")
    env_path = tmp_path / "absent" / "nested" / ".env"
    monkeypatch.setenv("ENV_FILE", str(env_path))

    preview_text, changes = preview_env_setup(home, provider="openai")

    assert not env_path.parent.exists()
    assert changes[0] == f"created {env_path}"
    assert "OPENAI_API_KEY=" in preview_text


@pytest.mark.unit
def test_preview_and_apply_reject_an_invalid_provider_alike(tmp_path: Path) -> None:
    home = _prepare_home(tmp_path, "missing-env")
    (home / ".env.example").unlink()
    env_path = home / ".env"

    with pytest.raises(SetupError) as preview_error:
        preview_env_setup(home, provider="gemini")
    with pytest.raises(SetupError) as apply_error:
        apply_setup(home, provider="gemini", configure_git_hooks=False)

    assert str(preview_error.value) == str(apply_error.value)
    assert "--provider must be one of" in str(apply_error.value)
    assert not env_path.exists()
