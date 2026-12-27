"""Contract-checked subprocess boundary to a separately installed Beacon package.

Menhir and Beacon pin incompatible framework versions, so Beacon is NEVER
imported into Menhir's environment. All Beacon contact is a subprocess run by
a caller-supplied interpreter, using fixed argument vectors only: no shell, no
repository-derived text is ever executed.

Compatibility gate (issue #120 debt, removed 2026-09-18): the old boundary
hard-failed unless ``beacon.__version__ == "0.1.0"`` exactly, which refused
the actual v0.2/v0.3 implementations while the manifest schema stayed
``"0.1"``. The gate is now the **supported build contract**: the interpreter
must provide a Beacon whose CLI supports the two operations Menhir relies on
— ``beacon build`` (generation from the evidence document) and
``beacon validate`` (authoritative validation). The manifest schema version
is what the artifact carries; the product version is irrelevant and is no
longer inspected.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

__all__ = [
    "BeaconCompatError",
    "beacon_python_is_usable",
    "build_manifest_via_beacon",
    "child_environment",
    "validate_manifest_file",
]

#: The build contract: the manifest/schema contract Beacon must support for
#: Menhir's generated artifacts. Beacon's ``beacon_version`` manifest field
#: stays ``"0.1"`` across these product versions.
_REQUIRED_COMMANDS = ("build", "validate")

_SUBPROCESS_TIMEOUT_SECONDS = 120


#: Environment variables a Beacon child (and the git it runs) may inherit. Everything else is
#: dropped: Menhir's process holds NEO4J_PASSWORD, provider API keys, and auth tokens loaded by
#: ``load_menhir_env``, and a caller-chosen ``--beacon-python`` must never see them (PR #125 F3).
#: Process plumbing only -- executable lookup, the Windows runtime, home/config lookup for git,
#: temp space, and locale. The locale entries are an explicit allowlist (not a ``LC_*`` prefix
#: match); LANG/LANGUAGE and the LC_* categories are the only locale variables forwarded.
_ALLOWED_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "LC_COLLATE",
        "LC_MESSAGES",
        "LC_MONETARY",
        "LC_NUMERIC",
        "LC_TIME",
    }
)

#: Redact URL userinfo in diagnostic text: scheme://user:pass@host -> scheme://***@host.
#: The scheme start is anchored with a fixed-width lookbehind for scheme characters, so the
#: scan is linear: a match can only begin where the preceding character cannot continue a
#: scheme, instead of rescanning every suffix of a long unbroken string.
_URL_USERINFO_RE = re.compile(r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")

#: Maximum captured stdout bytes allowed from a Beacon subprocess before any decoding.
_MAX_OUTPUT_BYTES = 1024 * 1024

#: Maximum failure-diagnostic bytes decoded from stderr (or fallback stdout). A longer
#: diagnostic is withheld rather than truncated: a cut could split a credential and leave a
#: partial secret in the message.
_MAX_DIAGNOSTIC_BYTES = 64 * 1024

#: Evidence-document flag spellings accepted in ``beacon build --help``.
_EVIDENCE_FLAGS = (b"--menhir-evidence", b"--memory-evidence")


class BeaconCompatError(RuntimeError):
    """Raised when the Beacon compatibility boundary fails or is unavailable."""


def child_environment(parent: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the minimal allowlisted environment for a Beacon (or git) child process."""
    source = os.environ if parent is None else parent
    env: dict[str, str] = {}
    for key, value in source.items():
        if key.upper() in _ALLOWED_ENV:
            env[key] = value
    return env


def _run(beacon_python: str, args: list[str], *, cwd: Path | None, timeout: int) -> bytes:
    try:
        completed = subprocess.run(  # nosec B603 - fixed argv, no shell
            # -I removes repository imports and ignores Python env switches.
            # -X utf8 keeps the captured CLI output decodable on Windows.
            [beacon_python, "-I", "-X", "utf8", *args],
            capture_output=True,
            check=False,
            timeout=timeout,
            cwd=str(cwd) if cwd else None,
            env=child_environment(),
        )
    except FileNotFoundError as exc:
        raise BeaconCompatError(
            f"beacon python interpreter not found: {beacon_python}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise BeaconCompatError("beacon subprocess timed out") from exc
    except OSError as exc:
        raise BeaconCompatError(f"beacon subprocess failed to start: {exc}") from exc
    stdout = completed.stdout
    if len(stdout) > _MAX_OUTPUT_BYTES:
        raise BeaconCompatError("beacon subprocess output exceeds 1 MiB cap")
    if completed.returncode != 0:
        detail = _failure_detail(completed.stderr, completed.stdout)
        raise BeaconCompatError(
            f"beacon subprocess failed ({completed.returncode}): {detail}"
        )
    return stdout


def _failure_detail(stderr: bytes, stdout: bytes) -> str:
    """Decode and redact the child's failure diagnostic, bounded before decoding.

    stderr is preferred; stdout is the fallback when stderr is empty. A diagnostic over the
    cap is withheld whole: truncating it could cut a credential in half and disclose the
    surviving fragment.
    """
    raw = stderr if stderr.strip() else stdout
    if len(raw) > _MAX_DIAGNOSTIC_BYTES:
        return (
            f"[diagnostic withheld: {len(raw)} bytes exceeds the "
            f"{_MAX_DIAGNOSTIC_BYTES} byte cap]"
        )
    return _redact_url_userinfo(raw.decode("utf-8", errors="replace").strip())


def _redact_url_userinfo(text: str) -> str:
    """Redact URL userinfo in diagnostic text: scheme://user:pass@host -> scheme://***@host."""
    return _URL_USERINFO_RE.sub(r"\1***@", text)


def beacon_python_is_usable(beacon_python: str) -> None:
    """Fail closed unless the interpreter provides the supported build contract.

    Probes ``beacon build --help`` and ``beacon validate --help``: Menhir
    requires those two commands, not any particular product version.
    """
    try:
        _run(beacon_python, ["-c", "import beacon"], cwd=None, timeout=30)
    except BeaconCompatError as exc:
        raise BeaconCompatError(
            f"beacon is not importable from {beacon_python}: {exc}"
        ) from exc
    for command in _REQUIRED_COMMANDS:
        try:
            output = _run(
                beacon_python, ["-m", "beacon", command, "--help"], cwd=None, timeout=60
            )
        except BeaconCompatError as exc:
            raise BeaconCompatError(
                f"beacon at {beacon_python} does not support the required "
                f"'{command}' command; unsupported build contract: {exc}"
            ) from exc
        # Current Beacon lists --memory-evidence and keeps --menhir-evidence (the flag Menhir
        # passes) as an undocumented alias, so either spelling in the help is accepted.
        if command == "build" and not any(flag in output for flag in _EVIDENCE_FLAGS):
            raise BeaconCompatError(
                f"beacon at {beacon_python} 'build --help' advertises neither "
                f"--menhir-evidence nor --memory-evidence; unsupported build contract"
            )


def build_manifest_via_beacon(
    beacon_python: str,
    *,
    repo_root: Path,
    evidence_path: Path,
    note: str,
) -> bytes:
    """Generate manifest YAML through ``beacon build``; return the exact bytes.

    Beacon owns projection, serialization, and validation; the manifest is
    streamed to stdout (``--out -``) so Menhir keeps publication ownership
    (atomic replace, advisory lock, compare-and-swap refresh) without ever
    mapping manifest fields itself.
    """
    output = _run(
        beacon_python,
        [
            "-m",
            "beacon",
            "build",
            "--repo",
            str(repo_root),
            "--menhir-evidence",
            str(evidence_path),
            "--out",
            "-",
            "--note",
            note,
        ],
        cwd=repo_root,
        timeout=_SUBPROCESS_TIMEOUT_SECONDS,
    )
    try:
        output.decode("utf-8")  # strict validity check only; do not re-encode
    except UnicodeDecodeError as exc:
        raise BeaconCompatError("beacon build output is not valid UTF-8") from exc
    # Normalise CRLF to LF so the publication prefix check and digest are platform-independent.
    return output.replace(b"\r\n", b"\n")


def validate_manifest_file(beacon_python: str, manifest_path: Path) -> None:
    """Validate an on-disk manifest with Beacon's authoritative validator; raise on errors."""
    _run(
        beacon_python,
        ["-m", "beacon", "validate", "--", str(manifest_path)],
        cwd=manifest_path.parent,
        timeout=_SUBPROCESS_TIMEOUT_SECONDS,
    )
