from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests.e2e._harness.evidence import LaneEvidence
from tests.e2e._harness.validate_evidence import (
    EvidenceValidationError,
    validate_evidence,
)


COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _write_junit(
    path: Path,
    names: tuple[str, ...] = ("stdio",),
    *,
    outcome: str | None = None,
    root_name: str = "testsuite",
) -> None:
    suite = ET.Element(
        "testsuite",
        tests=str(len(names)),
        failures="1" if outcome == "failure" else "0",
        errors="1" if outcome == "error" else "0",
        skipped="1" if outcome == "skipped" else "0",
    )
    for index, name in enumerate(names):
        testcase = ET.SubElement(suite, "testcase", classname="e2e", name=name)
        if index == 0 and outcome is not None:
            ET.SubElement(testcase, outcome)
    root = suite
    if root_name == "testsuites":
        root = ET.Element("testsuites")
        root.append(suite)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _write_lane(
    root: Path,
    lane: str = "stdio",
    *,
    result_status: str = "PASS",
    manifest_status: str = "PASS",
    commit: str = COMMIT,
    criteria_total: int = 1,
    criteria_passed: int = 1,
    criteria_unproven: list[str] | None = None,
    directory: str | None = None,
) -> Path:
    lane_root = root / (directory or lane)
    lane_root.mkdir(parents=True, exist_ok=True)
    (lane_root / "result.json").write_text(
        json.dumps(
            {
                "lane": lane,
                "status": result_status,
                "criteria_total": criteria_total,
                "criteria_passed": criteria_passed,
                "criteria_unproven": criteria_unproven or [],
            }
        ),
        encoding="utf-8",
    )
    (lane_root / "manifest.json").write_text(
        json.dumps(
            {
                "status": manifest_status,
                "commit": commit,
                "stack": {"repo_commit": commit},
            }
        ),
        encoding="utf-8",
    )
    return lane_root


def _valid_run(tmp_path: Path) -> tuple[Path, Path]:
    junit = tmp_path / "junit.xml"
    evidence = tmp_path / "evidence"
    _write_junit(junit)
    _write_lane(evidence)
    return evidence, junit


@pytest.mark.parametrize("root_name", ["testsuite", "testsuites"])
def test_accepts_complete_pass_evidence(tmp_path: Path, root_name: str) -> None:
    junit = tmp_path / "junit.xml"
    evidence = tmp_path / "evidence"
    _write_junit(junit, root_name=root_name)
    _write_lane(evidence)

    summary = validate_evidence(evidence, junit, COMMIT)

    assert summary.testcases == 1
    assert summary.lanes == ("stdio",)


def test_lane_evidence_canonicalizes_repo_commit(tmp_path: Path) -> None:
    evidence = LaneEvidence(lane="stdio", directory=tmp_path / "stdio")
    evidence.record_stack(repo_commit=COMMIT)
    evidence.record("tools/list", passed=True)
    evidence.close(status="PASS")

    manifest = json.loads(
        (tmp_path / "stdio" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["commit"] == COMMIT
    assert manifest["stack"]["repo_commit"] == COMMIT


def test_accepts_stack_repo_commit_identity(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)
    manifest_path = evidence / "stdio" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("commit")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    summary = validate_evidence(evidence, junit, COMMIT)

    assert summary.lanes == ("stdio",)


@pytest.mark.parametrize("status", ["PENDING", "INCOMPLETE"])
def test_rejects_non_pass_result_status(tmp_path: Path, status: str) -> None:
    evidence, junit = _valid_run(tmp_path)
    _write_lane(evidence, result_status=status)

    with pytest.raises(EvidenceValidationError, match="status must be PASS"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_skipped_junit(tmp_path: Path) -> None:
    evidence = tmp_path / "evidence"
    junit = tmp_path / "junit.xml"
    _write_junit(junit, outcome="skipped")
    _write_lane(evidence)

    with pytest.raises(EvidenceValidationError, match="skipped"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_missing_result(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)
    (evidence / "stdio" / "result.json").unlink()

    with pytest.raises(EvidenceValidationError, match="no sibling result"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_duplicate_lane(tmp_path: Path) -> None:
    junit = tmp_path / "junit.xml"
    evidence = tmp_path / "evidence"
    _write_junit(junit, names=("test_lane[a]", "test_lane[b]"))
    _write_lane(evidence, lane="same", directory="first")
    _write_lane(evidence, lane="same", directory="second")

    with pytest.raises(EvidenceValidationError, match="Duplicate result lane"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_unproven_criterion(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)
    _write_lane(
        evidence,
        criteria_total=2,
        criteria_passed=1,
        criteria_unproven=["tools/list"],
    )

    with pytest.raises(EvidenceValidationError, match="criteria_passed"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_malformed_result_json(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)
    (evidence / "stdio" / "result.json").write_text("{", encoding="utf-8")

    with pytest.raises(EvidenceValidationError, match="Malformed result JSON"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_sha_mismatch(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)

    with pytest.raises(EvidenceValidationError, match="does not match"):
        validate_evidence(evidence, junit, "f" * 40)


@pytest.mark.parametrize("outcome", ["failure", "error"])
def test_rejects_nonpassing_junit(tmp_path: Path, outcome: str) -> None:
    evidence = tmp_path / "evidence"
    junit = tmp_path / "junit.xml"
    _write_junit(junit, outcome=outcome)
    _write_lane(evidence)

    with pytest.raises(EvidenceValidationError, match=outcome):
        validate_evidence(evidence, junit, COMMIT)


@pytest.mark.parametrize("kind", ["missing", "malformed", "empty"])
def test_rejects_unusable_junit(tmp_path: Path, kind: str) -> None:
    evidence = tmp_path / "evidence"
    junit = tmp_path / "junit.xml"
    _write_lane(evidence)
    if kind == "malformed":
        junit.write_text("<testsuite>", encoding="utf-8")
    elif kind == "empty":
        _write_junit(junit, names=())

    with pytest.raises(EvidenceValidationError):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_extra_result(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)
    _write_lane(evidence, lane="extra")

    with pytest.raises(EvidenceValidationError, match="Expected 1 result"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_equal_count_with_mismatched_lane_identity(tmp_path: Path) -> None:
    evidence = tmp_path / "evidence"
    junit = tmp_path / "junit.xml"
    _write_junit(junit, names=("junit-lane",))
    _write_lane(evidence, lane="stale-evidence-lane")

    with pytest.raises(EvidenceValidationError, match="lane identity mismatch"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_non_pass_manifest(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)
    _write_lane(evidence, manifest_status="INCOMPLETE")

    with pytest.raises(EvidenceValidationError, match="Manifest status must be PASS"):
        validate_evidence(evidence, junit, COMMIT)


@pytest.mark.parametrize(
    ("criteria_total", "criteria_passed"),
    [(0, 0), (2, 1)],
)
def test_rejects_incomplete_criteria_counts(
    tmp_path: Path, criteria_total: int, criteria_passed: int
) -> None:
    evidence, junit = _valid_run(tmp_path)
    _write_lane(
        evidence,
        criteria_total=criteria_total,
        criteria_passed=criteria_passed,
    )

    with pytest.raises(EvidenceValidationError):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_nonempty_unproven_even_when_counts_match(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)
    _write_lane(evidence, criteria_unproven=["tools/list"])

    with pytest.raises(EvidenceValidationError, match="criteria_unproven"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_missing_commit_identity(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)
    manifest_path = evidence / "stdio" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("commit")
    manifest["stack"].pop("repo_commit")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(EvidenceValidationError, match="identity is missing"):
        validate_evidence(evidence, junit, COMMIT)


def test_rejects_conflicting_commit_identities(tmp_path: Path) -> None:
    evidence, junit = _valid_run(tmp_path)
    manifest_path = evidence / "stdio" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["stack"]["repo_commit"] = "f" * 40
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(EvidenceValidationError, match="identities conflict"):
        validate_evidence(evidence, junit, COMMIT)
