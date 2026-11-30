"""Stage 1 pre-enablement gate for noticing promotion (P2), against a real Neo4j.

Three properties, proven with the REAL ingest service (``IngestIntakeMixin.queue_episode_for_enrichment``
through ``RuntimeProviderDataOpsMixin.queue_episode``, ``store_only=True``, ``role="system"``) and the
real graph; only the SQLite sidecar is a per-test temp file:

1. Crash-safe, idempotent re-promotion: a notice left in PROMOTING (crash before ingest, or crash
   after ingest but before the episode uuid was recorded) re-promotes to exactly ONE episode.
2. Namespace erasure removes every promoted notice episode in that namespace and only that one.
3. A namespace-pinned caller cannot read another namespace's (or ``agent-experience``'s) promoted
   notices; unpinned and same-namespace reads see their own.

Run with: pytest tests/test_noticing_promotion_online.py --run-online -q
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.core.backend_runtime_data_ops import RuntimeProviderDataOpsMixin
from menhir.core.request_context import bind_request_session, reset_request_session
from menhir.domain.ingest import episode_ingest_key
from menhir.domain.namespace import normalize_namespace
from menhir.domain.noticing import Notice
from menhir.domain.session import new_session
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.noticing_store import (
    initialize_noticing_schema,
    persist_noticing_rebuild,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.ingest_intake import IngestIntakeMixin
from menhir.services import noticing_promotion
from menhir.services.noticing_promotion import (
    DEPLOYMENT_EXPERIENCE_NAMESPACE,
    promote_open_notices_async,
)

pytestmark = pytest.mark.online

PIN_CLIENT = "noticingpinned"
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
ONSET = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)


def _id() -> str:
    return uuid.uuid4().hex[:16]


def _notice(notice_id: str, namespace: str, *, subject: str = "ci/menhir/tests/lint") -> Notice:
    return Notice(
        notice_id=notice_id,
        kind="shift_up",
        subject=subject,
        signal="duration_ms",
        namespace=namespace,
        detector="shift",
        onset_at=ONSET,
        noticed_at=ONSET,
        observed={"median": 15000.0, "n": 5},
        expected={"median": 8000.0, "spread": 1482.6},
        evidence=[("ci_runs", "100:200")],
    )


class _Rig:
    """Real graph + real ingest + real erasure coordinator + a temp noticing sidecar."""

    def __init__(self, repo: Any, tmp_path: Path) -> None:
        self.repo = repo
        self.tag = uuid.uuid4().hex[:8]
        self.db = tmp_path / "noticing.db"
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        telemetry_db = tmp_path / "erasure.db"
        McpTelemetryStore(db_path=telemetry_db)._ensure_ready()
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=GraphOperationsJournal(db_path=telemetry_db),
            subjects=ErasureSubjectStore(db_path=telemetry_db),
        )
        adapter = self.adapter

        class _Intake(IngestIntakeMixin):
            graph_adapter = adapter
            _enrichment_enabled = False  # episodes stay durable PENDING; no worker, no LLM

        intake = _Intake()
        coord = self.coord

        class _Runtime(RuntimeProviderDataOpsMixin):
            def __init__(self) -> None:
                self.built = SimpleNamespace(graph_adapter=adapter, ingest_service=intake)
                self._erasure_coordinator = coord

            async def _off_loop(self, fn, *args, **kwargs):
                return fn(*args, **kwargs)

        self.runtime = _Runtime()
        self.notice_ids: list[str] = []
        self.namespaces: list[str] = []
        self.extra_uuids: list[str] = []

    def ns(self, label: str) -> str:
        name = f"notice-{label}-{self.tag}"
        self.namespaces.append(name)
        return name

    def seed(self, *notices: Notice) -> None:
        self.notice_ids.extend(n.notice_id for n in notices)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            initialize_noticing_schema(conn)
            persist_noticing_rebuild(conn, baselines=[], states=[], notices=list(notices))

    def row(self, notice_id: str) -> dict[str, Any]:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            r = conn.execute(
                "SELECT state, promoted_episode_uuid, promotion_namespace "
                "FROM noticing_notices WHERE notice_id = ?",
                (notice_id,),
            ).fetchone()
        assert r is not None, f"notice {notice_id} not in sidecar"
        return dict(r)

    def force_state(self, notice_id: str, state: str, episode_uuid: str | None) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute(
                "UPDATE noticing_notices SET state = ?, promoted_episode_uuid = ?, promoted_at = NULL "
                "WHERE notice_id = ?",
                (state, episode_uuid, notice_id),
            )
            conn.commit()

    def episodes(self, notice_id: str) -> list[dict[str, Any]]:
        """Every episode carrying this notice, found by CONTENT so a missing/changed idempotency
        key (which would let a duplicate through) cannot hide a duplicate."""
        return self.repo.execute(
            "MATCH (e:Episodic) WHERE e.content CONTAINS $needle "
            "RETURN e.uuid AS uuid, e.namespace AS namespace, e.ingest_key AS ingest_key, "
            "e.extraction_mode AS extraction_mode, e.turn_role AS role",
            params={"needle": f"[notice_id={notice_id}]"},
        )

    def episodes_by_key(self, notice_id: str, namespace: str) -> int:
        key = episode_ingest_key(f"notice:{notice_id}", normalize_namespace(namespace))
        rows = self.repo.execute(
            "MATCH (e:Episodic {ingest_key: $k}) RETURN count(e) AS n", params={"k": key}
        )
        return int(rows[0]["n"])

    def promote(self, queue_episode=None) -> dict[str, int]:
        return asyncio.run(
            promote_open_notices_async(
                self.db,
                queue_episode=queue_episode or self.runtime.queue_episode,
                allowed_sources=("ci",),
                allowed_detectors=("shift",),
                now=NOW,
            )
        )

    def cleanup(self) -> None:
        for nid in self.notice_ids:
            self.repo.execute(
                "MATCH (e:Episodic) WHERE e.content CONTAINS $needle DETACH DELETE e",
                params={"needle": f"[notice_id={nid}]"},
            )
        if self.namespaces:
            self.repo.execute(
                "MATCH (n) WHERE n.namespace IN $ns OR n.group_id IN $ns "
                "OR n.namespace_key IN $ns DETACH DELETE n",
                params={"ns": self.namespaces},
            )


@pytest.fixture
def rig(test_neo4j_repo, tmp_path):
    r = _Rig(test_neo4j_repo, tmp_path)
    try:
        yield r
    finally:
        r.cleanup()


# ---------------------------------------------------------------- property 1: crash-safe idempotency
def test_crash_after_ingest_before_uuid_recorded_repromotes_to_one_episode(rig: _Rig) -> None:
    """The ingest committed, then the process died before the episode uuid reached the sidecar.

    Would fail if noticing_promotion.py:646 (``idempotency_key=f"notice:{notice_id}"``) is dropped or
    made non-deterministic (the re-run would mint a second episode), or if the PROMOTING retry stops
    reusing the stored ``promotion_namespace`` (noticing_promotion.py:400-401: a different namespace
    gives a different namespace-scoped key, hence a second episode).
    """
    ns = rig.ns("crash-after")
    nid = _id()
    rig.seed(_notice(nid, ns))

    async def ingest_then_crash(*args, **kwargs):
        await rig.runtime.queue_episode(*args, **kwargs)
        raise RuntimeError("simulated crash after ingest, before the ack was recorded")

    first = rig.promote(ingest_then_crash)
    assert first["promoted"] == 0, first
    row = rig.row(nid)
    assert row["state"] == "PROMOTING" and row["promoted_episode_uuid"] is None, row
    after_crash = rig.episodes(nid)
    assert len(after_crash) == 1, "precondition: the crashed pass really did ingest once"
    assert after_crash[0]["namespace"] == ns
    assert after_crash[0]["extraction_mode"] is not None, "promotion must ingest store_only"

    second = rig.promote()
    assert second["promoted"] == 1, second

    episodes = rig.episodes(nid)
    assert len(episodes) == 1, f"re-promotion minted a duplicate episode: {episodes}"
    assert rig.episodes_by_key(nid, ns) == 1
    row = rig.row(nid)
    assert row["state"] == "PROMOTED"
    assert row["promoted_episode_uuid"] == after_crash[0]["uuid"] == episodes[0]["uuid"]
    assert episodes[0]["role"] == "system"


def test_crash_before_ingest_repromotes_to_exactly_one_episode(rig: _Rig) -> None:
    """The notice was claimed OPEN->PROMOTING and the process died before any ingest.

    Would fail if the PROMOTING row is not picked up again (noticing_promotion.py:296
    ``state IN ('OPEN', 'PROMOTING')``) or the retry ingests without the idempotency key.
    """
    ns = rig.ns("crash-before")
    nid = _id()
    rig.seed(_notice(nid, ns))

    # Real claim step of the pass, then "crash": no ingest, no finish.
    with contextlib.closing(sqlite3.connect(rig.db)) as conn:
        conn.row_factory = sqlite3.Row
        item = noticing_promotion._load_candidates(conn)[0]
        plan = noticing_promotion._prepare_notice(
            conn, item, src_allow={"ci"}, det_allow={"shift"}
        )
    assert plan["action"] == "ingest" and plan["namespace"] == ns
    row = rig.row(nid)
    assert row["state"] == "PROMOTING" and row["promotion_namespace"] == ns, row
    assert rig.episodes(nid) == []

    result = rig.promote()
    assert result["promoted"] == 1, result
    episodes = rig.episodes(nid)
    assert len(episodes) == 1, episodes
    assert rig.episodes_by_key(nid, ns) == 1
    row = rig.row(nid)
    assert row["state"] == "PROMOTED" and row["promoted_episode_uuid"] == episodes[0]["uuid"]


def test_promoting_twice_and_replaying_a_lost_ack_create_no_second_episode(rig: _Rig) -> None:
    """A PROMOTED notice is not re-promoted; and even if the PROMOTED write is lost (row forced back
    to PROMOTING with no uuid) the idempotent replay returns the SAME episode.

    Would fail if the key is dropped (noticing_promotion.py:646) or the replay's episode id stops
    being extracted/stored (``_extract_accepted_episode_id`` / ``_finish_notice``).
    """
    ns = rig.ns("twice")
    nid = _id()
    rig.seed(_notice(nid, ns))

    assert rig.promote()["promoted"] == 1
    original = rig.row(nid)
    assert original["state"] == "PROMOTED"
    [episode] = rig.episodes(nid)
    assert original["promoted_episode_uuid"] == episode["uuid"]

    again = rig.promote()
    assert again == {"promoted": 0, "skipped": 0, "failed": 0}, again
    assert [e["uuid"] for e in rig.episodes(nid)] == [episode["uuid"]]
    assert rig.row(nid) == original

    # Lost-ack replay: the graph has the episode, the sidecar forgot.
    rig.force_state(nid, "PROMOTING", None)
    replay = rig.promote()
    assert replay["promoted"] == 1, replay
    assert [e["uuid"] for e in rig.episodes(nid)] == [episode["uuid"]], "replay minted a new episode"
    assert rig.episodes_by_key(nid, ns) == 1
    assert rig.row(nid)["promoted_episode_uuid"] == episode["uuid"]


# ---------------------------------------------------------------- property 2: namespace erasure
def test_namespace_erasure_removes_every_promoted_notice_and_spares_other_namespace(
    rig: _Rig,
) -> None:
    """Would fail if erase_namespace missed promoted notice episodes (e.g. they were stamped with a
    namespace/group_id the erasure partition does not cover) or erased beyond its namespace."""
    ns_a, ns_b = rig.ns("erase-a"), rig.ns("erase-b")
    a1, a2, b1 = _id(), _id(), _id()
    rig.seed(_notice(a1, ns_a), _notice(a2, ns_a, subject="ci/menhir/tests/other"), _notice(b1, ns_b))
    assert rig.promote()["promoted"] == 3

    for nid, ns in ((a1, ns_a), (a2, ns_a), (b1, ns_b)):
        [ep] = rig.episodes(nid)
        assert ep["namespace"] == ns and rig.row(nid)["state"] == "PROMOTED"
    b_before = rig.episodes(b1)[0]["uuid"]

    asyncio.run(rig.runtime.delete_namespace(ns_a, force=True))

    assert rig.episodes(a1) == [], "promoted notice episode survived namespace erasure"
    assert rig.episodes(a2) == [], "promoted notice episode survived namespace erasure"
    assert rig.episodes_by_key(a1, ns_a) == 0 and rig.episodes_by_key(a2, ns_a) == 0
    left = rig.repo.execute(
        "MATCH (n:Episodic) WHERE n.namespace = $ns OR n.group_id = $ns RETURN count(n) AS n",
        params={"ns": ns_a},
    )
    assert int(left[0]["n"]) == 0, f"nodes still in erased namespace: {left}"

    survivors = rig.episodes(b1)
    assert [e["uuid"] for e in survivors] == [b_before], "other namespace's promoted notice was damaged"
    assert rig.episodes_by_key(b1, ns_b) == 1


# ---------------------------------------------------------------- property 3: pinned-caller isolation
class _Pinned:
    """A REAL request session whose client name resolves to a pin via MENHIR_CLIENT_NAMESPACES."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, namespace: str) -> None:
        monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", f"{PIN_CLIENT}={namespace}")
        self._token = None

    def __enter__(self):
        self._token = bind_request_session(new_session("notice-user", client_name=PIN_CLIENT))
        return self

    def __exit__(self, *exc) -> None:
        reset_request_session(self._token)


def _ids(page: dict[str, Any]) -> set[str]:
    return {item["id"] for item in page["items"]}


def test_pinned_caller_cannot_recall_other_namespace_or_agent_experience_notices(
    rig: _Rig, monkeypatch
) -> None:
    """Reads go through the production backend read paths that existing isolation tests use:
    ``list_namespace_records`` (pin forces the silo), ``fetch_memory_by_uuid`` and the
    ``_require_own_memory`` ownership guard.

    Would fail if promoted notice episodes lose their namespace stamp (the pin predicate would then
    match nothing or everything), or if a foreign promoted notice becomes visible to a pinned caller.
    """
    ns_a, ns_b = rig.ns("pin-a"), rig.ns("pin-b")
    na, nb, nx = _id(), _id(), _id()
    # A deployment-wide notice resolves to agent-experience (no evidence lookup supplied).
    rig.seed(_notice(na, ns_a), _notice(nb, ns_b), _notice(nx, "_deployment"))
    assert rig.promote()["promoted"] == 3
    [ep_a], [ep_b], [ep_x] = rig.episodes(na), rig.episodes(nb), rig.episodes(nx)
    rig.extra_uuids.append(ep_x["uuid"])
    assert ep_x["namespace"] == DEPLOYMENT_EXPERIENCE_NAMESPACE, ep_x
    assert ep_a["namespace"] == ns_a and ep_b["namespace"] == ns_b
    uuid_a, uuid_b, uuid_x = ep_a["uuid"], ep_b["uuid"], ep_x["uuid"]

    try:
        async def pinned_to_a() -> None:
            with _Pinned(monkeypatch, ns_a):
                # Naming B or agent-experience gets A's silo, never theirs.
                for named in (ns_a, ns_b, DEPLOYMENT_EXPERIENCE_NAMESPACE):
                    page = await rig.runtime.list_namespace_records(named, limit=100)
                    assert page["namespace"] == ns_a, page
                    assert uuid_a in _ids(page), f"pinned caller cannot see its own notice ({named})"
                    assert uuid_b not in _ids(page) and uuid_x not in _ids(page), page
                assert await rig.runtime.fetch_memory_by_uuid(uuid_a, namespace=ns_a) is not None
                assert await rig.runtime.fetch_memory_by_uuid(uuid_b, namespace=ns_a) is None
                assert await rig.runtime.fetch_memory_by_uuid(uuid_x, namespace=ns_a) is None
                await rig.runtime._require_own_memory(uuid_a)
                for foreign in (uuid_b, uuid_x):
                    with pytest.raises(PermissionError):
                        await rig.runtime._require_own_memory(foreign)

        asyncio.run(pinned_to_a())

        # Same-namespace read for the pinned agent-experience caller: sees its own notice, not A's.
        async def pinned_to_agent_experience() -> None:
            with _Pinned(monkeypatch, DEPLOYMENT_EXPERIENCE_NAMESPACE):
                assert (
                    await rig.runtime.fetch_memory_by_uuid(
                        uuid_x, namespace=DEPLOYMENT_EXPERIENCE_NAMESPACE
                    )
                    is not None
                )
                await rig.runtime._require_own_memory(uuid_x)
                with pytest.raises(PermissionError):
                    await rig.runtime._require_own_memory(uuid_a)

        asyncio.run(pinned_to_agent_experience())

        # Unpinned (no request session): reads each namespace explicitly and sees its own notice.
        async def unpinned() -> None:
            for named, mine, other in ((ns_a, uuid_a, uuid_b), (ns_b, uuid_b, uuid_a)):
                page = await rig.runtime.list_namespace_records(named, limit=100)
                assert mine in _ids(page) and other not in _ids(page), page
            await rig.runtime._require_own_memory(uuid_b)  # no pin, no refusal

        asyncio.run(unpinned())
    finally:
        rig.repo.execute(
            "MATCH (e:Episodic) WHERE e.uuid IN $ids DETACH DELETE e", params={"ids": rig.extra_uuids}
        )
