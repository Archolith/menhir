"""Retained Graphiti observation payload ``graphiti-observation.1`` (#469, Phase 3).

What a replay needs to serve one episode's model and embedding requests without the provider:
the chat responses by request digest and ordinal, the embedding vector references by input
digest, the BM25 lane rankings by key digest and ordinal, and the candidate-universe reads, split
into the ``add_episode`` and ``finalize`` parts.

Not in the payload: ``publish_seq``, written uuids, the output digest (they stay on the twin) and
any prompt text. The namespace, source episode uuid and capture id make every observation digest
unique to one attempt.

The digest is the sha256 of the canonical uncompressed JSON; the stored bytes are its zlib form.
"""

from __future__ import annotations

import hashlib
import json
import zlib
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

#: A receipt ``Identifier`` (no "/"): the payload, the sidecar row and the twin all carry it.
OBSERVATION_SCHEMA_ID = "graphiti-observation.1"


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ObservationChatAttempt(_Model):
    request_sha256: str
    ordinal: int
    outcome: str
    #: The response JSON as the call returned it; None when none was kept (an invalid response).
    response: Any = None
    #: The prompt that built the request (``group.method`` for Graphiti, the operation for
    #: Menhir). Empty on observations captured before #469 version migration Phase 2.
    prompt_name: str = ""


class ObservationVectorRef(_Model):
    input_sha256: str
    model: str
    dimensions: int
    vector_sha256: str


class ObservationFulltextRanking(_Model):
    """One BM25 lane call: the ranked uuids it returned, best first. The key is a digest only."""

    key_sha256: str
    ordinal: int
    uuids: list[str]


class ObservationCaptureItem(_Model):
    kind: str
    key: str
    ordinal: int
    pools: list[list[str]]


class ObservationCapture(_Model):
    add_episode: list[ObservationCaptureItem] = []
    finalize: list[ObservationCaptureItem] = []


class GraphitiObservation(_Model):
    schema_id: Literal["graphiti-observation.1"] = OBSERVATION_SCHEMA_ID
    namespace: str
    source_episode_uuid: str
    capture_id: str
    chat_attempts: list[ObservationChatAttempt] = []
    vectors: list[ObservationVectorRef] = []
    fulltext_rankings: list[ObservationFulltextRanking] = []
    capture: ObservationCapture = ObservationCapture()
    #: ``prompt_name`` -> fingerprint of the sources that render it, for every prompt the
    #: attempts name. A migration dry run compares them to estimate what will be paid again;
    #: they never decide reuse (the request digest does). Empty before migration Phase 2.
    prompt_fingerprints: dict[str, str] = {}
    #: Fingerprint of the result-affecting settings (``menhir.config.result_settings``). A
    #: migration treats a difference as a code change; empty means unknown (before Phase 3).
    settings_sha256: str = ""

    def canonical_bytes(self) -> bytes:
        """Sorted-key, compact, ASCII JSON of the whole payload."""
        return json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")

    def digest(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()

    def compressed_bytes(self) -> bytes:
        return zlib.compress(self.canonical_bytes(), 6)


__all__ = [
    "GraphitiObservation",
    "OBSERVATION_SCHEMA_ID",
    "ObservationCapture",
    "ObservationCaptureItem",
    "ObservationChatAttempt",
    "ObservationFulltextRanking",
    "ObservationVectorRef",
]
