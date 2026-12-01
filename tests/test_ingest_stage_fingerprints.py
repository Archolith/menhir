"""Each declared ingest stage version is pinned to the behaviour it names (ADR 0011, D4).

The release gate only sees version constants. These fingerprints fail when the behaviour behind
a constant changes, so a change cannot ship under the old version. When one fails: bump the
stage's version constant, add the new fingerprint, and register a compatibility decision.
"""

from __future__ import annotations

import dataclasses
import json
from hashlib import sha256

import pytest

from menhir.domain.projection import evaluate_projection
from menhir.domain.secret_scrub import prepare_memory_text
from menhir.infrastructure.episode_lifecycle import QUEUE_SOURCE_CAPTURE_VERSION
from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION

pytestmark = pytest.mark.unit


def _digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, default=str)
    return sha256(encoded.encode("utf-8")).hexdigest()


_SOURCE_CORPUS = [
    "plain note about a meeting",
    "deploy token ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8" + " end",
    "aws AKIA" + "IOSFODNN7EXAMPLE" + " secret wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "password=hunter2 in a config line",
    "café — résumé \U0001f600",
    "x" * 9000,
    "line one\r\nline two\n\n\tindented",
]

#: Source capture is the scrubbed text the queue stores, under the default redact policy.
_SOURCE_FINGERPRINTS = {
    1: "04abb5b748c29c882c3c5463bfc85b5e264c6650866a1bfa97b1cecf2325e9ce",
}


def test_source_capture_matches_the_declared_version() -> None:
    captured = [
        [str(text), list(text.kinds)]
        for text in (prepare_memory_text(raw, policy="redact") for raw in _SOURCE_CORPUS)
    ]
    assert _SOURCE_FINGERPRINTS.get(QUEUE_SOURCE_CAPTURE_VERSION) == _digest(captured), (
        "queue source capture changed; bump QUEUE_SOURCE_CAPTURE_VERSION and record the new "
        "fingerprint"
    )


def _row(assertion_id, operation, value, valid_at, *, tier="user", attribute="owned", **extra):
    row = {
        "assertion_id": assertion_id,
        "subject_uuid": "entity-1",
        "subject_display": "Alice",
        "attribute": attribute,
        "scope": "",
        "value_kind": "number",
        "unit": "count",
        "operation": operation,
        "value": value,
        "valid_at": valid_at,
        "learned_at": valid_at,
        "evidence_tier": tier,
        "episode_uuid": f"episode-{assertion_id}",
        "absolute_semantics": "ordinary",
        "namespace": "default",
    }
    row.update(extra)
    return row


#: Targets covering a materialized state, an anchor plus delta, an ambiguous anchor, and expiry.
_PROJECTION_CORPUS = [
    _row("a1", "absolute", 10, "2026-01-01T00:00:00+00:00", attribute="plain"),
    _row("b1", "absolute", 10, "2026-01-01T00:00:00+00:00", attribute="anchored"),
    _row("b2", "delta", 2, "2026-01-02T00:00:00+00:00", tier="trusted_tool", attribute="anchored"),
    _row("c1", "absolute", 10, "2026-01-01T00:00:00+00:00", attribute="ambiguous"),
    _row("c2", "absolute", 11, "2026-01-01T00:00:00+00:00", attribute="ambiguous"),
    _row("d1", "absolute", 3, "2026-01-01T00:00:00+00:00", attribute="expiring"),
    _row("d2", "expire", None, "2026-01-05T00:00:00+00:00", attribute="expiring"),
]

_PROJECTION_FINGERPRINTS = {
    1: "b27af06bb1520bb0c10bea5bae3be4c119769884ee1678dd3f93b512de8b8bdf",
}


def _outcome(outcome: object) -> dict[str, object]:
    fields = dataclasses.asdict(outcome) if dataclasses.is_dataclass(outcome) else {}
    return {"type": type(outcome).__name__, **fields}


def test_scalar_projection_matches_the_declared_version() -> None:
    outcomes = sorted(
        (_outcome(o) for o in evaluate_projection(SCALAR_STATE_PROJECTION, _PROJECTION_CORPUS)),
        key=lambda o: json.dumps(o, sort_keys=True, default=str),
    )
    assert _PROJECTION_FINGERPRINTS.get(SCALAR_STATE_PROJECTION.version) == _digest(outcomes), (
        "scalar projection behaviour changed; bump SCALAR_STATE_PROJECTION.version and record "
        "the new fingerprint"
    )
