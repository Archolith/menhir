"""Fence-reason classification for PublishFenced / FenceLost / CopyFenced.

Pure constants: no menhir imports. This is the single place that classifies every fence reason.

Transient reasons clear by themselves (another owner reclaimed, erase finishes, a re-claim
re-reads state); permanent reasons are structural and the same on every retry. Anything not in
either set is ``unknown`` and is treated as retryable by the enrichment failure classifier, which
the retry poller bounds with TRANSIENT_RETRY_CAP. ``twin_missing`` and ``twin_erasure_marker``
(episode_lifecycle_ready.py FenceLost) are deliberately unknown: whether they clear depends on the
erase, so they are neither requeued unbounded nor parked.
"""

from __future__ import annotations

from typing import Literal

__all__ = [
    "PERMANENT_FENCE_REASONS",
    "TRANSIENT_FENCE_REASONS",
    "REASON_EVIDENCE",
    "fence_reason_class",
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
        "rollback_pending",
        "undo_journal_unwritable",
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
        "rollback_failed",
        "rollback_unreadable",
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
    "rollback_pending": "falkor.py:_run_journaled_publish — a FalkorDBLite publish waits while an earlier failed publish in its namespace is not yet undone; transient, the next attempt finishes that undo first (#1347).",
    "undo_journal_unwritable": "falkor.py:_journaled_statement — a FalkorDBLite publish statement is not sent because its undo journal could not be written (a full or read-only disk); transient, a later attempt writes it (#1347).",
    "rollback_failed": "falkor_publish_undo.py:namespace_hold_reason — an earlier FalkorDBLite publish in the namespace failed to undo UNDO_FAILURE_LIMIT times; permanent, parked for an operator, who finds the journal under the database's .publish-undo folder (#1347).",
    "rollback_unreadable": "falkor_publish_undo.py:namespace_hold_reason — an undo journal for the namespace could not be read and was set aside as *.unreadable; permanent, an operator has to check the graph and remove the file (#1347).",
    "source_marked": "publish_fence.py:942 — execute_copy_fenced raises CopyFenced when a source has an ErasureMarker; transient, the erase finishes.",
    "uuid_not_reserved": "publish_fence.py:447 — _failed_check returns it when the episode uuid is not the claim's reserved twin; permanent, a structural mismatch.",
    "link_target_missing": "publish_fence.py:558 — MenhirPublishFence.after_write raises PublishFenced when the link wrote no twin; permanent, the same structural failure on every retry.",
    "namespace_mismatch": "publish_fence.py:428 — _failed_check returns it when the queue node's stored fence key differs from the claim namespace; permanent, structural.",
    "claim_namespace_blank": "publish_fence.py:426 — _failed_check returns it when the claim namespace key is blank; permanent, no fence can be locked for a blank key.",
    "key_node_missing": "publish_fence.py:921 — execute_copy_fenced raises CopyFenced when the key node is absent; permanent, structural.",
    "key_mismatch": "publish_fence.py:924 — execute_copy_fenced raises CopyFenced when the key does not match the claim; permanent, structural.",
    "stage_refused": "graphiti_observation_store.py:53 — StageRefused(PublishFenced) uses reason stage_refused; permanent, the staged row is ignored on every retry.",
}


def fence_reason_class(reason: str) -> Literal["permanent", "transient", "unknown"]:
    """Classify a fence reason as permanent, transient, or unknown."""
    if reason in PERMANENT_FENCE_REASONS:
        return "permanent"
    if reason in TRANSIENT_FENCE_REASONS:
        return "transient"
    return "unknown"
