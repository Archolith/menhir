"""Tests for the strict pure SourceClaim candidate JSON codec."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from menhir.domain.document_claim import (
    ActorMention,
    ConfirmPayload,
    CorrectionPayload,
    EntityLink,
    LinkPayload,
    RejectPayload,
    ReviewEntry,
    ReviewState,
    SourceClaim,
    UnlinkPayload,
    VerifiedSourceClaim,
)
from menhir.domain.document_citation import DocumentCitation
from menhir.domain.document_claim_codec import (
    CLAIM_SCHEMA_VERSION,
    MAX_CLAIM_DEPTH,
    MAX_CLAIM_SERIALIZED_BYTES,
    source_claim_bytes,
    source_claim_from_bytes,
)
from menhir.domain.document_time import IntervalEndpoint, TimeValue
from tests.domain.test_document_claim import (
    NATIVE_ONE,
    _claim,
    _converted_citation,
    _converted_verified,
    _native_citation,
    _native_verified,
    _pdf_citation,
    _pdf_verified,
)


def _time(**overrides: object) -> TimeValue:
    values: dict[str, object] = {"kind": "unknown", "basis": "codec-test-basis"}
    values.update(overrides)
    return TimeValue(**values)  # type: ignore[arg-type]


def _entry(
    decision: str,
    payload: object,
    *,
    review_id: str = "rev-1",
    prior: int = 1,
) -> ReviewEntry:
    if payload is None and decision == "confirm":
        payload = ConfirmPayload()
    if payload is None and decision == "reject":
        payload = RejectPayload()
    return ReviewEntry(
        review_id=review_id,
        reviewer="reviewer-1",
        at="2026-09-29T00:00:00Z",
        decision=decision,
        decision_payload=payload,  # type: ignore[arg-type]
        evidence=("ev-1",),
        reason="stated by source",
        prior_revision=prior,
        resulting_revision=prior + 1,
    )


def _decoded(claim: SourceClaim) -> SourceClaim:
    return source_claim_from_bytes(source_claim_bytes(claim))


def _doc(claim: SourceClaim | None = None) -> dict:
    return json.loads(source_claim_bytes(claim if claim else _claim()))


def _recode(doc: dict) -> SourceClaim:
    return source_claim_from_bytes(json.dumps(doc).encode("utf-8"))


def _dict_paths(node: object, path: tuple = ()) -> list[tuple]:
    paths: list[tuple] = []
    if "payload" in path:
        return paths  # Extension payloads are open mappings, not fixed codec shapes.
    if isinstance(node, dict):
        paths.append(path)
        for key, value in node.items():
            paths.extend(_dict_paths(value, path + (key,)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            paths.extend(_dict_paths(value, path + (index,)))
    return paths


def _at(doc: dict, path: tuple) -> object:
    node: object = doc
    for step in path:
        node = node[step]  # type: ignore[index]
    return node


def _mutated(doc: dict, path: tuple, transform) -> dict:
    copy = deepcopy(doc)
    if not path:
        return transform(copy)
    parent = copy
    for step in path[:-1]:
        parent = parent[step]
    parent[path[-1]] = transform(parent[path[-1]])
    return copy


class TestRoundTrips:
    def test_baseline_round_trip_and_canonical_form(self) -> None:
        claim = _claim()
        encoded = source_claim_bytes(claim)
        assert encoded.decode("utf-8") == json.dumps(
            _doc(claim), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        assert "\\u00ef" not in encoded.decode("utf-8")
        decoded = source_claim_from_bytes(encoded)
        assert isinstance(decoded, SourceClaim)
        assert not isinstance(decoded, VerifiedSourceClaim)
        assert decoded == claim
        assert source_claim_bytes(decoded) == encoded

    def test_schema_version_is_one_and_superseded_by_present(self) -> None:
        doc = _doc()
        assert doc["claim_schema_version"] == CLAIM_SCHEMA_VERSION == 1
        assert "superseded_by" in doc

    def test_superseded_and_granted_candidate_round_trip(self) -> None:
        claim = replace(_claim(), superseded_by="claim-2", grant_id="grant-1")
        decoded = _decoded(claim)
        assert decoded.superseded_by == "claim-2"
        assert decoded.grant_id == "grant-1"
        assert decoded == claim

    @pytest.mark.parametrize(
        "time",
        [
            _time(kind="day", day="2024-02-29"),
            _time(kind="instant", instant="2026-09-29T12:34:56.5Z"),
            _time(kind="month", month="2024-02"),
            _time(kind="year", year=2024),
            _time(
                kind="interval",
                interval_start=IntervalEndpoint(value="2020-01-01", precision="day"),
                interval_end=IntervalEndpoint(value="2020-03", precision="month"),
                reported_label="Q1 2020",
            ),
            _time(kind="unknown", reported_label="un dat\u00e9"),
        ],
    )
    def test_all_time_kinds_round_trip(self, time: TimeValue) -> None:
        claim = replace(_claim(), time=time)
        decoded = _decoded(claim)
        assert decoded.time == time
        assert decoded.time.reported_label == time.reported_label
        assert decoded.time.basis == time.basis

    def test_interval_endpoints_preserved(self) -> None:
        claim = replace(
            _claim(),
            time=_time(
                kind="interval",
                interval_start=IntervalEndpoint(value="2019", precision="year"),
                interval_end=IntervalEndpoint(value="2020-06", precision="month"),
            ),
        )
        decoded = _decoded(claim)
        assert decoded.time.interval_start == IntervalEndpoint("2019", "year")
        assert decoded.time.interval_end == IntervalEndpoint("2020-06", "month")

    def test_native_locator_round_trip(self) -> None:
        decoded = _decoded(_claim())
        assert decoded.spans[0].locator.kind == "text_range"
        assert decoded.spans[0].locator == _claim().spans[0].locator

    def test_pdf_locator_round_trip(self) -> None:
        verified = _pdf_verified()
        claim = replace(_claim(verified=None), spans=(_pdf_citation(verified),))
        decoded = _decoded(claim)
        assert decoded.spans[0].locator.kind == "pdf_page"
        assert decoded.spans[0].locator == claim.spans[0].locator

    def test_converted_locator_round_trip(self) -> None:
        verified = _converted_verified()
        claim = replace(_claim(), spans=(_converted_citation(verified),))
        decoded = _decoded(claim)
        assert decoded.spans == claim.spans

    def test_actors_and_entity_links_round_trip(self) -> None:
        actors = (
            ActorMention("m-1", "Ada Lovelace", None, None),
            ActorMention(
                "m-2",
                "Gr\u00e4fin",
                "author",
                EntityLink("entity-9", "decision-4", "linked"),
            ),
        )
        decoded = _decoded(replace(_claim(), actors=actors))
        assert decoded.actors == actors

    @pytest.mark.parametrize(
        "decision,payload,status",
        [
            ("confirm", None, "confirmed"),
            ("reject", None, "rejected"),
            ("link", LinkPayload("m-1", "entity-2"), "unreviewed"),
            ("unlink", UnlinkPayload("decision-7"), "unreviewed"),
        ],
    )
    def test_review_decisions_round_trip(self, decision, payload, status) -> None:
        entry = _entry(decision, payload)
        claim = replace(
            _claim(),
            revision=2,
            review=ReviewState(status=status, history=(entry,)),
        )
        decoded = _decoded(claim)
        assert decoded.review.status == status
        assert decoded.review.history[0].decision_payload == entry.decision_payload
        assert decoded == claim

    def test_correction_decision_full_round_trip(self) -> None:
        payload = CorrectionPayload(
            "1.2.3",
            {"value": 2, "nested": {"k": None, "xs": (1, 2)}},
            time=_time(kind="day", day="2024-01-01"),
            correction_of_review_id="rev-0",
            span_ids=("span-extra",),
            actors=(ActorMention("m-9", "Ada", "author", None),),
        )
        entry = _entry("correct", payload)
        claim = replace(
            _claim(),
            revision=2,
            review=ReviewState(status="corrected", history=(entry,)),
        )
        decoded = _decoded(claim)
        assert decoded.review.history[0].decision_payload == entry.decision_payload
        assert decoded == claim

    @pytest.mark.parametrize(
        "confidence",
        [Decimal("0.500"), Decimal("1E-10"), Decimal("-0.00"), Decimal("1")],
    )
    def test_confidence_spellings_round_trip(self, confidence: Decimal) -> None:
        claim = replace(_claim(), confidence=confidence)
        encoded = source_claim_bytes(claim)
        assert str(confidence).encode("utf-8") in encoded
        decoded = _decoded(claim)
        assert str(decoded.confidence) == str(confidence)
        assert decoded.confidence == confidence

    def test_unicode_combining_and_supplementary_round_trip(self) -> None:
        quote = "cafe\u0301 \U0001F600 na\u00efve \u2014 \U0001D11E"
        verified = _native_verified(quote)
        citation = _native_citation(verified)
        claim = replace(
            _claim(verified=verified),
            spans=(citation,),
            actors=(ActorMention("m-1", "A\U0001F600b", None, None),),
        )
        encoded = source_claim_bytes(claim)
        assert quote.encode("utf-8") in encoded
        assert _decoded(claim) == claim

    def test_empty_spans_payload_and_premise_lists_round_trip(self) -> None:
        claim = replace(
            _claim(),
            interpretation="inference",
            spans=(),
            premise_claim_ids=("p-1", "p-2"),
            payload={"value": None, "list": (True, 1.5, "x")},
        )
        decoded = _decoded(claim)
        assert decoded == claim
        assert decoded.payload["list"] == (True, 1.5, "x")

    def test_no_schema_callback_is_invoked(self) -> None:
        claim = replace(
            _claim(), payload_kind="never-registered-kind", payload={"anything": 1}
        )
        assert _decoded(claim) == claim


class TestEncodeRefusals:
    def test_requires_source_claim(self) -> None:
        with pytest.raises(TypeError):
            source_claim_bytes({"claim_id": "claim-1"})  # type: ignore[arg-type]

    def test_oversized_envelope_refused(self) -> None:
        verified = _native_verified(NATIVE_ONE)
        spans = tuple(
            DocumentCitation(
                span_id=f"span-{index}",
                representation_id=verified.representation.representation_id,
                unit_id="n1",
                locator=verified.payload.units[0].locator,
                char_start=0,
                char_end=len(NATIVE_ONE),
                quote=NATIVE_ONE,
            )
            for index in range(24000)
        )
        claim = replace(_claim(verified=verified), spans=spans)
        with pytest.raises(ValueError, match="MAX_CLAIM_SERIALIZED_BYTES"):
            source_claim_bytes(claim)

    def test_non_finite_payload_float_refused_on_encode(self) -> None:
        with pytest.raises(ValueError):
            claim = replace(_claim(), payload={"value": float("1e400")})
            source_claim_bytes(claim)


class TestDecodeInputGuards:
    def test_bytes_and_bytearray_only(self) -> None:
        encoded = source_claim_bytes(_claim())
        assert _decoded_source(encoded) is not None
        assert _decoded_source(bytearray(encoded)) is not None
        with pytest.raises(TypeError):
            source_claim_from_bytes(encoded.decode("utf-8"))  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            source_claim_from_bytes(None)  # type: ignore[arg-type]

    def test_invalid_utf8_refused(self) -> None:
        with pytest.raises(ValueError, match="UTF-8"):
            source_claim_from_bytes(b'{"claim_id": "\xff"}')

    def test_raw_input_size_bound(self) -> None:
        with pytest.raises(ValueError, match="MAX_CLAIM_SERIALIZED_BYTES"):
            source_claim_from_bytes(b" " * (MAX_CLAIM_SERIALIZED_BYTES + 1))

    def test_malformed_json_refused(self) -> None:
        with pytest.raises(ValueError):
            source_claim_from_bytes(b"{not json}")

    def test_deep_nesting_refused(self) -> None:
        deep = ("[" * 5000 + "]" * 5000).encode("utf-8")
        with pytest.raises(ValueError, match="depth|JSON"):
            source_claim_from_bytes(self._with_payload(deep))

    def test_depth_limit_message_at_boundary(self) -> None:
        deep = ("[" * (MAX_CLAIM_DEPTH + 1) + "]" * (MAX_CLAIM_DEPTH + 1)).encode(
            "utf-8"
        )
        with pytest.raises(ValueError, match="depth"):
            source_claim_from_bytes(self._with_payload(deep))

    def test_1e400_rejected_in_payload(self) -> None:
        with pytest.raises(ValueError, match="non-finite"):
            source_claim_from_bytes(self._with_payload(b'{"value":1e400}'))

    def test_deep_but_bounded_payload_round_trips(self) -> None:
        nested: object = "v"
        for _ in range(28):
            nested = [nested]
        payload_json = json.dumps({"v": nested})
        decoded = source_claim_from_bytes(
            self._with_payload(payload_json.encode("utf-8"))
        )
        node = decoded.payload["v"]
        for _ in range(28):
            node = node[0]
        assert node == "v"

    @staticmethod
    def _with_payload(payload_json: bytes) -> bytes:
        text = source_claim_bytes(_claim()).decode("utf-8")
        return text.replace('"payload":{"value":1}', '"payload":' + payload_json.decode()).encode("utf-8")


def _decoded_source(data: object) -> SourceClaim:
    return source_claim_from_bytes(data)  # type: ignore[arg-type]


class TestDuplicateKeys:
    def test_duplicate_root_key_refused(self) -> None:
        text = source_claim_bytes(_claim()).decode("utf-8")
        mutated = text.replace(
            '"authority":"advisory"',
            '"authority":"advisory","authority":"evil"',
            1,
        )
        assert mutated != text
        with pytest.raises(ValueError, match="duplicate"):
            source_claim_from_bytes(mutated.encode("utf-8"))

    def test_duplicate_nested_key_refused(self) -> None:
        text = source_claim_bytes(_claim()).decode("utf-8")
        mutated = text.replace('"basis":"', '"basis":"dupe","basis":"', 1)
        with pytest.raises(ValueError, match="duplicate"):
            source_claim_from_bytes(mutated.encode("utf-8"))

    def test_duplicate_key_in_payload_refused(self) -> None:
        text = source_claim_bytes(_claim()).decode("utf-8")
        mutated = text.replace('"payload":{"value":1}', '"payload":{"value":1,"value":2}')
        with pytest.raises(ValueError, match="duplicate"):
            source_claim_from_bytes(mutated.encode("utf-8"))


class TestExactKeysAtEveryNesting:
    def test_deleting_any_key_is_refused_everywhere(self) -> None:
        doc = _doc()
        for path in _dict_paths(doc):
            for key in list(_at(doc, path)):  # type: ignore[arg-type]
                mutated = _mutated(doc, path, lambda node, key=key: {
                    k: v for k, v in node.items() if k != key
                })
                with pytest.raises(ValueError):
                    _recode(mutated)

    def test_extra_key_is_refused_everywhere(self) -> None:
        doc = _doc()
        for path in _dict_paths(doc):
            mutated = _mutated(
                doc, path, lambda node: {**node, "surely_extra": 1}
            )
            with pytest.raises(ValueError, match="unexpected"):
                _recode(mutated)

    def test_correction_decision_payload_exact_keys(self) -> None:
        payload = CorrectionPayload("1.0.0", {"value": 1})
        entry = _entry("correct", payload)
        claim = replace(
            _claim(),
            revision=2,
            review=ReviewState(status="corrected", history=(entry,)),
        )
        doc = _doc(claim)
        entry_doc = doc["review"]["history"][0]
        entry_doc["decision_payload"]["granted"] = True
        with pytest.raises(ValueError, match="unexpected"):
            _recode(doc)

    def test_confirm_payload_must_be_exactly_empty(self) -> None:
        entry = _entry("confirm", None)
        claim = replace(
            _claim(),
            revision=2,
            review=ReviewState(status="confirmed", history=(entry,)),
        )
        doc = _doc(claim)
        doc["review"]["history"][0]["decision_payload"]["x"] = 1
        with pytest.raises(ValueError):
            _recode(doc)

    def test_confirm_and_reject_empty_payloads_round_trip(self) -> None:
        confirm = replace(
            _claim(),
            revision=2,
            review=ReviewState(status="confirmed", history=(_entry("confirm", None),)),
        )
        reject = replace(
            _claim(),
            revision=2,
            review=ReviewState(status="rejected", history=(_entry("reject", None),)),
        )
        assert _decoded(confirm).review.history[0].decision_payload is not None
        assert _decoded(reject).review.history[0].decision_payload is not None


class TestVersionsAndTypes:
    def test_unknown_schema_version_refused(self) -> None:
        doc = _doc()
        doc["claim_schema_version"] = 2
        with pytest.raises(ValueError, match="claim_schema_version"):
            _recode(doc)

    def test_bool_schema_version_refused(self) -> None:
        doc = _doc()
        doc["claim_schema_version"] = True
        with pytest.raises(ValueError, match="claim_schema_version"):
            _recode(doc)

    def test_string_schema_version_refused(self) -> None:
        doc = _doc()
        doc["claim_schema_version"] = "1"
        with pytest.raises(ValueError):
            _recode(doc)

    def test_bool_integer_fields_refused(self) -> None:
        doc = _doc()
        doc["revision"] = True
        with pytest.raises(ValueError):
            _recode(doc)
        doc = _doc()
        doc["spans"][0]["char_start"] = False
        with pytest.raises(ValueError):
            _recode(doc)
        year_doc = _doc(replace(_claim(), time=_time(kind="year", year=2024)))
        year_doc["time"]["year"] = True
        with pytest.raises(ValueError):
            _recode(year_doc)

    def test_wrong_scalars_refused_without_coercion(self) -> None:
        cases = [
            ("revision", "2"),
            ("claim_id", 5),
            ("spans", {}),
            ("actors", "actors"),
            ("premise_claim_ids", [1]),
            ("payload", []),
            ("superseded_by", 7),
            ("authority", None),
        ]
        for key, value in cases:
            doc = _doc()
            doc[key] = value
            with pytest.raises(ValueError):
                _recode(doc)

    def test_wrong_nested_scalars_refused(self) -> None:
        span_cases = [
            ("quote", 42),
            ("char_end", "3"),
            ("locator", "text_range"),
        ]
        for key, value in span_cases:
            doc = _doc()
            doc["spans"][0][key] = value
            with pytest.raises(ValueError):
                _recode(doc)
        doc = _doc()
        doc["spans"][0]["locator"]["coordinates"] = {"line_start": 1}
        with pytest.raises(ValueError):
            _recode(doc)
        doc = _doc()
        doc["spans"][0]["locator"]["coordinates"] = [["line_end", True], ["line_start", 1]]
        with pytest.raises(ValueError):
            _recode(doc)
        doc = _doc()
        doc["spans"][0]["locator"]["coordinates"] = [["line_end", 1, 2], ["line_start", 1]]
        with pytest.raises(ValueError):
            _recode(doc)
        doc = _doc()
        doc["review"]["history"] = {}
        with pytest.raises(ValueError):
            _recode(doc)

    def test_review_entry_scalars(self) -> None:
        doc = _doc(
            replace(
                _claim(),
                revision=2,
                review=ReviewState(status="confirmed", history=(_entry("confirm", None),)),
            )
        )
        entry = doc["review"]["history"][0]
        entry["evidence"] = "ev-1"
        with pytest.raises(ValueError):
            _recode(doc)
        doc = _doc(
            replace(
                _claim(),
                revision=2,
                review=ReviewState(status="confirmed", history=(_entry("confirm", None),)),
            )
        )
        doc["review"]["history"][0]["prior_revision"] = 1.0
        with pytest.raises(ValueError):
            _recode(doc)

    def test_unknown_decision_refused(self) -> None:
        doc = _doc()
        doc["review"]["history"] = [
            {
                "review_id": "rev-1",
                "reviewer": "r",
                "at": "2026-09-29T00:00:00Z",
                "decision": "escalate",
                "decision_payload": {},
                "evidence": ["ev-1"],
                "reason": "r",
                "prior_revision": 1,
                "resulting_revision": 2,
            }
        ]
        doc["revision"] = 2
        with pytest.raises(ValueError, match="decision"):
            _recode(doc)

    def test_decision_payload_mismatch_refused(self) -> None:
        doc = _doc()
        doc["review"]["history"] = [
            {
                "review_id": "rev-1",
                "reviewer": "r",
                "at": "2026-09-29T00:00:00Z",
                "decision": "confirm",
                "decision_payload": {"mention_id": "m-1"},
                "evidence": ["ev-1"],
                "reason": "r",
                "prior_revision": 1,
                "resulting_revision": 2,
            }
        ]
        doc["revision"] = 2
        with pytest.raises(ValueError):
            _recode(doc)


class TestConfidenceRefusals:
    @pytest.mark.parametrize(
        "value",
        [
            0.5,
            1,
            True,
            "",
            "abc",
            " 0.5",
            "0.5 ",
            "1_0",
            "NaN",
            "-NaN",
            "Infinity",
            "-Infinity",
            "1e-10",
            "0.5E+1",
            "+0.5",
            "1E+5",
            ".5",
            "01",
        ],
    )
    def test_bad_confidence_refused(self, value) -> None:
        doc = _doc()
        doc["confidence"] = value
        with pytest.raises(ValueError):
            _recode(doc)


class TestConstructorFailuresBecomeValueError:
    def test_malformed_values_surface_as_value_error(self) -> None:
        doc = _doc()
        doc["interpretation"] = "not-an-interpretation"
        with pytest.raises(ValueError):
            _recode(doc)
        doc = _doc()
        doc["time"]["kind"] = "decade"
        with pytest.raises(ValueError):
            _recode(doc)
        doc = _doc()
        doc["spans"][0]["locator"]["kind"] = "no_such_kind"
        with pytest.raises(ValueError):
            _recode(doc)
        doc = _doc()
        doc["time"]["day"] = "2024-13-45"
        doc["time"]["kind"] = "day"
        with pytest.raises(ValueError):
            _recode(doc)
        doc = _doc()
        doc["spans"][0]["char_end"] = 0
        with pytest.raises(ValueError):
            _recode(doc)
