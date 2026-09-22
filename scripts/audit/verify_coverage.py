#!/usr/bin/env python3
"""Verify that combined coverage artifacts are current, complete, and sufficient."""

from __future__ import annotations

import argparse
import json
import math
import posixpath
import sys
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path


DEFAULT_REQUIRED_LANES = ("offline", "online")


class CoverageVerificationError(ValueError):
    """Raised when a coverage artifact cannot satisfy the verification contract."""


def configured_fail_under(path: str | Path) -> float:
    """Read the authoritative coverage ratchet from pyproject.toml."""
    pyproject = Path(path)
    try:
        document = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        value = document["tool"]["coverage"]["report"]["fail_under"]
        threshold = float(value)
    except FileNotFoundError as exc:
        raise CoverageVerificationError(f"pyproject not found: {pyproject}") from exc
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise CoverageVerificationError(
            f"cannot read coverage ratchet from {pyproject}: {exc}"
        ) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise CoverageVerificationError(
            f"{pyproject} must define tool.coverage.report.fail_under"
        ) from exc
    if not math.isfinite(threshold) or not 0.0 <= threshold <= 100.0:
        raise CoverageVerificationError(
            f"tool.coverage.report.fail_under must be from 0 to 100: {value!r}"
        )
    return threshold


def _read_metadata(path: Path) -> dict[str, object]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise CoverageVerificationError(f"metadata JSON not found: {path}") from exc
    except UnicodeDecodeError as exc:
        raise CoverageVerificationError(
            f"metadata JSON is malformed: {path}: invalid UTF-8"
        ) from exc
    except OSError as exc:
        raise CoverageVerificationError(
            f"cannot read metadata JSON {path}: {exc}"
        ) from exc

    try:
        metadata = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CoverageVerificationError(
            f"metadata JSON is malformed: {path}: {exc}"
        ) from exc
    if not isinstance(metadata, dict):
        raise CoverageVerificationError("metadata JSON must contain an object")
    return metadata


def _read_coverage(path: Path) -> ET.Element:
    try:
        return ET.parse(path).getroot()
    except FileNotFoundError as exc:
        raise CoverageVerificationError(f"coverage XML not found: {path}") from exc
    except ET.ParseError as exc:
        raise CoverageVerificationError(
            f"coverage XML is malformed: {path}: {exc}"
        ) from exc
    except OSError as exc:
        raise CoverageVerificationError(
            f"cannot read coverage XML {path}: {exc}"
        ) from exc


def _metadata_lanes(metadata: dict[str, object]) -> tuple[str, set[str]]:
    commit_sha = metadata.get("commit_sha")
    if not isinstance(commit_sha, str) or not commit_sha.strip():
        raise CoverageVerificationError(
            "metadata commit_sha must be a non-empty string"
        )

    lanes = metadata.get("lanes")
    if (
        not isinstance(lanes, list)
        or not lanes
        or any(not isinstance(lane, str) or not lane.strip() for lane in lanes)
    ):
        raise CoverageVerificationError(
            "metadata lanes must be a non-empty list of non-empty strings"
        )
    return commit_sha.strip(), {lane.strip() for lane in lanes}


def _coverage_total(root: ET.Element, name: str) -> int:
    raw = root.get(name)
    try:
        value = int(raw) if raw is not None else None
    except ValueError as exc:
        raise CoverageVerificationError(
            f"coverage XML has invalid {name}: {raw!r}"
        ) from exc
    if value is None or value < 0:
        raise CoverageVerificationError(
            f"coverage XML has invalid {name}: {raw!r}"
        )
    return value


def _normalize_filename(value: str) -> str:
    normalized = posixpath.normpath(value.strip().replace("\\", "/"))
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _covered_filenames(root: ET.Element) -> set[str]:
    filenames: set[str] = set()
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "class":
            continue
        raw = element.get("filename")
        if not raw or not raw.strip():
            raise CoverageVerificationError(
                "coverage XML contains a class without a filename"
            )
        filenames.add(_normalize_filename(raw))
    return filenames


def _filename_is_covered(
    relative_path: Path,
    source_root: Path,
    covered_filenames: set[str],
) -> bool:
    relative = relative_path.as_posix()
    package_relative = f"{source_root.name}/{relative}"
    accepted = {relative, package_relative}
    if source_root.parent.name == "src":
        accepted.add(f"src/{package_relative}")

    absolute = _normalize_filename(str(source_root.resolve() / relative_path))
    accepted.add(absolute)
    package_suffix = f"/{package_relative}"
    return any(
        filename in accepted or filename.endswith(package_suffix)
        for filename in covered_filenames
    )


def _verify_source_coverage(source_root: Path, root: ET.Element) -> None:
    if not source_root.exists():
        raise CoverageVerificationError(f"source root not found: {source_root}")
    if not source_root.is_dir():
        raise CoverageVerificationError(
            f"source root is not a directory: {source_root}"
        )

    source_files = sorted(
        path.relative_to(source_root)
        for path in source_root.rglob("*.py")
        if path.is_file()
    )
    if not source_files:
        raise CoverageVerificationError(
            f"source root contains no Python files: {source_root}"
        )

    covered_filenames = _covered_filenames(root)
    missing = [
        path.as_posix()
        for path in source_files
        if not _filename_is_covered(path, source_root, covered_filenames)
    ]
    if missing:
        preview = ", ".join(missing[:10])
        if len(missing) > 10:
            preview += f", and {len(missing) - 10} more"
        raise CoverageVerificationError(
            f"coverage XML is missing Python source files: {preview}"
        )


def verify_coverage(
    coverage_xml: str | Path,
    metadata_json: str | Path,
    source_root: str | Path,
    expected_commit_sha: str,
    fail_under: float,
    required_lanes: Sequence[str] = DEFAULT_REQUIRED_LANES,
) -> float:
    """Validate artifacts and return combined line-plus-branch coverage percent."""
    try:
        threshold = float(fail_under)
    except (TypeError, ValueError) as exc:
        raise CoverageVerificationError(
            f"fail-under must be a number from 0 to 100: {fail_under!r}"
        ) from exc
    if not math.isfinite(threshold) or not 0.0 <= threshold <= 100.0:
        raise CoverageVerificationError(
            f"fail-under must be a number from 0 to 100: {fail_under!r}"
        )
    if not isinstance(expected_commit_sha, str) or not expected_commit_sha.strip():
        raise CoverageVerificationError("expected commit SHA must be non-empty")

    required = []
    for lane in required_lanes:
        if not isinstance(lane, str) or not lane.strip():
            raise CoverageVerificationError(
                "required lanes must contain only non-empty strings"
            )
        required.append(lane.strip())

    metadata = _read_metadata(Path(metadata_json))
    commit_sha, lanes = _metadata_lanes(metadata)
    expected_sha = expected_commit_sha.strip()
    if commit_sha.lower() != expected_sha.lower():
        raise CoverageVerificationError(
            f"coverage metadata SHA mismatch: expected {expected_sha}, got {commit_sha}"
        )

    missing_lanes = sorted(set(required) - lanes)
    if missing_lanes:
        raise CoverageVerificationError(
            "coverage metadata missing required lanes: " + ", ".join(missing_lanes)
        )

    root = _read_coverage(Path(coverage_xml))
    lines_covered = _coverage_total(root, "lines-covered")
    lines_valid = _coverage_total(root, "lines-valid")
    branches_covered = _coverage_total(root, "branches-covered")
    branches_valid = _coverage_total(root, "branches-valid")
    if lines_covered > lines_valid:
        raise CoverageVerificationError(
            "coverage XML has lines-covered greater than lines-valid"
        )
    if branches_covered > branches_valid:
        raise CoverageVerificationError(
            "coverage XML has branches-covered greater than branches-valid"
        )
    if branches_valid <= 0:
        raise CoverageVerificationError(
            "coverage XML reports branches-valid=0; regenerate with branch "
            "coverage enabled"
        )

    _verify_source_coverage(Path(source_root), root)

    covered = lines_covered + branches_covered
    valid = lines_valid + branches_valid
    percentage = covered * 100.0 / valid
    if percentage < threshold:
        raise CoverageVerificationError(
            f"combined line+branch coverage {percentage:.2f}% is below required "
            f"{threshold:.2f}% (covered={covered}, valid={valid})"
        )
    return percentage


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify combined line and branch coverage artifacts."
    )
    parser.add_argument("--coverage-xml", required=True, type=Path)
    parser.add_argument("--metadata-json", required=True, type=Path)
    parser.add_argument("--source-root", required=True, type=Path)
    parser.add_argument("--expected-commit-sha", required=True)
    parser.add_argument(
        "--fail-under",
        type=float,
        help="Override pyproject.toml's tool.coverage.report.fail_under ratchet.",
    )
    parser.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    parser.add_argument(
        "--required-lane",
        action="append",
        dest="required_lanes",
        help=(
            "Required metadata lane; repeat for multiple lanes "
            "(default: offline, online)."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    required_lanes = args.required_lanes or list(DEFAULT_REQUIRED_LANES)
    try:
        fail_under = (
            args.fail_under
            if args.fail_under is not None
            else configured_fail_under(args.pyproject)
        )
        percentage = verify_coverage(
            args.coverage_xml,
            args.metadata_json,
            args.source_root,
            args.expected_commit_sha,
            fail_under,
            required_lanes,
        )
    except CoverageVerificationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(
        f"coverage verified: {percentage:.2f}% combined; "
        f"lanes={','.join(required_lanes)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
