"""Tests for the pure conversion lineage contract in document_conversion."""

from __future__ import annotations

import hashlib
import json

import pytest

from menhir.domain.document_conversion import (
    CONVERSION_SCHEMA_VERSION,
    ConversionRendition,
    VerifiedConversionRendition,
    conversion_rendition_bytes,
    conversion_rendition_from_bytes,
    conversion_rendition_identity,
)
from menhir.domain.document_source import source_identity

NAMESPACE = "pi-core"
SOURCE_BYTES = b"original pdf bytes here"
DERIVED_BYTES = b"<html>derived</html>"
SOURCE_DIGEST = hashlib.sha256(SOURCE_BYTES).hexdigest()
DERIVED_DIGEST = hashlib.sha256(DERIVED_BYTES).hexdigest()
SETTINGS_DIGEST = hashlib.sha256(b"settings").hexdigest()
CONVERTED_AT = "2026-09-29T00:00:00+00:00"


def make_rendition(**overrides: object) -> ConversionRendition:
    values: dict[str, object] = {
        "namespace": NAMESPACE,
        "source_id": source_identity(NAMESPACE, SOURCE_DIGEST),
        "source_digest": SOURCE_DIGEST,
        "derived_digest": DERIVED_DIGEST,
        "converter_id": "pdf-bridge",
        "converter_version": "1.2.0",
        "converter_settings_digest": SETTINGS_DIGEST,
        "converted_at": CONVERTED_AT,
        "output_media_type": "text/html",
        "fidelity": "partial",
        "omissions": ("spreadsheet-formulas",),
        "warnings": ("hidden-sheets-not-converted",),
        "rendition_id": None,
    }
    values.update(overrides)
    if values["rendition_id"] is None:
        values["rendition_id"] = conversion_rendition_identity(
            namespace=values["namespace"],
            source_id=values["source_id"],
            source_digest=values["source_digest"],
            derived_digest=values["derived_digest"],
            converter_id=values["converter_id"],
            converter_version=values["converter_version"],
            converter_settings_digest=values["converter_settings_digest"],
            converted_at=values["converted_at"],
            output_media_type=values["output_media_type"],
            fidelity=values["fidelity"],
            omissions=values["omissions"],
            warnings=values["warnings"],
        )
    return ConversionRendition(**values)  # type: ignore[arg-type]


def make_verified() -> VerifiedConversionRendition:
    return VerifiedConversionRendition(
        rendition=make_rendition(),
        source_bytes=SOURCE_BYTES,
        derived_bytes=DERIVED_BYTES,
    )


def test_valid_rendition_roundtrip_and_identity() -> None:
    rendition = make_rendition()
    assert rendition.rendition_id == conversion_rendition_identity(
            namespace=rendition.namespace,
            source_id=rendition.source_id,
            source_digest=rendition.source_digest,
            derived_digest=rendition.derived_digest,
            converter_id=rendition.converter_id,
            converter_version=rendition.converter_version,
            converter_settings_digest=rendition.converter_settings_digest,
            converted_at=rendition.converted_at,
            output_media_type=rendition.output_media_type,
            fidelity=rendition.fidelity,
            omissions=rendition.omissions,
            warnings=rendition.warnings,
        )


def test_identity_is_deterministic_and_order_sensitive() -> None:
    first = conversion_rendition_identity(
            namespace=NAMESPACE,
            source_id=source_identity(NAMESPACE, SOURCE_DIGEST),
            source_digest=SOURCE_DIGEST,
            derived_digest=DERIVED_DIGEST,
            converter_id="c",
            converter_version="1",
            converter_settings_digest=SETTINGS_DIGEST,
            converted_at=CONVERTED_AT,
            output_media_type="text/html",
            fidelity="partial",
            omissions=("a",),
            warnings=("b",),
        )
    second = conversion_rendition_identity(
            namespace=NAMESPACE,
            source_id=source_identity(NAMESPACE, SOURCE_DIGEST),
            source_digest=SOURCE_DIGEST,
            derived_digest=DERIVED_DIGEST,
            converter_id="c",
            converter_version="1",
            converter_settings_digest=SETTINGS_DIGEST,
            converted_at=CONVERTED_AT,
            output_media_type="text/html",
            fidelity="partial",
            omissions=("a",),
            warnings=("b",),
        )
    swapped = conversion_rendition_identity(
            namespace=NAMESPACE,
            source_id=source_identity(NAMESPACE, SOURCE_DIGEST),
            source_digest=SOURCE_DIGEST,
            derived_digest=DERIVED_DIGEST,
            converter_id="c",
            converter_version="1",
            converter_settings_digest=SETTINGS_DIGEST,
            converted_at=CONVERTED_AT,
            output_media_type="text/html",
            fidelity="partial",
            omissions=("b",),
            warnings=("a",),
        )
    assert first == second
    assert first != swapped


def test_metadata_changes_change_identity() -> None:
    base = make_rendition()
    later = make_rendition(converted_at="2026-09-29T01:00:00+00:00")
    assert base.rendition_id != later.rendition_id


def test_tampered_source_id_is_refused() -> None:
    wrong = source_identity("other-ns", SOURCE_DIGEST)
    with pytest.raises(ValueError, match="source_id"):
        make_rendition(source_id=wrong)


def test_tampered_rendition_id_is_refused() -> None:
    with pytest.raises(ValueError, match="rendition_id"):
        make_rendition(rendition_id="0" * 64)


def test_tampered_namespace_is_refused() -> None:
    with pytest.raises(ValueError):
        make_rendition(namespace="foreign")
    with pytest.raises(ValueError):
        make_rendition(namespace="ns with spaces", source_id=source_identity("ns with spaces", SOURCE_DIGEST))


def test_tampered_digests_are_refused() -> None:
    with pytest.raises(ValueError, match="source_digest"):
        make_rendition(source_digest=SOURCE_DIGEST.upper())
    with pytest.raises(ValueError, match="source_digest"):
        make_rendition(source_digest="z" * 64)
    with pytest.raises(ValueError, match="derived_digest"):
        make_rendition(derived_digest=DERIVED_DIGEST[:-1] + "Z")
    with pytest.raises(ValueError, match="converter_settings_digest"):
        make_rendition(converter_settings_digest=123)


def test_malformed_field_types_are_refused() -> None:
    with pytest.raises(ValueError, match="namespace"):
        make_rendition(namespace=None)
    with pytest.raises(ValueError, match="converted_at"):
        make_rendition(converted_at="2026-09-29")
    with pytest.raises(ValueError, match="timezone-aware"):
        make_rendition(converted_at="2026-09-29T00:00:00")
    with pytest.raises(ValueError, match="UTC"):
        make_rendition(converted_at="2026-09-29T00:00:00+02:00")
    with pytest.raises(ValueError, match="output_media_type"):
        make_rendition(output_media_type="  ")
    with pytest.raises(ValueError, match="fidelity"):
        make_rendition(fidelity="lossless")
    with pytest.raises(ValueError, match="omissions"):
        make_rendition(omissions=["list-not-tuple"])
    with pytest.raises(ValueError, match="omissions"):
        make_rendition(omissions=(" ",))
    with pytest.raises(ValueError, match="warnings"):
        make_rendition(warnings=(1,))


def test_converter_pairing_is_enforced() -> None:
    with pytest.raises(ValueError, match="converter_id"):
        make_rendition(converter_id=None, converter_version="1.2.0")
    with pytest.raises(ValueError, match="converter_version"):
        make_rendition(converter_id="pdf-bridge", converter_version=None)
    with pytest.raises(ValueError, match="converter_id"):
        make_rendition(converter_id=" ", converter_version="1.2.0")


def test_pending_converter_rendition_is_representable() -> None:
    pending = make_rendition(converter_id=None, converter_version=None)
    assert pending.pending_converter
    assert not pending.complete_record_eligible


def test_pending_converter_refuses_verification() -> None:
    pending = make_rendition(converter_id=None, converter_version=None)
    with pytest.raises(ValueError, match="pending"):
        VerifiedConversionRendition(
            rendition=pending,
            source_bytes=SOURCE_BYTES,
            derived_bytes=DERIVED_BYTES,
        )


def test_fidelity_coverage_rules() -> None:
    with pytest.raises(ValueError, match="complete fidelity forbids omissions"):
        make_rendition(fidelity="complete", omissions=("x",), warnings=())
    assert not make_rendition(fidelity="complete", omissions=(), warnings=("x",)).complete_record_eligible
    with pytest.raises(ValueError, match="partial fidelity requires"):
        make_rendition(fidelity="partial", omissions=(), warnings=())
    assert not make_rendition(fidelity="unknown", omissions=(), warnings=()).complete_record_eligible


def test_complete_record_eligible_is_conservative() -> None:
    clean = make_rendition(fidelity="complete", omissions=(), warnings=())
    assert clean.complete_record_eligible
    partial = make_rendition()
    assert not partial.complete_record_eligible


def test_bytes_are_canonical_and_roundtrip_identically() -> None:
    rendition = make_rendition()
    data = conversion_rendition_bytes(rendition)
    text = data.decode("utf-8")
    assert text == json.dumps(
        json.loads(text), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    decoded = conversion_rendition_from_bytes(data)
    assert decoded == rendition
    assert conversion_rendition_bytes(decoded) == data


def test_from_bytes_refuses_duplicate_keys() -> None:
    rendition = make_rendition()
    text = conversion_rendition_bytes(rendition).decode("utf-8")
    duplicated = text.replace('"fidelity":', '"derived_digest": "' + DERIVED_DIGEST + '", "fidelity":', 1)
    with pytest.raises(ValueError, match="duplicate"):
        conversion_rendition_from_bytes(duplicated.encode("utf-8"))


def test_from_bytes_refuses_unknown_schema_version() -> None:
    rendition = make_rendition()
    value = json.loads(conversion_rendition_bytes(rendition).decode("utf-8"))
    value["conversion_schema_version"] = 2
    with pytest.raises(ValueError, match="conversion_schema_version"):
        conversion_rendition_from_bytes(json.dumps(value, sort_keys=True).encode("utf-8"))
    value["conversion_schema_version"] = True
    with pytest.raises(ValueError, match="conversion_schema_version"):
        conversion_rendition_from_bytes(json.dumps(value).encode("utf-8"))


def test_from_bytes_refuses_extra_keys_and_malformed_shapes() -> None:
    rendition = make_rendition()
    value = json.loads(conversion_rendition_bytes(rendition).decode("utf-8"))
    value["extra"] = 1
    with pytest.raises(ValueError, match="exactly"):
        conversion_rendition_from_bytes(json.dumps(value, sort_keys=True).encode("utf-8"))
    del value["extra"]
    value["omissions"] = "not-a-list"
    with pytest.raises(ValueError, match="omissions"):
        conversion_rendition_from_bytes(json.dumps(value, sort_keys=True).encode("utf-8"))
    with pytest.raises(ValueError, match="UTF-8 JSON"):
        conversion_rendition_from_bytes(b"{not json")
    with pytest.raises(ValueError, match="data must be bytes"):
        conversion_rendition_from_bytes("string")  # type: ignore[arg-type]


def test_verified_checks_bytes_and_copies_bytearrays() -> None:
    verified = make_verified()
    assert verified.source_bytes == SOURCE_BYTES
    assert verified.derived_bytes == DERIVED_BYTES
    mutable = VerifiedConversionRendition(
        rendition=make_rendition(),
        source_bytes=bytearray(SOURCE_BYTES),
        derived_bytes=bytearray(DERIVED_BYTES),
    )
    assert isinstance(mutable.source_bytes, bytes)
    assert isinstance(mutable.derived_bytes, bytes)


def test_verified_refuses_tampered_bytes() -> None:
    with pytest.raises(ValueError, match="source_bytes"):
        VerifiedConversionRendition(
            rendition=make_rendition(),
            source_bytes=b"tampered",
            derived_bytes=DERIVED_BYTES,
        )
    with pytest.raises(ValueError, match="derived_bytes"):
        VerifiedConversionRendition(
            rendition=make_rendition(),
            source_bytes=SOURCE_BYTES,
            derived_bytes=b"tampered",
        )
    with pytest.raises(ValueError, match="source_bytes must be bytes"):
        VerifiedConversionRendition(
            rendition=make_rendition(),
            source_bytes="text",  # type: ignore[arg-type]
            derived_bytes=DERIVED_BYTES,
        )


def test_schema_version_constant_is_exported() -> None:
    assert CONVERSION_SCHEMA_VERSION == 1


def test_pending_converter_never_claims_complete_record() -> None:
    pending = make_rendition(converter_id=None, converter_version=None,
        fidelity="complete", omissions=(), warnings=())
    assert not pending.complete_record_eligible


@pytest.mark.parametrize("field,value", [
    ("converter_id", "another-converter"), ("converter_version", "99"),
    ("converter_settings_digest", "a" * 64), ("converted_at", "2026-09-30T00:00:00Z"),
    ("output_media_type", "application/pdf"), ("fidelity", "unknown"),
    ("omissions", ("other",)), ("warnings", ("other",)),
    ("derived_digest", "b" * 64),
])
def test_receipt_identity_binds_every_conversion_detail(field, value):
    from dataclasses import replace
    original = make_rendition()
    with pytest.raises(ValueError, match="rendition_id"):
        replace(original, **{field: value})
    assert make_rendition(**{field: value}).rendition_id != original.rendition_id
