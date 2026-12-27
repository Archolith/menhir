"""Journaled entity split and its undo, with crash-recovery wiring (Unit 3b).

The forward operation splits ONE entity (the original, O) into O plus a new entity (N) by moving
picked episodes' mentions, facts wholly sourced from them, and their retention provenance in ONE
fenced statement. It records a durable keep-separate decision for (O, N) BEFORE preparing the
journal row, so an automatic merge can never re-join the split pair; the undo clears that decision
only after its own row commits.

Both directions are replayable sagas in the same shape as ``MergeCoordinator`` and
``UnmergeCoordinator``:

    ELIGIBLE   fail-closed policy and plan on current graph state
    PREPARE    journal the row (forward carries the split snapshot) before touching the graph
    MUTATE     one fenced statement, keyed by the split's op id
    VERIFY     re-read the classified state; only an exact after-state may COMMIT
    RECONCILE  replay a PREPARED row; drift is quarantined, never repaired

The decisions themselves live in ``menhir.domain.entity_split``; this module owns only the saga
ordering, journal transitions and recovery mapping.
"""

from __future__ import annotations

import json
import logging
import uuid as uuidlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from menhir.clock import utc_now_iso as _utc_now_iso
from menhir.domain import entity_split as es
from menhir.domain import merge_snapshot as ms
from menhir.domain.entity_split import (
    AssertionGrounding,
    SplitPlan,
    SplitRecord,
    SplitState,
)
from menhir.domain.erasure import is_erased_marker
from menhir.domain.merge_eligibility import NodeSignals
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure import merge_pair_decisions as mpd
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.departed_subjects import Departure, KIND_NODE
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_erasure_watermark import ErasureWatermark
from menhir.infrastructure.graph_operations_transitions import StaleTransitionError
from menhir.infrastructure.merge_pair_decisions import MergePairDecisionStore
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.services.merge_coordinator import MergeDrift, _canonical, pair_key
from menhir.services.saga_reconcile_outcomes import (
    DRIFTED,
    FAILED,
    REPLAYED,
    SKIP,
    SKIPPED,
    STALE,
    WOULD_MARK_ALREADY_APPLIED,
    WOULD_NEEDS_REVIEW,
    WOULD_REPLAY,
    WOULD_RESTORE,
    summarize_outcomes,
)
from menhir.services.saga_writer_heartbeat import owned_mutation
from menhir.services.saga_writer_outcomes import (
    COMPLETED_BY_OTHER_OWNER,
    close_after_failed_mutation,
    commit_or_settle,
    quarantine_after_graph_work,
)
from menhir.services.split_unmerge_guard import find_unmerge_blocking_split

logger = logging.getLogger(__name__)

SPLIT_KIND = "ENTITY_SPLIT"
UNDO_KIND = "ENTITY_SPLIT_UNDO"
_SPLIT_KINDS = frozenset({SPLIT_KIND, UNDO_KIND})
SCALAR_COMPLETE = "complete"
SCALAR_PENDING = "pending"
SCALAR_NOT_NEEDED = "not_needed"

# Stable refusal reason codes (contract surface for operator tooling and tests).
NOT_FOUND = es.NOT_FOUND
NOT_ELIGIBLE = es.NOT_ELIGIBLE
INVALID_NAME = es.INVALID_NAME
NO_EPISODES = es.NO_EPISODES
EPISODE_NOT_LINKED = es.EPISODE_NOT_LINKED
ALL_EPISODES = es.ALL_EPISODES
TOO_MANY = es.TOO_MANY
EMBEDDING_UNAVAILABLE = es.EMBEDDING_UNAVAILABLE
CHANGED = es.CHANGED
UNDO_BLOCKED = es.UNDO_BLOCKED
BAN_NOT_RECORDED = "ban_not_recorded"
PREPARE_FAILED = "PREPARE_FAILED"
ALREADY_UNDONE = "already_undone"
NOT_COMMITTED = "not_committed"
INVALID_SNAPSHOT = "invalid_snapshot"
SNAPSHOT_TOO_LARGE = "MERGE_SNAPSHOT_TOO_LARGE"
UNMERGE_IN_PROGRESS = "unmerge_in_progress"


class SplitGraphAdapter(Protocol):
    """The narrow graph surface the split coordinator needs."""

    def fetch_node_signals(self, uuids: list[str]) -> dict[str, NodeSignals]: ...

    def capture_node_state(self, uuid: str) -> dict[str, object] | None: ...

    def list_split_episodes(self, uuid: str, *, namespace: str | None) -> list[str]: ...

    def fetch_split_groundings(self, uuid: str) -> list[AssertionGrounding]: ...

    def split_rebound_source_keys(self, split_op_id: str) -> list[str]: ...

    def fetch_split_state(
        self, original_uuid: str, new_uuid: str, op_id: str
    ) -> SplitState: ...

    def split_entity(
        self,
        *,
        original_uuid: str,
        new_uuid: str,
        op_id: str,
        name: str,
        name_embedding: list[float] | None,
        labels: list[str],
        episode_uuids: list[str],
        moved_fact_uuids: list[str],
        moved_mention_count: int,
        audit_entry: str,
    ) -> dict[str, int] | None: ...

    def undo_split_entity(
        self,
        *,
        original_uuid: str,
        new_uuid: str,
        op_id: str,
        episode_uuids: list[str],
        moved_fact_uuids: list[str],
        rebound_source_keys: list[str],
        audit_entry: str,
    ) -> dict[str, int] | None: ...


class SplitScalarState(Protocol):
    """The narrow scalar-repair surface the coordinator reports ONE committed op to."""

    def repair_split_reconciliations(
        self, *, committed_splits: list[dict[str, object]],
        committed_split_undos: list[dict[str, object]],
        allowed_namespaces: set[str] | None = None,
    ) -> dict[str, object]: ...


def _refused(reason: str, details: Mapping[str, object] | None = None) -> dict[str, object]:
    """A refusal result. Details are limited to uuids, codes and counts -- never stored text."""
    return {"status": "refused", "reason": str(reason), "details": dict(details or {})}


def _as_str(value: object) -> str:
    return "" if value is None else str(value)


def _source_key(item: object) -> str | None:
    if isinstance(item, str):
        return item or None
    key = getattr(item, "source_key", None)
    return str(key) if key else None


def _str_list(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if isinstance(item, (str, int))]


def _as_int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _unmerge_refusal(
    unmerge_op_id: str,
    *,
    op_id: str,
    original_uuid: str,
    new_uuid: str,
    split_op_id: str | None = None,
) -> dict[str, object]:
    """The refusal for an unresolved ENTITY_UNMERGE touching one of this op's moved facts."""
    details: dict[str, object] = {
        "op_id": op_id,
        "original_uuid": original_uuid,
        "new_uuid": new_uuid,
        "unmerge_op_id": unmerge_op_id,
        "message": (
            f"cannot proceed: unmerge operation {unmerge_op_id} is unresolved and touches "
            "one of the moved facts"
        ),
    }
    if split_op_id is not None:
        details["split_op_id"] = split_op_id
    return _refused(UNMERGE_IN_PROGRESS, details)


def _plan_fields(plan: SplitPlan) -> dict[str, object]:
    return {
        "episode_uuids": list(plan.episode_uuids),
        "moved_fact_uuids": list(plan.moved_fact_uuids),
        "facts_citing_both": list(plan.facts_citing_both),
        "facts_without_source": list(plan.facts_without_source),
        "moved_source_keys": list(plan.moved_source_keys),
        "assertions_citing_both": list(plan.assertions_citing_both),
        "assertions_without_source": list(plan.assertions_without_source),
        "left_in_place": {str(kind): int(count) for kind, count in plan.left_in_place},
        "mentions_moved": int(plan.mentions_moved),
    }


def _request_fields(request: Mapping[str, object]) -> dict[str, object]:
    """The plan-review fields that are durable in a split request (no graph-only lists)."""
    return {
        "episode_uuids": _str_list(request.get("episode_uuids")),
        "moved_fact_uuids": _str_list(request.get("moved_fact_uuids")),
        "facts_citing_both": [],
        "facts_without_source": [],
        "moved_source_keys": _str_list(request.get("moved_source_keys")),
        "assertions_citing_both": [],
        "assertions_without_source": [],
        "left_in_place": {},
        "mentions_moved": _as_int(request.get("moved_mention_count")),
    }


def _counts_from_fields(fields: Mapping[str, object]) -> dict[str, object]:
    return {
        "episodes": len(_str_list(fields.get("episode_uuids"))),
        "moved_facts": len(_str_list(fields.get("moved_fact_uuids"))),
        "facts_citing_both": len(_str_list(fields.get("facts_citing_both"))),
        "facts_without_source": len(_str_list(fields.get("facts_without_source"))),
        "assertions_moving": len(_str_list(fields.get("moved_source_keys"))),
        "assertions_citing_both": len(_str_list(fields.get("assertions_citing_both"))),
        "assertions_without_source": len(_str_list(fields.get("assertions_without_source"))),
        "left_in_place": fields.get("left_in_place", {}),
        "mentions_moved": _as_int(fields.get("mentions_moved")),
    }


def _split_result(
    request: Mapping[str, object],
    *,
    fields: Mapping[str, object] | None = None,
    applied: Mapping[str, object] | None = None,
    replayed: bool = False,
    completed: bool = False,
) -> dict[str, object]:
    shown = dict(fields) if fields is not None else _request_fields(request)
    counts = _counts_from_fields(shown)
    if applied is not None:
        counts["mentions_moved"] = _as_int(applied.get("mentions_moved"))
        counts["facts_moved"] = _as_int(applied.get("facts_moved"))
        counts["retention_copied"] = _as_int(applied.get("retention_copied"))
    result: dict[str, object] = {
        "status": "split",
        "op_id": _as_str(request.get("op_id")),
        "original_uuid": _as_str(request.get("original_uuid")),
        "new_uuid": _as_str(request.get("new_uuid")),
        "counts": counts,
        **shown,
    }
    if replayed:
        result["replayed"] = True
    if completed:
        result["completed_by_other_owner"] = True
    return result


def _undo_counts(new_state: Mapping[str, object] | None, record: SplitRecord) -> dict[str, int]:
    rels = (new_state or {}).get("relationships")
    relationships = [r for r in rels if isinstance(r, Mapping)] if isinstance(rels, list) else []
    episodes = frozenset(record.episode_uuids)
    moved_facts = frozenset(record.moved_fact_uuids)
    mentions = facts = retention = assertions = 0
    for rel in relationships:
        props = rel.get("properties")
        prop_map = props if isinstance(props, Mapping) else {}
        peer = rel.get("peer_uuid")
        rel_type = rel.get("type")
        if rel_type == "MENTIONS" and rel.get("direction") == "in" and peer in episodes:
            mentions += 1
        elif (
            rel_type == "RELATES_TO"
            and prop_map.get("uuid") in moved_facts
            and peer != record.original_uuid
        ):
            facts += 1
        elif rel_type == "RETENTION_SOURCE" and rel.get("direction") == "in" and peer in episodes:
            retention += 1
        elif rel_type == "HAS_ASSERTION" and rel.get("direction") == "out":
            assertions += 1
    return {
        "mentions_moved": mentions,
        "facts_moved": facts,
        "retention_removed": retention,
        "assertion_links_removed": assertions,
    }


def _undo_result(
    request: Mapping[str, object],
    *,
    applied: Mapping[str, object] | None = None,
    replayed: bool = False,
    completed: bool = False,
) -> dict[str, object]:
    keys = ("mentions_moved", "facts_moved", "retention_removed", "assertion_links_removed")
    counts: dict[str, int] = {key: 0 for key in keys}
    if applied is not None:
        counts.update({key: _as_int(applied.get(key)) for key in keys})
    result: dict[str, object] = {
        "status": "undone",
        "op_id": _as_str(request.get("op_id")),
        "split_op_id": _as_str(request.get("split_op_id")),
        "original_uuid": _as_str(request.get("original_uuid")),
        "new_uuid": _as_str(request.get("new_uuid")),
        "counts": counts,
    }
    if replayed:
        result["replayed"] = True
    if completed:
        result["completed_by_other_owner"] = True
    return result


@dataclass
class SplitCoordinator:
    """The ONLY sanctioned journaled split / split-undo entry point."""

    graph_adapter: SplitGraphAdapter
    journal: GraphOperationsJournal
    decisions: MergePairDecisionStore | None = None
    scalar_state: SplitScalarState | None = None

    def __post_init__(self) -> None:
        # Public read initialises the journal schema without touching private members.
        self.journal.get("")
        if self.decisions is None:
            self.decisions = MergePairDecisionStore(db_path=self.journal.db_path)
        self.decisions.ensure_ready()

    def _decision_store(self) -> MergePairDecisionStore:
        store = self.decisions
        if store is None:
            store = MergePairDecisionStore(db_path=self.journal.db_path)
            self.decisions = store
        return store

    # ------------------------------------------------------------------ forward split
    def split_node(
        self,
        original_uuid: str,
        *,
        episode_uuids: object,
        new_name: object,
        name_embedding: object = None,
        namespace: str | None = None,
        execute: bool = False,
    ) -> dict[str, object]:
        """Split O into O and a new entity. Refusals are structured results, never exceptions."""
        # Read BEFORE any fact about O (ADR 0028): it admits the journal row that stores the
        # new entity's name.
        watermark = self.journal.read_erasure_watermark()
        collected = self._collect_split_inputs(
            original_uuid,
            episode_uuids=episode_uuids,
            new_name=new_name,
            namespace=namespace,
        )
        if isinstance(collected, dict):
            return collected
        plan, captured, normalized_name, resolved_namespace = collected
        if not execute:
            return {
                "status": "preview",
                "original_uuid": str(original_uuid),
                "counts": _counts_from_fields(_plan_fields(plan)),
                **_plan_fields(plan),
            }
        return self._with_scalar_state(
            self._run_split(
                original_uuid=str(original_uuid),
                plan=plan,
                captured=captured,
                normalized_name=normalized_name,
                resolved_namespace=resolved_namespace,
                name_embedding=name_embedding,
                watermark=watermark,
            ),
            undo=False,
        )

    def _collect_split_inputs(
        self,
        original_uuid: str,
        *,
        episode_uuids: object,
        new_name: object,
        namespace: str | None,
    ) -> tuple[SplitPlan, dict[str, object], str, str] | dict[str, object]:
        signals = self.graph_adapter.fetch_node_signals([str(original_uuid)])
        signal = signals.get(str(original_uuid)) if isinstance(signals, Mapping) else None
        if signal is None or not getattr(signal, "exists", False):
            return _refused(NOT_FOUND, {"uuid": str(original_uuid)})
        resolved_namespace = normalize_namespace(getattr(signal, "namespace", ""))
        if namespace is not None and normalize_namespace(namespace) != resolved_namespace:
            return _refused(NOT_FOUND, {"uuid": str(original_uuid)})
        try:
            es.check_split_eligible(signal)
            normalized_name = es.normalize_split_name(new_name)
        except es.SplitRefused as exc:
            return _refused(exc.code, exc.details)
        captured = self.graph_adapter.capture_node_state(str(original_uuid))
        if captured is None:
            return _refused(NOT_FOUND, {"uuid": str(original_uuid)})
        try:
            visible = self.graph_adapter.list_split_episodes(
                str(original_uuid), namespace=resolved_namespace
            )
            picks = es.select_episodes(
                captured, episode_uuids, visible_episode_uuids=visible
            )
            groundings = self.graph_adapter.fetch_split_groundings(str(original_uuid))
            plan = es.plan_split(captured, picks, assertions=groundings)
        except es.SplitRefused as exc:
            return _refused(exc.code, exc.details)
        return plan, captured, normalized_name, resolved_namespace

    def _build_forward_snapshot(
        self,
        *,
        captured: Mapping[str, object],
        normalized_name: str,
        name_embedding: object,
    ) -> str | dict[str, object]:
        labels = captured.get("labels")
        label_list = [str(x) for x in labels] if isinstance(labels, (list, tuple)) else []
        try:
            snapshot = es.build_split_snapshot(
                name=normalized_name, name_embedding=name_embedding, labels=label_list
            )
            snapshot_json = ms.dumps(snapshot)
            es.load_split_snapshot(snapshot)
        except es.SplitRefused as exc:
            return _refused(EMBEDDING_UNAVAILABLE, exc.details)
        except ms.SnapshotTooLargeError:
            return _refused(SNAPSHOT_TOO_LARGE, {"reason": "snapshot_too_large"})
        except ms.SnapshotSchemaError as exc:
            if "name_embedding" in str(exc):
                return _refused(EMBEDDING_UNAVAILABLE, {"reason": "invalid"})
            return _refused(INVALID_SNAPSHOT, {"reason": type(exc).__name__})
        return snapshot_json

    def _run_split(
        self,
        *,
        original_uuid: str,
        plan: SplitPlan,
        captured: Mapping[str, object],
        normalized_name: str,
        resolved_namespace: str,
        name_embedding: object,
        watermark: ErasureWatermark,
    ) -> dict[str, object]:
        snapshot_json = self._build_forward_snapshot(
            captured=captured,
            normalized_name=normalized_name,
            name_embedding=name_embedding,
        )
        if isinstance(snapshot_json, dict):
            return snapshot_json

        new_uuid = str(uuidlib.uuid4())
        split_op_id = uuidlib.uuid4().hex
        before_state = self.graph_adapter.fetch_split_state(
            original_uuid, new_uuid, split_op_id
        )
        if es.classify_split_state(before_state) != es.STATE_BEFORE:
            return _refused(CHANGED, {"uuid": original_uuid, "reason": "not_before"})
        before_fp = es.split_state_fingerprint(before_state, op_id=split_op_id)
        after_fp = es.split_state_fingerprint(
            SplitState(
                original_present=True,
                new_node=es.NEW_FROM_THIS_SPLIT,
                audit_recorded=True,
            ),
            op_id=split_op_id,
        )

        blocking = find_unmerge_blocking_split(
            self.journal,
            moved_fact_uuids=sorted(plan.moved_fact_uuids),
            own_op_id=split_op_id,
        )
        if blocking is not None:
            return _unmerge_refusal(
                blocking,
                op_id=split_op_id,
                original_uuid=original_uuid,
                new_uuid=new_uuid,
            )

        try:
            self._decision_store().record(original_uuid, new_uuid, mpd.KEEP_SEPARATE)
        except Exception as exc:  # noqa: BLE001 -- fail closed before preparing anything
            return _refused(BAN_NOT_RECORDED, {"error": type(exc).__name__})

        requested_at = _utc_now_iso()
        audit_entry = es.build_split_audit_entry(
            op_id=split_op_id, new_uuid=new_uuid, at=requested_at, plan=plan
        )
        request: dict[str, object] = {
            "op_id": split_op_id,
            "original_uuid": original_uuid,
            "new_uuid": new_uuid,
            "namespace": resolved_namespace,
            "episode_uuids": sorted(plan.episode_uuids),
            "moved_fact_uuids": sorted(plan.moved_fact_uuids),
            "moved_mention_count": int(plan.mentions_moved),
            "moved_source_keys": sorted(plan.moved_source_keys),
            "split_audit_entry": audit_entry,
            "requested_at": requested_at,
            "expected_before_sha256": before_fp,
        }
        token = oo.new_claim_token()
        try:
            self.journal.prepare(
                operation_kind=SPLIT_KIND,
                request_json=_canonical(request),
                target_uuid=original_uuid,
                target_key=pair_key(original_uuid, new_uuid),
                before_snapshot_json=snapshot_json,
                expected_after_sha256=after_fp,
                op_id=split_op_id,
                owner_token=token,
                erasure_watermark=watermark,
            )
        except Exception as exc:  # noqa: BLE001 -- includes pair/participant fencing
            return _refused(PREPARE_FAILED, {"error": str(exc)})
        return self._apply(
            request, owner_token=token, plan_fields=_plan_fields(plan)
        )

    # ------------------------------------------------------------------ forward apply
    def _load_forward_snapshot(self, row: Mapping[str, object]) -> es.SplitSnapshot:
        raw = row.get("before_snapshot_json")
        if not isinstance(raw, str) or not raw or is_erased_marker(raw):
            raise ms.SnapshotSchemaError("split snapshot is missing or erased")
        return es.load_split_snapshot(ms.loads(raw))

    def _classify_split_row(
        self, row: Mapping[str, object], request: Mapping[str, object]
    ) -> tuple[str, dict[str, object]]:
        op_id = _as_str(request["op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        expected_before = request.get("expected_before_sha256")
        expected_after = row.get("expected_after_sha256")
        state = self.graph_adapter.fetch_split_state(original, new_uuid, op_id)
        observed_fp = es.split_state_fingerprint(state, op_id=op_id)
        classification = es.classify_split_state(state)
        diag: dict[str, object] = {
            "op_id": op_id,
            "operation_kind": SPLIT_KIND,
            "original_uuid": original,
            "new_uuid": new_uuid,
            "observed_fp": observed_fp,
            "classification": classification,
            "expected_before": expected_before,
            "expected_after": expected_after,
        }
        if expected_after and observed_fp == expected_after:
            return WOULD_MARK_ALREADY_APPLIED, diag
        if expected_before is None:
            diag["observed_error"] = (
                "request has no expected_before_sha256; cannot verify precondition"
            )
            return WOULD_NEEDS_REVIEW, diag
        if observed_fp != expected_before:
            diag["observed_error"] = (
                f"split precondition drift: observed={observed_fp} "
                f"expected_before={expected_before} expected_after={expected_after} "
                f"classification={classification}"
            )
            return WOULD_NEEDS_REVIEW, diag
        try:
            self._load_forward_snapshot(row)
        except (TypeError, ValueError, KeyError, ms.SnapshotSchemaError) as exc:
            diag["observed_error"] = f"unreplayable row: {exc}"
            return WOULD_NEEDS_REVIEW, diag
        return WOULD_REPLAY, diag

    def _apply(
        self,
        request: Mapping[str, object],
        *,
        owner_token: str,
        plan_fields: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """Open this operation's ownership heartbeat, then run the shared body."""
        op_id = _as_str(request["op_id"])
        kind = UNDO_KIND if "split_op_id" in request else SPLIT_KIND
        with owned_mutation(
            self.journal, op_id, operation_kind=kind, owner_token=owner_token
        ):
            return self._apply_owned(
                request, owner_token=owner_token, plan_fields=plan_fields
            )

    def _apply_owned(
        self,
        request: Mapping[str, object],
        *,
        owner_token: str,
        plan_fields: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        if "split_op_id" in request:
            return self._apply_owned_undo(request, owner_token=owner_token)
        return self._apply_owned_split(
            request, owner_token=owner_token, plan_fields=plan_fields
        )

    def _apply_owned_split(
        self,
        request: Mapping[str, object],
        *,
        owner_token: str,
        plan_fields: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        op_id = _as_str(request["op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        row = self.journal.get(op_id) or {}
        outcome, diag = self._classify_split_row(row, request)
        if outcome == WOULD_MARK_ALREADY_APPLIED:
            settled = commit_or_settle(
                self.journal, op_id, owner_token=owner_token, after_graph_work=False,
                observed=f"split already applied observed_fp={diag['observed_fp']}",
            )
            return _split_result(
                request,
                fields=plan_fields,
                replayed=True,
                completed=settled == COMPLETED_BY_OTHER_OWNER,
            )
        if outcome == WOULD_NEEDS_REVIEW:
            self.journal.mark_needs_review(
                op_id, observed_error=str(diag["observed_error"]),
                owner_token=owner_token,
            )
            raise MergeDrift(
                f"split {original} -> {new_uuid} (op {op_id}): "
                f"{diag['observed_error']}; NOT mutating"
            )
        loaded = self._load_snapshot_for_apply(
            row, request=request, owner_token=owner_token
        )
        blocking = find_unmerge_blocking_split(
            self.journal,
            moved_fact_uuids=_str_list(request.get("moved_fact_uuids")),
            own_op_id=op_id,
        )
        if blocking is not None:
            self.journal.mark_failed(
                op_id,
                owner_token=owner_token,
                reason=f"{UNMERGE_IN_PROGRESS}: unmerge operation {blocking} is unresolved",
            )
            return _unmerge_refusal(
                blocking, op_id=op_id, original_uuid=original, new_uuid=new_uuid
            )
        return self._mutate_split(
            request,
            loaded=loaded,
            plan_fields=plan_fields,
            owner_token=owner_token,
        )

    def _load_snapshot_for_apply(
        self,
        row: Mapping[str, object],
        *,
        request: Mapping[str, object],
        owner_token: str,
    ) -> es.SplitSnapshot:
        try:
            return self._load_forward_snapshot(row)
        except (TypeError, ValueError, KeyError, ms.SnapshotSchemaError) as exc:
            observed = f"unreplayable row: {exc}"
            self.journal.mark_needs_review(
                _as_str(request["op_id"]), observed_error=observed, owner_token=owner_token
            )
            raise MergeDrift(observed) from exc

    def _mutate_split(
        self,
        request: Mapping[str, object],
        *,
        loaded: es.SplitSnapshot,
        plan_fields: Mapping[str, object] | None,
        owner_token: str,
    ) -> dict[str, object]:
        op_id = _as_str(request["op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        fenced_reason: str | None = None
        result: dict[str, int] | None = None
        try:
            result = self.graph_adapter.split_entity(
                original_uuid=original,
                new_uuid=new_uuid,
                op_id=op_id,
                name=loaded.name,
                name_embedding=list(loaded.name_embedding),
                labels=list(loaded.labels),
                episode_uuids=_str_list(request.get("episode_uuids")),
                moved_fact_uuids=_str_list(request.get("moved_fact_uuids")),
                moved_mention_count=_as_int(request.get("moved_mention_count")),
                audit_entry=_as_str(request.get("split_audit_entry")),
            )
        except Exception as exc:
            if isinstance(exc, CopyFenced):
                fenced_reason = _as_str(exc.reason)
            else:
                self._close_failed_split(request, owner_token=owner_token, exc=exc)
                raise
        if result is None:
            return self._adjudicate_split_abstention(
                request,
                fenced_reason=fenced_reason,
                plan_fields=plan_fields,
                owner_token=owner_token,
            )
        state = self.graph_adapter.fetch_split_state(original, new_uuid, op_id)
        if es.classify_split_state(state) != es.STATE_AFTER:
            observed = (
                f"split after-state drift classification={es.classify_split_state(state)} "
                f"observed={es.split_state_fingerprint(state, op_id=op_id)}"
            )
            quarantine_after_graph_work(
                self.journal, op_id, owner_token=owner_token, observed_error=observed
            )
            raise MergeDrift(f"split after-state drift for {original} -> {new_uuid} (op {op_id})")
        settled = commit_or_settle(
            self.journal, op_id, owner_token=owner_token, after_graph_work=True,
            observed="split verified after-state",
        )
        return _split_result(
            request,
            fields=plan_fields,
            applied=result,
            completed=settled == COMPLETED_BY_OTHER_OWNER,
        )

    def _close_failed_split(
        self,
        request: Mapping[str, object],
        *,
        owner_token: str,
        exc: BaseException,
    ) -> None:
        op_id = _as_str(request["op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        expected_before = request.get("expected_before_sha256")

        def _prove_before() -> bool:
            state = self.graph_adapter.fetch_split_state(original, new_uuid, op_id)
            return (
                expected_before is not None
                and es.split_state_fingerprint(state, op_id=op_id) == expected_before
            )

        close_after_failed_mutation(
            self.journal, op_id, owner_token=owner_token, exc=exc, prove_before=_prove_before
        )

    def _adjudicate_split_abstention(
        self,
        request: Mapping[str, object],
        *,
        fenced_reason: str | None,
        plan_fields: Mapping[str, object] | None,
        owner_token: str,
    ) -> dict[str, object]:
        op_id = _as_str(request["op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        state = self.graph_adapter.fetch_split_state(original, new_uuid, op_id)
        classification = es.classify_split_state(state)
        if classification == es.STATE_BEFORE:
            reason = CHANGED if not fenced_reason else f"{CHANGED}: {fenced_reason}"
            self.journal.mark_failed(op_id, owner_token=owner_token, reason=reason)
            details: dict[str, object] = {
                "op_id": op_id,
                "original_uuid": original,
                "new_uuid": new_uuid,
            }
            if fenced_reason:
                details["fence_reason"] = fenced_reason
            return _refused(CHANGED, details)
        if classification == es.STATE_AFTER:
            settled = commit_or_settle(
                self.journal, op_id, owner_token=owner_token, after_graph_work=False,
                observed=f"split abstained ({fenced_reason}); graph already at after-state",
            )
            return _split_result(
                request, fields=plan_fields, replayed=True,
                completed=settled == COMPLETED_BY_OTHER_OWNER,
            )
        observed = (
            f"split abstained ({fenced_reason}) but graph is not at the before-state: "
            f"classification={classification}"
        )
        self.journal.mark_needs_review(op_id, observed_error=observed, owner_token=owner_token)
        raise MergeDrift(observed)

    # ------------------------------------------------------------------ undo
    def undo_split(
        self,
        split_op_id: str,
        *,
        namespace: str | None = None,
        execute: bool = False,
    ) -> dict[str, object]:
        """Undo a COMMITTED split. Refusals are structured results, never exceptions."""
        split_id = str(split_op_id)
        row = self.journal.get(split_id)
        if row is None or row.get("operation_kind") != SPLIT_KIND:
            return _refused(NOT_FOUND, {"split_op_id": split_id})
        try:
            split_request = json.loads(str(row.get("request_json") or ""))
        except (TypeError, ValueError):
            return _refused(NOT_FOUND, {"split_op_id": split_id})
        if not isinstance(split_request, dict):
            return _refused(NOT_FOUND, {"split_op_id": split_id})
        if namespace is not None and normalize_namespace(namespace) != normalize_namespace(
            split_request.get("namespace")
        ):
            return _refused(NOT_FOUND, {"split_op_id": split_id})
        state = row.get("state")
        if state == "REVERSED":
            return _refused(ALREADY_UNDONE, {"split_op_id": split_id})
        if state == "COMMITTED":
            committed = self.journal.committed_split_undo_op_ids(split_id)
            if committed:
                return _refused(
                    ALREADY_UNDONE,
                    {"split_op_id": split_id, "undo_op_ids": list(committed)},
                )
        else:
            return _refused(
                NOT_COMMITTED, {"split_op_id": split_id, "state": _as_str(state)}
            )
        collected = self._collect_undo_inputs(split_id, split_request)
        if isinstance(collected, dict):
            return collected
        record, _original_state, new_state = collected
        if not execute:
            return {
                "status": "preview",
                "split_op_id": split_id,
                "original_uuid": record.original_uuid,
                "new_uuid": record.new_uuid,
                "episode_uuids": list(record.episode_uuids),
                "moved_fact_uuids": list(record.moved_fact_uuids),
                "rebound_source_keys": list(record.rebound_source_keys),
                "counts": _undo_counts(new_state, record),
            }
        return self._with_scalar_state(
            self._run_undo(split_id, split_request, record), undo=True
        )

    def _rebound_source_keys(self, split_op_id: str) -> list[str]:
        """Source keys whose claims THIS split moved to N: the undo guard allows exactly those
        claim edges on N. A read error PROPAGATES — refusing an undo is safe, guessing ``[]`` is
        not (it would refuse every legitimate undo as an unrebound assertion)."""
        return [
            str(key)
            for key in self.graph_adapter.split_rebound_source_keys(split_op_id)
            if str(key)
        ]

    def _collect_undo_inputs(
        self, split_id: str, split_request: Mapping[str, object]
    ) -> tuple[SplitRecord, dict[str, object] | None, dict[str, object] | None] | dict[str, object]:
        rebound = self._rebound_source_keys(split_id)
        record = SplitRecord(
            op_id=split_id,
            original_uuid=_as_str(split_request["original_uuid"]),
            new_uuid=_as_str(split_request["new_uuid"]),
            episode_uuids=tuple(_str_list(split_request.get("episode_uuids"))),
            moved_fact_uuids=tuple(_str_list(split_request.get("moved_fact_uuids"))),
            rebound_source_keys=tuple(rebound),
        )
        original = self.graph_adapter.capture_node_state(record.original_uuid)
        new = self.graph_adapter.capture_node_state(record.new_uuid)
        groundings = self.graph_adapter.fetch_split_groundings(record.new_uuid)
        assertion_keys = [
            key for item in groundings if (key := _source_key(item)) is not None
        ]
        try:
            es.check_undo_allowed(
                record,
                original=original,
                new=new,
                new_assertion_source_keys=assertion_keys,
            )
        except es.SplitRefused as exc:
            return _refused(exc.code, exc.details)
        return record, original, new

    def _run_undo(
        self,
        split_id: str,
        split_request: Mapping[str, object],
        record: SplitRecord,
    ) -> dict[str, object]:
        state = self.graph_adapter.fetch_split_state(
            record.original_uuid, record.new_uuid, split_id
        )
        if es.classify_split_undo_state(state) != es.STATE_BEFORE:
            return _refused(
                CHANGED,
                {
                    "split_op_id": split_id,
                    "original_uuid": record.original_uuid,
                    "new_uuid": record.new_uuid,
                    "reason": "not_before",
                },
            )
        before_fp = es.split_state_fingerprint(state, op_id=split_id)
        after_fp = es.split_state_fingerprint(
            SplitState(
                original_present=True,
                new_node=es.NEW_ABSENT,
                audit_recorded=False,
            ),
            op_id=split_id,
        )
        undo_op_id = uuidlib.uuid4().hex
        requested_at = _utc_now_iso()
        request: dict[str, object] = {
            "op_id": undo_op_id,
            "split_op_id": split_id,
            "original_uuid": record.original_uuid,
            "new_uuid": record.new_uuid,
            "namespace": normalize_namespace(split_request.get("namespace")),
            "episode_uuids": sorted(record.episode_uuids),
            "moved_fact_uuids": sorted(record.moved_fact_uuids),
            "rebound_source_keys": list(record.rebound_source_keys),
            "split_audit_entry": _as_str(split_request.get("split_audit_entry")),
            "requested_at": requested_at,
            "expected_before_sha256": before_fp,
        }
        blocking = find_unmerge_blocking_split(
            self.journal,
            moved_fact_uuids=sorted(record.moved_fact_uuids),
            own_op_id=undo_op_id,
        )
        if blocking is not None:
            return _unmerge_refusal(
                blocking,
                op_id=undo_op_id,
                original_uuid=record.original_uuid,
                new_uuid=record.new_uuid,
                split_op_id=split_id,
            )
        token = oo.new_claim_token()
        try:
            self.journal.prepare(
                operation_kind=UNDO_KIND,
                request_json=_canonical(request),
                target_uuid=record.original_uuid,
                target_key=pair_key(record.original_uuid, record.new_uuid),
                expected_after_sha256=after_fp,
                reverses_op_id=split_id,
                op_id=undo_op_id,
                owner_token=token,
                # The undo deletes node N (the split's new entity); its namespace is the one the
                # forward request carried, recorded with the journal row (#895).
                departures=[Departure(record.new_uuid, str(request["namespace"]), KIND_NODE)],
            )
        except Exception as exc:  # noqa: BLE001
            return _refused(PREPARE_FAILED, {"error": str(exc)})
        return self._apply(request, owner_token=token)

    def _classify_undo_row(
        self, row: Mapping[str, object], request: Mapping[str, object]
    ) -> tuple[str, dict[str, object]]:
        op_id = _as_str(request["op_id"])
        split_id = _as_str(request["split_op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        expected_before = request.get("expected_before_sha256")
        expected_after = row.get("expected_after_sha256")
        state = self.graph_adapter.fetch_split_state(original, new_uuid, split_id)
        observed_fp = es.split_state_fingerprint(state, op_id=split_id)
        classification = es.classify_split_undo_state(state)
        diag: dict[str, object] = {
            "op_id": op_id,
            "operation_kind": UNDO_KIND,
            "split_op_id": split_id,
            "original_uuid": original,
            "new_uuid": new_uuid,
            "observed_fp": observed_fp,
            "classification": classification,
            "expected_before": expected_before,
            "expected_after": expected_after,
        }
        if expected_after and observed_fp == expected_after:
            return WOULD_MARK_ALREADY_APPLIED, diag
        if expected_before is None:
            diag["observed_error"] = (
                "request has no expected_before_sha256; cannot verify precondition"
            )
            return WOULD_NEEDS_REVIEW, diag
        if observed_fp != expected_before:
            diag["observed_error"] = (
                f"split-undo precondition drift: observed={observed_fp} "
                f"expected_before={expected_before} expected_after={expected_after} "
                f"classification={classification}"
            )
            return WOULD_NEEDS_REVIEW, diag
        return WOULD_RESTORE, diag

    def _apply_owned_undo(
        self, request: Mapping[str, object], *, owner_token: str
    ) -> dict[str, object]:
        op_id = _as_str(request["op_id"])
        split_id = _as_str(request["split_op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        # Only ANOTHER undo blocks this one: recovery may already have committed this very op.
        committed = [
            undo_id
            for undo_id in self.journal.committed_split_undo_op_ids(split_id)
            if undo_id != op_id
        ]
        if committed:
            self.journal.mark_failed(
                op_id, owner_token=owner_token,
                reason=f"already_undone: committed undo(s) {committed}",
            )
            return _refused(
                ALREADY_UNDONE,
                {"op_id": op_id, "split_op_id": split_id, "undo_op_ids": committed},
            )
        row = self.journal.get(op_id) or {}
        outcome, diag = self._classify_undo_row(row, request)
        if outcome == WOULD_MARK_ALREADY_APPLIED:
            settled = commit_or_settle(
                self.journal, op_id, owner_token=owner_token, after_graph_work=False,
                observed=f"split undo already applied observed_fp={diag['observed_fp']}",
            )
            self._finish_undo(split_id, original, new_uuid, owner_token=owner_token)
            return _undo_result(
                request, replayed=True,
                completed=settled == COMPLETED_BY_OTHER_OWNER,
            )
        if outcome == WOULD_NEEDS_REVIEW:
            self.journal.mark_needs_review(
                op_id, observed_error=str(diag["observed_error"]),
                owner_token=owner_token,
            )
            raise MergeDrift(
                f"undo split {original} -> {new_uuid} (op {op_id}): "
                f"{diag['observed_error']}; NOT mutating"
            )
        blocking = find_unmerge_blocking_split(
            self.journal,
            moved_fact_uuids=_str_list(request.get("moved_fact_uuids")),
            own_op_id=op_id,
        )
        if blocking is not None:
            self.journal.mark_failed(
                op_id,
                owner_token=owner_token,
                reason=f"{UNMERGE_IN_PROGRESS}: unmerge operation {blocking} is unresolved",
            )
            return _unmerge_refusal(
                blocking,
                op_id=op_id,
                original_uuid=original,
                new_uuid=new_uuid,
                split_op_id=split_id,
            )
        return self._mutate_undo(request, owner_token=owner_token)

    def _mutate_undo(
        self, request: Mapping[str, object], *, owner_token: str
    ) -> dict[str, object]:
        op_id = _as_str(request["op_id"])
        split_id = _as_str(request["split_op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        fenced_reason: str | None = None
        result: dict[str, int] | None = None
        try:
            result = self.graph_adapter.undo_split_entity(
                original_uuid=original,
                new_uuid=new_uuid,
                op_id=split_id,
                episode_uuids=_str_list(request.get("episode_uuids")),
                moved_fact_uuids=_str_list(request.get("moved_fact_uuids")),
                rebound_source_keys=_str_list(request.get("rebound_source_keys")),
                audit_entry=_as_str(request.get("split_audit_entry")),
            )
        except Exception as exc:
            if isinstance(exc, CopyFenced):
                fenced_reason = _as_str(exc.reason)
            else:
                self._close_failed_undo(request, owner_token=owner_token, exc=exc)
                raise
        if result is None:
            return self._adjudicate_undo_abstention(
                request, fenced_reason=fenced_reason, owner_token=owner_token
            )
        state = self.graph_adapter.fetch_split_state(original, new_uuid, split_id)
        if es.classify_split_undo_state(state) != es.STATE_AFTER:
            observed = (
                "split-undo after-state drift classification="
                f"{es.classify_split_undo_state(state)} observed="
                f"{es.split_state_fingerprint(state, op_id=split_id)}"
            )
            quarantine_after_graph_work(
                self.journal, op_id, owner_token=owner_token, observed_error=observed
            )
            raise MergeDrift(
                f"split-undo after-state drift for {original} -> {new_uuid} (op {op_id})"
            )
        settled = commit_or_settle(
            self.journal, op_id, owner_token=owner_token, after_graph_work=True,
            observed="split undo verified after-state",
        )
        self._finish_undo(split_id, original, new_uuid, owner_token=owner_token)
        return _undo_result(
            request, applied=result, completed=settled == COMPLETED_BY_OTHER_OWNER
        )

    def _close_failed_undo(
        self,
        request: Mapping[str, object],
        *,
        owner_token: str,
        exc: BaseException,
    ) -> None:
        op_id = _as_str(request["op_id"])
        split_id = _as_str(request["split_op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        expected_before = request.get("expected_before_sha256")

        def _prove_before() -> bool:
            state = self.graph_adapter.fetch_split_state(original, new_uuid, split_id)
            return (
                expected_before is not None
                and es.split_state_fingerprint(state, op_id=split_id) == expected_before
            )

        close_after_failed_mutation(
            self.journal, op_id, owner_token=owner_token, exc=exc, prove_before=_prove_before
        )

    def _adjudicate_undo_abstention(
        self,
        request: Mapping[str, object],
        *,
        fenced_reason: str | None,
        owner_token: str,
    ) -> dict[str, object]:
        op_id = _as_str(request["op_id"])
        split_id = _as_str(request["split_op_id"])
        original = _as_str(request["original_uuid"])
        new_uuid = _as_str(request["new_uuid"])
        state = self.graph_adapter.fetch_split_state(original, new_uuid, split_id)
        classification = es.classify_split_undo_state(state)
        if classification == es.STATE_BEFORE:
            reason = CHANGED if not fenced_reason else f"{CHANGED}: {fenced_reason}"
            self.journal.mark_failed(op_id, owner_token=owner_token, reason=reason)
            details: dict[str, object] = {
                "op_id": op_id,
                "split_op_id": split_id,
                "original_uuid": original,
                "new_uuid": new_uuid,
            }
            if fenced_reason:
                details["fence_reason"] = fenced_reason
            return _refused(CHANGED, details)
        if classification == es.STATE_AFTER:
            settled = commit_or_settle(
                self.journal, op_id, owner_token=owner_token, after_graph_work=False,
                observed=f"split undo abstained ({fenced_reason}); graph already at after-state",
            )
            self._finish_undo(split_id, original, new_uuid, owner_token=owner_token)
            return _undo_result(
                request, replayed=True, completed=settled == COMPLETED_BY_OTHER_OWNER
            )
        observed = (
            f"split undo abstained ({fenced_reason}) but graph is not at the before-state: "
            f"classification={classification}"
        )
        self.journal.mark_needs_review(op_id, observed_error=observed, owner_token=owner_token)
        raise MergeDrift(observed)

    def _finish_undo(
        self, split_id: str, original: str, new_uuid: str, *, owner_token: str
    ) -> None:
        try:
            self.journal.mark_reversed(split_id, owner_token=owner_token)
        except Exception as exc:  # noqa: BLE001 -- audit hygiene only; U is already committed
            logger.warning("could not mark split %s REVERSED: %s", split_id, exc)
        try:
            self._decision_store().clear(original, new_uuid)
        except Exception as exc:  # noqa: BLE001 -- the undo itself is committed
            logger.warning(
                "could not clear keep-separate ban for %s / %s: %s", original, new_uuid, exc
            )

    # ------------------------------------------------------------------ recovery
    def classify_prepared_row(
        self, row: Mapping[str, object]
    ) -> tuple[str, dict[str, object]]:
        """Classify ONE PREPARED split/undo row. Pure: performs no durable mutation."""
        op_id = _as_str(row.get("op_id"))
        kind = row.get("operation_kind")
        diagnostics: dict[str, object] = {"op_id": op_id, "operation_kind": kind}
        if kind not in _SPLIT_KINDS:
            return SKIP, diagnostics
        try:
            request = json.loads(str(row["request_json"]))
        except (TypeError, ValueError, KeyError):
            diagnostics["observed_error"] = "unparseable request_json"
            return WOULD_NEEDS_REVIEW, diagnostics
        if not isinstance(request, dict):
            diagnostics["observed_error"] = "unparseable request_json"
            return WOULD_NEEDS_REVIEW, diagnostics
        try:
            if kind == SPLIT_KIND:
                outcome, diag = self._classify_split_row(row, request)
            else:
                outcome, diag = self._classify_undo_row(row, request)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            diagnostics["observed_error"] = (
                f"unclassifiable row: {type(exc).__name__}: {exc}"
            )
            return WOULD_NEEDS_REVIEW, diagnostics
        diag.setdefault("operation_kind", kind)
        return outcome, diag

    def replay_prepared_row(
        self, row: Mapping[str, object], *, owner_token: str
    ) -> tuple[str, dict[str, object]]:
        """Replay ONE PREPARED split or split-undo row for an authority that claimed it."""
        op_id = _as_str(row["op_id"])
        kind = row.get("operation_kind")
        if kind not in _SPLIT_KINDS:
            return SKIPPED, {}
        try:
            request = json.loads(str(row["request_json"]))
        except (TypeError, ValueError):
            self.journal.mark_needs_review(
                op_id, observed_error="unparseable request_json", owner_token=owner_token
            )
            return DRIFTED, {"observed_error": "unparseable request_json"}
        if not isinstance(request, dict):
            self.journal.mark_needs_review(
                op_id, observed_error="unparseable request_json", owner_token=owner_token
            )
            return DRIFTED, {"observed_error": "unparseable request_json"}
        try:
            result = self._apply(request, owner_token=owner_token)
            if result.get("completed_by_other_owner"):
                return STALE, {
                    "observed_error": "completed by another owner during this claim",
                    "stale": True,
                }
            return REPLAYED, {}
        except StaleTransitionError as exc:
            logger.warning("split saga: op %s moved under the replay (stale): %s", op_id, exc)
            return STALE, {"observed_error": f"stale transition: {exc}", "stale": True}
        except MergeDrift as exc:
            return DRIFTED, {"observed_error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- one bad row must not abort the pass
            logger.warning("split saga: replay of op %s failed: %s", op_id, exc)
            return FAILED, {"observed_error": f"{type(exc).__name__}: {exc}"}

    def reconcile(self, *, limit: int = 500, dry_run: bool = True) -> dict[str, object]:
        """Classify the PREPARED backlog for split kinds. Observation only."""
        if not dry_run:
            raise NotImplementedError(
                "per-coordinator live reconciliation is disabled: recovery must go through the "
                "central dispatcher, which holds the reconciliation gate, checks operation "
                "ownership, and claims an abandoned row before mutating. Use reconcile() to "
                "classify, or replay_prepared_row() from an authority that already owns the rows."
            )
        return self._reconcile_sweep(limit=limit)

    def _reconcile_sweep(self, *, limit: int = 500) -> dict[str, object]:
        scanned = 0
        outcomes: list[dict[str, object]] = []
        for row in self.journal.list_by_state("PREPARED", limit=limit):
            scanned += 1
            outcome, diag = self.classify_prepared_row(row)
            entry: dict[str, object] = {
                "op_id": _as_str(row.get("op_id")),
                "operation_kind": row.get("operation_kind"),
                "outcome": outcome,
            }
            if "observed_error" in diag:
                entry["observed_error"] = diag["observed_error"]
            outcomes.append(entry)
        return {
            "replayed": 0,
            "drifted": 0,
            "failed": 0,
            "dry_run": True,
            "scanned": scanned,
            "counts": summarize_outcomes(outcomes),
            "outcomes": outcomes,
        }

    # ------------------------------------------------------------------ scalar state hook
    def _with_scalar_state(
        self, result: dict[str, object], *, undo: bool
    ) -> dict[str, object]:
        """Report ONE just-committed split / undo to the scalar-repair hook (public entry points
        only). Previews and refusals never reach the hook: they have nothing to move."""
        if result.get("status") != ("undone" if undo else "split"):
            return result
        out = dict(result)
        out["scalar_state"] = self._scalar_state_for_op(_as_str(result.get("op_id")), undo=undo)
        return out

    def _journaled_request(self, op_id: str) -> dict[str, object] | None:
        """The op's OWN journaled request (the single source of what it moves), or None."""
        row = self.journal.get(op_id)
        if not row:
            return None
        try:
            request = json.loads(str(row.get("request_json") or ""))
        except (TypeError, ValueError):
            return None
        return request if isinstance(request, dict) else None

    def _scalar_state_for_op(self, op_id: str, *, undo: bool) -> str:
        """"complete" | "pending" | "not_needed" for one committed op; NEVER raises and never
        re-runs the statement: a scalar failure can only report pending, never change the result."""
        try:
            request = self._journaled_request(op_id)
        except Exception as exc:  # noqa: BLE001 - scalar reporting must not fail a committed split
            logger.warning(
                "split coordinator: reading the journal for op %s failed: %s",
                op_id, type(exc).__name__)
            return SCALAR_PENDING
        if request is None:
            return SCALAR_PENDING
        keys = _str_list(request.get("rebound_source_keys" if undo else "moved_source_keys"))
        if not keys:
            return SCALAR_NOT_NEEDED                 # nothing of this op's to move
        if self.scalar_state is None:
            return SCALAR_PENDING                    # recovered ops are finished by the pass
        if undo:
            row: dict[str, object] = {
                "op_id": op_id,
                "split_op_id": _as_str(request.get("split_op_id")),
                "original_uuid": _as_str(request.get("original_uuid")),
                "new_uuid": _as_str(request.get("new_uuid")),
            }
            payload: dict[str, object] = {"committed_splits": [],
                                          "committed_split_undos": [row]}
            done_key = "split_undo_op_ids"
        else:
            row = {
                "op_id": op_id,
                "original_uuid": _as_str(request.get("original_uuid")),
                "new_uuid": _as_str(request.get("new_uuid")),
                "source_keys": keys,
            }
            payload = {"committed_splits": [row], "committed_split_undos": []}
            done_key = "split_op_ids"
        try:
            outcome = self.scalar_state.repair_split_reconciliations(**payload)
            completed = [str(x) for x in (outcome or {}).get(done_key) or []]
        except Exception as exc:  # noqa: BLE001 - scalar failure never hides a committed result
            logger.warning(
                "split coordinator: scalar repair for op %s raised %s; leaving it to the "
                "scheduled pass", op_id, type(exc).__name__)
            return SCALAR_PENDING
        return SCALAR_COMPLETE if op_id in completed else SCALAR_PENDING


__all__ = [
    "ALL_EPISODES",
    "ALREADY_UNDONE",
    "BAN_NOT_RECORDED",
    "CHANGED",
    "EMBEDDING_UNAVAILABLE",
    "EPISODE_NOT_LINKED",
    "INVALID_NAME",
    "INVALID_SNAPSHOT",
    "NOT_COMMITTED",
    "NOT_ELIGIBLE",
    "NOT_FOUND",
    "NO_EPISODES",
    "PREPARE_FAILED",
    "SCALAR_COMPLETE",
    "SCALAR_NOT_NEEDED",
    "SCALAR_PENDING",
    "SNAPSHOT_TOO_LARGE",
    "SPLIT_KIND",
    "TOO_MANY",
    "UNDO_BLOCKED",
    "UNDO_KIND",
    "UNMERGE_IN_PROGRESS",
    "SplitCoordinator",
    "SplitGraphAdapter",
    "SplitScalarState",
]
