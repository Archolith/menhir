"""Online cases of the scheduled job ``erasure_retry``. Both engines.

Real fence, real checked deletes and a per-test SQLite journal, on the rig of
``test_erasure_attempt_replay_online``.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.services.erasure_retry import MAX_FAILURES, run_erasure_retries
from tests.test_erasure_attempt_replay_online import _Rig, rig  # noqa: F401 - fixture
from tests.test_erasure_resend_online import _crashed, _rows

pytestmark = [pytest.mark.online]


def _run(rig: _Rig) -> dict[str, Any]:  # noqa: F811
    """One job run with every retry time passed."""
    rig.sql(
        "UPDATE graph_operations SET erasure_next_retry_at = '2000-01-01T00:00:00+00:00' "
        "WHERE erasure_next_retry_at IS NOT NULL"
    )
    return run_erasure_retries(rig.adapter, journal=rig.journal)


def test_the_job_finishes_a_failed_namespace_erase(rig) -> None:  # noqa: F811
    rig.crash("namespace")
    assert rig.listed() and rig.exists(rig.target)

    out = _run(rig)

    assert out["finished"] == [rig.op_id]
    assert _rows(rig) == [(rig.op_id, "COMMITTED")]
    assert not rig.listed() and not rig.exists(rig.target)


def test_a_persistent_failure_ends_in_review_with_the_fence_closed(rig) -> None:  # noqa: F811
    rig.crash("namespace")

    def fail() -> None:
        rig.adapter.before_delete = fail  # the hook clears itself on each call
        raise RuntimeError("injected")

    rig.adapter.before_delete = fail
    runs = []
    for _ in range(MAX_FAILURES):
        runs.append(_run(rig))
        if runs[-1]["needs_review"]:
            break

    assert [run["failed"] for run in runs] == [1] * (MAX_FAILURES - 1) + [0]
    assert runs[-1]["needs_review"] == [rig.op_id]
    assert _rows(rig) == [(rig.op_id, "NEEDS_REVIEW")]
    assert rig.listed() and rig.exists(rig.target)


def test_one_run_finishes_a_memory_erase_waiting_behind_its_namespace(rig) -> None:  # noqa: F811
    memory = _crashed(rig, "memory")
    rig.op_id = memory  # ``listed`` looks for this op
    assert rig.listed()
    namespace = _crashed(rig, "namespace")

    out = _run(rig)

    assert out["finished"] == [namespace, memory]
    assert dict(_rows(rig)) == {memory: "COMMITTED", namespace: "COMMITTED"}
    assert not rig.listed() and not rig.exists(rig.target)
    rig.op_id = namespace
    assert not rig.listed()
