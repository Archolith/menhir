"""Tests for the pure deep-frozen JSON payload helpers.

Covers: deep freezing with defensive copies, allowed/refused JSON value types, depth
and size limits, cycle refusal, canonical byte encoding, strict decoding (UTF-8, no
duplicate keys, no NaN/infinity, mapping root), and absence of Unicode normalization.
"""

from __future__ import annotations

import math
from decimal import Decimal
from types import MappingProxyType

import pytest

from menhir.domain.document_payload import (
    MAX_CANONICAL_PAYLOAD_BYTES,
    MAX_PAYLOAD_DEPTH,
    canonical_payload_bytes,
    freeze_payload,
    payload_from_bytes,
)


def _deep(level: int) -> object:
    value: object = {"leaf": True}
    for _ in range(level):
        value = {"nest": value}
    return value


# ---------------------------------------------------------------------------
# freeze_payload
# ---------------------------------------------------------------------------


class TestFreezePayload:
    @pytest.mark.unit
    def test_freezes_nested_mappings_and_sequences(self) -> None:
        frozen = freeze_payload({"a": {"b": [1, {"c": None}]}, "d": (2, 3)})
        assert isinstance(frozen, MappingProxyType)
        assert isinstance(frozen["a"], MappingProxyType)
        assert frozen["a"]["b"] == (1, {"c": None})
        assert frozen["d"] == (2, 3)

    @pytest.mark.unit
    def test_defensive_copy_input_mutation_does_not_leak(self) -> None:
        inner = {"b": 1}
        source = {"a": inner}
        frozen = freeze_payload(source)
        inner["b"] = 999
        source["a"] = None
        assert frozen["a"]["b"] == 1

    @pytest.mark.unit
    def test_scalar_values_pass_through(self) -> None:
        payload = {
            "s": "text",
            "b": True,
            "i": 7,
            "f": 1.5,
            "n": None,
        }
        frozen = freeze_payload(payload)
        assert dict(frozen) == payload

    @pytest.mark.unit
    def test_nonfinite_floats_refused(self) -> None:
        with pytest.raises(ValueError, match="finite"):
            freeze_payload({"x": float("nan")})
        with pytest.raises(ValueError, match="finite"):
            freeze_payload({"x": float("inf")})
        with pytest.raises(ValueError, match="finite"):
            freeze_payload({"x": float("-inf")})

    @pytest.mark.unit
    def test_non_json_values_refused(self) -> None:
        for bad in (Decimal("1.5"), b"bytes", {1, 2}, object()):
            with pytest.raises(TypeError):
                freeze_payload({"x": bad})

    @pytest.mark.unit
    def test_non_string_keys_refused(self) -> None:
        with pytest.raises(TypeError, match="keys"):
            freeze_payload({1: "one"})

    @pytest.mark.unit
    def test_cycle_refused(self) -> None:
        payload: dict[str, object] = {"a": 1}
        payload["self"] = payload
        with pytest.raises(ValueError, match="cycle"):
            freeze_payload(payload)

    @pytest.mark.unit
    def test_nested_cycle_refused(self) -> None:
        inner: list[object] = []
        payload = {"a": [inner, inner]}
        inner.append(payload)
        with pytest.raises(ValueError, match="cycle"):
            freeze_payload(payload)

    @pytest.mark.unit
    def test_depth_within_limit_accepted(self) -> None:
        value = _deep(MAX_PAYLOAD_DEPTH)
        frozen = freeze_payload(value)  # type: ignore[arg-type]
        assert isinstance(frozen, MappingProxyType)

    @pytest.mark.unit
    def test_depth_beyond_limit_refused(self) -> None:
        value = _deep(MAX_PAYLOAD_DEPTH + 1)
        with pytest.raises(ValueError, match="MAX_PAYLOAD_DEPTH"):
            freeze_payload(value)  # type: ignore[arg-type]

    @pytest.mark.unit
    def test_non_mapping_input_refused(self) -> None:
        with pytest.raises(TypeError):
            freeze_payload([{"a": 1}])  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# canonical_payload_bytes
# ---------------------------------------------------------------------------


class TestCanonicalPayloadBytes:
    @pytest.mark.unit
    def test_deterministic_sorted_compact_encoding(self) -> None:
        first = canonical_payload_bytes({"b": 1, "a": {"d": [1, 2], "c": "x"}})
        second = canonical_payload_bytes({"a": {"c": "x", "d": [1, 2]}, "b": 1})
        assert first == second
        assert first == b'{"a":{"c":"x","d":[1,2]},"b":1}'

    @pytest.mark.unit
    def test_roundtrip_via_decode(self) -> None:
        payload = {"kind": "widget", "count": 3, "ratio": 0.5, "tags": ["a", "b"]}
        decoded = payload_from_bytes(canonical_payload_bytes(payload))
        assert decoded == freeze_payload(payload)

    @pytest.mark.unit
    def test_oversized_payload_refused(self) -> None:
        payload = {"pad": "x" * (MAX_CANONICAL_PAYLOAD_BYTES + 1)}
        with pytest.raises(ValueError, match="MAX_CANONICAL_PAYLOAD_BYTES"):
            canonical_payload_bytes(payload)


# ---------------------------------------------------------------------------
# payload_from_bytes
# ---------------------------------------------------------------------------


class TestPayloadFromBytes:
    @pytest.mark.unit
    def test_root_whitespace_permitted(self) -> None:
        decoded = payload_from_bytes(b'\n  {"a": 1}  \n')
        assert dict(decoded) == {"a": 1}

    @pytest.mark.unit
    def test_result_is_frozen(self) -> None:
        decoded = payload_from_bytes(b'{"a": {"b": [1, 2]}}')
        assert isinstance(decoded, MappingProxyType)
        assert isinstance(decoded["a"], MappingProxyType)
        assert isinstance(decoded["a"]["b"], tuple)

    @pytest.mark.unit
    def test_invalid_utf8_refused(self) -> None:
        with pytest.raises(ValueError, match="UTF-8"):
            payload_from_bytes(b'{"a": "\xff"}')

    @pytest.mark.unit
    def test_malformed_json_refused(self) -> None:
        with pytest.raises(ValueError):
            payload_from_bytes(b'{"a": }')

    @pytest.mark.unit
    def test_duplicate_keys_refused(self) -> None:
        with pytest.raises(ValueError, match="duplicate"):
            payload_from_bytes(b'{"a": 1, "a": 2}')

    @pytest.mark.unit
    def test_nan_and_infinity_refused(self) -> None:
        for literal in (b"NaN", b"Infinity", b"-Infinity"):
            with pytest.raises(ValueError):
                payload_from_bytes(b'{"a": ' + literal + b"}")

    @pytest.mark.unit
    def test_non_mapping_root_refused(self) -> None:
        with pytest.raises(ValueError, match="object at the root"):
            payload_from_bytes(b"[1, 2, 3]")
        with pytest.raises(ValueError, match="object at the root"):
            payload_from_bytes(b'"text"')

    @pytest.mark.unit
    def test_non_bytes_input_refused(self) -> None:
        with pytest.raises(TypeError):
            payload_from_bytes('{"a": 1}')  # type: ignore[arg-type]

    @pytest.mark.unit
    def test_no_unicode_normalization(self) -> None:
        composed = "cafe\u0301"
        decoded = payload_from_bytes(
            canonical_payload_bytes({"name": composed})
        )
        assert decoded["name"] == composed
        assert decoded["name"] != "caf\u00e9"


# ---------------------------------------------------------------------------
# Limit sanity
# ---------------------------------------------------------------------------


class TestLimits:
    @pytest.mark.unit
    def test_limits_are_documented_values(self) -> None:
        assert MAX_PAYLOAD_DEPTH == 32
        assert MAX_CANONICAL_PAYLOAD_BYTES == 1024 * 1024

    @pytest.mark.unit
    def test_finite_float_edge_values_accepted(self) -> None:
        decoded = payload_from_bytes(
            canonical_payload_bytes({"max": 1.7976931348623157e308, "tiny": 5e-324})
        )
        assert math.isfinite(decoded["max"])
        assert decoded["tiny"] == 5e-324
