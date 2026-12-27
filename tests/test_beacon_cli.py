"""`menhir beacon generate` boundary: expected refusals are one line and a stable exit code.

Before PR #125 F7 a stale-index refusal ("re-ingest first"), the normal operator outcome,
printed a Typer/Rich traceback. Unexpected errors must still propagate so they are not
mistaken for refusals.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from menhir.cli import beacon as cli_module
from menhir.cli.beacon import beacon_app
from menhir.infrastructure.falkor import FalkorStoreBusy
from menhir.services import beacon_generation as generation_module
from menhir.services.beacon_compat import BeaconCompatError
from menhir.services.beacon_generation import BeaconGenerationError

# A single-command Typer app runs its command at the root, so no "generate" token here;
# through `menhir` it is `menhir beacon generate ...`.
#: The stable refusal exit code (`menhir.cli.beacon.EXIT_REFUSED`), spelled out so a change
#: to the contract fails this test rather than following it.
EXIT_REFUSED = 2

_ARGS = ["proj", "--repo", "C:/repo", "--beacon-python", "C:/venv/python.exe"]


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch):
    """A generate command whose graph connection is a closed-tracking stub."""
    neo4j = SimpleNamespace(closed=False)
    neo4j.close = lambda: setattr(neo4j, "closed", True)
    monkeypatch.setattr(cli_module, "_reader", lambda: (object(), neo4j))

    def run(raises: BaseException | None = None):
        def fake_generate(*args, **kwargs):
            if raises is not None:
                raise raises
            return generation_module.GenerationOutcome(
                output_path=kwargs.get("repo_root", "x"), sha256="ab" * 32, created=True,
                scan_fingerprint="fp", git_head=None,
            )

        monkeypatch.setattr(generation_module, "generate_beacon", fake_generate)
        return CliRunner().invoke(beacon_app, _ARGS), neo4j

    return run


@pytest.mark.parametrize(
    "error",
    [
        BeaconGenerationError("project index is stale for the current checkout; re-ingest first: proj"),
        BeaconCompatError("beacon subprocess failed (2): build_no_canonical_docs"),
        OSError(30, "Read-only file system"),
        FalkorStoreBusy("the embedded graph is held by another process"),
    ],
    ids=["stale-index", "beacon-failure", "os-error", "store-busy"],
)
def test_expected_refusal_is_one_line_and_exit_2(cli, error) -> None:
    result, neo4j = cli(error)

    assert result.exit_code == EXIT_REFUSED == cli_module.EXIT_REFUSED
    assert "Traceback" not in result.output
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0].startswith("beacon generate refused: ")
    assert str(error).split(":")[-1].strip()[:20] in lines[0]
    assert neo4j.closed, "the graph connection is closed on refusal"


def test_refusal_message_is_capped(cli) -> None:
    result, _ = cli(BeaconCompatError("x" * 20_000))

    assert result.exit_code == EXIT_REFUSED
    assert len(result.output) < 5_000
    assert "[truncated]" in result.output


def test_unexpected_error_still_propagates(cli) -> None:
    result, neo4j = cli(RuntimeError("bug"))

    assert result.exit_code != EXIT_REFUSED
    assert isinstance(result.exception, RuntimeError)
    assert neo4j.closed


def test_success_reports_outcome(cli) -> None:
    result, _ = cli()

    assert result.exit_code == 0, result.output
    assert "sha256: " + "ab" * 32 in result.output
    assert "git_head: none" in result.output


def _invoke(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    *,
    reader_error: BaseException | None = None,
    generate_error: BaseException | None = None,
    close_raises: bool = False,
    created: bool = True,
):
    """Stub _reader/generate_beacon like the existing cli fixture, with capture."""
    neo4j = SimpleNamespace(closed=False)

    if close_raises:
        def close():
            neo4j.closed = True
            raise RuntimeError("close failed")

        neo4j.close = close
    else:
        neo4j.close = lambda: setattr(neo4j, "closed", True)

    if reader_error is None:
        monkeypatch.setattr(cli_module, "_reader", lambda: (object(), neo4j))
    else:
        def _reader():
            raise reader_error

        monkeypatch.setattr(cli_module, "_reader", _reader)

    captured: dict[str, object] = {}

    def fake_generate(*a, **kw):
        captured["args"] = a
        captured.update(kw)
        if reader_error is not None:
            raise AssertionError("generate_beacon must not be called when _reader refuses")
        if generate_error is not None:
            raise generate_error
        return generation_module.GenerationOutcome(
            output_path=kw.get("repo_root", "x"),
            sha256="ab" * 32,
            created=created,
            scan_fingerprint="fp",
            git_head=None,
        )

    monkeypatch.setattr(generation_module, "generate_beacon", fake_generate)
    result = CliRunner().invoke(beacon_app, args)
    return result, neo4j, captured


@pytest.mark.parametrize(
    "args,expected_refresh,expected_sha",
    [
        (
            [
                "proj",
                "--repo",
                "C:/repo",
                "--beacon-python",
                "C:/venv/python.exe",
                "--refresh",
                "--expected-sha256",
                "ab" * 32,
            ],
            True,
            "ab" * 32,
        ),
        (list(_ARGS), False, None),
        # An explicitly supplied empty digest is passed through as "", not collapsed to None.
        (
            [
                "proj",
                "--repo",
                "C:/repo",
                "--beacon-python",
                "C:/venv/python.exe",
                "--expected-sha256",
                "",
            ],
            False,
            "",
        ),
    ],
    ids=["refresh-with-sha", "omitted", "explicit-empty"],
)
def test_refresh_and_expected_sha256_kwargs(monkeypatch, args, expected_refresh, expected_sha):
    result, _, captured = _invoke(monkeypatch, args)

    assert result.exit_code == 0, result.output
    assert captured["refresh"] is expected_refresh
    assert captured["expected_sha256"] == expected_sha
    assert (captured["expected_sha256"] is None) is (expected_sha is None)


@pytest.mark.parametrize(
    "error",
    [
        BeaconCompatError("beacon subprocess failed (2): build_no_canonical_docs"),
        OSError(30, "Read-only file system"),
        ValueError("bad value"),
    ],
    ids=["beacon-compat", "os-error", "value-error"],
)
def test_reader_refusal_is_one_line_and_exit_2(monkeypatch, error):
    result, _, captured = _invoke(monkeypatch, _ARGS, reader_error=error)

    assert result.exit_code == EXIT_REFUSED
    assert not captured
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0].startswith("beacon generate refused: ")


def test_close_failure_does_not_change_exit_code(monkeypatch):
    result, neo4j, _ = _invoke(
        monkeypatch, _ARGS, generate_error=BeaconGenerationError("boom"), close_raises=True
    )
    assert result.exit_code == EXIT_REFUSED
    assert neo4j.closed

    result, neo4j, _ = _invoke(monkeypatch, _ARGS, close_raises=True)
    assert result.exit_code == 0
    assert neo4j.closed


def test_created_false_prints_refreshed(monkeypatch):
    result, _, _ = _invoke(monkeypatch, _ARGS, created=False)

    assert result.exit_code == 0, result.output
    assert "refreshed" in result.output


def test_empty_repo_refused_before_generate_beacon(monkeypatch):
    called = []

    def fake(*a, **kw):
        called.append(True)
        raise AssertionError("generate_beacon must not be called")

    monkeypatch.setattr(generation_module, "generate_beacon", fake)
    result = CliRunner().invoke(
        beacon_app, ["proj", "--repo", "", "--beacon-python", "C:/venv/python.exe"]
    )

    assert result.exit_code == EXIT_REFUSED
    assert not called
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0].startswith("beacon generate refused: --repo must not be empty")


def test_relative_beacon_python_made_absolute(monkeypatch):
    result, _, captured = _invoke(
        monkeypatch, ["proj", "--repo", "C:/repo", "--beacon-python", "venv/python.exe"]
    )

    assert result.exit_code == 0, result.output
    assert captured["beacon_python"] == str(Path.cwd() / "venv/python.exe")


def test_relative_repo_not_resolved(monkeypatch):
    result, _, captured = _invoke(
        monkeypatch, ["proj", "--repo", "relative/repo", "--beacon-python", "C:/venv/python.exe"]
    )

    assert result.exit_code == 0, result.output
    assert captured["args"][2] == Path.cwd() / "relative/repo"


def test_bare_beacon_python_from_which_is_made_absolute(monkeypatch):
    monkeypatch.setattr(cli_module.shutil, "which", lambda name: "venv/bin/python")
    result, _, captured = _invoke(
        monkeypatch, ["proj", "--repo", "C:/repo", "--beacon-python", "python3"]
    )

    assert result.exit_code == 0, result.output
    assert captured["beacon_python"] == str(Path("venv/bin/python").absolute())
    assert Path(captured["beacon_python"]).is_absolute()
