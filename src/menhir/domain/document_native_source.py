"""Verified native representation values bound to stored source bytes.

Frozen value objects binding a :class:`NativeRepresentation` of a
:class:`SourceRecord` to its raw source bytes and its schema-v2
:class:`RepresentationPayload`. Validation happens in ``__post_init__``, so
the value cannot be bypassed by constructing it directly. No network, no
parser invocation, no persistence, no inferred authority.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from menhir.domain.document_representation import (
    NativeRepresentation,
    RepresentationPayload,
    representation_payload_digest,
)
from menhir.domain.document_source import SourceRecord

__all__ = ["VerifiedNativeRepresentation"]


@dataclass(frozen=True)
class VerifiedNativeRepresentation:
    """A source record whose native representation and bytes have been checked."""

    source: SourceRecord
    representation: NativeRepresentation
    source_bytes: bytes
    payload: RepresentationPayload

    def __post_init__(self) -> None:
        if not isinstance(self.source, SourceRecord):
            raise ValueError("source must be a SourceRecord")
        if not isinstance(self.representation, NativeRepresentation):
            raise ValueError("representation must be a NativeRepresentation")
        if not isinstance(self.payload, RepresentationPayload):
            raise ValueError("payload must be a RepresentationPayload")
        if not isinstance(self.source_bytes, (bytes, bytearray)):
            raise ValueError("source_bytes must be bytes")
        source_bytes = bytes(self.source_bytes)
        if len(source_bytes) != self.source.byte_size:
            raise ValueError("source_bytes length does not match the source byte_size")
        if hashlib.sha256(source_bytes).hexdigest() != self.source.content_hash:
            raise ValueError("source_bytes do not match the source content_hash")
        if self.representation.source_id != self.source.source_id:
            raise ValueError("representation source_id must match the source")
        if self.representation.namespace != self.source.namespace:
            raise ValueError("representation namespace must match the source")
        if self.representation.source_digest != self.source.content_hash:
            raise ValueError("representation source_digest must match the source content_hash")
        if self.representation.parsed_digest != self.representation.source_digest:
            raise ValueError(
                "conversion lineage required: parsed_digest differs from source_digest; "
                "only native inputs are verifiable in this slice"
            )
        if self.representation not in self.source.native_representations:
            raise ValueError(
                "representation must be a member of the source native_representations tuple"
            )
        if representation_payload_digest(self.payload) != self.representation.payload_digest:
            raise ValueError("payload digest does not match the representation payload_digest")
        if self.payload.media_type != self.source.media_type:
            raise ValueError("payload media_type must equal the source media_type")
        object.__setattr__(self, "source_bytes", source_bytes)
