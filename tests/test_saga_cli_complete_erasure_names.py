"""`menhir saga complete-erasure --memory/--namespace`: naming the erase's target.

Command layer only: ``_wiring`` and the operator call are replaced, so no database or graph is
opened. Whether a supplied name matches the row is the operator's decision.
"""

from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from menhir.cli import saga_ops
from menhir.services import saga_operator

pytestmark = [pytest.mark.unit]


@pytest.fixture
def complete_erasure_call(monkeypatch) -> Mock:
    call = Mock(return_value={"ok": True, "op_id": "op-1"})
    monkeypatch.setattr(saga_ops, "_wiring", lambda: nullcontext((Mock(), {}, Mock())))
    monkeypatch.setattr(saga_operator, "complete_erasure", call)
    return call


def _invoke(*args: str):
    from menhir.cli import app

    return CliRunner().invoke(app, ["saga", "complete-erasure", *args])


def test_memory_and_namespace_are_passed_through(complete_erasure_call):
    result = _invoke("op-1", "--by", "alice", "--memory", "mem-1", "--namespace", "ns-1")
    assert result.exit_code == 0
    args, kwargs = complete_erasure_call.call_args
    assert args[2] == "op-1"
    assert kwargs["by"] == "alice"
    assert kwargs["memory"] == "mem-1"
    assert kwargs["namespace"] == "ns-1"


def test_memory_and_namespace_default_to_none(complete_erasure_call):
    result = _invoke("op-1", "--by", "alice")
    assert result.exit_code == 0
    _args, kwargs = complete_erasure_call.call_args
    assert kwargs["memory"] is None
    assert kwargs["namespace"] is None
