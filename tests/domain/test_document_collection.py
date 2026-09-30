"""Domain tests for named document collections and their deterministic identity."""

from __future__ import annotations

from dataclasses import replace

import pytest

from menhir.domain.document_collection import (
    COLLECTION_IDENTITY_VERSION,
    DocumentCollection,
    collection_identity,
)

NAMESPACE = "collection-domain-test"
CREATED_AT = "2026-09-29T00:00:00+00:00"


def _collection(
    name: str = "reports",
    namespace: str = NAMESPACE,
    source_ids: tuple[str, ...] = (),
    created_at: str = CREATED_AT,
    revision: int = 1,
    collection_id: str | None = None,
) -> DocumentCollection:
    return DocumentCollection(
        collection_id=collection_id if collection_id is not None else collection_identity(namespace, name),
        namespace=namespace,
        name=name,
        source_ids=source_ids,
        created_at=created_at,
        revision=revision,
    )


class TestCollectionIdentity:
    def test_identity_is_deterministic_for_the_same_namespace_and_name(self) -> None:
        assert collection_identity(NAMESPACE, "reports") == collection_identity(NAMESPACE, "reports")

    def test_identity_differs_across_namespaces_and_names(self) -> None:
        assert collection_identity("ns-one", "reports") != collection_identity("ns-two", "reports")
        assert collection_identity(NAMESPACE, "reports") != collection_identity(NAMESPACE, "invoices")

    def test_identity_handles_unicode_names_deterministically(self) -> None:
        assert collection_identity(NAMESPACE, "r\u00e9ports-\u03a9") == collection_identity(NAMESPACE, "r\u00e9ports-\u03a9")
        assert collection_identity(NAMESPACE, "r\u00e9ports") != collection_identity(NAMESPACE, "reports")

    def test_identity_is_a_sha256_hex_digest_tagged_by_version(self) -> None:
        import hashlib
        import json

        payload = json.dumps(
            [COLLECTION_IDENTITY_VERSION, NAMESPACE, "reports"],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        assert collection_identity(NAMESPACE, "reports") == hashlib.sha256(
            payload.encode("utf-8")
        ).hexdigest()

    def test_identity_refuses_blank_oversized_names_but_preserves_whitespace(self) -> None:
        with pytest.raises(ValueError):
            collection_identity(NAMESPACE, "")
        with pytest.raises(ValueError):
            collection_identity(NAMESPACE, "   ")
        assert collection_identity(NAMESPACE, " x") != collection_identity(NAMESPACE, "x")
        with pytest.raises(ValueError):
            collection_identity(NAMESPACE, "x" * 257)
        with pytest.raises(ValueError):
            collection_identity("", "reports")

    def test_name_of_exactly_256_characters_is_accepted(self) -> None:
        assert len(collection_identity(NAMESPACE, "x" * 256)) == 64


class TestDocumentCollectionValidation:
    def test_collection_id_must_equal_the_deterministic_identity(self) -> None:
        with pytest.raises(ValueError):
            _collection(collection_id="f" * 64)
        with pytest.raises(ValueError):
            _collection(namespace="other-ns", collection_id=collection_identity(NAMESPACE, "reports"))

    def test_membership_must_be_an_exact_sorted_tuple_of_unique_nonblank_strings(self) -> None:
        _collection(source_ids=("a", "b", "z"))
        with pytest.raises(ValueError):
            _collection(source_ids=("b", "a"))
        with pytest.raises(ValueError):
            _collection(source_ids=("a", "a"))
        with pytest.raises(ValueError):
            _collection(source_ids=("a", ""))
        with pytest.raises(ValueError):
            _collection(source_ids=("a", "  "))
        with pytest.raises(ValueError):
            _collection(source_ids=("a", 5))  # type: ignore[list-item]
        with pytest.raises(ValueError):
            _collection(source_ids=["a", "b"])  # type: ignore[arg-type]

    def test_non_hex_and_foreign_shaped_source_ids_are_accepted(self) -> None:
        collection = _collection(source_ids=("0x1234", "not-hex", "zzz-last"))
        assert collection.source_ids == ("0x1234", "not-hex", "zzz-last")

    def test_created_at_must_be_an_explicit_utc_instant(self) -> None:
        with pytest.raises(ValueError):
            _collection(created_at="2026-09-29")
        with pytest.raises(ValueError):
            _collection(created_at="2026-09-29T00:00:00+02:00")
        with pytest.raises(ValueError):
            _collection(created_at="not-a-time")
        with pytest.raises(ValueError):
            _collection(created_at="2026-09-29T00:00:00")
        _collection(created_at="2026-09-29T12:34:56Z")
        _collection(created_at="2026-09-29T12:34:56+00:00")

    def test_revision_must_be_an_actual_positive_int(self) -> None:
        with pytest.raises(ValueError):
            _collection(revision=0)
        with pytest.raises(ValueError):
            _collection(revision=True)
        with pytest.raises(ValueError):
            _collection(revision="1")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            _collection(revision=1.0)  # type: ignore[arg-type]

    def test_collection_is_frozen_and_membership_preserved_verbatim(self) -> None:
        collection = _collection(name="  spaced  name ", source_ids=("b", "c"))
        with pytest.raises(Exception):
            collection.name = "other"  # type: ignore[misc]
        with pytest.raises(Exception):
            collection.source_ids = ()  # type: ignore[misc]
        assert collection.name == "  spaced  name "
        assert collection.source_ids == ("b", "c")

    def test_replace_keeps_identity_stable_for_invariant_fields(self) -> None:
        collection = _collection()
        grown = replace(collection, source_ids=("s-1",), revision=2)
        assert grown.collection_id == collection.collection_id
        assert grown.source_ids == ("s-1",)
        assert grown.revision == 2
