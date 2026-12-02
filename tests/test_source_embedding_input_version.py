"""The embedding input receipt version must change when the prepared input changes (#469)."""

from __future__ import annotations

import json
from hashlib import sha256

import pytest

from menhir.domain.secret_scrub import (
    EMBED_MAX_CHARS,
    SOURCE_EMBEDDING_INPUT_VERSION,
    embed_input_text,
)

pytestmark = pytest.mark.unit

_CORPUS = [
    "plain note about a meeting",
    "deploy token ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8" + " end",
    "aws AKIA" + "IOSFODNN7EXAMPLE" + " secret wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "password=hunter2 in a config line",
    "café — résumé \U0001f600",
    "x" * (EMBED_MAX_CHARS + 500),
    "line one\r\nline two\n\n\tindented",
]

#: Fingerprint of the prepared corpus for each receipt version. When this test fails, the
#: preparation changed: bump SOURCE_EMBEDDING_INPUT_VERSION and add the new fingerprint.
_FINGERPRINTS = {
    1: "6bebec3591df4dfea7a75ab2109823de4c2d03cd8cbaf421546e9d0218a968f7",
}


def test_prepared_input_matches_the_declared_receipt_version() -> None:
    prepared = [embed_input_text(text) for text in _CORPUS]
    digest = sha256(json.dumps(prepared, ensure_ascii=True).encode("utf-8")).hexdigest()
    assert _FINGERPRINTS.get(SOURCE_EMBEDDING_INPUT_VERSION) == digest, (
        "source-memory embedding input preparation changed; bump "
        "SOURCE_EMBEDDING_INPUT_VERSION and record the new fingerprint"
    )
