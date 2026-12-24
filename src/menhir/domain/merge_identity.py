"""Order-independent identity for a merge PAIR (two party uuids, no survivors).

Lives in ``domain`` rather than in ``services.merge_coordinator`` so the durable pair-decision store
(``infrastructure.merge_pair_decisions``) can share the exact same key without importing the service
layer -- which would be a cycle, since the coordinator imports the store. ``merge_coordinator``
re-exports :func:`pair_key` from here so existing importers are unaffected.
"""

from __future__ import annotations

__all__ = ["pair_key"]


def pair_key(uuid_a: str, uuid_b: str) -> str:
    """Order-independent pair identity, so a reversed-direction merge of the same two nodes is
    fenced by the same journal key."""
    return "::".join(sorted([str(uuid_a), str(uuid_b)]))
