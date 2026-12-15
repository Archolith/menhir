"""P4 write attribution on the real engines: the SET rides the publication CAS statement.

Neo4j and FalkorDBLite. A write records who published (by, source, auth, at) on the
``:ProjectIdentity`` in the same statement as the publication check, so a refused write -- stale
observation order or a name owned by another identity -- leaves the previous attribution as it was.

Run with ``pytest --run-online``; locally these skip.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.structure_write_fence import (
    WriteAttribution,
    StaleObservation,
    StructureNameOwned,
)
from menhir.services.observation_apply import apply_observation
from tests.infrastructure.test_p3b_observation_order import (
    _NAME,
    _NEWER,
    _OLDER,
    _ROOT,
    _neo4j_adapter,
    _observation,
    _patch_hosted,
    _remote_claim,
    _scan,
    falkor_repo,  # noqa: F401  (fixture re-export)
)

pytestmark = pytest.mark.online


def _identity_attribution(repo: Any, project_id: str) -> dict[str, Any] | None:
    rows = repo.execute(
        "MATCH (p:ProjectIdentity {project_id: $id}) RETURN p.last_write_by AS by, "
        "p.last_write_source AS source, p.last_write_auth AS auth, p.last_write_at AS at",
        {"id": project_id},
    )
    if not rows or rows[0].get("by") is None:
        return None
    return dict(rows[0])


def _apply(adapter, observed_at: int, upload_id: str, principal: str, auth: str, fp: str, path: str):
    return apply_observation(
        adapter,
        _observation(fp, path),
        host_label="laptop",
        root_path=_ROOT,
        name=_NAME,
        scan_started_at=observed_at,
        principal=principal,
        upload_id=upload_id,
        write_auth=auth,
    )


def _remote_apply_records_attribution(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)
    assert _identity_attribution(repo, claim.project_id) is None

    result = _apply(adapter, _NEWER, "up-new", "alice", "verified", "fp-new", "src/new.py")
    assert result["applied"] is True, result

    stored = _identity_attribution(repo, claim.project_id)
    assert stored is not None
    assert (stored["by"], stored["source"], stored["auth"]) == ("alice", "observation:up-new", "verified")
    assert int(stored["at"]) > 0, "last_write_at is server time"

    rows = [r for r in adapter.list_structure_projects() if r.get("name") == _NAME]
    assert rows, adapter.list_structure_projects()
    listed = rows[0]["last_write"]
    assert (listed["by"], listed["source"], listed["auth"]) == ("alice", "observation:up-new", "verified")
    assert int(listed["at"]) == int(stored["at"])


def _refused_writes_leave_attribution_unchanged(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)
    first = _apply(adapter, _NEWER, "up-new", "alice", "verified", "fp-new", "src/new.py")
    assert first["applied"] is True, first
    before = _identity_attribution(repo, claim.project_id)

    # Stale order: refused by the observation gate.
    stale = _apply(adapter, _OLDER, "up-old", "mallory", "self_declared", "fp-old", "src/old.py")
    assert stale["applied"] is False and stale["code"] == "observation.stale_order", stale
    assert _identity_attribution(repo, claim.project_id) == before

    # The same refusal one layer down, with the attribution that would have been recorded.
    token = adapter.begin_structure_scan(claim)
    with pytest.raises(StaleObservation):
        adapter.backend.write_project_structure(
            _scan("fp-old2", "src/old2.py", claim, token), "s", "u",
            host=claim.host, observation_at=_OLDER,
            attribution=WriteAttribution(by="mallory", source="observation:x", auth="self_declared"),
        )
    assert _identity_attribution(repo, claim.project_id) == before

    # Name owned by another bound identity: a second checkout of the same name is refused.
    other = adapter_other_claim(adapter)
    other_token = adapter.begin_structure_scan(other)
    other_scan = _scan("fp-other", "src/other.py", other, other_token)
    other_scan.root_path = "/srv/other-checkout"
    with pytest.raises(StructureNameOwned):
        adapter.backend.write_project_structure(
            other_scan, "s", "u",
            host=other.host, observation_at=_NEWER + 1,
            attribution=WriteAttribution(by="mallory", source="observation:y", auth="self_declared"),
        )
    assert _identity_attribution(repo, claim.project_id) == before
    assert _identity_attribution(repo, other.project_id) is None


def adapter_other_claim(adapter):
    from menhir.services.project_identity_service import settle_remote_checkout

    return settle_remote_checkout(
        adapter, host_label="desktop", root_path="/srv/other-checkout",
        repository="https://example.com/menhir.git",
    )


def _a_later_accepted_write_overwrites_attribution(repo, adapter, monkeypatch):
    _patch_hosted(monkeypatch)
    claim = _remote_claim(adapter)
    _apply(adapter, _OLDER, "up-1", "alice", "verified", "fp-1", "src/a.py")
    _apply(adapter, _NEWER, "up-2", "bob", "self_declared", "fp-2", "src/b.py")

    stored = _identity_attribution(repo, claim.project_id)
    assert (stored["by"], stored["source"], stored["auth"]) == ("bob", "observation:up-2", "self_declared")


@pytest.mark.online
def test_remote_apply_records_attribution_neo4j(test_neo4j_repo, monkeypatch):
    _remote_apply_records_attribution(test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch)


@pytest.mark.online
def test_remote_apply_records_attribution_falkor(falkor_repo, monkeypatch):  # noqa: F811
    _remote_apply_records_attribution(falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch)


@pytest.mark.online
def test_refused_writes_leave_attribution_unchanged_neo4j(test_neo4j_repo, monkeypatch):
    _refused_writes_leave_attribution_unchanged(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


@pytest.mark.online
def test_refused_writes_leave_attribution_unchanged_falkor(falkor_repo, monkeypatch):  # noqa: F811
    _refused_writes_leave_attribution_unchanged(
        falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch
    )


@pytest.mark.online
def test_later_accepted_write_overwrites_attribution_neo4j(test_neo4j_repo, monkeypatch):
    _a_later_accepted_write_overwrites_attribution(
        test_neo4j_repo, _neo4j_adapter(test_neo4j_repo), monkeypatch
    )


@pytest.mark.online
def test_later_accepted_write_overwrites_attribution_falkor(falkor_repo, monkeypatch):  # noqa: F811
    _a_later_accepted_write_overwrites_attribution(
        falkor_repo, MemoryGraphAdapter(falkor_repo), monkeypatch
    )
