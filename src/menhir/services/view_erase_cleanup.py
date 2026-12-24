"""Operator cleanup that blanks Views retired by erasures done before #901.

Preview lists what an erasure left behind without writing anything. Apply blanks the listed
Views and clears the leftover name fields on repair receipts page by page, then re-lists the
targets to report what remains. Every page is safe to repeat, so an interrupted run is finished
by running it again.

This module holds no Cypher and never calls ``store.execute`` directly; the graph statements
live in ``menhir.infrastructure.view_erase_cleanup``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.view_erase_cleanup import (
    MAX_WRITE_ROWS,
    list_head_uuids,
    list_receipt_keys,
    list_target_views,
    walk_supersedes,
    write_blank_views,
    write_clear_receipts,
)


@dataclass(frozen=True)
class ViewEraseCleanupReport:
    """What the cleanup found, what it wrote, and what is left afterwards."""

    applied: bool
    views: int
    by_view_kind: dict[str, int]
    older_versions: int
    receipts: int
    view_uuids: tuple[str, ...]
    blanked: dict[str, int]
    skipped: int
    remaining: dict[str, int]

    @property
    def ok(self) -> bool:
        """Preview is always ok; apply is ok when the listing afterwards finds nothing left.

        A skipped row alone is not a failure: it stopped being a target before its write.
        """
        return not self.applied or not any(self.remaining.values())

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "applied": self.applied,
            "views": self.views,
            "by_view_kind": dict(self.by_view_kind),
            "older_versions": self.older_versions,
            "receipts": self.receipts,
            "view_uuids": list(self.view_uuids),
            "blanked": dict(self.blanked),
            "skipped": self.skipped,
            "remaining": dict(self.remaining),
        }

    def render(self) -> str:
        """Human-readable summary. It never prints a uuid, subject, name, key or text."""
        mode = "APPLIED" if self.applied else "PREVIEW"
        kinds = (
            ", ".join(f"{kind}={count}" for kind, count in sorted(self.by_view_kind.items()))
            or "none"
        )
        return "\n".join(
            [
                f"Erasure blank-views cleanup ({mode})",
                f"  Views to blank    : {self.views}",
                f"  older versions    : {self.older_versions}",
                f"  receipts to clear : {self.receipts}",
                f"  by view_kind      : {kinds}",
                (
                    f"  blanked           : views={self.blanked.get('views', 0)}, "
                    f"receipts={self.blanked.get('receipts', 0)}"
                ),
                f"  skipped           : {self.skipped}",
                (
                    f"  remaining         : views={self.remaining.get('views', 0)}, "
                    f"receipts={self.remaining.get('receipts', 0)}"
                ),
                f"  status            : {'OK' if self.ok else 'INCOMPLETE'}",
            ]
        )


def _list_heads(store: GraphExecutor, page_size: int) -> list[str]:
    heads: list[str] = []
    after = ""
    while True:
        page = list_head_uuids(store, after=after, limit=page_size)
        if not page:
            break
        heads.extend(page)
        after = page[-1]
        if len(page) < page_size:
            break
    return heads


def _list_receipts(store: GraphExecutor, page_size: int) -> list[str]:
    keys: list[str] = []
    after = ""
    while True:
        page = list_receipt_keys(store, after=after, limit=page_size)
        if not page:
            break
        keys.extend(page)
        after = page[-1]
        if len(page) < page_size:
            break
    return keys


def _list_targets(store: GraphExecutor, page_size: int) -> list[dict[str, Any]]:
    heads = _list_heads(store, page_size)
    if not heads:
        return []
    witnesses = walk_supersedes(store, heads, page_size=page_size)
    targets = list_target_views(
        store,
        sorted(witnesses),
        head_uuids=heads,
        page_size=page_size,
    )
    for target in targets:
        target["head"] = witnesses[str(target["uuid"])]
    return sorted(targets, key=lambda row: str(row["uuid"]))


def _count_by_kind(targets: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for target in targets:
        kind = str(target.get("view_kind") or "") or "unknown"
        counts[kind] = counts.get(kind, 0) + 1
    return dict(sorted(counts.items()))


def run_view_erase_cleanup(
    store: GraphExecutor, *, apply: bool = False, page_size: int = 200
) -> ViewEraseCleanupReport:
    """Preview or apply the cleanup; apply re-lists afterwards to report what remains."""
    if page_size < 1:
        raise ValueError("page_size must be positive")

    targets = _list_targets(store, page_size)
    receipt_keys = _list_receipts(store, page_size)
    blanked = {"views": 0, "receipts": 0}
    skipped = 0
    remaining = {"views": len(targets), "receipts": len(receipt_keys)}

    if apply:
        chunk_size = min(page_size, MAX_WRITE_ROWS)
        for start in range(0, len(targets), chunk_size):
            page = targets[start:start + chunk_size]
            rows = [
                {"uuid": str(target["uuid"]), "head": str(target["head"])}
                for target in page
            ]
            written = write_blank_views(store, rows)
            blanked["views"] += len(written)
            skipped += max(0, len(page) - len(written))
        for start in range(0, len(receipt_keys), chunk_size):
            page = receipt_keys[start:start + chunk_size]
            written = write_clear_receipts(store, page)
            blanked["receipts"] += len(written)
            skipped += max(0, len(page) - len(written))
        remaining = {
            "views": len(_list_targets(store, page_size)),
            "receipts": len(_list_receipts(store, page_size)),
        }

    return ViewEraseCleanupReport(
        applied=bool(apply),
        views=len(targets),
        by_view_kind=_count_by_kind(targets),
        older_versions=sum(1 for target in targets if not target["is_head"]),
        receipts=len(receipt_keys),
        view_uuids=tuple(sorted(str(target["uuid"]) for target in targets)),
        blanked=blanked,
        skipped=skipped,
        remaining=remaining,
    )


__all__ = ["ViewEraseCleanupReport", "run_view_erase_cleanup"]
