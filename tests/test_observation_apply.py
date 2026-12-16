"""Tests for menhir.services.observation_apply.apply_observation.

Offline: fakes record every adapter call; no filesystem/git access is exercised
by the implementation itself, and the no-disk test asserts that even a real
tmp dir at root_path is never touched.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from menhir.infrastructure.project_identity_binding import RootBinding
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleIdentityClaim,
    StaleObservation,
    StaleStructureScan,
    StructureNameOwned,
    StructureWritesFrozen,
)
from menhir.services.observation_apply import apply_observation
from menhir.snapshot.observation import ObservationError, encode_observation
from menhir.infrastructure.project_scanner_core import (
    CallEdge,
    CrossProjectRef,
    DirEntry,
    EndpointEntry,
    FileEntry,
    ImportEdge,
    ProjectScanResult,
    SymbolEntry,
    TestEdge,
)


def _fixture_scan() -> ProjectScanResult:
    return ProjectScanResult(
        name="proj",
        root_path="/srv/proj",
        stack="python",
        description="desc",
        directories=[DirEntry("pkg", "")],
        files=[
            FileEntry(
                "pkg/mod.py",
                "file",
                "",
                False,
                1.0,
                "",
                "",
            )
        ],
        dependencies=["pkg"],
        imports=[ImportEdge("pkg/mod.py", "pkg/mod.py")],
        test_edges=[TestEdge("pkg/mod.py", "pkg/mod.py")],
        endpoints=[EndpointEntry("GET /x", "pkg/mod.py", "http_route")],
        cross_project_refs=[CrossProjectRef("other", "http", "evidence")],
        scan_fingerprint="fp-1",
        indexed_commit="a" * 40,
        indexed_repository="https://example.com/repo.git",
        indexed_dirty=False,
        files_discovered=1,
        files_eligible=1,
        files_indexed=1,
        symbols=[SymbolEntry("pkg/mod.py", "f", "function", 1, "", "", "", "")],
        truncated_symbol_files=[],
        call_edges=[CallEdge("pkg/mod.py::f", "pkg/mod.py::f")],
        import_sources_unread=[],
        nested_repos=[],
        omitted_files=0,
    )


def _observation() -> dict:
    payload = encode_observation(_fixture_scan())
    import json

    return json.loads(payload)

class _FakeBackend:
    def __init__(self, *, hosted: bool = True, bound: RootBinding | None = None) -> None:
        self.hosted = hosted
        self.bound = bound
        self.lookup_calls: list[tuple[str, str | None]] = []
        self.bind_calls: list[dict[str, object]] = []
        self.begin_calls: list[IdentityClaim] = []
        self.fingerprint_calls: list[tuple[str, str | None]] = []
        self.refresh_calls: list[dict[str, object]] = []
        self.write_calls: list[dict[str, object]] = []
        self.fingerprint_value: str | None = None
        self.scan_generation_value: int = 5
        self.write_result = {"entities": 3, "edges": 2}

    def hosted_repositories(self):
        class _Registry:
            def __init__(self, hosted: bool) -> None:
                self.hosted = hosted

            def is_hosted(self, key: str) -> bool:
                return self.hosted

        return _Registry(self.hosted)

    def lookup_project_root_binding(self, root_path: str, host: str | None = None):
        self.lookup_calls.append((root_path, host))
        return self.bound

    def project_identity_bindings(self):
        class _Bindings:
            def __init__(self, backend: _FakeBackend) -> None:
                self._backend = backend

            def bind_project_identity(self, *, project_id, root_path, rebind, repository, host, resolve_conflict=False):
                self._backend.bind_calls.append(
                    {
                        "project_id": project_id,
                        "root_path": root_path,
                        "rebind": rebind,
                        "resolve_conflict": resolve_conflict,
                        "repository": repository,
                        "host": host,
                    }
                )
                return SimpleNamespace(
                    project_id=project_id,
                    canonical_root_path=root_path,
                    state="bound",
                    claim_generation=7,
                )

        return _Bindings(self)

    def begin_structure_scan(self, claim: IdentityClaim) -> int:
        self.begin_calls.append(claim)
        return self.scan_generation_value

    def get_scan_fingerprint(self, name: str, *, project_id: str | None = None) -> str | None:
        self.fingerprint_calls.append((name, project_id))
        return self.fingerprint_value

    def refresh_indexed_binding(
        self,
        name: str,
        fingerprint: str,
        commit: str,
        repository: str,
        dirty: bool,
        *,
        claim: IdentityClaim,
        scan_generation: int,
        observation_at: int | None = None,
        attribution: object = None,
    ) -> None:
        self.refresh_calls.append(
            {
                "name": name,
                "fingerprint": fingerprint,
                "commit": commit,
                "repository": repository,
                "dirty": dirty,
                "claim": claim,
                "scan_generation": scan_generation,
                "observation_at": observation_at,
                "attribution": attribution,
            }
        )

    def write_project_structure(
        self,
        scan: ProjectScanResult,
        session_id: str,
        user_id: str,
        *,
        host: str | None = None,
        observation_at: int | None = None,
        attribution: object = None,
    ) -> dict[str, int]:
        self.write_calls.append(
            {
                "scan": scan,
                "session_id": session_id,
                "user_id": user_id,
                "host": host,
                "observation_at": observation_at,
                "attribution": attribution,
            }
        )
        return self.write_result


class _FakeAdapter:
    """Adapter surface used by apply_observation, delegating to _FakeBackend."""

    def __init__(self, backend: _FakeBackend) -> None:
        self.backend = backend

    def begin_structure_scan(self, claim: IdentityClaim) -> int:
        return self.backend.begin_structure_scan(claim)

    def get_scan_fingerprint(self, name: str, *, project_id: str | None = None) -> str | None:
        return self.backend.get_scan_fingerprint(name, project_id=project_id)

    def refresh_indexed_binding(
        self,
        name: str,
        fingerprint: str,
        commit: str,
        repository: str,
        dirty: bool,
        *,
        claim: IdentityClaim,
        scan_generation: int,
        observation_at: int | None = None,
        attribution: object = None,
    ) -> None:
        return self.backend.refresh_indexed_binding(
            name,
            fingerprint,
            commit,
            repository,
            dirty,
            claim=claim,
            scan_generation=scan_generation,
            observation_at=observation_at,
            attribution=attribution,
        )

    def write_project_structure(
        self,
        scan: ProjectScanResult,
        session_id: str,
        user_id: str,
        *,
        host: str | None = None,
        observation_at: int | None = None,
        attribution: object = None,
    ) -> dict[str, int]:
        return self.backend.write_project_structure(
            scan,
            session_id,
            user_id,
            host=host,
            observation_at=observation_at,
            attribution=attribution,
        )


def _adapter(
    *, hosted: bool = True, bound: RootBinding | None = None
) -> tuple[_FakeAdapter, _FakeBackend]:
    backend = _FakeBackend(hosted=hosted, bound=bound)
    return _FakeAdapter(backend), backend


def test_written_path_records_host_and_observation_at():
    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)

    result = apply_observation(
        adapter,
        observation,
        host_label="laptop",
        root_path="/srv/proj",
        name="proj",
        scan_started_at=1234567890,
        principal="alice",
        upload_id="up-1",
    )

    assert result["applied"] is True
    assert result["applied"] is True
    assert result["outcome"] == "written"
    assert result["project_id"] == backend.bind_calls[0]["project_id"]
    assert result["scan_generation"] == 5
    assert result["counts"] == {"entities": 3, "edges": 2}

    claim = backend.begin_calls[0]
    assert claim.project_id == backend.bind_calls[0]["project_id"]
    assert claim.generation == 7
    assert claim.host == "remote:laptop"
    assert backend.fingerprint_calls == [("proj", backend.bind_calls[0]["project_id"])]
    assert len(backend.write_calls) == 1
    call = backend.write_calls[0]
    assert call["session_id"] == "observation:up-1"
    assert call["user_id"] == "alice"
    assert call["host"] == "remote:laptop"
    assert call["observation_at"] == 1234567890
    assert call["scan"].project_id == backend.bind_calls[0]["project_id"]
    assert call["scan"].identity_generation == 7
    assert call["scan"].scan_generation == 5


def test_same_fingerprint_refreshes_and_skips():
    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)
    backend.fingerprint_value = _fixture_scan().scan_fingerprint

    result = apply_observation(
        adapter,
        observation,
        host_label="laptop",
        root_path="/srv/proj",
        name="proj",
        scan_started_at=999,
        principal="alice",
        upload_id="up-2",
    )

    assert result["applied"] is True
    assert result["outcome"] == "skipped"
    assert result["counts"] == {}
    assert backend.write_calls == []
    assert len(backend.refresh_calls) == 1
    refresh = backend.refresh_calls[0]
    assert refresh["name"] == "proj"
    assert refresh["fingerprint"] == _fixture_scan().scan_fingerprint
    assert refresh["commit"] == _fixture_scan().indexed_commit
    assert refresh["repository"] == _fixture_scan().indexed_repository
    assert refresh["dirty"] == _fixture_scan().indexed_dirty
    assert refresh["claim"] is backend.begin_calls[0]
    assert refresh["claim"].project_id == backend.bind_calls[0]["project_id"]
    assert refresh["claim"].generation == 7
    assert refresh["scan_generation"] == 5
    assert refresh["observation_at"] == 999


def test_unhosted_repository_refused_no_scan_or_write():
    observation = _observation()
    adapter, backend = _adapter(hosted=False, bound=None)

    result = apply_observation(
        adapter,
        observation,
        host_label="laptop",
        root_path="/srv/proj",
        name="proj",
        scan_started_at=1,
        principal="alice",
        upload_id="up-3",
    )

    assert result["applied"] is False
    assert result["code"] == "observation.unhosted"
    assert backend.begin_calls == []
    assert backend.write_calls == []
    assert backend.refresh_calls == []


def test_stale_observation_before_stale_structure_scan():
    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)

    def raise_stale(*args, **kwargs):
        raise StaleObservation("older than last applied")

    adapter.begin_structure_scan = raise_stale

    result = apply_observation(
        adapter,
        observation,
        host_label="laptop",
        root_path="/srv/proj",
        name="proj",
        scan_started_at=1,
        principal="alice",
        upload_id="up-4",
    )

    assert result["applied"] is False
    assert result["code"] == "observation.stale_order"

def test_structure_name_owned():
    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)

    def raise_owned(*args, **kwargs):
        raise StructureNameOwned("name taken")

    adapter.begin_structure_scan = raise_owned

    result = apply_observation(
        adapter,
        observation,
        host_label="laptop",
        root_path="/srv/proj",
        name="proj",
        scan_started_at=1,
        principal="alice",
        upload_id="up-5",
    )

    assert result["applied"] is False
    assert result["code"] == "observation.name_owned"
def test_structure_name_conflict_is_a_stable_refusal_not_internal():
    from menhir.infrastructure.structure_write_fence import StructureNameConflict

    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)

    def refuse(*args, **kwargs):
        raise StructureNameConflict("already indexed as 'proj'; renaming is not supported")

    adapter.write_project_structure = refuse

    result = apply_observation(adapter, observation, **_apply_kwargs("up-nc"))

    assert result["applied"] is False
    assert result["code"] == "observation.name_conflict"
    assert "renaming is not supported" in result["message"]
    assert result["attempts"] == 1
    assert len(backend.begin_calls) == 1


def test_stale_structure_scan_and_stale_identity_claim():
    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)

    for exc in (StaleStructureScan("stale scan"), StaleIdentityClaim("stale claim")):
        backend.begin_calls.clear()
        backend.write_calls.clear()

        def raise_exc(*args, _exc=exc, **kwargs):
            raise _exc

        adapter.begin_structure_scan = raise_exc
        result = apply_observation(
            adapter,
            observation,
            host_label="laptop",
            root_path="/srv/proj",
            name="proj",
            scan_started_at=1,
            principal="alice",
            upload_id="up-6",
        )
        assert result["applied"] is False
        assert result["code"] == "observation.stale_scan"
        assert result["attempts"] == 3


def _apply_kwargs(upload_id: str) -> dict:
    return {
        "host_label": "laptop",
        "root_path": "/srv/proj",
        "name": "proj",
        "scan_started_at": 77,
        "principal": "alice",
        "upload_id": upload_id,
    }


def test_superseded_generation_is_retried_then_written():
    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)
    real_write = adapter.write_project_structure
    calls = {"n": 0}

    def flaky_write(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise StaleStructureScan("generation superseded")
        return real_write(*args, **kwargs)

    adapter.write_project_structure = flaky_write

    result = apply_observation(adapter, observation, **_apply_kwargs("up-r1"))

    assert result["applied"] is True
    assert result["outcome"] == "written"
    assert result["attempts"] == 2
    assert len(backend.begin_calls) == 2
    assert backend.write_calls[-1]["observation_at"] == 77


def test_three_supersessions_end_as_stale_scan():
    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)

    def always_superseded(*args, **kwargs):
        raise StaleStructureScan("generation superseded")

    adapter.write_project_structure = always_superseded

    result = apply_observation(adapter, observation, **_apply_kwargs("up-r2"))

    assert result["applied"] is False
    assert result["code"] == "observation.stale_scan"
    assert result["attempts"] == 3
    assert len(backend.begin_calls) == 3


def test_stale_observation_and_name_owned_are_not_retried():
    for exc, code in (
        (StaleObservation("older than last applied"), "observation.stale_order"),
        (StructureNameOwned("name taken"), "observation.name_owned"),
    ):
        observation = _observation()
        adapter, backend = _adapter(hosted=True, bound=None)

        def refuse(*args, _exc=exc, **kwargs):
            raise _exc

        adapter.write_project_structure = refuse

        result = apply_observation(adapter, observation, **_apply_kwargs("up-r3"))

        assert result["code"] == code
        assert result["attempts"] == 1
        assert len(backend.begin_calls) == 1


def test_structure_writes_frozen():
    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)

    def raise_frozen(*args, **kwargs):
        raise StructureWritesFrozen("frozen")

    adapter.write_project_structure = raise_frozen

    result = apply_observation(
        adapter,
        observation,
        host_label="laptop",
        root_path="/srv/proj",
        name="proj",
        scan_started_at=1,
        principal="alice",
        upload_id="up-7",
    )

    assert result["applied"] is False
    assert result["code"] == "observation.frozen"


def test_observation_error_and_value_error_invalid():
    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)

    for exc in (ObservationError("observation.invalid"), ValueError("bad")):
        backend.begin_calls.clear()
        backend.write_calls.clear()

        def raise_exc(*args, _exc=exc, **kwargs):
            raise _exc

        adapter.begin_structure_scan = raise_exc
        result = apply_observation(
            adapter,
            observation,
            host_label="laptop",
            root_path="/srv/proj",
            name="proj",
            scan_started_at=1,
            principal="alice",
            upload_id="up-8",
        )
        assert result["applied"] is False
        assert result["code"] == "observation.invalid"


def test_no_disk_touches_nothing(tmp_path, monkeypatch):
    """apply_observation never reads root_path, even when it names a real dir."""
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n")

    observation = _observation()
    adapter, backend = _adapter(hosted=True, bound=None)

    def boom(*args, **kwargs):
        raise AssertionError("apply_observation touched the filesystem or ran a process")

    with monkeypatch.context() as m:
        m.setattr(Path, "stat", boom)
        m.setattr("menhir.infrastructure.git_binding.read_origin", boom, raising=False)
        m.setattr("menhir.services.project_identity_service.read_origin", boom, raising=False)
        m.setattr("menhir.services.project_identity_service.read_identity", boom, raising=False)
        m.setattr("menhir.infrastructure.project_identity_binding.classify_root", boom, raising=False)
        m.setattr("menhir.infrastructure.project_identity_binding.read_origin", boom, raising=False)
        m.setattr("menhir.infrastructure.project_identity_binding.root_key_for", boom, raising=False)
        m.setattr("menhir.infrastructure.project_identity_binding.binding_host", boom, raising=False)
        m.setattr("menhir.infrastructure.hosted_repository_registry.is_hosted", boom, raising=False)
        m.setattr("menhir.infrastructure.project_scanner.ProjectScanner.scan", boom, raising=False)
        m.setattr("menhir.infrastructure.project_scanner.ProjectScanner", boom, raising=False)

        result = apply_observation(
            adapter,
            observation,
            host_label="laptop",
            root_path=str(root),
            name="proj",
            scan_started_at=1,
            principal="alice",
            upload_id="up-9",
        )

    assert result["applied"] is True
    assert result["outcome"] == "written"
