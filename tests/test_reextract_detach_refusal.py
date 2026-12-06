"""Pure refusal checks for the in-place re-extraction detach (#469)."""

import pytest

from menhir.infrastructure.episode_reextract_detach import detach_refusal

Q_UUID = "q1"


def _ok_row(**overrides):
    row = {
        "key": "default",
        "state": "READY",
        "twin_uuid": "t1",
        "not_erased": True,
        "no_marker": True,
        "twin_no_marker": True,
        "erasing_ops": 0,
        "twin_found": True,
        "twin_owner": "q1",
        "anchored_turns": 0,
        "anchored_views": 0,
        "anchored_assertions": 0,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("namespace_key", [None, "default"])
def test_ok_row_passes(namespace_key):
    assert detach_refusal(_ok_row(), Q_UUID, namespace_key=namespace_key) is None


def test_missing_row():
    assert detach_refusal(None, Q_UUID, namespace_key=None) == "queue_node_missing"


def test_namespace_mismatch():
    assert detach_refusal(_ok_row(), Q_UUID, namespace_key="other") == "namespace_mismatch"


def test_erased():
    assert detach_refusal(_ok_row(not_erased=False), Q_UUID, namespace_key=None) == "erased"


@pytest.mark.parametrize("overrides", [{"no_marker": False}, {"twin_no_marker": False}])
def test_erasure_marker(overrides):
    assert detach_refusal(_ok_row(**overrides), Q_UUID, namespace_key=None) == "erasure_marker"


def test_erasing_ops():
    assert detach_refusal(_ok_row(erasing_ops=1), Q_UUID, namespace_key=None) == "erasing_ops"


@pytest.mark.parametrize("state", ["PENDING", "ENRICHING", "FAILED", None])
def test_not_ready(state):
    assert detach_refusal(_ok_row(state=state), Q_UUID, namespace_key=None) == "not_ready"


@pytest.mark.parametrize("twin_uuid", [None, ""])
def test_not_linked(twin_uuid):
    assert detach_refusal(_ok_row(twin_uuid=twin_uuid), Q_UUID, namespace_key=None) == "not_linked"


def test_twin_missing():
    assert detach_refusal(_ok_row(twin_found=False), Q_UUID, namespace_key=None) == "twin_missing"


@pytest.mark.parametrize("twin_owner", ["someone-else", None])
def test_twin_owner_mismatch(twin_owner):
    assert (
        detach_refusal(_ok_row(twin_owner=twin_owner), Q_UUID, namespace_key=None)
        == "twin_owner_mismatch"
    )


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"anchored_turns": 1}, "twin_anchored_turns"),
        ({"anchored_views": 2}, "twin_anchored_views"),
        ({"anchored_assertions": 1}, "twin_anchored_assertions"),
    ],
)
def test_twin_anchored(overrides, reason):
    assert detach_refusal(_ok_row(**overrides), Q_UUID, namespace_key=None) == reason


def test_erasure_precedes_state():
    row = _ok_row(not_erased=False, state="PENDING")
    assert detach_refusal(row, Q_UUID, namespace_key=None) == "erased"


def test_erasing_ops_precedes_state():
    row = _ok_row(erasing_ops=1, state="PENDING")
    assert detach_refusal(row, Q_UUID, namespace_key=None) == "erasing_ops"
