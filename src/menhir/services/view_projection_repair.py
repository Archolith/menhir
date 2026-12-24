"""One idempotent pass over durable generic View projection-repair receipts.

Each consolidation pass runs :meth:`run_pending` for the namespaces it processed, after its lanes
(#170 item 5). That is not a standalone always-on job: receipts of namespaces no pass visits wait
for one. Claims and transitions are lease- and token-conditional and rebuilds are deterministic;
a rebuild racing a lane write from another pass over the same namespace is not fenced here. A
receipt missing projection-identity fields (some namespace-deletion producers) fails retryably and
is retried on later passes.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Protocol

from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.infrastructure.view_projection_repair import ViewProjectionRepairClaim

logger = logging.getLogger(__name__)

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_REBUILD_FAILED_TEXT = "rebuild failed"


class RepairStore(Protocol):
    def claim_pending(
        self, *, owner_id: str, limit: int, lease_seconds: int,
        namespaces: list[str] | None = None, operation_id: str | None = None,
    ) -> list[ViewProjectionRepairClaim]: ...

    def complete(self, claim: ViewProjectionRepairClaim) -> bool: ...

    def fail(self, claim: ViewProjectionRepairClaim, error: str) -> bool: ...

    def release(self, claim: ViewProjectionRepairClaim) -> bool:
        """Return a claim to pending without recording a failure (optional capability)."""
        ...

    def terminal_not_rebuildable(
        self, claim: ViewProjectionRepairClaim, reason: str
    ) -> bool: ...


class ScalarProjectionRebuilder(Protocol):
    def rebuild_scalar_state(
        self, subject_uuid: str, *, namespace: str | None = None, source: str = "scalar-state",
        as_of: datetime | None = None,
    ) -> dict[str, Any]: ...

    def rebuild_scalar_history(
        self, subject_uuid: str, *, namespace: str | None = None, source: str = "scalar-history",
        as_of: datetime | None = None,
    ) -> dict[str, Any]: ...


class ViewProjectionRepairService:
    """Claim, dispatch, and conditionally finalize one bounded queue pass.

    Receipts record no View text: a failure detail is only an exception type name, an
    identifier-shaped rebuild field, or a fixed text.
    """

    _TERMINAL_KINDS = frozenset({"admission_audit"})

    def __init__(
        self,
        store: RepairStore,
        *,
        scalar_rebuilder: ScalarProjectionRebuilder,
    ) -> None:
        self._store = store
        self._scalar = scalar_rebuilder

    def run_pending(
        self,
        *,
        owner_id: str,
        limit: int = 25,
        lease_seconds: int = 300,
        namespaces: list[str] | None = None,
        operation_id: str | None = None,
        as_of: datetime | None = None,
    ) -> dict[str, Any]:
        """Run one bounded, idempotent claim/dispatch pass.

        Repeating the pass is safe: completed/terminal rows are not claimable, failures retain
        retry accounting, and all dispatched rebuild APIs are deterministic.  A stale owner cannot
        finalize after lease loss because every transition is token- and lease-conditional.
        ``namespaces`` limits the pass to those namespaces' receipts, ``operation_id`` to one
        producer's. ``as_of`` pins the scalar evaluation time (default: now, as the live fold).

        A rebuild raising ``GraphOperationNotImplemented`` propagates out of the pass
        (#1254): the current and all undispatched claims are first released back to
        pending (claim-time attempt increment undone, no failure recorded), so the
        abort neither burns retry budget nor leaves the batch leased until expiry.

        A rebuild the erase fence refuses (``CopyFenced``, ADR 0028) releases its claim the same
        way and the pass goes on; the summary then counts it under ``refused``.
        """
        claim_kwargs: dict[str, Any] = {
            "owner_id": owner_id, "limit": limit, "lease_seconds": lease_seconds,
        }
        if namespaces is not None:
            claim_kwargs["namespaces"] = list(namespaces)
        if operation_id is not None:
            claim_kwargs["operation_id"] = operation_id
        pinned: dict[str, Any] = {} if as_of is None else {"as_of": as_of}
        claims = self._store.claim_pending(**claim_kwargs)
        summary: dict[str, Any] = {
            "claimed": len(claims),
            "complete": 0,
            "failed": 0,
            "terminal_not_rebuildable": 0,
            "lost_claim": 0,
            "results": [],
        }
        for index, claim in enumerate(claims):
            try:
                outcome, detail = self._dispatch(claim, pinned)
                transitioned = self._transition(claim, outcome, detail)
            except GraphOperationNotImplemented:
                # Permanent capability gap (#1254): release this claim and every
                # undispatched one still leased by this pass, then surface the error.
                self._release_claims(claims[index:])
                raise
            except CopyFenced as fenced:
                self._release_claims([claim])
                summary["refused"] = summary.get("refused", 0) + 1
                summary["results"].append({
                    "repair_key": claim.repair_key, "view_kind": claim.view_kind,
                    "outcome": "refused", "detail": fenced.reason,
                })
                logger.info("view_projection_repair: refused %s (namespace=%s): %s; released",
                            claim.repair_key, claim.namespace, fenced.reason)
                continue
            if transitioned:
                summary[outcome] += 1
            else:
                summary["lost_claim"] += 1
            summary["results"].append({
                "repair_key": claim.repair_key,
                "view_kind": claim.view_kind,
                "outcome": outcome if transitioned else "lost_claim",
                "detail": detail,
            })
        return summary

    def _release_claims(self, claims: Iterable[ViewProjectionRepairClaim]) -> None:
        """Best-effort release of leased claims; never masks the error being surfaced."""
        release = getattr(self._store, "release", None)
        if release is None:
            return
        for claim in claims:
            try:
                release(claim)
            except Exception:  # noqa: BLE001 - the GONI being surfaced must not be masked
                logger.warning(
                    "view_projection_repair: could not release claim %s",
                    getattr(claim, "repair_key", "<unknown>"),
                )

    def _dispatch(
        self, claim: ViewProjectionRepairClaim, pinned: dict[str, Any] | None = None
    ) -> tuple[str, str]:
        pinned = pinned or {}
        kind = claim.view_kind.strip().lower()
        try:
            if kind in {"scalar_state", "scalar_history"}:
                missing = self._missing(claim, "view_key", "subject_uuid")
                if missing:
                    return "failed", self._missing_receipt_error(missing)
                if kind == "scalar_state":
                    result = self._scalar.rebuild_scalar_state(
                        claim.subject_uuid,
                        namespace=claim.namespace,
                        source="view-projection-repair",
                        **pinned,
                    )
                else:
                    result = self._scalar.rebuild_scalar_history(
                        claim.subject_uuid,
                        namespace=claim.namespace,
                        source="view-projection-repair",
                        **pinned,
                    )
                return self._rebuild_outcome(result)

            if kind == "timeline":
                return (
                    "terminal_not_rebuildable",
                    "timeline has no deterministic source-log rebuild API "
                    "(the event-history rebuild was archived)",
                )

            if kind == "counter":
                return (
                    "failed",
                    "counter repair requires honest namespace-wide reperception; "
                    "no safe deterministic rebuild API is registered",
                )

            if kind in self._TERMINAL_KINDS:
                return (
                    "terminal_not_rebuildable",
                    f"{kind} is an append-only legacy View without a deterministic rebuild API",
                )

            return (
                "terminal_not_rebuildable",
                f"unsupported View projection kind: {kind or '<missing>'}",
            )
        except GraphOperationNotImplemented:
            # Permanent capability gap, not a dispatch failure (#1254): surface it before
            # the broad catch so the claim is neither failed (no retry budget burned) nor
            # completed. The claim stays leased until expiry, then is reclaimable.
            raise
        except CopyFenced:
            raise  # not a dispatch failure: run_pending releases the claim
        except Exception as exc:  # noqa: BLE001 - durable queue must record dispatch failures
            return "failed", type(exc).__name__

    def _transition(
        self,
        claim: ViewProjectionRepairClaim,
        outcome: str,
        detail: str,
    ) -> bool:
        if outcome == "complete":
            return self._store.complete(claim)
        if outcome == "terminal_not_rebuildable":
            return self._store.terminal_not_rebuildable(claim, detail)
        return self._store.fail(claim, detail)

    @staticmethod
    def _rebuild_outcome(result: dict[str, Any]) -> tuple[str, str]:
        if bool(result.get("complete")):
            return "complete", "deterministic rebuild completed"
        reason = result.get("reason")
        if reason:
            return "failed", ViewProjectionRepairService._sanitize_rebuild_text(str(reason))
        for field in ("failed_slots", "stale_skipped", "abstained"):
            if result.get(field):
                return "failed", field
        error = result.get("error")
        if error not in (None, False, True, ""):
            if isinstance(error, BaseException):
                return "failed", type(error).__name__
            return "failed", ViewProjectionRepairService._sanitize_rebuild_text(str(error))
        return "failed", "rebuild returned complete=false"

    @staticmethod
    def _sanitize_rebuild_text(text: str) -> str:
        """Keep only a leading identifier; free text and anything after it is dropped."""
        head = text.split(":", 1)[0]
        if _IDENTIFIER.fullmatch(head):
            return head
        return _REBUILD_FAILED_TEXT

    @staticmethod
    def _missing(claim: ViewProjectionRepairClaim, *fields: str) -> list[str]:
        return [name for name in fields if not str(getattr(claim, name, "") or "").strip()]

    @staticmethod
    def _missing_receipt_error(fields: list[str]) -> str:
        return "repair receipt missing required projection identity fields: " + ", ".join(fields)
