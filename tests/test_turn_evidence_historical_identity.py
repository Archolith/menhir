"""Byte-exact synthetic TurnEvidence vectors, intercepted before any graph statement."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from menhir.infrastructure import turn_evidence_repository_record as neo_record
from menhir.infrastructure.falkor_backend import _turn_evidence_cypher_evidence as falkor_record
from menhir.infrastructure.falkor_backend.turn_evidence import FalkorTurnEvidenceRepository
from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository

pytestmark = pytest.mark.unit

TEXT = "Caf\u00e9 has four blue cups."
PROMPT_HASH = "c99fd0b55354334c925daf5987595a69f6774e732021d62cfe43faee0c8634aa"
REQUEST = {
    "source_kind": "fixture-hook",
    "session_id": "fixture-session",
    "cwd": "/workspace/tiles",
}
RECEIPT = {
    "turn_id": "previous-fixture-turn",
    "created": False,
    "recorded_at": "2026-01-02T03:04:05Z",
    "occurred_at": "2026-01-01T01:02:03Z",
}

# Independent SHA-256 vectors from the documented bytes, not from either implementation.
# Derived: each UTF-8 field ends in NUL, including namespace. Supplied: scope, NUL, input key.
LEGACY_EMPTY_DERIVED = "5bb9d28f15d07910425faf2e0dc6fd6b2798a6bb927bfdf97072ac2b84c80a98"
LEGACY_EMPTY_SUPPLIED = "2b18c1eedc09f6b6346d3053eb25cfe94f3948da678984525fda7334494a0791"
DEFAULT_DERIVED = "3648dfc30524e4d987c7f5a33284f9e69771c60583eeb614270513fb3afa3288"


class NoGraph:
    def execute(self, *args: Any, **kwargs: Any) -> None:
        pytest.fail("identity vector must not generate or execute a graph statement")


@pytest.fixture(params=[TurnEvidenceRepository, FalkorTurnEvidenceRepository], ids=["neo4j", "falkor"])
def writer_boundary(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    payloads: list[dict[str, Any]] = []

    def intercept(_execute, *, params, **_expressions):
        payloads.append(deepcopy(params))
        return [dict(RECEIPT)]

    monkeypatch.setenv("MENHIR_SECRET_POLICY", "redact")
    monkeypatch.setattr(neo_record, "write_turn_evidence", intercept)
    monkeypatch.setattr(falkor_record, "write_turn_evidence", intercept)
    return request.param(NoGraph()), payloads


@pytest.mark.parametrize("supplied", [False, True], ids=["derived", "caller-supplied"])
@pytest.mark.parametrize(("scope", "stamp", "fence", "derived", "caller_key"), [
    pytest.param({}, "default", "default", LEGACY_EMPTY_DERIVED, LEGACY_EMPTY_SUPPLIED, id="omitted"),
    pytest.param({"namespace": None}, "default", "default", LEGACY_EMPTY_DERIVED, LEGACY_EMPTY_SUPPLIED, id="null"),
    pytest.param({"namespace": ""}, "", "default", LEGACY_EMPTY_DERIVED, LEGACY_EMPTY_SUPPLIED, id="empty"),
    pytest.param(
        {"namespace": "default"}, "default", "default", DEFAULT_DERIVED,
        "325aefbb58c01a92da2749fa5a7d36ec0f2594c23b7a3274b3cca239a8180d10", id="literal-default",
    ),
    pytest.param(
        {"namespace": "project-blue"}, "project-blue", "project-blue",
        "3af4bb7f21e64ce69db53b76c1f8351ed1ebfb749b55e970b8a5e440ef0e8707",
        "ab2744772d28b405fa3aeda1f1885156853d70b3feedb63b9bbd1837da21e286", id="named",
    ),
    pytest.param(
        {"namespace": "   "}, "   ", "default",
        "60bd7e50f3bba388c66a7a120e94c2dbda9504d33f0fc2c2e086478c1f4db901",
        "d68d37bd0992c789927fdb1df9be2075f273a507cc8e41ad3c01bf882e03d526", id="raw-space",
    ),
])
def test_historical_key_bytes_do_not_follow_stamp_or_fence(
    writer_boundary, scope, stamp, fence, derived, caller_key, supplied,
) -> None:
    repo, payloads = writer_boundary
    request_fields = {**REQUEST, **scope, "text": f"  {TEXT}  ", "prompt_id": "  prompt-fixture-1  "}
    if supplied:
        request_fields["turn_key"] = "receipt-fixture-42"
    assert repo.record_turn_evidence(**request_fields) == RECEIPT

    payload, = payloads
    expected_key = caller_key if supplied else derived
    assert payload["turn_key"] == expected_key
    assert payload["operation_id"] == "turn-evidence:" + expected_key
    assert payload["namespace"] == stamp
    assert payload["namespace_key"] == fence
    assert payload["text"] == TEXT
    assert payload["prompt_hash"] == PROMPT_HASH


@pytest.mark.parametrize("prompt_id", [None, " \t "], ids=["omitted-id", "blank-id"])
def test_text_fallback_hashes_before_storage_truncates(writer_boundary, prompt_id) -> None:
    repo, payloads = writer_boundary
    prefix = "blue tile " * 800
    prompt_fields = {} if prompt_id is None else {"prompt_id": prompt_id}
    for tail in ("red", "green"):
        repo.record_turn_evidence(**REQUEST, **prompt_fields, namespace="default", text=prefix + tail)

    assert [payload["text"] for payload in payloads] == [prefix, prefix]
    assert [payload["prompt_length"] for payload in payloads] == [8003, 8005]
    assert [payload["turn_key"] for payload in payloads] == [
        "a1239654e3ac8f3ad301b749204786b0681dd497b513141ecf611d1264c43a78",
        "a4c1bbcf4d1dd12c35e1b4815409eb79e47ce3204c3811cf7b0116c4185c9a2e",
    ]


def test_no_prompt_id_uses_trimmed_utf8_bytes(writer_boundary) -> None:
    repo, payloads = writer_boundary
    repo.record_turn_evidence(**REQUEST, namespace="default", text=f"  {TEXT}  ")
    payload, = payloads
    assert payload["turn_key"] == "62191ad9e82aa51c79daf4ca3623681fa0e5b12d4c3d1341a0f2e7015b01815c"
    assert payload["text"] == TEXT and payload["prompt_hash"] == PROMPT_HASH


def test_no_prompt_id_hashes_redacted_text_not_input(writer_boundary) -> None:
    repo, payloads = writer_boundary
    # Deliberately nonfunctional text; the real scrubber recognizes the keyword.
    repo.record_turn_evidence(
        **REQUEST, namespace="default", text='  Caf\u00e9 demo password = "fixture-only-01234"  ',
    )
    payload, = payloads
    assert payload["text"] == 'Caf\u00e9 demo password = "[REDACTED:Secret Keyword]"'
    assert payload["prompt_hash"] == "dddaec7374db044b48749197a0770bc03d35dc172b83236bc836ea2f00dd0c0c"
    assert payload["turn_key"] == "184c72e8d78637dc43abc10d4cd98b70101736ec751ca4e7b6ccfb99d847753e"


def test_derived_seed_uses_the_legacy_utf8_replacement_policy(writer_boundary) -> None:
    repo, payloads = writer_boundary
    repo.record_turn_evidence(**REQUEST, text="tile \ud800 label")
    payload, = payloads
    assert payload["turn_key"] == "53bdbb7af136565116768e9ea5c1eb3470ec823356cdf83a8da52b703934ac1e"


@pytest.mark.parametrize("turn_key_fields", [{}, {"turn_key": None}, {"turn_key": ""}])
def test_missing_optional_fields_and_empty_caller_key_keep_derived_bytes(writer_boundary, turn_key_fields) -> None:
    repo, payloads = writer_boundary
    repo.record_turn_evidence(text=TEXT, prompt_id="prompt-fixture-1", **turn_key_fields)
    payload, = payloads
    assert payload["turn_key"] == "280f4317a1c8bb2f7e89463c5e98857c1c97f21feb003e43418439ae73eaed56"


def test_prompt_id_is_stable_across_text_changes_but_not_across_distinct_turns(writer_boundary) -> None:
    repo, payloads = writer_boundary
    for prompt_id, text in (
        ("prompt-fixture-1", TEXT),
        ("prompt-fixture-1", "Four blue cups are on the table."),
        ("prompt-fixture-2", TEXT),
    ):
        repo.record_turn_evidence(**REQUEST, namespace="default", text=text, prompt_id=prompt_id)

    assert [payload["turn_key"] for payload in payloads] == [
        DEFAULT_DERIVED,
        DEFAULT_DERIVED,
        "938da540999f33168ca7eeabea72e55a07a39adbfb024487c71a7fab30a2d581",
    ]
