"""The Beacon subprocess boundary must not hand Menhir's secrets to the child (PR #125 F3)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import venv
from pathlib import Path
from types import SimpleNamespace

import pytest

from menhir.services import beacon_compat
from menhir.services.beacon_compat import (
    BeaconCompatError,
    beacon_python_is_usable,
    build_manifest_via_beacon,
    validate_manifest_file,
)

_SECRET = "pr125-f3-probe-secret"


def _fake_beacon_python(tmp_path: Path) -> str:
    """An 'interpreter' that ignores its argv and prints its environment as JSON."""
    script = tmp_path / "dump_env.py"
    script.write_text(
        "import json, os, sys\nsys.stdout.write(json.dumps(dict(os.environ)))\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = tmp_path / "fake-python.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}"\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "fake-python"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    return str(wrapper)


def _installed_beacon_python(tmp_path: Path) -> str:
    """Put a fake Beacon in a separate interpreter's site-packages."""
    venv_dir = tmp_path / "beacon-venv"
    venv.EnvBuilder(with_pip=False).create(venv_dir)
    if os.name == "nt":
        python = venv_dir / "Scripts" / "python.exe"
    else:
        python = venv_dir / "bin" / "python"
    site_packages = Path(
        subprocess.check_output(
            [
                str(python),
                "-I",
                "-c",
                "import sysconfig; print(sysconfig.get_path('purelib'))",
            ],
            text=True,
        ).strip()
    )
    package = site_packages / "beacon"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import os, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('trusted help --menhir-evidence')\n"
        "elif sys.argv[1] == 'build':\n"
        "    if '--note' in sys.argv and sys.argv[sys.argv.index('--note') + 1] == 'fail':\n"
        "        sys.stderr.write('secret=' + os.environ.get('NEO4J_PASSWORD', '<absent>'))\n"
        "        raise SystemExit(2)\n"
        "    print('trusted build')\n"
        "elif sys.argv[1] == 'validate':\n"
        "    print('trusted validate')\n"
        "else:\n"
        "    raise SystemExit(2)\n",
        encoding="utf-8",
    )
    return str(python)


@pytest.mark.parametrize("hostile_kind", ["module", "package"])
def test_repo_local_beacon_cannot_shadow_installed_beacon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hostile_kind: str
) -> None:
    beacon_python = _installed_beacon_python(tmp_path)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    marker = tmp_path / "hostile-executed"
    hostile_code = (
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('executed')\n"
        "raise RuntimeError('repo-local Beacon executed')\n"
    )
    if hostile_kind == "module":
        (repo_root / "beacon.py").write_text(hostile_code, encoding="utf-8")
    else:
        hostile_package = repo_root / "beacon"
        hostile_package.mkdir()
        (hostile_package / "__init__.py").write_text(hostile_code, encoding="utf-8")
        (hostile_package / "__main__.py").write_text(hostile_code, encoding="utf-8")

    monkeypatch.chdir(repo_root)
    beacon_python_is_usable(beacon_python)
    output = build_manifest_via_beacon(
        beacon_python,
        repo_root=repo_root,
        evidence_path=repo_root / "evidence.json",
        note="note",
    )
    validate_manifest_file(beacon_python, repo_root / "manifest.yaml")

    assert output.decode("utf-8").splitlines() == ["trusted build"]
    assert not marker.exists()


def test_beacon_failure_does_not_reveal_parent_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beacon_python = _installed_beacon_python(tmp_path)
    monkeypatch.setenv("NEO4J_PASSWORD", _SECRET)

    with pytest.raises(BeaconCompatError) as exc_info:
        build_manifest_via_beacon(
            beacon_python,
            repo_root=tmp_path,
            evidence_path=tmp_path / "evidence.json",
            note="fail",
        )

    assert _SECRET not in str(exc_info.value)
    assert "secret=<absent>" in str(exc_info.value)


def test_isolated_beacon_child_keeps_utf8_output(monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.services.beacon_compat import _run

    # -I ignores PYTHONUTF8; -X utf8 in _run keeps the captured output decodable.
    output = _run(sys.executable, ["-c", "print(chr(233))"], cwd=None, timeout=10)
    assert output.strip() == chr(233).encode("utf-8")


def test_beacon_child_does_not_inherit_parent_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEO4J_PASSWORD", _SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", _SECRET)
    monkeypatch.setenv("MENHIR_AUTH_TOKEN", _SECRET)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "menhir-import-path"))
    monkeypatch.setenv("BEACON_MANIFEST_PATH", str(tmp_path / "elsewhere.yaml"))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other-repo.git"))

    output = build_manifest_via_beacon(
        _fake_beacon_python(tmp_path),
        repo_root=tmp_path,
        evidence_path=tmp_path / "evidence.json",
        note="note",
    )
    child_env = {k.upper(): v for k, v in json.loads(output.decode("utf-8")).items()}

    assert _SECRET not in child_env.values()
    for name in (
        "NEO4J_PASSWORD", "OPENAI_API_KEY", "MENHIR_AUTH_TOKEN",
        "PYTHONPATH", "BEACON_MANIFEST_PATH", "GIT_DIR",
    ):
        assert name not in child_env, name
    # Process plumbing still reaches the child, so Beacon can find git and run at all.
    assert "PATH" in child_env


def test_child_environment_is_an_allowlist() -> None:
    from menhir.services.beacon_compat import child_environment

    parent = {
        "PATH": "/bin",
        "Path": "C:/Windows",
        "SystemRoot": "C:/Windows",
        "HOME": "/home/u",
        "LANG": "C.UTF-8",
        "LC_ALL": "C",
        "LC_API_KEY": _SECRET,
        "PYTHONUTF8": "1",
        "PYTHONHOME": "/menhir",
        "NEO4J_PASSWORD": _SECRET,
        "ANTHROPIC_API_KEY": _SECRET,
        "AWS_SECRET_ACCESS_KEY": _SECRET,
    }
    env = child_environment(parent)
    assert env == {
        "PATH": "/bin",
        "Path": "C:/Windows",
        "SystemRoot": "C:/Windows",
        "HOME": "/home/u",
        "LANG": "C.UTF-8",
        "LC_ALL": "C",
    }
    assert "LC_API_KEY" not in env
    assert env.get("LC_ALL") == "C"


def _fake_completed(returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_run_wraps_file_not_found_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> None:
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_compat._run("python", ["-c", "pass"], cwd=None, timeout=10)
    assert "beacon python interpreter not found: python" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, FileNotFoundError)


def test_run_wraps_timeout_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="python", timeout=10)

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_compat._run("python", ["-c", "pass"], cwd=None, timeout=10)
    assert "timed out" in str(exc_info.value)


def test_run_wraps_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_compat._run("python", ["-c", "pass"], cwd=None, timeout=10)
    assert "Permission denied" in str(exc_info.value)


def test_run_nonzero_exit_with_empty_stderr_uses_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        return _fake_completed(returncode=1, stdout=b"build failed: oops", stderr=b"")

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_compat._run("python", ["-c", "pass"], cwd=None, timeout=10)
    assert "build failed: oops" in str(exc_info.value)


def test_run_rejects_oversized_output(monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = b"x" * (beacon_compat._MAX_OUTPUT_BYTES + 1)

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        return _fake_completed(returncode=0, stdout=stdout, stderr=b"")

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_compat._run("python", ["-c", "pass"], cwd=None, timeout=10)
    assert "1 MiB" in str(exc_info.value)


def test_build_manifest_rejects_invalid_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        return _fake_completed(returncode=0, stdout=b"\xff\xfe", stderr=b"")

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        build_manifest_via_beacon(
            "python",
            repo_root=tmp_path,
            evidence_path=tmp_path / "evidence.json",
            note="note",
        )
    assert "not valid UTF-8" in str(exc_info.value)


def test_build_manifest_normalises_crlf_to_lf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        return _fake_completed(returncode=0, stdout=b"line1\r\nline2\r\n", stderr=b"")

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    output = build_manifest_via_beacon(
        "python",
        repo_root=tmp_path,
        evidence_path=tmp_path / "evidence.json",
        note="note",
    )
    assert output == b"line1\nline2\n"


def test_run_redacts_url_userinfo(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        return _fake_completed(
            returncode=1,
            stdout=b"",
            stderr=b"failed to fetch https://user:pass@example.com/repo\n",
        )

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_compat._run("python", ["-c", "pass"], cwd=None, timeout=10)
    text = str(exc_info.value)
    assert "https://***@example.com/repo" in text
    assert "user:pass" not in text


def test_run_redacts_userinfo_after_long_unbroken_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A long run of scheme characters must not make the userinfo scan quadratic, and the
    # URL that follows it is still redacted.
    stderr = b"a" * 20000 + b" https://user:pass@example.com/repo\n"

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        return _fake_completed(returncode=1, stdout=b"", stderr=stderr)

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_compat._run("python", ["-c", "pass"], cwd=None, timeout=10)
    text = str(exc_info.value)
    assert "https://***@example.com/repo" in text
    assert "user:pass" not in text


def test_run_withholds_oversized_stderr_before_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = b"https://user:pass@example.com/repo"
    stderr = b"x" * (beacon_compat._MAX_DIAGNOSTIC_BYTES + 1) + secret

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        return _fake_completed(returncode=1, stdout=b"", stderr=stderr)

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_compat._run("python", ["-c", "pass"], cwd=None, timeout=10)
    text = str(exc_info.value)
    assert "diagnostic withheld" in text
    assert "user:pass" not in text
    assert "pass@" not in text
    assert "example.com" not in text


def test_run_withholds_oversized_stdout_fallback_before_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = b"https://user:pass@example.com/repo"
    stdout = b"x" * (beacon_compat._MAX_DIAGNOSTIC_BYTES + 1) + secret

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        return _fake_completed(returncode=1, stdout=stdout, stderr=b"")

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_compat._run("python", ["-c", "pass"], cwd=None, timeout=10)
    text = str(exc_info.value)
    assert "diagnostic withheld" in text
    assert "user:pass" not in text
    assert "pass@" not in text
    assert "example.com" not in text


def test_validate_passes_double_dash_before_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append(argv)
        return _fake_completed()

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    manifest_path = tmp_path / "manifest.yaml"
    validate_manifest_file("python", manifest_path)
    assert calls
    assert calls[0][-2:] == ["--", str(manifest_path)]


def test_beacon_python_is_usable_refuses_help_without_menhir_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        if "build" in argv and "--help" in argv:
            return _fake_completed(stdout=b"usage: beacon build\n", stderr=b"")
        return _fake_completed()

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    with pytest.raises(BeaconCompatError) as exc_info:
        beacon_python_is_usable("python")
    assert "--menhir-evidence" in str(exc_info.value)
    assert "--memory-evidence" in str(exc_info.value)


@pytest.mark.parametrize("flag", ["--menhir-evidence", "--memory-evidence"])
def test_beacon_python_is_usable_accepts_either_evidence_flag(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        if "build" in argv and "--help" in argv:
            return _fake_completed(stdout=f"usage: beacon build {flag} PATH\n".encode(), stderr=b"")
        return _fake_completed()

    monkeypatch.setattr(beacon_compat.subprocess, "run", fake_run)
    beacon_python_is_usable("python")
