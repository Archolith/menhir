"""Offline guard: both Falkor projection write queries supersede quarantined holds (#1335)."""

from __future__ import annotations

import ast
import inspect
import textwrap

import pytest

from menhir.infrastructure.falkor_backend.projection_lifecycle_core import _DIRTY_TARGETS_BODY
from menhir.infrastructure.falkor_backend.projection_lifecycle_reconcile import ProjectionReconcileMixin

_RETAINED_CLAUSE = "AND NOT coalesce(w.quarantine_generation = w.generation, false)"


def _reconcile_write_query() -> str:
    source = textwrap.dedent(inspect.getsource(ProjectionReconcileMixin.reconcile_all_targets))
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "UNWIND $targets AS row" in node.value
            and "AS retained" in node.value
        ):
            return node.value
    raise AssertionError("reconcile_all_targets write query not found")


@pytest.mark.parametrize(
    "query",
    [_DIRTY_TARGETS_BODY, _reconcile_write_query()],
    ids=["dirty_targets", "reconcile_all_targets"],
)
def test_write_query_supersedes_a_quarantined_hold(query: str) -> None:
    start = query.index("WITH w, row, coalesce(")
    end = query.index("AS retained", start)
    assert _RETAINED_CLAUSE in query[start:end]
