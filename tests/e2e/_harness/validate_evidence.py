"""Fail-closed validation for E2E lane evidence."""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

__all__ = [
    "EvidenceValidationError",
    "ValidationSummary",
    "main",
    "validate_evidence",
]


class EvidenceValidationError(ValueError):
    """Raised when the E2E evidence gate cannot prove a complete passing run."""


@dataclass(frozen=True)
class ValidationSummary:
    """The validated evidence set."""

    testcases: int
    lanes: tuple[str, ...]


def _tag_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _parse_junit(junit_xml: Path) -> tuple[str, ...]:
    if not junit_xml.is_file():
        raise EvidenceValidationError(f"JUnit XML is missing: {junit_xml}")

    try:
        root = ET.parse(junit_xml).getroot()
    except (ET.ParseError, OSError) as exc:
        raise EvidenceValidationError(f"JUnit XML is malformed: {junit_xml}: {exc}") from exc

    root_tag = _tag_name(root)
    if root_tag not in {"testsuite", "testsuites"}:
        raise EvidenceValidationError(
            f"JUnit root must be testsuite or testsuites, found {root_tag!r}"
        )

    suites = [element for element in root.iter() if _tag_name(element) == "testsuite"]
    if not suites:
        raise EvidenceValidationError("JUnit XML contains no testsuite")

    for suite in suites:
        for field in ("failures", "errors", "skipped"):
            raw_value = suite.get(field)
            if raw_value is None:
                continue
            try:
                value = int(raw_value)
            except ValueError as exc:
                raise EvidenceValidationError(
                    f"JUnit testsuite has invalid {field} count: {raw_value!r}"
                ) from exc
            if value < 0:
                raise EvidenceValidationError(
                    f"JUnit testsuite has negative {field} count: {value}"
                )
            if value:
                raise EvidenceValidationError(
                    f"JUnit reports {value} {field} testcase(s)"
                )

    testcases = [
        element for element in root.iter() if _tag_name(element) == "testcase"
    ]
    for testcase in testcases:
        outcome = next(
            (
                _tag_name(child)
                for child in testcase
                if _tag_name(child) in {"failure", "error", "skipped"}
            ),
            None,
        )
        if outcome is not None:
            name = testcase.get("name", "<unnamed>")
            raise EvidenceValidationError(
                f"JUnit testcase {name!r} has disallowed outcome {outcome}"
            )

    if not testcases:
        raise EvidenceValidationError("JUnit contains zero passing testcases")
    names: list[str] = []
    for testcase in testcases:
        name = testcase.get("name")
        if not isinstance(name, str) or not name.strip():
            raise EvidenceValidationError("JUnit testcase name must be non-empty")
        names.append(name.strip())
    if len(set(names)) != len(names):
        raise EvidenceValidationError("JUnit contains duplicate testcase names")
    return tuple(names)


def _load_object(path: Path, kind: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise EvidenceValidationError(f"Malformed {kind} JSON: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise EvidenceValidationError(f"{kind} JSON must be an object: {path}")
    return value


def _require_pass(document: dict[str, Any], path: Path, kind: str) -> None:
    status = document.get("status")
    if status != "PASS":
        raise EvidenceValidationError(
            f"{kind} status must be PASS, found {status!r}: {path}"
        )


def _require_commit(
    manifest: dict[str, Any], path: Path, expected_commit: str
) -> None:
    identities: list[tuple[str, Any]] = []
    if "commit" in manifest:
        identities.append(("commit", manifest["commit"]))

    stack = manifest.get("stack")
    if stack is not None and not isinstance(stack, dict):
        raise EvidenceValidationError(f"Manifest stack must be an object: {path}")
    if isinstance(stack, dict) and "repo_commit" in stack:
        identities.append(("stack.repo_commit", stack["repo_commit"]))

    if not identities:
        raise EvidenceValidationError(f"Manifest commit identity is missing: {path}")

    normalized: list[tuple[str, str]] = []
    for location, value in identities:
        if not isinstance(value, str) or not value.strip() or value == "unknown":
            raise EvidenceValidationError(
                f"Manifest {location} is not a commit identity: {path}"
            )
        normalized.append((location, value.strip()))

    distinct = {value.lower() for _, value in normalized}
    if len(distinct) != 1:
        raise EvidenceValidationError(f"Manifest commit identities conflict: {path}")
    actual_commit = normalized[0][1]
    if actual_commit.lower() != expected_commit.lower():
        raise EvidenceValidationError(
            f"Manifest commit {actual_commit!r} does not match expected "
            f"{expected_commit!r}: {path}"
        )


def _require_complete_result(result: dict[str, Any], path: Path) -> str:
    _require_pass(result, path, "Result")

    lane = result.get("lane")
    if not isinstance(lane, str) or not lane.strip():
        raise EvidenceValidationError(f"Result lane must be a non-empty string: {path}")
    lane = lane.strip()

    criteria_total = result.get("criteria_total")
    criteria_passed = result.get("criteria_passed")
    if isinstance(criteria_total, bool) or not isinstance(criteria_total, int):
        raise EvidenceValidationError(f"criteria_total must be an integer: {path}")
    if criteria_total <= 0:
        raise EvidenceValidationError(f"criteria_total must be greater than zero: {path}")
    if isinstance(criteria_passed, bool) or not isinstance(criteria_passed, int):
        raise EvidenceValidationError(f"criteria_passed must be an integer: {path}")
    if criteria_passed != criteria_total:
        raise EvidenceValidationError(
            f"criteria_passed must equal criteria_total: {path}"
        )

    criteria_unproven = result.get("criteria_unproven")
    if not isinstance(criteria_unproven, list):
        raise EvidenceValidationError(f"criteria_unproven must be a list: {path}")
    if criteria_unproven:
        raise EvidenceValidationError(f"criteria_unproven must be empty: {path}")
    return lane


def validate_evidence(
    evidence_root: str | Path,
    junit_xml: str | Path,
    expected_commit: str,
) -> ValidationSummary:
    """Validate a complete passing JUnit run and its one-result-per-test evidence."""

    if not isinstance(expected_commit, str) or not expected_commit.strip():
        raise EvidenceValidationError("Expected commit SHA must be non-empty")
    expected_commit = expected_commit.strip()

    junit_path = Path(junit_xml)
    testcase_names = _parse_junit(junit_path)
    testcase_count = len(testcase_names)

    root = Path(evidence_root)
    if not root.is_dir():
        raise EvidenceValidationError(f"Evidence root is missing: {root}")

    result_paths = sorted(root.rglob("result.json"))
    manifest_paths = sorted(root.rglob("manifest.json"))
    result_directories = {path.parent for path in result_paths}
    manifest_directories = {path.parent for path in manifest_paths}

    missing_manifests = sorted(result_directories - manifest_directories)
    if missing_manifests:
        raise EvidenceValidationError(
            f"Result has no sibling manifest: {missing_manifests[0]}"
        )
    orphan_manifests = sorted(manifest_directories - result_directories)
    if orphan_manifests:
        raise EvidenceValidationError(
            f"Manifest has no sibling result: {orphan_manifests[0]}"
        )

    lanes: list[str] = []
    seen_lanes: set[str] = set()
    for result_path in result_paths:
        result = _load_object(result_path, "result")
        lane = _require_complete_result(result, result_path)
        if lane in seen_lanes:
            raise EvidenceValidationError(f"Duplicate result lane {lane!r}")
        seen_lanes.add(lane)
        lanes.append(lane)

        manifest_path = result_path.parent / "manifest.json"
        manifest = _load_object(manifest_path, "manifest")
        _require_pass(manifest, manifest_path, "Manifest")
        _require_commit(manifest, manifest_path, expected_commit)

    if len(result_paths) != testcase_count:
        raise EvidenceValidationError(
            f"Expected {testcase_count} result document(s), found {len(result_paths)}"
        )
    junit_lanes = set(testcase_names)
    result_lanes = set(lanes)
    if junit_lanes != result_lanes:
        missing = sorted(junit_lanes - result_lanes)
        unexpected = sorted(result_lanes - junit_lanes)
        raise EvidenceValidationError(
            "JUnit/result lane identity mismatch: "
            f"missing_results={missing}, unexpected_results={unexpected}"
        )

    return ValidationSummary(testcases=testcase_count, lanes=tuple(sorted(lanes)))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-root", required=True, type=Path)
    parser.add_argument("--junit-xml", required=True, type=Path)
    parser.add_argument("--expected-commit", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        summary = validate_evidence(
            args.evidence_root,
            args.junit_xml,
            args.expected_commit,
        )
    except EvidenceValidationError as exc:
        print(f"E2E evidence validation failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"E2E evidence validated: {summary.testcases} testcase(s), "
        f"{len(summary.lanes)} lane(s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
