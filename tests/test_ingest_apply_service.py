"""``menhir ingest-apply`` embeddings stage-local repair service (ADR 0011 phase 4), offline.

The graph is an in-memory fake with the same compare-and-set rules as
``set_episode_content_embedding``; the run journal is the real sqlite store.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from menhir.infrastructure import ingest_apply_runs as runs
from menhir.infrastructure.ingest_apply_runs import (
    IngestApplyRunError,
    IngestApplyRunStore,
)
from menhir.services import ingest_apply as svc
from menhir.services.ingest_apply import ApplyRefused
from tests._erasure_fence_fakes import NoErase

MODEL = "m-1"
SNAP: dict[str, Any] = {
    "generation": "g-1",
    "dataset_sha256": "d" * 64,
    "database": "neo4j",
    "store_id": "store-1",
    "store_created": "2026-01-01T00:00:00Z",
}


class FakeRepo(NoErase):
    """In-memory episodes with the listing, scope-state and CAS-write contract of the real repo."""

    def __init__(self) -> None:
        self.eps: dict[str, dict[str, Any]] = {}
        self.scope: dict[str, dict[str, int]] = {}
        self.writes = 0
        self.scope_calls = 0
        self.tick = 0
        self.before_write: Callable[[str], None] | None = None
        self.on_scope: Callable[[int], None] | None = None

    def add(
        self,
        uuid: str,
        ns: str = "a",
        *,
        content: str | None = None,
        state: str = "READY",
        model: str | None = None,
        receipt: bool = False,
        vec: list[float] | None = None,
        at: str | None = None,
    ) -> None:
        self.scope.setdefault(ns, {"erasing": 0, "in_flight": 0})
        self.eps[uuid] = {
            "uuid": uuid, "ns": ns, "content": content or f"text {uuid}", "state": state,
            "model": model, "receipt": receipt, "vec": vec, "at": at,
        }

    @staticmethod
    def _current(e: dict[str, Any], model: str) -> bool:
        return bool(e["vec"]) and e["model"] == model and e["receipt"]

    def list_episodes_needing_reembed(
        self,
        namespaces: list[str],
        *,
        model: str,
        uuids: list[str] | None = None,
        after_uuid: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        out = []
        for uuid in sorted(self.eps):
            e = self.eps[uuid]
            if e["ns"] not in namespaces or e["state"] not in ("READY", "FAILED"):
                continue
            if uuids is not None and uuid not in uuids:
                continue
            if after_uuid is not None and uuid <= after_uuid:
                continue
            if self._current(e, model):
                continue
            out.append({
                "uuid": uuid, "content": e["content"], "namespace": e["ns"],
                "content_embedding_at": e["at"],
            })
        return out[: max(1, min(limit, 1000))]

    def reembed_scope_state(self, namespaces: list[str]) -> dict[str, dict[str, int]]:
        self.scope_calls += 1
        if self.on_scope is not None:
            self.on_scope(self.scope_calls)
        zero = {"erasing": 0, "in_flight": 0}
        return {ns: dict(self.scope.get(ns, zero)) for ns in namespaces}

    def set_episode_content_embedding(
        self,
        uuid: str,
        embedding: list[float],
        model: str,
        *,
        expected_content: str | None,
        embedding_input_sha256: str | None,
        expected_embedding_at: Any,
    ) -> bool:
        if self.before_write is not None:
            self.before_write(uuid)
        e = self.eps.get(uuid)
        if e is None or self.scope[e["ns"]]["erasing"]:
            return False
        if expected_content is not None and e["content"] != expected_content:
            return False
        if (e["at"] or "") != (expected_embedding_at or ""):
            return False
        self.tick += 1
        e.update(vec=list(embedding), model=model, at=f"T{self.tick}",
                 receipt=embedding_input_sha256 is not None and expected_content is not None)
        self.writes += 1
        return True


class Embedder:
    def __init__(self, behavior: Callable[[int, str], list[float] | None] | None = None) -> None:
        self.texts: list[str] = []
        self.behavior = behavior

    async def __call__(self, text: str) -> list[float] | None:
        self.texts.append(text)
        if self.behavior is not None:
            return self.behavior(len(self.texts), text)
        return [1.0, 0.0]


@pytest.fixture
def store(tmp_path: Path) -> IngestApplyRunStore:
    return IngestApplyRunStore(db_path=tmp_path / "journal.db")


def _seed(repo: FakeRepo, count: int, ns: str = "a", prefix: str = "u") -> list[str]:
    uuids = [f"{prefix}-{i:03d}" for i in range(count)]
    for uuid in uuids:
        repo.add(uuid, ns)
    return uuids


def _approve(repo: FakeRepo, namespaces: list[str], model: str = MODEL) -> str:
    return svc.dry_run(repo, snapshot=SNAP, namespaces=namespaces, model=model)["manifest_sha256"]


def _apply(
    repo: FakeRepo,
    store: IngestApplyRunStore,
    sha: str,
    embed: Embedder,
    *,
    namespaces: list[str] | None = None,
    model: str = MODEL,
    max_calls: int = 1000,
    owner: str = "A",
) -> svc.ApplyReport:
    return asyncio.run(
        svc.apply(
            repo, store, approval_sha256=sha, snapshot=SNAP,
            namespaces=namespaces or ["a"], model=model, embed=embed,
            max_embed_calls=max_calls, owner_token=owner,
        )
    )


# --- dry run -------------------------------------------------------------------------------


def test_dry_run_calls_no_embedder_writes_nothing_and_hashes_the_listed_targets() -> None:
    repo = FakeRepo()
    repo.add("u-1")
    repo.add("u-2")
    repo.add("u-3", "b")
    repo.add("u-current", model=MODEL, receipt=True, vec=[1.0], at="T0")
    repo.add("u-pending", state="PENDING")
    repo.scope["a"]["in_flight"] = 1  # what the real scope read reports for the PENDING row
    before = {k: dict(v) for k, v in repo.eps.items()}

    report = svc.dry_run(repo, snapshot=SNAP, namespaces=["a", "b"], model=MODEL)

    listed = [r["uuid"] for r in repo.list_episodes_needing_reembed(["a", "b"], model=MODEL)]
    assert listed == ["u-1", "u-2", "u-3"]
    expected = svc.manifest_sha256(
        svc.build_manifest(snapshot=SNAP, namespaces=["a", "b"], model=MODEL, targets=listed)
    )
    assert report["manifest_sha256"] == expected
    assert report["dry_run"] is True
    assert report["targets"] == 3 and report["estimated_embed_calls"] == 3
    assert report["targets_by_namespace"] == {"a": 2, "b": 1}
    assert report["scope_state"]["a"]["in_flight"] == 1
    assert repo.writes == 0
    assert repo.eps == before


def test_manifest_sha_is_sensitive_to_targets_model_scope_and_snapshot() -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    base = _approve(repo, ["a"])
    assert _approve(repo, ["a"]) == base
    assert _approve(repo, ["a"], model="m-2") != base
    assert _approve(repo, ["a", "b"]) != base
    other = {**SNAP, "store_id": "store-2"}
    assert svc.dry_run(repo, snapshot=other, namespaces=["a"], model=MODEL)["manifest_sha256"] != base
    repo.add("u-new")
    assert _approve(repo, ["a"]) != base


def test_manifest_targets_are_order_and_duplicate_insensitive() -> None:
    one = svc.build_manifest(snapshot=SNAP, namespaces=["b", "a", "a"], model=MODEL,
                             targets=["u-2", "u-1", "u-2"])
    two = svc.build_manifest(snapshot=SNAP, namespaces=["a", "b"], model=MODEL,
                             targets=["u-1", "u-2"])
    assert svc.manifest_sha256(one) == svc.manifest_sha256(two)


def test_snapshot_identity_reads_the_store_id_and_refuses_when_unreadable() -> None:
    class Graph:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self.rows = rows

        def execute(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
            return self.rows

    identity = svc.snapshot_identity(
        Graph([{"id": 7, "created": "2026-02-02"}]),
        generation="g-1", dataset_sha256="d" * 64, database="neo4j",
    )
    assert identity["store_id"] == "7" and identity["store_created"] == "2026-02-02"
    assert identity["generation"] == "g-1" and identity["database"] == "neo4j"
    with pytest.raises(ApplyRefused):
        svc.snapshot_identity(
            Graph([]), generation="g-1", dataset_sha256="d" * 64, database="neo4j"
        )


# --- approval and scope gates --------------------------------------------------------------


def test_wrong_approval_sha_refused_before_any_embed(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    embed = Embedder()
    with pytest.raises(ApplyRefused):
        _apply(repo, store, "0" * 64, embed)
    assert embed.texts == [] and repo.writes == 0
    assert store.get("0" * 64) is None


def test_new_target_after_dry_run_drifts_the_sha_and_is_refused(
    store: IngestApplyRunStore,
) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])
    repo.add("u-zzz-late")  # appears between the dry run and the apply
    embed = Embedder()
    with pytest.raises(ApplyRefused):
        _apply(repo, store, sha, embed)
    assert embed.texts == [] and repo.writes == 0
    assert store.get(sha) is None


@pytest.mark.parametrize("flag", ["erasing", "in_flight"])
def test_apply_refused_when_a_namespace_is_erasing_or_in_flight(
    store: IngestApplyRunStore, flag: str
) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])
    repo.scope["a"][flag] = 1
    embed = Embedder()
    with pytest.raises(ApplyRefused):
        _apply(repo, store, sha, embed)
    assert embed.texts == [] and repo.writes == 0
    assert store.get(sha) is None


def test_check_scope_names_the_offending_namespace_and_rejects_partial_state() -> None:
    repo = FakeRepo()
    repo.add("u-1", "a")
    repo.add("u-2", "b")
    repo.scope["b"]["erasing"] = 2
    with pytest.raises(ApplyRefused, match=r"erasure.*\['b'\]"):
        svc.check_scope(repo, ["a", "b"])
    repo.scope["b"]["erasing"] = 0
    repo.scope["a"]["in_flight"] = 1
    with pytest.raises(ApplyRefused, match=r"PENDING/ENRICHING.*\['a'\]"):
        svc.check_scope(repo, ["a", "b"])
    repo.scope["a"]["in_flight"] = 0
    assert set(svc.check_scope(repo, ["a", "b"])) == {"a", "b"}

    repo.reembed_scope_state = lambda namespaces: {"a": {"erasing": 0, "in_flight": 0}}  # type: ignore[method-assign]
    with pytest.raises(ApplyRefused, match="incomplete"):
        svc.check_scope(repo, ["a", "b"])


def test_negative_call_budget_is_refused(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    _seed(repo, 1)
    sha = _approve(repo, ["a"])
    with pytest.raises(ApplyRefused):
        _apply(repo, store, sha, Embedder(), max_calls=-1)


# --- budget, resume, journal ---------------------------------------------------------------


def test_budget_stops_exactly_at_n_calls_and_resume_finishes_without_re_embedding(
    store: IngestApplyRunStore,
) -> None:
    repo = FakeRepo()
    uuids = _seed(repo, 6)
    sha = _approve(repo, ["a"])
    first = Embedder()
    report = _apply(repo, store, sha, first, max_calls=4, owner="A")
    assert len(first.texts) == 4
    assert report.state == "INCOMPLETE" and report.stopped == "call_budget"
    assert report.embed_calls == 4 and report.written == 4 and report.remaining == 2
    row = store.get(sha)
    assert row is not None
    assert row["embed_calls"] == 4 and row["written"] == 4 and row["state"] == "INCOMPLETE"
    assert row["owner_token"] is None  # released, so another owner may resume at once

    second = Embedder()
    resumed = _apply(repo, store, sha, second, max_calls=100, owner="B")
    assert resumed.state == "APPLIED" and resumed.remaining == 0
    assert len(first.texts) + len(second.texts) == len(uuids)
    assert set(first.texts).isdisjoint(second.texts)
    assert sorted(first.texts + second.texts) == sorted(f"text {u}" for u in uuids)
    done = store.get(sha)
    assert done is not None
    assert done["state"] == "APPLIED" and done["embed_calls"] == 6 and done["written"] == 6
    assert repo.list_episodes_needing_reembed(["a"], model=MODEL) == []


def test_zero_budget_makes_no_calls_and_stays_incomplete(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    _seed(repo, 2)
    sha = _approve(repo, ["a"])
    embed = Embedder()
    report = _apply(repo, store, sha, embed, max_calls=0)
    assert embed.texts == [] and report.state == "INCOMPLETE"
    assert report.stopped == "call_budget" and report.remaining == 2


def test_resume_over_different_namespaces_is_refused(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    _seed(repo, 2, "a", "a")
    _seed(repo, 2, "b", "b")
    sha = _approve(repo, ["a", "b"])
    _apply(repo, store, sha, Embedder(), namespaces=["a", "b"], max_calls=1)
    embed = Embedder()
    with pytest.raises(IngestApplyRunError):
        _apply(repo, store, sha, embed, namespaces=["a"], owner="B")
    assert embed.texts == []
    row = store.get(sha)
    assert row is not None and row["embed_calls"] == 1 and row["state"] == "INCOMPLETE"


def test_resume_with_a_different_model_is_refused(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])
    _apply(repo, store, sha, Embedder(), max_calls=1)
    embed = Embedder()
    with pytest.raises(IngestApplyRunError):
        _apply(repo, store, sha, embed, model="m-2", owner="B")
    assert embed.texts == []
    row = store.get(sha)
    assert row is not None and row["model"] == MODEL and row["embed_calls"] == 1


def test_resume_works_from_the_approved_targets_not_a_fresh_listing(
    store: IngestApplyRunStore,
) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])
    _apply(repo, store, sha, Embedder(), max_calls=1)
    repo.add("u-zzz-late")  # not approved
    embed = Embedder()
    report = _apply(repo, store, sha, embed, owner="B")
    assert report.state == "APPLIED"
    assert "text u-zzz-late" not in embed.texts
    assert repo.eps["u-zzz-late"]["vec"] is None


def test_apply_on_an_applied_run_does_nothing(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    _seed(repo, 2)
    sha = _approve(repo, ["a"])
    assert _apply(repo, store, sha, Embedder()).state == "APPLIED"
    embed = Embedder()
    again = _apply(repo, store, sha, embed, owner="B")
    assert again.state == "APPLIED" and again.remaining == 0
    assert embed.texts == []


def test_an_applied_journal_over_a_re_restored_graph_is_refused(
    store: IngestApplyRunStore,
) -> None:
    # Same snapshot identity and SHA, but the vectors are missing again (a fresh copy).
    repo = FakeRepo()
    _seed(repo, 2)
    sha = _approve(repo, ["a"])
    assert _apply(repo, store, sha, Embedder()).state == "APPLIED"
    for e in repo.eps.values():
        e["vec"], e["receipt"] = None, False
    embed = Embedder()
    with pytest.raises(ApplyRefused, match="--journal-db"):
        _apply(repo, store, sha, embed, owner="B")
    assert embed.texts == []


def test_zero_targets_makes_no_calls_and_is_applied(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    repo.add("u-1", model=MODEL, receipt=True, vec=[1.0], at="T0")
    sha = _approve(repo, ["a"])
    embed = Embedder()
    report = _apply(repo, store, sha, embed)
    assert embed.texts == [] and report.embed_calls == 0
    assert report.state == "APPLIED" and report.remaining == 0
    row = store.get(sha)
    assert row is not None and row["state"] == "APPLIED" and row["targets"] == []


# --- erasure, concurrent writers ----------------------------------------------------------


def test_erasure_beginning_mid_run_stops_embedding_that_namespace(
    store: IngestApplyRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svc, "PAGE_SIZE", 2)
    repo = FakeRepo()
    for i in range(1, 5):
        repo.add(f"a-{i}", "a")
        repo.add(f"b-{i}", "b")
    sha = _approve(repo, ["a", "b"])

    def flip(call: int) -> None:
        # scope reads: 1 = check_scope, 2 = page 1, 3 = page 2 -> erasure starts before page 2.
        if call == 3:
            repo.scope["a"]["erasing"] = 1

    repo.scope_calls = 0  # the dry run above already read the scope once
    repo.on_scope = flip
    embed = Embedder()
    report = _apply(repo, store, sha, embed, namespaces=["a", "b"])

    assert sorted(embed.texts) == sorted(
        [f"text a-{i}" for i in (1, 2)] + [f"text b-{i}" for i in range(1, 5)]
    )
    assert repo.eps["a-3"]["vec"] is None and repo.eps["a-4"]["vec"] is None
    assert report.state == "INCOMPLETE"
    assert report.excluded_namespaces == ["a"]
    assert report.remaining == 2
    row = store.get(sha)
    assert row is not None and row["state"] == "INCOMPLETE" and row["embed_calls"] == 6


def test_vector_replaced_by_another_writer_after_listing_is_refused_not_overwritten(
    store: IngestApplyRunStore,
) -> None:
    repo = FakeRepo()
    repo.add("x-1")
    repo.add("x-2", model="m-old", vec=[5.0, 5.0], at="T-old")
    repo.add("x-3")
    sha = _approve(repo, ["a"])

    def other_writer(uuid: str) -> None:
        if uuid == "x-2":
            e = repo.eps["x-2"]
            e.update(vec=[9.0, 9.0], model="m-other", at="T-other")

    repo.before_write = other_writer
    report = _apply(repo, store, sha, Embedder())

    assert report.refused == 1 and report.written == 2 and report.embed_calls == 3
    assert repo.eps["x-2"]["vec"] == [9.0, 9.0]
    assert repo.eps["x-2"]["at"] == "T-other" and repo.eps["x-2"]["model"] == "m-other"
    assert report.state == "INCOMPLETE" and report.remaining == 1
    row = store.get(sha)
    assert row is not None and row["refused"] == 1 and row["written"] == 2


def test_content_changed_after_listing_is_refused(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])

    def edit(uuid: str) -> None:
        if uuid == "u-001":
            repo.eps[uuid]["content"] = "edited meanwhile"

    repo.before_write = edit
    report = _apply(repo, store, sha, Embedder())
    assert report.refused == 1 and report.written == 2
    assert repo.eps["u-001"]["vec"] is None
    assert repo.eps["u-001"]["content"] == "edited meanwhile"
    assert report.state == "INCOMPLETE"


# --- embedder failures ----------------------------------------------------------------------


def test_embedder_failing_every_call_stops_after_the_consecutive_limit(
    store: IngestApplyRunStore,
) -> None:
    repo = FakeRepo()
    _seed(repo, 12)
    sha = _approve(repo, ["a"])

    def boom(_n: int, _text: str) -> list[float] | None:
        raise RuntimeError("embedder down")

    embed = Embedder(boom)
    report = _apply(repo, store, sha, embed)
    limit = svc.MAX_CONSECUTIVE_FAILURES
    assert len(embed.texts) == limit
    assert report.stopped == "embedder_failing" and report.state == "INCOMPLETE"
    assert report.failed == limit and report.written == 0 and repo.writes == 0
    row = store.get(sha)
    assert row is not None and row["failed"] == limit and row["embed_calls"] == limit


def test_a_success_resets_the_consecutive_failure_count(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    _seed(repo, 10)
    sha = _approve(repo, ["a"])
    limit = svc.MAX_CONSECUTIVE_FAILURES

    def flaky(n: int, _text: str) -> list[float] | None:
        if n % limit == 0:  # limit-1 failures, then one success, repeating
            return [1.0, 0.0]
        raise RuntimeError("flaky")

    embed = Embedder(flaky)
    report = _apply(repo, store, sha, embed)
    assert len(embed.texts) == 10 and report.stopped is None
    assert report.written == 2 and report.failed == 8
    assert report.state == "INCOMPLETE"


def test_empty_embedding_is_counted_and_nothing_is_written(store: IngestApplyRunStore) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])
    report = _apply(repo, store, sha, Embedder(lambda _n, _t: None))
    assert report.empty == 3 and report.written == 0 and repo.writes == 0
    assert report.state == "INCOMPLETE" and report.remaining == 3


# --- lease ----------------------------------------------------------------------------------


def test_lease_lost_mid_run_stops_calls_and_leaves_the_journal_to_the_new_owner(
    store: IngestApplyRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Clock:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)

        def __call__(self) -> datetime:
            return self.now

    clock = Clock()
    monkeypatch.setattr(runs, "_now", clock)
    repo = FakeRepo()
    _seed(repo, 6)
    sha = _approve(repo, ["a"])
    snapshot_sha = svc.run_identity(snapshot=SNAP, namespaces=["a"], dimension=None)

    def steal_on_second_call(n: int, _text: str) -> list[float] | None:
        if n == 2:
            clock.now += timedelta(seconds=store.lease_ttl_s + 1)  # A's lease lapses
            row = store.get(sha)
            assert row is not None
            claimed = store.begin(
                manifest_sha256=sha, snapshot_sha256=snapshot_sha, stage=svc.STAGE,
                model=MODEL, targets=row["targets"], owner_token="B",
            )
            assert claimed["owner_token"] == "B"
        return [1.0, 0.0]

    embed = Embedder(steal_on_second_call)
    report = _apply(repo, store, sha, embed, owner="A")

    assert len(embed.texts) == 2  # no call after the lease was lost
    assert report.state == "LEASE_LOST" and report.stopped == "lease_lost"
    row = store.get(sha)
    assert row is not None
    assert row["owner_token"] == "B" and row["state"] == "APPLYING"
    assert row["embed_calls"] == 2 and row["written"] == 1


# --- review F5 / F7 / F8 ---------------------------------------------------------------------


def _apply_dim(repo, store, sha, embed, *, dimension, owner="A", max_calls=1000):
    return asyncio.run(
        svc.apply(
            repo, store, approval_sha256=sha, snapshot=SNAP, namespaces=["a"], model=MODEL,
            embed=embed, max_embed_calls=max_calls, owner_token=owner, dimension=dimension,
        )
    )


def test_the_manifest_sha_binds_the_embedding_dimension() -> None:
    repo = FakeRepo()
    _seed(repo, 2)
    one = svc.dry_run(repo, snapshot=SNAP, namespaces=["a"], model=MODEL, dimension=1536)
    two = svc.dry_run(repo, snapshot=SNAP, namespaces=["a"], model=MODEL, dimension=768)
    assert one["manifest_sha256"] != two["manifest_sha256"]
    assert one["embedding_dimension"] == 1536


def test_a_resume_under_another_embedding_dimension_is_refused(
    store: IngestApplyRunStore,
) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = svc.dry_run(repo, snapshot=SNAP, namespaces=["a"], model=MODEL,
                      dimension=1536)["manifest_sha256"]
    assert _apply_dim(repo, store, sha, Embedder(), dimension=1536, max_calls=1).state \
        == "INCOMPLETE"
    embed = Embedder()
    with pytest.raises(IngestApplyRunError, match="different"):
        _apply_dim(repo, store, sha, embed, dimension=768, owner="B")
    assert embed.texts == []


def test_a_resume_under_another_input_version_is_refused(
    store: IngestApplyRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])
    _apply(repo, store, sha, Embedder(), max_calls=1)
    monkeypatch.setattr(svc, "SOURCE_EMBEDDING_INPUT_VERSION", 999)
    embed = Embedder()
    with pytest.raises(IngestApplyRunError, match="different"):
        _apply(repo, store, sha, embed, owner="B")
    assert embed.texts == []


def test_embeddings_inputs_digest_names_model_and_dimension() -> None:
    base = svc.embeddings_inputs_sha256(model="m-1", dimension=1536)
    assert base == svc.embeddings_inputs_sha256(model="m-1", dimension=1536)
    assert base != svc.embeddings_inputs_sha256(model="m-2", dimension=1536)
    assert base != svc.embeddings_inputs_sha256(model="m-1", dimension=768)


def test_an_unexpected_error_mid_run_releases_the_run_for_resume(
    store: IngestApplyRunStore,
) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])

    def boom(_uuid: str) -> None:
        raise RuntimeError("graph went away")

    repo.before_write = boom
    with pytest.raises(RuntimeError, match="graph went away"):
        _apply(repo, store, sha, Embedder())
    row = store.get(sha)
    assert row is not None and row["state"] == "INCOMPLETE" and row["owner_token"] is None
    repo.before_write = None
    assert _apply(repo, store, sha, Embedder(), owner="B").state == "APPLIED"


def test_cli_refuses_a_target_that_does_not_approve_this_embedder() -> None:
    from menhir.cli.ingest_apply import embedder_refusal

    expected = svc.embeddings_inputs_sha256(model="m-1", dimension=1536)
    assert embedder_refusal(expected, expected, model="m-1", dimension=1536) is None
    reason = embedder_refusal("0" * 64, expected, model="m-1", dimension=1536)
    assert reason is not None and expected in reason and "m-1" in reason


def test_cli_refuses_a_source_manifest_from_another_store() -> None:
    from menhir.cli.ingest_apply import store_refusal

    assert store_refusal(None, "s-1") is None  # older manifests carry no store id
    assert store_refusal("s-1", "s-1") is None
    reason = store_refusal("s-1", "s-2")
    assert reason is not None and "s-1" in reason and "s-2" in reason


def test_pages_and_recount_with_no_calls_keep_the_lease_alive(
    store: IngestApplyRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review F6: a resume whose pages need no calls used to renew nothing until finish.
    class Clock:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)

        def __call__(self) -> datetime:
            return self.now

    clock = Clock()
    monkeypatch.setattr(runs, "_now", clock)
    repo = FakeRepo()
    _seed(repo, svc.PAGE_SIZE * 3)
    sha = _approve(repo, ["a"])
    assert _apply(repo, store, sha, Embedder(), max_calls=0).state == "INCOMPLETE"
    for e in repo.eps.values():  # another writer finished the work meanwhile
        e.update(vec=[1.0], model=MODEL, receipt=True, at="T9")

    def slow(_n: int) -> None:
        clock.now += timedelta(seconds=store.lease_ttl_s * 0.6)

    repo.on_scope = slow
    embed = Embedder()
    report = _apply(repo, store, sha, embed, owner="B")
    assert embed.texts == []
    assert report.state == "APPLIED", report


def test_a_lease_lost_during_the_recount_is_not_applied(
    store: IngestApplyRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = FakeRepo()
    _seed(repo, 2)
    sha = _approve(repo, ["a"])
    real = store.heartbeat
    beats = {"n": 0}

    def flaky(manifest: str, owner: str) -> None:
        beats["n"] += 1
        if beats["n"] > 1:  # the first is the page's; then the recount's
            raise runs.LeaseLost("gone")
        real(manifest, owner)

    monkeypatch.setattr(store, "heartbeat", flaky)
    report = _apply(repo, store, sha, Embedder())
    assert report.state == "LEASE_LOST"
    row = store.get(sha)
    assert row is not None and row["state"] != "APPLIED"
