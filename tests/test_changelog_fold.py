"""Changelog fragments: validation and verbatim folding (scripts/changelog_fold.py)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("changelog_fold_mod", ROOT / "scripts" / "changelog_fold.py")
assert _SPEC is not None and _SPEC.loader is not None
fold = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = fold  # dataclasses resolve annotations through sys.modules
_SPEC.loader.exec_module(fold)

pytestmark = pytest.mark.unit

PREAMBLE = "# Changelog\n\nOlder entries: archive.\n\nSecond paragraph.\n\n"
OLD = "## 2026-01-01 - old\n\n- old bullet.\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _frag(day: str, name: str) -> str:
    return f"## {day} - {name}\n\n- {name} body.\n"


def test_fold_orders_newest_first_with_filename_tiebreak_and_deletes(tmp_path: Path) -> None:
    _write(tmp_path / "CHANGELOG.md", PREAMBLE + OLD)
    _write(tmp_path / "changelog.d/a-mid.md", _frag("2026-02-01", "mid"))
    _write(tmp_path / "changelog.d/z-new.md", _frag("2026-03-01", "newz"))
    _write(tmp_path / "changelog.d/b-new.md", _frag("2026-03-01", "newb"))
    assert fold.main(["--root", str(tmp_path)]) == 0
    expected = (
        PREAMBLE
        + _frag("2026-03-01", "newb")
        + "\n"
        + _frag("2026-03-01", "newz")
        + "\n"
        + _frag("2026-02-01", "mid")
        + "\n"
        + OLD
    )
    assert (tmp_path / "CHANGELOG.md").read_bytes().decode() == expected
    assert list((tmp_path / "changelog.d").glob("*.md")) == []


def test_agent_directory_feeds_agent_changelog_and_trailing_whitespace_is_stripped(tmp_path: Path) -> None:
    _write(tmp_path / ".agent/CHANGELOG.md", PREAMBLE + OLD)
    _write(tmp_path / ".agent/changelog.d/x.md", _frag("2026-02-01", "x") + "\n\n  \n")
    assert fold.main(["--root", str(tmp_path)]) == 0
    got = (tmp_path / ".agent/CHANGELOG.md").read_text(encoding="utf-8")
    assert got == PREAMBLE + _frag("2026-02-01", "x") + "\n" + OLD
    assert not (tmp_path / "CHANGELOG.md").exists()


@pytest.mark.parametrize(
    "text",
    [
        "## not a date\n\n- body\n",
        "## 2026-02-01 - a\n\n- body\n\n## 2026-02-02 - b\n\n- body\n",
        "## 2026-02-01 - a\n\n   \n",
        "## 2026-13-45 - a\n\n- body\n",
    ],
)
def test_invalid_fragment_blocks_every_write(tmp_path: Path, text: str, capsys) -> None:
    _write(tmp_path / "CHANGELOG.md", PREAMBLE + OLD)
    _write(tmp_path / "changelog.d/good.md", _frag("2026-02-01", "good"))
    _write(tmp_path / "changelog.d/bad.md", text)
    assert fold.main(["--root", str(tmp_path)]) == 1
    assert "changelog.d/bad.md" in capsys.readouterr().err
    assert (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8") == PREAMBLE + OLD
    assert (tmp_path / "changelog.d/good.md").exists()
    assert fold.main(["--root", str(tmp_path), "--check"]) == 1


def test_check_writes_nothing_on_valid_fragments(tmp_path: Path) -> None:
    _write(tmp_path / "CHANGELOG.md", PREAMBLE + OLD)
    _write(tmp_path / "changelog.d/good.md", _frag("2026-02-01", "good"))
    assert fold.main(["--root", str(tmp_path), "--check"]) == 0
    assert (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8") == PREAMBLE + OLD
    assert (tmp_path / "changelog.d/good.md").exists()


def test_non_utf8_fragment_is_invalid(tmp_path: Path) -> None:
    (tmp_path / "changelog.d").mkdir()
    (tmp_path / "changelog.d/bin.md").write_bytes(b"## 2026-02-01 - a\n\n\xff\xfe\n")
    assert fold.main(["--root", str(tmp_path), "--check"]) == 1


def test_missing_or_empty_directories_are_a_noop(tmp_path: Path) -> None:
    assert fold.main(["--root", str(tmp_path)]) == 0
    (tmp_path / "changelog.d").mkdir()
    _write(tmp_path / "CHANGELOG.md", PREAMBLE + OLD)
    assert fold.main(["--root", str(tmp_path)]) == 0
    assert (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8") == PREAMBLE + OLD


def test_target_without_entries_appends_after_preamble(tmp_path: Path) -> None:
    _write(tmp_path / "CHANGELOG.md", "# Changelog\n\nPreamble.\n")
    _write(tmp_path / "changelog.d/a.md", _frag("2026-02-01", "a"))
    assert fold.main(["--root", str(tmp_path)]) == 0
    assert (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8") == (
        "# Changelog\n\nPreamble.\n\n" + _frag("2026-02-01", "a")
    )


def test_committed_fragments_are_valid() -> None:
    assert fold.main(["--root", str(ROOT), "--check"]) == 0
