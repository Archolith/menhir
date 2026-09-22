from __future__ import annotations

import importlib.util
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest


MODULE_PATH = (
    Path(__file__).parents[1] / "scripts" / "audit" / "verify_coverage.py"
)
SPEC = importlib.util.spec_from_file_location("verify_coverage", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

COMMIT_SHA = "0123456789abcdef0123456789abcdef01234567"


def _source_tree(tmp_path: Path, *filenames: str) -> Path:
    source_root = tmp_path / "src" / "menhir"
    for filename in filenames:
        path = source_root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("VALUE = 1\n", encoding="ascii")
    return source_root


def _metadata(
    tmp_path: Path,
    *,
    commit_sha: str = COMMIT_SHA,
    lanes: list[str] | None = None,
) -> Path:
    path = tmp_path / "coverage-metadata.json"
    path.write_text(
        json.dumps({
            "commit_sha": commit_sha,
            "lanes": ["offline", "online"] if lanes is None else lanes,
        }),
        encoding="ascii",
    )
    return path


def _coverage_xml(
    tmp_path: Path,
    filenames: list[str],
    *,
    lines_covered: int = 8,
    lines_valid: int = 10,
    branches_covered: int = 2,
    branches_valid: int = 4,
) -> Path:
    root = ET.Element("coverage", {
        "lines-covered": str(lines_covered),
        "lines-valid": str(lines_valid),
        "branches-covered": str(branches_covered),
        "branches-valid": str(branches_valid),
    })
    classes = ET.SubElement(
        ET.SubElement(ET.SubElement(root, "packages"), "package"),
        "classes",
    )
    for filename in filenames:
        ET.SubElement(classes, "class", {"filename": filename})
    path = tmp_path / "coverage.xml"
    ET.ElementTree(root).write(path, encoding="ascii", xml_declaration=True)
    return path


def test_accepts_current_complete_combined_coverage(tmp_path: Path) -> None:
    source_root = _source_tree(tmp_path, "alpha.py", "pkg/beta.py")
    coverage_xml = _coverage_xml(tmp_path, ["alpha.py", "pkg/beta.py"])
    metadata_json = _metadata(tmp_path, lanes=["online", "offline", "extra"])

    percentage = MODULE.verify_coverage(
        coverage_xml,
        metadata_json,
        source_root,
        COMMIT_SHA,
        70.0,
    )

    assert percentage == pytest.approx(10 * 100 / 14)


def test_rejects_zero_valid_branches(tmp_path: Path) -> None:
    source_root = _source_tree(tmp_path, "module.py")
    coverage_xml = _coverage_xml(
        tmp_path,
        ["module.py"],
        branches_covered=0,
        branches_valid=0,
    )

    with pytest.raises(MODULE.CoverageVerificationError, match="branches-valid=0"):
        MODULE.verify_coverage(
            coverage_xml,
            _metadata(tmp_path),
            source_root,
            COMMIT_SHA,
            0.0,
        )


def test_rejects_python_module_missing_from_xml(tmp_path: Path) -> None:
    source_root = _source_tree(tmp_path, "present.py", "nested/missing.py")
    coverage_xml = _coverage_xml(tmp_path, ["present.py"])

    with pytest.raises(
        MODULE.CoverageVerificationError,
        match="missing Python source files: nested/missing.py",
    ):
        MODULE.verify_coverage(
            coverage_xml,
            _metadata(tmp_path),
            source_root,
            COMMIT_SHA,
            0.0,
        )


def test_rejects_stale_commit_sha(tmp_path: Path) -> None:
    source_root = _source_tree(tmp_path, "module.py")
    coverage_xml = _coverage_xml(tmp_path, ["module.py"])

    with pytest.raises(MODULE.CoverageVerificationError, match="SHA mismatch"):
        MODULE.verify_coverage(
            coverage_xml,
            _metadata(tmp_path, commit_sha="f" * 40),
            source_root,
            COMMIT_SHA,
            0.0,
        )


def test_rejects_missing_required_lane(tmp_path: Path) -> None:
    source_root = _source_tree(tmp_path, "module.py")
    coverage_xml = _coverage_xml(tmp_path, ["module.py"])

    with pytest.raises(
        MODULE.CoverageVerificationError,
        match="missing required lanes: online",
    ):
        MODULE.verify_coverage(
            coverage_xml,
            _metadata(tmp_path, lanes=["offline"]),
            source_root,
            COMMIT_SHA,
            0.0,
        )


def test_rejects_combined_coverage_threshold_regression(tmp_path: Path) -> None:
    source_root = _source_tree(tmp_path, "module.py")
    coverage_xml = _coverage_xml(
        tmp_path,
        ["module.py"],
        lines_covered=7,
        lines_valid=10,
        branches_covered=1,
        branches_valid=2,
    )

    with pytest.raises(
        MODULE.CoverageVerificationError,
        match=r"66\.67% is below required 70\.00%",
    ):
        MODULE.verify_coverage(
            coverage_xml,
            _metadata(tmp_path),
            source_root,
            COMMIT_SHA,
            70.0,
        )


@pytest.mark.parametrize(
    "filename",
    [
        "module.py",
        "menhir/module.py",
        "src/menhir/module.py",
        r"src\menhir\module.py",
        r"C:\agent\repo\src\menhir\module.py",
    ],
)
def test_normalizes_coverage_py_filename_variants(
    tmp_path: Path,
    filename: str,
) -> None:
    source_root = _source_tree(tmp_path, "module.py")

    assert MODULE.verify_coverage(
        _coverage_xml(tmp_path, [filename]),
        _metadata(tmp_path),
        source_root,
        COMMIT_SHA,
        0.0,
    ) == pytest.approx(10 * 100 / 14)


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("missing-xml", "coverage XML not found"),
        ("bad-xml", "coverage XML is malformed"),
        ("missing-metadata", "metadata JSON not found"),
        ("bad-json", "metadata JSON is malformed"),
        ("missing-source", "source root not found"),
    ],
)
def test_rejects_missing_or_malformed_files(
    tmp_path: Path,
    case: str,
    match: str,
) -> None:
    source_root = _source_tree(tmp_path, "module.py")
    coverage_xml = _coverage_xml(tmp_path, ["module.py"])
    metadata_json = _metadata(tmp_path)

    if case == "missing-xml":
        coverage_xml = tmp_path / "absent.xml"
    elif case == "bad-xml":
        coverage_xml.write_text("<coverage", encoding="ascii")
    elif case == "missing-metadata":
        metadata_json = tmp_path / "absent.json"
    elif case == "bad-json":
        metadata_json.write_text("{", encoding="ascii")
    else:
        source_root = tmp_path / "absent-source"

    with pytest.raises(MODULE.CoverageVerificationError, match=match):
        MODULE.verify_coverage(
            coverage_xml,
            metadata_json,
            source_root,
            COMMIT_SHA,
            0.0,
        )


@pytest.mark.parametrize(
    ("metadata", "match"),
    [
        ({"lanes": ["offline", "online"]}, "commit_sha"),
        ({"commit_sha": COMMIT_SHA, "lanes": []}, "lanes"),
        ({"commit_sha": COMMIT_SHA, "lanes": ["offline", 1]}, "lanes"),
    ],
)
def test_rejects_malformed_metadata_contract(
    tmp_path: Path,
    metadata: dict[str, object],
    match: str,
) -> None:
    source_root = _source_tree(tmp_path, "module.py")
    coverage_xml = _coverage_xml(tmp_path, ["module.py"])
    metadata_json = tmp_path / "coverage-metadata.json"
    metadata_json.write_text(json.dumps(metadata), encoding="ascii")

    with pytest.raises(MODULE.CoverageVerificationError, match=match):
        MODULE.verify_coverage(
            coverage_xml,
            metadata_json,
            source_root,
            COMMIT_SHA,
            0.0,
        )


def test_cli_returns_nonzero_with_actionable_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_root = _source_tree(tmp_path, "module.py")
    result = MODULE.main([
        "--coverage-xml",
        str(tmp_path / "absent.xml"),
        "--metadata-json",
        str(_metadata(tmp_path)),
        "--source-root",
        str(source_root),
        "--expected-commit-sha",
        COMMIT_SHA,
        "--fail-under",
        "80",
    ])

    assert result == 1
    assert "ERROR: coverage XML not found" in capsys.readouterr().err


def test_cli_uses_pyproject_coverage_ratchet(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_root = _source_tree(tmp_path, "module.py")
    coverage_xml = _coverage_xml(
        tmp_path,
        ["module.py"],
        lines_covered=8,
        lines_valid=10,
        branches_covered=8,
        branches_valid=10,
    )
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[tool.coverage.report]\nfail_under = 85\n",
        encoding="utf-8",
    )

    result = MODULE.main([
        "--coverage-xml",
        str(coverage_xml),
        "--metadata-json",
        str(_metadata(tmp_path)),
        "--source-root",
        str(source_root),
        "--expected-commit-sha",
        COMMIT_SHA,
        "--pyproject",
        str(pyproject),
    ])

    assert result == 1
    assert "below required 85.00%" in capsys.readouterr().err


@pytest.mark.parametrize(
    "content",
    [
        "[tool.coverage.report]\n",
        "[tool.coverage.report]\nfail_under = 101\n",
    ],
)
def test_rejects_missing_or_invalid_pyproject_ratchet(
    tmp_path: Path,
    content: str,
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(content, encoding="utf-8")

    with pytest.raises(MODULE.CoverageVerificationError):
        MODULE.configured_fail_under(pyproject)
