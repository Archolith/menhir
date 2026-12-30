"""Upload-client guards that no integration test can reach.

A sampled mutation run against the Docker lane settled a question I had asserted rather than
proven: of four `upload_client.py` mutations, the lane killed two and **two survived it**. So the
"its tests live in the Docker lane" caveat was half right. These are the other half.

Both survivors guard against a reply a REAL Menhir never sends -- an empty body, or a payload that
is not an object. `tests/remote_sim` talks to an actual server, so it cannot produce either, and no
amount of integration testing will reach them. They need a fake transport, which is the honest
division of labour: the lane proves the client works against Menhir, these prove it behaves when
the thing on the other end is not one.

That matters because the client's URL is operator-supplied. Pointed at a proxy, a load balancer
error page, or a different service entirely, these are the paths that run.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Self

import pytest

from menhir.snapshot.upload_client import SnapshotUploader, SnapshotUploadError


def _uploader() -> SnapshotUploader:
    return SnapshotUploader("https://example.invalid", auth_key="k")


class _FakeResponse:
    """The minimum `urlopen` contract `_call` uses: a context manager with `.read()`."""

    def __init__(self, raw: str) -> None:
        self._raw = raw
        self.status = 200

    def read(self) -> bytes:
        return self._raw.encode("utf-8")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def _reply(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    """Make the client's redirect-denying transport return `raw` as a 200 body.

    The real opener blocks redirects before it can forward the operator bearer key.
    These malformed-response tests replace only that transport seam.
    """
    monkeypatch.setattr(
        "menhir.snapshot.upload_client._open_no_redirect",
        lambda _request, timeout=None: _FakeResponse(raw),
    )


def test_an_empty_body_is_refused_rather_than_read_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 200 with nothing in it.

    A proxy that terminates a connection early, or a service that answers health checks and
    nothing else, produces exactly this. Returning it as a parsed result would make an upload
    appear to progress against a server that said nothing at all.
    """
    uploader = _uploader()
    _reply(monkeypatch, "")

    with pytest.raises(SnapshotUploadError) as excinfo:
        uploader._call("begin_project_snapshot", {})

    assert excinfo.value.code == "sync.server.unreadable_reply"


def test_a_body_that_is_not_json_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """An HTML error page is the common case, and it arrives with a 200 more often than it should."""
    uploader = _uploader()
    _reply(monkeypatch, "<html><body>502 Bad Gateway</body></html>")

    with pytest.raises(SnapshotUploadError) as excinfo:
        uploader._call("begin_project_snapshot", {})

    assert excinfo.value.code == "sync.server.unreadable_reply"


def test_a_payload_that_is_not_an_object_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valid JSON, valid MCP envelope, and the tool's own body is a bare string.

    This is the guard the Docker lane cannot reach: Menhir's tools always render an object. A
    different MCP server, or a future tool that returns text, would land here -- and the client
    must refuse rather than call `.get()` on a string and fail with an AttributeError the caller
    cannot interpret.
    """
    uploader = _uploader()
    envelope = {"result": {"content": [{"text": json.dumps("just a string")}]}}
    _reply(monkeypatch, json.dumps(envelope))

    with pytest.raises(SnapshotUploadError) as excinfo:
        uploader._call("begin_project_snapshot", {})

    assert excinfo.value.code == "sync.server.unreadable_reply"


def test_a_structured_refusal_still_carries_its_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The negative control: these guards must not be swallowing legitimate replies.

    A test that only asserts malformed bodies are refused would also pass if every reply were
    refused, which would break the client entirely while looking like good coverage.
    """
    uploader = _uploader()
    body = {
        "ok": False,
        "error": {"code": "snapshot.upload.not_found", "message": "gone"},
    }
    envelope = {"result": {"content": [{"text": json.dumps(body)}]}}
    _reply(monkeypatch, json.dumps(envelope))

    with pytest.raises(SnapshotUploadError) as excinfo:
        uploader._call("get_project_snapshot_status", {"upload_id": "x"})

    assert excinfo.value.code == "snapshot.upload.not_found"


def test_a_well_formed_reply_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half of the control: a good reply must come back intact."""
    uploader = _uploader()
    body = {"ok": True, "upload_id": "abc", "chunk_bytes": 1024, "total_chunks": 2}
    envelope = {"result": {"content": [{"text": json.dumps(body)}]}}
    _reply(monkeypatch, json.dumps(envelope))

    payload = uploader._call("begin_project_snapshot", {})

    assert payload["upload_id"] == "abc"
    assert payload["chunk_bytes"] == 1024


def test_missing_archive_fails_before_begin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    uploader = _uploader()
    monkeypatch.setattr(uploader, "_call", lambda *_: pytest.fail("unexpected network call"))
    with pytest.raises(SnapshotUploadError) as exc:
        uploader.upload(tmp_path / "missing.zip", project_key="p")
    assert exc.value.code == "sync.source.unreadable"


@pytest.mark.parametrize("abort_fails", [False, True])
def test_read_failure_aborts_partial_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, abort_fails: bool,
) -> None:
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"abcd")
    uploader = _uploader()
    calls = []

    class BrokenReader(io.BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise OSError("private local path")
            return super().read(size)

    def call(tool, args):
        calls.append(tool)
        if tool == "begin_project_snapshot":
            return {"upload_id": "u1", "chunk_bytes": 2, "total_chunks": 2}
        assert args["upload_id"] == "u1"
        if tool == "abort_project_snapshot" and abort_fails:
            raise SnapshotUploadError("sync.transport", "abort unavailable")
        return {"ok": True}

    monkeypatch.setattr(uploader, "_call", call)
    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", lambda *_: BrokenReader(b"abcd"))
        with pytest.raises(SnapshotUploadError) as exc:
            uploader.upload(archive, project_key="p")
    assert exc.value.code == "sync.source.unreadable"
    assert "private local path" not in str(exc.value)
    assert calls == ["begin_project_snapshot", "put_project_snapshot_chunk", "abort_project_snapshot"]
