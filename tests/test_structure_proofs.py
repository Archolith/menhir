"""Lean evidence must be tied to declaration content, never just a timestamp."""
import json

import pytest

from menhir.infrastructure.project_scanner_core import FileEntry, ProjectScanResult
from menhir.infrastructure.project_scanner_lean_symbols import declarations
from menhir.infrastructure.structure_proofs import CompiledProof, publish_compiled_proofs
from menhir.snapshot.observation import (
    ObservationError,
    decode_observation,
    encode_observation,
    observation_to_scan,
)

SOURCE = "import Base\nnamespace N\ntheorem t : True := left\nlemma u : True := right\nend N\n"


def hashes(text):
    return {s.name: s.proof_hash for s in declarations("Test.lean", text)}


def test_declaration_fingerprints():
    original = hashes(SOURCE)
    assert set(original) == {"t", "u"}
    assert original == hashes(SOURCE.replace("theorem", "\ntheorem"))
    edited = hashes(SOURCE.replace("left", "right"))
    assert original["t"] != edited["t"]
    assert original["u"] == edited["u"]
    imported = hashes(SOURCE.replace("Base", "Other"))
    assert all(original[k] != imported[k] for k in original)
    assert set(hashes(SOURCE + '/- theorem fake -/\n#check "lemma foo"')) == {"t", "u"}


def test_lean_observation_carries_digest_without_proof():
    scan = ProjectScanResult(
        "project", "root", "lean", "", files=[FileEntry("Test.lean")],
        symbols=list(declarations("Test.lean", SOURCE)), files_discovered=1, files_eligible=1, files_indexed=1,
    )
    payload = encode_observation(scan)
    assert b"left" not in payload and b"right" not in payload
    data = decode_observation(payload)
    recovered = observation_to_scan(data, name="new", root_path="other")
    assert {s.name: s.proof_hash for s in recovered.symbols} == hashes(SOURCE)
    data["symbols"][0][-1] = "bad"
    with pytest.raises(ObservationError):
        decode_observation(json.dumps(data).encode())


def test_invalid_batches_fail_before_database_access():
    source = CompiledProof("a", "a" * 64, ())
    for proofs in ([], [source, source], [CompiledProof("b", "bad", ())]):
        with pytest.raises(ValueError):
            publish_compiled_proofs(None, None, project="x", generation=1, artifact="b" * 64, proofs=proofs)
