"""Shared namespace-filter helper for the work-artifact base modules.

Part of menhir.infrastructure.base.work_artifact_base; re-exported by that facade.
"""

from __future__ import annotations




def _safe_namespace_filter(namespace: str | None) -> str | None:
    """The READ counterpart of `_safe_namespace`.

    `_safe_namespace` is for WRITES, where an unspecified namespace must still land somewhere,
    so it substitutes the default. A read must not do that: substituting the default would turn
    "caller did not ask to be scoped" into "show only the default silo", silently hiding data
    from every existing unscoped caller. Isolation is opt-in, so absent means no filter.
    """
    value = (namespace or "").strip()
    return value or None
