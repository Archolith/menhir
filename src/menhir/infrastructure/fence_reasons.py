"""Fence-reason classification for PublishFenced / FenceLost / CopyFenced.

Pure constants: no menhir imports. This is the single place that classifies every fence reason.

Transient reasons clear by themselves (another owner reclaimed, erase finishes, a re-claim
re-reads state); permanent reasons are structural and the same on every retry. Anything not in
either set is ``unknown`` and is treated as retryable by the enrichment failure classifier, which
the retry poller bounds with TRANSIENT_RETRY_CAP. ``twin_missing`` and ``twin_erasure_marker``
(episode_lifecycle_ready.py FenceLost) are deliberately unknown: whether they clear depends on the
erase, so they are neither requeued unbounded nor parked. ``source_rederive_pending`` is unknown
for the same kind of reason: a repair clears the flag, but one that used up its requeues leaves it
set for ever, so the retry must be bounded. ``links_not_written`` (falkor_publish.py
PublishCapture.run) is unknown too: a retry normally writes the links, but a cause that stays would
fail every time, so it is neither requeued unbounded nor parked.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

__all__ = [
    "PERMANENT_FENCE_REASONS",
    "TRANSIENT_FENCE_REASONS",
    "REASON_EVIDENCE",
    "fence_reason_class",
    "SEVERAL_NAMESPACES",
    "refuse_removed_members",
    "removed_member_uuids",
    "resolve_refusal_detail",
    "several_namespaces_detail",
]

#: Reasons that clear on their own: requeue the claim and let a later attempt re-read state.
TRANSIENT_FENCE_REASONS = frozenset(
    {
        "queue_node_missing",
        "not_enriching",
        "owner_changed",
        "claim_instant_changed",
        "erasure_marker",
        "epoch_moved",
        "erasing_ops",
        "already_linked",
        "source_marked",
        "dispatch_abandoned",
        "no_read_epoch",
        "send_check_failed",
    }
)

#: Structural reasons: identical on every retry, so park for manual review instead of requeuing.
PERMANENT_FENCE_REASONS = frozenset(
    {
        "uuid_not_reserved",
        "link_target_missing",
        "namespace_mismatch",
        "claim_namespace_blank",
        "key_node_missing",
        "key_mismatch",
        "stage_refused",
        "retry_key_erased",
    }
)

#: One-line evidence of who raises each reason and why it is permanent or transient.
REASON_EVIDENCE = {
    "queue_node_missing": "publish_fence.py:424 — _failed_check returns it when the queue node is absent; transient, a later claim/reclaim may recreate it.",
    "not_enriching": "publish_fence.py:430 — _failed_check returns it when the queue node is no longer ENRICHING; transient, the claim moved on.",
    "owner_changed": "publish_fence.py:432 — _failed_check returns it when a different worker owns the node; transient, another owner reclaimed it.",
    "claim_instant_changed": "publish_fence.py:434 — _failed_check returns it when the claim instant no longer matches; transient, a stale attempt.",
    "erasure_marker": "publish_fence.py:436 — _failed_check returns it when an erasure marker is present; transient, the erase finishes.",
    "epoch_moved": "publish_fence.py:439 — _failed_check returns it when the fence epoch changed; transient, the erase epoch advanced.",
    "erasing_ops": "publish_fence.py:441 — _failed_check returns it while erasing ops are in flight; transient, the erase finishes.",
    "already_linked": "publish_fence.py:444 — _failed_check returns it when the twin is already linked; transient, finalize_from_link completes it on the next claim.",
    "dispatch_abandoned": "falkor_publish.py DISPATCH_GUARD_CYPHER — a Falkor publish command refuses itself when the settle barrier for its interrupted dispatch ran first; transient, only that abandoned dispatch is refused and a new claim publishes normally.",
    "source_marked": "publish_fence.py:942 — execute_copy_fenced raises CopyFenced when a source has an ErasureMarker; transient, the erase finishes.",
    "no_read_epoch": "typed_scalar_service.py — repair_pending_bindings raises CopyFenced when a row's namespace changed between its two reads, so no epoch was read for it; transient, the next pass reads that namespace first.",
    "send_check_failed": "enrichment_steps_extraction.py _publish_fence_guard — raises FenceLost when the fence check itself fails before a send; transient, nothing was sent, so the item is requeued and no attempt is spent.",
    "uuid_not_reserved": "publish_fence.py:447 — _failed_check returns it when the episode uuid is not the claim's reserved twin; permanent, a structural mismatch.",
    "link_target_missing": "publish_fence.py — MenhirPublishFence.after_write raises PublishFenced when the link wrote no twin (on Falkor, the composed command's commit or pending-finalize postcondition rolls it back); permanent, the same structural failure on every retry.",
    "namespace_mismatch": "publish_fence.py:428 — _failed_check returns it when the queue node's stored fence key differs from the claim namespace; permanent, structural.",
    "claim_namespace_blank": "publish_fence.py:426 — _failed_check returns it when the claim namespace key is blank; permanent, no fence can be locked for a blank key.",
    "key_node_missing": "publish_fence.py:921 — execute_copy_fenced raises CopyFenced when the key node is absent; permanent, structural.",
    "key_mismatch": "publish_fence.py:924 — execute_copy_fenced raises CopyFenced when the key does not match the claim; permanent, structural.",
    "retry_key_erased": "publish_fence.py — execute_copy_fenced raises CopyFenced when an ErasedRetryKey records the write's retry key; permanent, the record never expires.",
    "stage_refused": "graphiti_observation_store.py:53 — StageRefused(PublishFenced) uses reason stage_refused; permanent, the staged row is ignored on every retry.",
    "links_not_written": "falkor_publish.py PublishCapture.run — the composed command rolls back when Graphiti's MENTIONS or saved-fact link step wrote fewer links than rows; unknown, the endpoints are saved by the same command, so a retry normally links them, but a cause that stays would fail every time, so it is retried under the transient cap.",
}


def fence_reason_class(reason: str) -> Literal["permanent", "transient", "unknown"]:
    """Classify a fence reason as permanent, transient, or unknown."""
    if reason in PERMANENT_FENCE_REASONS:
        return "permanent"
    if reason in TRANSIENT_FENCE_REASONS:
        return "transient"
    return "unknown"


#: A conflict resolve that named no namespace found members in more than one.
SEVERAL_NAMESPACES = "several_namespaces"


def several_namespaces_detail(fence_keys: Iterable[object]) -> str | None:
    """Why a conflict resolve over members with these keys is refused; None when they share one."""
    keys = sorted({str(key or "default") for key in fence_keys})
    if len(keys) < 2:
        return None
    return (
        f"the group has members in {len(keys)} namespaces ({', '.join(keys)}); "
        "name one namespace to resolve its members only"
    )


def removed_member_uuids(rows: Iterable[Mapping[str, Any]]) -> set[str]:
    """The conflict members an earlier resolve already removed (freshness GONE)."""
    return {
        str(row["uuid"]) for row in rows if row.get("uuid") and row.get("freshness") == "GONE"
    }


def refuse_removed_members(removed: set[str], *, keep_uuid: str, remove_uuid: str | None) -> None:
    """Refuse a resolve that names a member an earlier resolve already removed (#1976)."""
    for argument, uuid in (("keep_uuid", keep_uuid), ("remove_uuid", remove_uuid)):
        if uuid in removed:
            raise ValueError(
                f"{argument} {uuid!r} was already removed by an earlier resolve. Nothing was "
                "changed. Name a live member, or use keep_both to close the group."
            )


def resolve_refusal_detail(reason: str) -> str:
    """What a conflict resolve refused by the fence tells its caller."""
    if reason == "source_rederive_pending":
        return (
            f"{reason}; a member is waiting for its text to be rebuilt after an erase; "
            "keep_both still works"
        )
    return f"{reason}; retry after the erasure finishes"
