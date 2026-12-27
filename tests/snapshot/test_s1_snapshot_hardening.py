"""Snapshot containment, limits and activation (S1 batches 21 and 24).

Safety property: a bundle never holds a file from outside the repository, never expands past the
configured limits, and the client refuses replies it cannot read as a verdict.
"""

from __future__ import annotations

import asyncio
import http.client
import io
import os
import struct
import subprocess
import sys
import threading
import urllib.error
import zipfile
from collections.abc import Sequence
from pathlib import Path

import pytest

from menhir.snapshot.archive_plan import plan_archive
from menhir.snapshot.bundler import (
    ERR_LIMIT_FILE_COUNT,
    BundlerError,
    build_plan,
    write_bundle,
)
from menhir.snapshot.policy import secret_risk_label
from menhir.snapshot.protocol import (
    ERR_LIMIT_EXPANSION_RATIO,
    ERR_MANIFEST_MALFORMED,
    ERR_PATH_BACKSLASH,
    BundleFormatError,
    OmissionReason,
    SnapshotLimits,
    SnapshotManifest,
)
from menhir.snapshot.upload_client import SnapshotUploader, SnapshotUploadError

pytestmark = pytest.mark.unit

SECRET = b"outside-the-repository-secret"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
    )


def _make_repo(tmp_path: Path, files: dict[str, bytes]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name, data in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    # These tests are about enumeration and containment, not the sync scope (#814): an untracked
    # list that admits every name keeps their arbitrary file names in scope without being bundled.
    (repo / ".menhir-sync").write_text("*\n")
    return repo


def _link_dir(link: Path, target: Path) -> None:
    """A directory symlink, or a junction on Windows (needs no privilege)."""
    if sys.platform == "win32":
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True
        )
        if done.returncode != 0:
            pytest.skip("cannot create a junction here")
    else:
        os.symlink(target, link, target_is_directory=True)


def _bundled_paths(plan) -> set[str]:
    buffer = io.BytesIO()
    write_bundle(plan, buffer)
    with zipfile.ZipFile(buffer) as archive:
        return {n for n in archive.namelist() if n.startswith("content/")}


# --- 039: containment ----------------------------------------------------------------------------


def test_a_tracked_file_replaced_by_a_symlink_is_not_bundled(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_bytes(SECRET)
    repo = _make_repo(tmp_path, {"a.txt": b"a", "b.txt": b"b"})
    (repo / "b.txt").unlink()
    try:
        os.symlink(outside, repo / "b.txt")
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")

    plan = build_plan(repo)

    assert [f.path for f in plan.manifest.files] == ["a.txt"]
    assert any(
        o.path == "b.txt" and o.reason == OmissionReason.SYMLINK for o in plan.manifest.omissions
    )


def test_a_tracked_directory_replaced_by_a_junction_out_of_the_repo_is_not_bundled(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(SECRET)
    repo = _make_repo(tmp_path, {"keep.txt": b"k", "d/secret.txt": b"placeholder"})
    (repo / "d" / "secret.txt").unlink()
    (repo / "d").rmdir()
    _link_dir(repo / "d", outside)

    plan = build_plan(repo)

    assert [f.path for f in plan.manifest.files] == ["keep.txt"]
    assert all(SECRET not in data for data in _zip_blobs(plan))


def _zip_blobs(plan) -> list[bytes]:
    buffer = io.BytesIO()
    write_bundle(plan, buffer)
    with zipfile.ZipFile(buffer) as archive:
        return [archive.read(n) for n in archive.namelist()]


def test_write_bundle_refuses_a_file_swapped_for_an_outside_link_after_planning(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.txt").write_bytes(SECRET)
    repo = _make_repo(tmp_path, {"d/x.txt": b"x"})
    plan = build_plan(repo)
    (repo / "d" / "x.txt").unlink()
    (repo / "d").rmdir()
    _link_dir(repo / "d", outside)

    with pytest.raises(BundlerError):
        write_bundle(plan, io.BytesIO())


def test_a_file_swapped_between_the_check_and_the_read_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.snapshot import bundler

    outside = tmp_path / "outside.txt"
    outside.write_bytes(SECRET)
    repo = _make_repo(tmp_path, {"a.txt": b"a"})
    target = repo / "a.txt"
    real_open = os.open

    def swapped_open(path, flags, *args, **kwargs):
        if Path(path) == target:
            return real_open(outside, flags, *args, **kwargs)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(bundler.os, "open", swapped_open)

    with pytest.raises(OSError):
        bundler._read_contained(repo.resolve(), target)


# --- 042: file-count limit ----------------------------------------------------------------------


def test_excluded_paths_past_the_file_limit_do_not_trip_it(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"a.py": b"a", "node_modules/x.js": b"x"})

    plan = build_plan(repo, limits=SnapshotLimits(max_file_count=1))

    assert [f.path for f in plan.manifest.files] == ["a.py"]


def test_a_secret_after_the_file_limit_is_still_reported(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"a.py": b"a", "b.py": b"b", "z.env": b"K=1"})
    (repo / ".menhir-sync").write_text("*.env\n")

    with pytest.raises(BundlerError) as excinfo:
        build_plan(repo, limits=SnapshotLimits(max_file_count=1))

    assert excinfo.value.code == ERR_LIMIT_FILE_COUNT
    assert "refused by the secret-risk policy" in str(excinfo.value)


# --- 043 / 047: clean errors ---------------------------------------------------------------------


def test_two_tracked_paths_that_collide_stop_the_sync_with_a_bundler_error(
    tmp_path: Path,
) -> None:
    nfc, nfd = "é.txt", "é.txt"
    repo = _make_repo(tmp_path, {nfc: b"1", nfd: b"2"})
    if len({p.name for p in repo.iterdir() if p.suffix == ".txt"}) < 2:
        pytest.skip("filesystem folds unicode forms")

    with pytest.raises(BundlerError):
        build_plan(repo)


def test_a_failed_git_status_does_not_become_a_clean_stamp(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"a.py": b"a"})

    def runner(args: Sequence[str]) -> bytes:
        if args[0] == "status":
            raise BundlerError("snapshot.source.git_failed", "git status timed out")
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=True
        ).stdout

    with pytest.raises(BundlerError):
        build_plan(repo, runner=runner)


# --- 048: secret suffix --------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["prod.env", "config/secrets.env", "app.env.local", ".env"])
def test_dotenv_style_names_are_refused(path: str) -> None:
    assert secret_risk_label(path) is not None


@pytest.mark.parametrize("path", [".env.example", "prod.env.sample", "env.py", "environment.md"])
def test_template_and_lookalike_names_are_not_refused(path: str) -> None:
    assert secret_risk_label(path) is None


# --- 040 / 041: archive plan ---------------------------------------------------------------------


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_the_configured_expansion_ratio_is_enforced() -> None:
    blob = _zip_bytes({"content/a.txt": b"\0" * 100_000})

    with pytest.raises(BundleFormatError) as excinfo:
        plan_archive(blob, SnapshotLimits(max_expansion_ratio=20.0))
    assert excinfo.value.code == ERR_LIMIT_EXPANSION_RATIO

    assert plan_archive(blob, SnapshotLimits(max_expansion_ratio=100_000.0))


def test_an_entry_declaring_content_from_zero_compressed_bytes_is_refused() -> None:
    blob = bytearray(_zip_bytes({"content/a.txt": b"hello world"}))
    central = blob.rindex(b"PK\x01\x02")
    struct.pack_into("<I", blob, central + 20, 0)  # compress_size

    with pytest.raises(BundleFormatError) as excinfo:
        plan_archive(bytes(blob))
    assert excinfo.value.code == ERR_LIMIT_EXPANSION_RATIO


def test_a_backslash_in_an_entry_name_is_refused_on_every_host() -> None:
    blob = _zip_bytes({"content/a/b.txt": b"x"}).replace(b"a/b", b"a\\b")

    with pytest.raises(BundleFormatError) as excinfo:
        plan_archive(blob)
    assert excinfo.value.code == ERR_PATH_BACKSLASH


# --- 044: manifest parsing -----------------------------------------------------------------------


def _raw(**overrides) -> dict:
    import json

    from menhir.snapshot.protocol import FileRecord, sha256_hex

    manifest = SnapshotManifest.build(
        display_name="p",
        files=[FileRecord(path="a.py", size=1, sha256=sha256_hex(b"a"), executable=False)],
    )
    raw = json.loads(manifest.to_canonical_bytes())
    raw.update(overrides)
    return raw


@pytest.mark.parametrize(
    "overrides",
    [
        {"omissions": 123},
        {"omissions": [{"path": "a"}]},
        {"omissions": ["x"]},
        {"deleted_count": -1},
        {"deleted_count": "3"},
        {"deleted_count": True},
        {"file_count": True},
        {"total_bytes": 1.0},
    ],
)
def test_malformed_manifest_scalars_and_omissions_are_refused(overrides: dict) -> None:
    with pytest.raises(BundleFormatError) as excinfo:
        SnapshotManifest.from_mapping(_raw(**overrides))
    assert excinfo.value.code == ERR_MANIFEST_MALFORMED


# --- 045 / 046: upload client --------------------------------------------------------------------


class _Reply:
    def __init__(self, raw: str = "", error: Exception | None = None) -> None:
        self._raw, self._error = raw, error

    def read(self) -> bytes:
        if self._error:
            raise self._error
        return self._raw.encode()

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None


def _uploader() -> SnapshotUploader:
    return SnapshotUploader("https://example.invalid", auth_key="k")


def test_an_incomplete_read_is_a_transport_error_not_a_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "menhir.snapshot.upload_client._open_no_redirect",
        lambda _r, timeout=None: _Reply(error=http.client.IncompleteRead(b"x")),
    )
    with pytest.raises(SnapshotUploadError) as excinfo:
        _uploader()._call("t", {})
    assert excinfo.value.code == "sync.transport.unreachable"


def test_an_http_error_response_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[bool] = []

    class _Err(urllib.error.HTTPError):
        def close(self) -> None:
            closed.append(True)

    def boom(_r, timeout=None):
        raise _Err("https://example.invalid", 500, "x", {}, io.BytesIO(b""))

    monkeypatch.setattr("menhir.snapshot.upload_client._open_no_redirect", boom)
    with pytest.raises(SnapshotUploadError):
        _uploader()._call("t", {})
    assert closed


def test_a_result_with_empty_content_is_not_a_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "menhir.snapshot.upload_client._open_no_redirect",
        lambda _r, timeout=None: _Reply('{"jsonrpc":"2.0","id":1,"result":{"content":[]}}'),
    )
    with pytest.raises(SnapshotUploadError) as excinfo:
        _uploader()._call("put_project_snapshot_chunk", {})
    assert excinfo.value.code == "sync.server.unreadable_reply"


def test_an_unreadable_bundle_after_begin_aborts_the_reservation(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"abc")
    calls: list[str] = []
    uploader = _uploader()

    def fake_call(tool: str, arguments: dict) -> dict:
        calls.append(tool)
        return {"ok": True, "upload_id": "u1", "chunk_bytes": 1024, "total_chunks": 1}

    uploader._call = fake_call  # type: ignore[method-assign]
    original = Path.open

    def failing_open(self, *args, **kwargs):
        if self == archive:
            raise PermissionError("denied")
        return original(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "open", failing_open)
        with pytest.raises(SnapshotUploadError) as excinfo:
            uploader.upload(archive, project_key="p")

    assert excinfo.value.code == "sync.source.unreadable"
    assert calls == ["begin_project_snapshot", "abort_project_snapshot"]


def test_upload_streams_every_chunk_at_the_negotiated_size(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"x" * 2500)
    sent: list[dict] = []
    uploader = _uploader()

    def fake_call(tool: str, arguments: dict) -> dict:
        if tool == "begin_project_snapshot":
            return {"ok": True, "upload_id": "u1", "chunk_bytes": 1000, "total_chunks": 3}
        if tool == "put_project_snapshot_chunk":
            sent.append(arguments)
            return {"ok": True}
        return {"ok": True, "state": "SEALED"}

    uploader._call = fake_call  # type: ignore[method-assign]
    outcome = uploader.upload(archive, project_key="p")

    assert [c["declared_len"] for c in sent] == [1000, 1000, 500]
    assert outcome.state == "SEALED" and outcome.bytes_sent == 2500


@pytest.mark.parametrize("chunk_bytes", [0, 3 * 1024 * 1024])
def test_a_server_chunk_size_outside_the_ceiling_aborts_without_sending(
    tmp_path: Path, chunk_bytes: int
) -> None:
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"x" * 10)
    calls: list[str] = []
    uploader = _uploader()

    def fake_call(tool: str, arguments: dict) -> dict:
        calls.append(tool)
        return {"ok": True, "upload_id": "u1", "chunk_bytes": chunk_bytes, "total_chunks": 1}

    uploader._call = fake_call  # type: ignore[method-assign]
    with pytest.raises(SnapshotUploadError):
        uploader.upload(archive, project_key="p")
    assert calls == ["begin_project_snapshot", "abort_project_snapshot"]


# --- 061: receiver work leaves the event loop ----------------------------------------------------


def test_the_staging_endpoints_run_the_receiver_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from menhir.mcp.tools.ingest import snapshot_staging as staging

    class _Session:
        user_id = "u"

    monkeypatch.setattr(staging, "get_mcp_session", lambda: _Session())
    monkeypatch.setattr(staging, "staging_enabled", lambda: True)
    seen: list[int] = []

    class _Record:
        upload_id = "u1"
        chunk_bytes = 1
        total_chunks = 1
        received: list = []
        received_bytes = 0
        missing: list = []
        failure_code = None

        class state:  # noqa: N801
            value = "RECEIVING"

    class _Receiver:
        def sweep(self):
            return {}

        def status(self, **_kw):
            seen.append(threading.get_ident())
            return _Record()

    monkeypatch.setattr(staging, "_receiver", lambda: _Receiver())

    async def run() -> int:
        await staging.GetProjectSnapshotStatusTool().endpoint(upload_id="u1")
        return threading.get_ident()

    loop_thread = asyncio.run(run())
    assert seen and seen[0] != loop_thread


# --- 062: keyless loopback hides the staging tools ----------------------------------------------


def test_keyless_loopback_removes_the_staging_tools_when_receive_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from archolith_mcp_framework import create_gateway_server

    from menhir.core.request_context import reset_request_tool_allowlist
    from menhir.mcp.server import apply_loopback_profile
    from menhir.mcp.tools import register_all_tools

    monkeypatch.setenv("MENHIR_SNAPSHOT_RECEIVE_MODE", "receive")
    server = create_gateway_server("menhir-test", always_visible=["recall_memories"])
    register_all_tools(server)
    assert asyncio.run(server.get_tool("begin_project_snapshot")) is not None

    token = apply_loopback_profile(server, backend_key="", loopback_profile="default")
    try:
        try:
            remaining = asyncio.run(server.get_tool("begin_project_snapshot"))
        except Exception:  # noqa: BLE001 - a removed tool may raise or return None
            remaining = None
        assert remaining is None
    finally:
        reset_request_tool_allowlist(token)
