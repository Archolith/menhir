"""Observation clients negotiate explicitly and cannot fall back to archive tools."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.project_scanner import ProjectScanResult
from menhir.snapshot.observation import encode_observation, observation_contract
from menhir.snapshot.protocol import PROVISIONAL_LIMITS, chunk_count, sha256_hex
from menhir.snapshot.upload_client import (
    ObservationUploader,
    SnapshotUploader,
    SnapshotUploadError,
)


class _Peer:
    def __init__(self, **plan: Any) -> None:
        self.plan = plan
        self.calls: list[str] = []
        self.received = bytearray()
        self.final = "VALIDATED"

    def __call__(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(tool)
        if tool == "begin_project_observation":
            contract = observation_contract()
            assert args["schema"] == contract["schema"]
            assert args["scanner"] == contract["scanner"]
            assert args["policy"] == contract["policy"]
            assert args["languages"] == contract["languages"]
            assert args["project_key"] == "project-1"
            return {
                "upload_id": "opaque",
                "observation_schema": 1,
                "chunk_bytes": 64,
                "total_chunks": chunk_count(args["declared_bytes"], 64),
                **self.plan,
            }
        assert args["upload_id"] == "opaque"
        if tool == "put_project_observation_chunk":
            packet = base64.b64decode(args["data_b64"], validate=True)
            assert args["index"] * 64 == len(self.received)
            assert args["declared_len"] == len(packet) <= 64
            assert args["digest"] == sha256_hex(packet)
            self.received.extend(packet)
            return {"ok": True}
        if tool == "get_project_observation_status":
            return {"state": self.final}
        assert tool == "abort_project_observation"
        return {"ok": True}


def _client(monkeypatch: pytest.MonkeyPatch, peer: _Peer) -> ObservationUploader:
    client = ObservationUploader("https://example.invalid", auth_key="test")
    monkeypatch.setattr(client, "_call", peer)
    return client


def _payload() -> bytes:
    return encode_observation(
        ProjectScanResult("name", "/private", "unknown", "secret")
    )


def test_exact_preview_arrives_in_negotiated_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = _Peer()
    outcome = _client(monkeypatch, peer).upload_bytes(
        _payload(), project_key="project-1"
    )
    assert peer.received == _payload()
    assert outcome.bytes_sent == len(peer.received)
    assert outcome.state == "VALIDATED"
    assert outcome.chunk_bytes == 64
    assert outcome.total_chunks == outcome.sent_chunks > 1
    assert peer.calls[-1] == "get_project_observation_status"


@pytest.mark.parametrize("schema", [None, True, 2, "1"])
def test_incompatible_peer_receives_no_records(
    monkeypatch: pytest.MonkeyPatch, schema: object
) -> None:
    peer = _Peer(observation_schema=schema)
    with pytest.raises(SnapshotUploadError) as refused:
        _client(monkeypatch, peer).upload_bytes(_payload(), project_key="project-1")
    assert refused.value.code == "sync.observation.incompatible"
    assert peer.calls == ["begin_project_observation"]


@pytest.mark.parametrize(
    "plan",
    [
        {"chunk_bytes": True},
        {"chunk_bytes": PROVISIONAL_LIMITS.max_chunk_bytes + 1, "total_chunks": 1},
        {"total_chunks": 0},
        {"total_chunks": "0"},
    ],
)
def test_invalid_chunk_plan_releases_slot(
    monkeypatch: pytest.MonkeyPatch, plan: dict[str, Any]
) -> None:
    peer = _Peer(**plan)
    with pytest.raises(SnapshotUploadError) as refused:
        _client(monkeypatch, peer).upload_bytes(_payload(), project_key="project-1")
    assert refused.value.code == "sync.server.unreadable_reply"
    assert peer.calls == ["begin_project_observation", "abort_project_observation"]


def test_sealed_is_not_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    peer = _Peer()
    peer.final = "SEALED"
    with pytest.raises(SnapshotUploadError) as refused:
        _client(monkeypatch, peer).upload_bytes(_payload(), project_key="project-1")
    assert refused.value.code == "sync.observation.unvalidated"
    assert peer.calls[-1] == "abort_project_observation"


def test_no_source_or_local_path_can_be_submitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = _Peer()
    client = _client(monkeypatch, peer)
    with pytest.raises(SnapshotUploadError):
        client.upload_bytes(b"PK\x03\x04source", project_key="project-1")
    with pytest.raises(SnapshotUploadError):
        client.upload_bytes(_payload(), project_key="/private/project")
    assert peer.calls == []


def test_legacy_upload_stays_on_archive_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "example.zip"
    archive.write_bytes(b"archive")
    client = SnapshotUploader("https://example.invalid", auth_key="test")
    calls: list[str] = []

    def peer(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        calls.append(tool)
        if tool == "begin_project_snapshot":
            assert "schema" not in args
            return {"upload_id": "archive", "chunk_bytes": 4, "total_chunks": 2}
        return {"state": "SEALED"}

    monkeypatch.setattr(client, "_call", peer)
    result = client.upload(archive, project_key="archive")
    assert result.state == "SEALED"
    assert result.bytes_sent == 7
    assert calls == [
        "begin_project_snapshot",
        "put_project_snapshot_chunk",
        "put_project_snapshot_chunk",
        "get_project_snapshot_status",
    ]


def test_reject_excessive_chunk_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("menhir.snapshot.observation.MAX_OBSERVATION_CHUNKS", 1)
    peer = _Peer()
    with pytest.raises(SnapshotUploadError) as refused:
        _client(monkeypatch, peer).upload_bytes(_payload(), project_key="project-1")
    assert refused.value.code == "sync.server.unreadable_reply"
    assert peer.calls == ["begin_project_observation", "abort_project_observation"]


@pytest.mark.parametrize("raw", [b"null", b"[]", b"\xff", b'{"error":true}'])
def test_malformed_rpc_is_a_transport_failure(
    monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    from io import BytesIO

    client = ObservationUploader("https://example.invalid", auth_key="test")
    monkeypatch.setattr(
        "menhir.snapshot.upload_client._open_no_redirect",
        lambda request, timeout: BytesIO(raw),
    )
    with pytest.raises(SnapshotUploadError):
        client.upload_bytes(_payload(), project_key="project-1")
