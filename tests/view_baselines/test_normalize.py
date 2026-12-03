from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from tests.view_baselines.normalize import normalize

U1 = "3f2b8c1e-1111-4222-8333-944455556666"
U2 = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
H1 = "0123456789abcdef0123456789abcdef"


def test_uuids_numbered_by_first_appearance_in_sorted_key_order():
    out = normalize({"b": U1, "a": U2, "c": f"x-{U1}-y"})
    assert out == {"a": "<uuid:1>", "b": "<uuid:2>", "c": "x-<uuid:2>-y"}


def test_hex_uuid_and_keep_verbatim():
    out = normalize({"k": U1, "v": H1, "w": U2}, keep=[U1])
    assert out == {"k": U1, "v": "<uuid:1>", "w": "<uuid:2>"}


def test_wall_clock_keys_replaced_but_inputs_kept():
    out = normalize(
        {"created_at": "2026-12-02T10:00:00Z", "valid_at": "2026-01-01T00:00:00+00:00", "n": None},
        ts_keys=["created_at", "n"],
    )
    assert out["created_at"] == "<ts>"
    assert out["valid_at"] == "2026-01-01T00:00:00+00:00"
    assert out["n"] is None


def test_opaque_keys_replaced():
    out = normalize({"history_signature": "abc123", "other": "abc123", "e": ""},
                    opaque_keys=["history_signature", "e"])
    assert out == {"e": "", "history_signature": "<opaque>", "other": "abc123"}


def test_scalar_conversion_and_float_rounding():
    out = normalize(
        {"d": Decimal("12.50"), "t": datetime(2026, 1, 1, tzinfo=timezone.utc), "f": 0.123456},
        float_dp=4,
    )
    assert out == {"d": "12.50", "t": "2026-01-01T00:00:00+00:00", "f": 0.1235}


def test_list_order_is_semantic_unless_declared_unordered():
    data = {"ranked": ["b", "a"], "bag": [{"id": U2, "n": 2}, {"id": U1, "n": 1}]}
    out = normalize(data, unordered=["bag"])
    assert out["ranked"] == ["b", "a"]
    assert [r["n"] for r in out["bag"]] == [1, 2]
    assert [r["id"] for r in out["bag"]] == ["<uuid:1>", "<uuid:2>"]


def test_unordered_sort_independent_of_uuid_values():
    a = normalize({"bag": [{"id": U1, "n": 2}, {"id": U2, "n": 1}]}, unordered=["bag"])
    b = normalize({"bag": [{"id": U2, "n": 2}, {"id": U1, "n": 1}]}, unordered=["bag"])
    assert a == b


def test_idempotent():
    data = {"x": [U1, {"created_at": "now", "y": U2, "z": Decimal("1.5")}], "bag": [U2, U1]}
    kw = dict(keep=[], ts_keys=["created_at"], unordered=["bag"], float_dp=4)
    once = normalize(data, **kw)
    assert normalize(once, **kw) == once
