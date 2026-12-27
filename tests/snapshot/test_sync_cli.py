"""CLI coverage for `menhir sync --check`.

Plan: `.agent/plans/menhir-mcp-snapshot-ingest-2026-09-16.md` (P1 gate: inspect-only, local only).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from menhir.cli import app

pytestmark = pytest.mark.unit

runner = CliRunner()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    project = tmp_path / "widget"
    (project / "src").mkdir(parents=True)
    try:
        _git(project, "init", "--quiet")
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:  # pragma: no cover
        pytest.skip(f"git unavailable: {exc}")
    _git(project, "config", "user.email", "test@example.invalid")
    _git(project, "config", "user.name", "Test")
    (project / "src" / "main.py").write_bytes(b"print('hi')\n")
    (project / "README.md").write_bytes(b"# widget\n")
    _git(project, "add", "-A")
    _git(project, "commit", "--quiet", "-m", "initial")
    return project


def test_check_reports_what_would_upload(repo: Path) -> None:
    result = runner.invoke(app, ["sync", str(repo), "--check"])
    assert result.exit_code == 0, result.output
    assert "files to upload 2" in result.output
    assert "tree digest     sha256:" in result.output
    assert "widget" in result.output


def test_check_makes_no_network_call(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1 is inspect-only; a socket here would mean the report reached out."""
    import socket

    def explode(*args: object, **kwargs: object) -> None:
        raise AssertionError("sync --check must not open a socket")

    monkeypatch.setattr(socket.socket, "connect", explode)
    result = runner.invoke(app, ["sync", str(repo), "--check"])
    assert result.exit_code == 0, result.output


def test_check_writes_no_archive(repo: Path, tmp_path: Path) -> None:
    before = {p for p in tmp_path.rglob("*")}
    runner.invoke(app, ["sync", str(repo), "--check"])
    assert {p for p in tmp_path.rglob("*")} == before


def test_a_tracked_dotenv_stays_on_the_machine_by_default(repo: Path) -> None:
    """#814: outside the sync scope, so it is left out and declared, not refused."""
    (repo / ".env").write_bytes(b"TOKEN=live\n")
    _git(repo, "add", "-f", ".env")
    result = runner.invoke(app, ["sync", str(repo), "--check"])
    assert result.exit_code == 0, result.output
    assert "REFUSED" not in result.output
    assert "kept on this machine" in result.output


def _list_dotenv(repo: Path) -> None:
    (repo / ".env").write_bytes(b"TOKEN=live\n")
    (repo / ".menhir-sync").write_text(".env\n")
    _git(repo, "add", "-f", ".env", ".menhir-sync")


def test_secret_risk_blocks_and_explains_the_override(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _list_dotenv(repo)
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["sync", str(repo), "--check"])
    assert result.exit_code == 1
    assert "REFUSED" in result.output
    assert "menhir sync --approve .env" in result.output
    assert "any edit voids it" in result.output
    assert "--allow-path" in result.output


def test_explicit_override_clears_the_block(repo: Path) -> None:
    _list_dotenv(repo)
    result = runner.invoke(app, ["sync", str(repo), "--check", "--allow-path", ".env"])
    assert result.exit_code == 0, result.output
    assert "REFUSED" not in result.output
    assert "sent anyway" in result.output


def _paste_approvals(repo: Path, output: str) -> None:
    """Do what `--approve` asks: add the printed lines to `.menhir-sync`."""
    lines = [line.strip() for line in output.splitlines() if line.strip().startswith("approve ")]
    assert lines, output
    with (repo / ".menhir-sync").open("a", encoding="utf-8") as handle:
        handle.write("".join(f"{line}\n" for line in lines))


def test_approve_prints_the_line_and_writes_nothing(repo: Path) -> None:
    _list_dotenv(repo)
    before = (repo / ".menhir-sync").read_text()
    approved = runner.invoke(app, ["sync", "--approve", str(repo / ".env")])
    assert approved.exit_code == 0, approved.output
    assert "  approve sha256:" in approved.output
    assert "Add these line(s) to .menhir-sync" in approved.output
    assert (repo / ".menhir-sync").read_text() == before

    _paste_approvals(repo, approved.output)
    check = runner.invoke(app, ["sync", str(repo), "--check"])
    assert check.exit_code == 0, check.output
    assert "sent anyway" in check.output


def test_the_suggested_approve_command_works_from_a_subdirectory(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _list_dotenv(repo)
    monkeypatch.chdir(repo / "src")
    check = runner.invoke(app, ["sync", "--check"])
    (hint,) = [line.strip() for line in check.output.splitlines() if "--approve" in line]
    assert hint == "menhir sync --approve ../.env"

    approved = runner.invoke(app, ["sync", "--approve", "../.env"])
    assert approved.exit_code == 0, approved.output
    _paste_approvals(repo, approved.output)
    assert runner.invoke(app, ["sync", "--check"]).exit_code == 0


def test_approve_falls_back_to_the_repository_root(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _list_dotenv(repo)
    monkeypatch.chdir(repo / "src")
    result = runner.invoke(app, ["sync", "--approve", ".env"])
    assert result.exit_code == 0, result.output
    assert "approve sha256:" in result.output
    assert result.output.rstrip().count(" .env") >= 1


def test_approve_says_when_a_file_is_kept_local(repo: Path) -> None:
    (repo / "config.yaml").write_text("port: 1\n")
    _git(repo, "add", "config.yaml")
    result = runner.invoke(app, ["sync", "--approve", str(repo / "config.yaml")])
    assert result.exit_code == 0, result.output
    assert "keeps it on this machine" in result.output


def test_editing_an_approved_file_voids_the_approval(repo: Path) -> None:
    _list_dotenv(repo)
    approved = runner.invoke(app, ["sync", "--approve", str(repo / ".env")])
    _paste_approvals(repo, approved.output)
    (repo / ".env").write_text("SECRET=changed\n")
    check = runner.invoke(app, ["sync", str(repo), "--check"])
    assert check.exit_code == 1
    assert "changed since it was approved" in check.output


def test_approve_counts_a_repeated_path_once(repo: Path) -> None:
    _list_dotenv(repo)
    result = runner.invoke(
        app, ["sync", "--approve", str(repo / ".env"), "--approve", str(repo / ".env")]
    )
    assert result.exit_code == 0, result.output
    assert result.output.count("approve sha256:") == 1


def test_approve_skips_a_file_no_rule_matches(repo: Path) -> None:
    result = runner.invoke(app, ["sync", "--approve", str(repo / "src" / "main.py")])
    assert result.exit_code == 0, result.output
    assert "needs no approval" in result.output
    assert not (repo / ".menhir-sync").exists()


def test_approve_refuses_a_path_outside_the_repository(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere.env"
    outside.write_text("X=1\n")
    _list_dotenv(repo)
    result = runner.invoke(
        app, ["sync", "--approve", str(repo / ".env"), "--approve", str(outside)]
    )
    assert result.exit_code == 1
    assert "nothing approved" in result.output
    assert "approve sha256:" not in (repo / ".menhir-sync").read_text()


def test_approve_is_used_alone(repo: Path) -> None:
    result = runner.invoke(app, ["sync", str(repo), "--check", "--approve", ".env"])
    assert result.exit_code == 2
    result = runner.invoke(app, ["sync", "--approve", ".env", "--host-label", "ci"])
    assert result.exit_code == 2


def test_name_override_is_used(repo: Path) -> None:
    result = runner.invoke(app, ["sync", str(repo), "--check", "--name", "other-name"])
    assert "project name    other-name" in result.output


def test_upload_without_a_remote_says_which_setting_is_missing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2B replaced the blanket refusal. This pins the message that took its place.

    The old test asserted `menhir sync` refuses because the upload path does not exist and the
    limits are unmeasured. Both became false, so it could not stay -- but the useful half of it
    can: an unqualified sync that cannot proceed must say exactly which setting is missing.
    """
    monkeypatch.delenv("MENHIR_BACKEND_URL", raising=False)

    result = runner.invoke(app, ["sync", str(repo)])

    assert result.exit_code == 2
    assert "MENHIR_BACKEND_URL" in result.output
    assert "--check" in result.output, "the local alternative should be offered"


def test_upload_with_a_non_operator_key_names_the_tier(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receive tools are operator-tier.

    Sending an agent key gets a permission refusal from the server that says nothing about tiers,
    so the caller goes looking for a broken server instead of a wrong key. Catch it locally and
    name the tier.
    """
    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    monkeypatch.delenv("MENHIR_OPERATOR_KEY", raising=False)
    monkeypatch.setenv("MENHIR_AGENT_KEY", "an-agent-key")

    result = runner.invoke(app, ["sync", str(repo)])

    assert result.exit_code == 2
    assert "MENHIR_OPERATOR_KEY" in result.output
    assert "operator-tier" in result.output


def test_send_observation_accepts_an_agent_key_alone(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The observation tools are agent-tier, so an agent key alone must be enough to send."""
    from menhir.snapshot.upload_client import UploadOutcome

    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    monkeypatch.delenv("MENHIR_OPERATOR_KEY", raising=False)
    monkeypatch.delenv("MENHIR_API_KEY", raising=False)
    monkeypatch.setenv("MENHIR_AGENT_KEY", "an-agent-key")
    monkeypatch.setattr("menhir.cli.sync.build_plan", lambda *_a, **_k: pytest.fail("Archive fallback"))
    seen: dict[str, object] = {}

    def fake_init(self: object, url: str, *, auth_key: str, **_kwargs: object) -> None:
        seen.update(url=url, key=auth_key)

    def fake_upload_bytes(self: object, payload: bytes, **_kwargs: object) -> UploadOutcome:
        return UploadOutcome(
            upload_id="x",
            state="VALIDATED",
            chunk_bytes=4,
            total_chunks=1,
            sent_chunks=1,
            bytes_sent=1,
            applied={"ok": True, "applied": True, "outcome": "skipped", "project_id": "p", "scan_generation": 2},
        )

    monkeypatch.setattr("menhir.snapshot.upload_client.ObservationUploader.__init__", fake_init)
    monkeypatch.setattr("menhir.snapshot.upload_client.ObservationUploader.upload_bytes", fake_upload_bytes)

    result = runner.invoke(app, ["sync", str(repo), "--send-observation", "widget"])

    assert result.exit_code == 0, (result.output, result.exception)
    assert seen["key"] == "an-agent-key"


def test_send_observation_without_any_key_names_the_agent_key(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    # Keyless settings must not trip the server bind guard; another test can leak a
    # non-loopback MENHIR_API_HOST into os.environ on the same xdist worker.
    monkeypatch.setenv("MENHIR_API_HOST", "127.0.0.1")
    for name in ("MENHIR_OPERATOR_KEY", "MENHIR_API_KEY", "MENHIR_AGENT_KEY"):
        monkeypatch.delenv(name, raising=False)

    result = runner.invoke(app, ["sync", str(repo), "--send-observation", "widget"])

    assert result.exit_code == 2
    assert "MENHIR_AGENT_KEY" in result.output
    assert "MENHIR_OPERATOR_KEY" in result.output


def test_a_secret_refusal_blocks_the_upload_before_any_network_call(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The safety property of the whole command, asserted without `--check`.

    Every other refusal test runs in `--check`, where nothing could be sent anyway. This one
    configures a complete, valid remote and proves the send is unreachable while a refusal stands
    -- by making any attempt to construct an uploader fail the test outright.
    """
    # `-f` because the file must be TRACKED to enter the plan at all -- an untracked .env is
    # never enumerated, so it can neither be refused nor sent, and a test that skipped this would
    # pass while proving nothing. Listed in `.menhir-sync`, or it would stay local (#814).
    _list_dotenv(repo)
    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    monkeypatch.setenv("MENHIR_OPERATOR_KEY", "an-operator-key")

    def explode(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a blocked plan reached the network")

    monkeypatch.setattr("menhir.cli.sync.SnapshotUploader", explode)

    result = runner.invoke(app, ["sync", str(repo)])

    assert result.exit_code == 1
    assert "REFUSED" in result.output


def test_outside_a_repository_fails_cleanly(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = runner.invoke(app, ["sync", str(plain), "--check"])
    assert result.exit_code == 1
    assert "git repositor" in result.output

def test_observation_matches_wire_bytes_without_upload(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    from menhir.snapshot.observation import decode_observation, encode_observation
    from menhir.snapshot.observation_scan import scan_observation

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Metadata preview entered the archive or network path")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr("menhir.cli.sync.build_plan", forbidden)
    monkeypatch.setattr("menhir.cli.sync._upload", forbidden)
    (repo / "src" / "main.py").write_text("def demo():\n    return 'private-value'\n")
    result = runner.invoke(app, ["sync", str(repo), "--check", "--observation"])
    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == encode_observation(scan_observation(repo))
    assert decode_observation(result.stdout_bytes)["symbols"][0][1] == "demo"
    assert "private-value" not in result.output
    assert str(len(result.stdout_bytes)) in result.stderr


@pytest.mark.parametrize("args", [[], ["--check", "--allow-path", ".env"], ["--check", "--name", "x"]])
def test_observation_never_falls_back_to_source(repo: Path, args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("menhir.cli.sync.build_plan", lambda *_a, **_k: pytest.fail("Archive fallback"))
    result = runner.invoke(app, ["sync", str(repo), "--observation", *args])
    assert result.exit_code == 2
    assert not result.stdout_bytes
    assert "No files sent" in result.stderr


def test_observation_omits_secret_file_and_never_emits_its_content(repo: Path) -> None:
    (repo / ".env").write_bytes(b"TOKEN=private-value\n")
    _git(repo, "add", "-f", ".env")
    result = runner.invoke(app, ["sync", str(repo), "--observation", "--check"])
    assert result.exit_code == 0
    assert b"private-value" not in result.stdout_bytes
    assert b'".env"' not in result.stdout_bytes
    assert "private-value" not in result.stderr


def test_send_observation_stages_exact_preview_through_mcp(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bridge just the transport. Exercise real command, chunk negotiation, handlers and storage."""
    import asyncio
    import json
    from typing import Any

    from menhir.mcp.tools import registered_tools
    from menhir.mcp.tools.ingest import observation_staging
    from menhir.snapshot.observation import observation_contract
    from menhir.snapshot.upload_client import ObservationUploader

    monkeypatch.setenv("MENHIR_SNAPSHOT_RECEIVE_MODE", "receive")
    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    monkeypatch.setenv("MENHIR_OPERATOR_KEY", "test-only-operator")
    monkeypatch.setattr(observation_staging, "_principal", lambda: "operator-A")
    monkeypatch.setattr(observation_staging, "state_dir", lambda: tmp_path)
    monkeypatch.setattr("menhir.cli.sync.build_plan", lambda *_a, **_k: pytest.fail("Archive fallback"))
    handlers = {tool.name: tool for tool in registered_tools() if "project_observation" in tool.name}

    class _FakeBackend:
        async def apply_project_observation(self, _observation: Any, **_kwargs: Any) -> dict[str, Any]:
            return {
                "applied": True,
                "outcome": "written",
                "project_id": "proj-1",
                "scan_generation": 3,
            }

    monkeypatch.setattr(
        observation_staging.ApplyProjectObservationTool,
        "get_backend",
        lambda self: _FakeBackend(),
    )

    def dispatch(self: ObservationUploader, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool == "begin_project_observation":
            contract = observation_contract()
            assert arguments["schema"] == contract["schema"]
            assert arguments["scanner"] == contract["scanner"]
            assert arguments["policy"] == contract["policy"]
            assert arguments["languages"] == contract["languages"]
            assert arguments["host_label"]
            assert arguments["root_path"] == str(repo.resolve())
            assert type(arguments["scan_started_at"]) is int
            assert arguments["name"] == "widget"
            arguments["chunk_bytes"] = 128
        return json.loads(asyncio.run(handlers[tool]().endpoint(**arguments)))

    monkeypatch.setattr(ObservationUploader, "_call", dispatch)
    preview = runner.invoke(app, ["sync", str(repo), "--check", "--observation"])
    assert preview.exit_code == 0, preview.output
    result = runner.invoke(app, ["sync", str(repo), "--send-observation", "widget"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "Validated" in result.output
    assert "Applied observation: written" in result.output
    assert "proj-1" in result.output
    assert "3" in result.output
    assert "No graph changes" not in result.output
    # The apply step drops the staged bytes once the server holds the outcome.
    assert list((tmp_path / "observation-staging").glob("*/blob")) == []
    assert not (tmp_path / "snapshot-staging").exists()


def test_send_observation_failure_shows_code_and_message(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.snapshot.upload_client import SnapshotUploadError

    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    monkeypatch.setenv("MENHIR_OPERATOR_KEY", "test-only-operator")

    def fail(self: object, payload: bytes, *, project_key: str, **_kwargs: object) -> None:
        raise SnapshotUploadError(
            "observation.scanner_version",
            "Server expects scanner 99. Set MENHIR_ALLOW_INSECURE_BACKEND_URL=1 or upgrade.",
        )
    monkeypatch.setattr(
        "menhir.snapshot.upload_client.ObservationUploader.upload_bytes", fail
    )
    result = runner.invoke(app, ["sync", str(repo), "--send-observation", "widget"])
    assert result.exit_code == 1
    assert "observation.scanner_version" in result.stderr
    assert "Server expects scanner 99" in result.stderr
    assert "MENHIR_ALLOW_INSECURE_BACKEND_URL" in result.stderr


def test_send_observation_allows_name_and_host_label(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.snapshot.upload_client import UploadOutcome

    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    monkeypatch.setenv("MENHIR_OPERATOR_KEY", "test-only-operator")
    monkeypatch.setattr("menhir.cli.sync.build_plan", lambda *_a, **_k: pytest.fail("Archive fallback"))
    captured: dict[str, object] = {}

    def fake_upload_bytes(
        self: object,
        payload: bytes,
        *,
        project_key: str,
        host_label: str,
        root_path: str,
        scan_started_at: int,
        name: str | None = None,
        apply: bool = False,
    ) -> UploadOutcome:
        captured.update(
            project_key=project_key,
            host_label=host_label,
            root_path=root_path,
            scan_started_at=scan_started_at,
            name=name,
            apply=apply,
        )
        return UploadOutcome(
            upload_id="x",
            state="VALIDATED",
            chunk_bytes=4,
            total_chunks=1,
            sent_chunks=1,
            bytes_sent=1,
            applied={
                "ok": True,
                "applied": True,
                "outcome": "skipped",
                "project_id": "p",
                "scan_generation": 2,
            },
        )

    monkeypatch.setattr(
        "menhir.snapshot.upload_client.ObservationUploader.upload_bytes", fake_upload_bytes
    )
    result = runner.invoke(
        app,
        ["sync", str(repo), "--send-observation", "widget", "--name", "custom", "--host-label", "my-host"],
    )
    assert result.exit_code == 0, result.output
    assert captured["project_key"] == "widget"
    assert captured["host_label"] == "my-host"
    assert captured["root_path"] == str(repo.resolve())
    assert type(captured["scan_started_at"]) is int
    assert captured["name"] == "custom"
    assert captured["apply"] is True
    assert "skipped" in result.output
    assert "p" in result.output
    assert "2" in result.output


def test_send_observation_rejects_allow_path(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    monkeypatch.setenv("MENHIR_OPERATOR_KEY", "test-only-operator")
    monkeypatch.setattr("menhir.cli.sync.build_plan", lambda *_a, **_k: pytest.fail("Archive fallback"))
    result = runner.invoke(
        app, ["sync", str(repo), "--send-observation", "widget", "--allow-path", ".env"]
    )
    assert result.exit_code == 2
    assert "No files sent" in result.stderr


def test_send_observation_captures_scan_started_at_before_scan(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:


    from menhir.snapshot.upload_client import UploadOutcome
    from menhir.snapshot.observation_scan import scan_observation as real_scan

    monkeypatch.setenv("MENHIR_BACKEND_URL", "https://example.invalid")
    monkeypatch.setenv("MENHIR_OPERATOR_KEY", "test-only-operator")
    monkeypatch.setattr("menhir.cli.sync.build_plan", lambda *_a, **_k: pytest.fail("Archive fallback"))
    order: list[str] = []

    def fake_time_ns() -> int:
        order.append("time_ns")
        return 42

    def fake_scan(path: object, **options: object) -> object:
        order.append("scan")
        return real_scan(path, **options)  # type: ignore[arg-type]

    monkeypatch.setattr("menhir.cli.sync.time.time_ns", fake_time_ns)
    monkeypatch.setattr("menhir.snapshot.observation_scan.scan_observation", fake_scan)

    captured: dict[str, object] = {}

    def fake_upload_bytes(
        self: object,
        payload: bytes,
        *,
        project_key: str,
        host_label: str,
        root_path: str,
        scan_started_at: int,
        name: str | None = None,
        apply: bool = False,
    ) -> UploadOutcome:
        captured["scan_started_at"] = scan_started_at
        captured["root_path"] = root_path
        return UploadOutcome(
            upload_id="x",
            state="VALIDATED",
            chunk_bytes=4,
            total_chunks=1,
            sent_chunks=1,
            bytes_sent=1,
            applied={"ok": True, "applied": True, "outcome": "written", "project_id": "p", "scan_generation": 1},
        )

    monkeypatch.setattr(
        "menhir.snapshot.upload_client.ObservationUploader.upload_bytes", fake_upload_bytes
    )
    result = runner.invoke(app, ["sync", str(repo), "--send-observation", "widget"])
    assert result.exit_code == 0, result.output
    assert order == ["time_ns", "scan"]
    assert captured["scan_started_at"] == 42
    assert captured["root_path"] == str(repo.resolve())


def test_check_observation_bytes_match_preview_functions(repo: Path) -> None:
    """CLI --check --observation bytes are the wheel preview() bytes.

    scanner preview() is encode_observation(scan_observation(path)); the CLI must
    print exactly those bytes for the same fixture in the same environment.
    """
    from menhir.snapshot.observation import encode_observation
    from menhir.snapshot.observation_scan import scan_observation


    result = runner.invoke(app, ["sync", str(repo), "--check", "--observation"])
    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == encode_observation(scan_observation(repo))
