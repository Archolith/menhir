"""Lean import headers, including scan selection, invalidation and nested Lake roots."""
from pathlib import Path

import pytest

from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.project_scanner_lean import lean_imports
from menhir.infrastructure.scan_memory import ScanMemory

pytestmark = pytest.mark.unit


def test_module_header():
    text = """\ufeff/- import Bad /- nested -/ -/
    module
    prelude
    public meta import all Foo.Bar
    -- import Fake
    import /- gap -/
      Δ.«part.with.dot».A'
    def example := "import Nope"
    import TooLate
    """
    assert lean_imports(text) == ["Foo/Bar.lean", "Δ/part.with.dot/A'.lean"]


@pytest.mark.parametrize("header", ["import", "import /- unfinished", "import A.", "import «../B»"])
def test_bad_headers(header):
    with pytest.raises(ValueError):
        lean_imports(header)


def test_package_scope_and_duplicates(tmp_path: Path):
    for path, text in {
        "lakefile.toml": 'name = "demo"',
        "A.lean": "import B.C\nimport B.C\nimport Mathlib\nimport Nested.D",
        "B/C.lean": "-- no imports",
        "Nested/lakefile.lean": "import Lake",
        "Nested/D.lean": "import B.C\nimport A",
        "Nested/B/C.lean": "",
        "Broken.lean": "import /- unfinished",
    }.items():
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
    result = ProjectScanner().scan(tmp_path)
    assert result.stack == "lean"
    assert result.import_sources_unread == ["Broken.lean"]
    assert sorted((e.source_path, e.target_path) for e in result.imports) == [
        ("A.lean", "B/C.lean"), ("Nested/D.lean", "Nested/B/C.lean"),
    ]


def test_resolve_against_current_selection(tmp_path: Path):
    root = tmp_path / "src"
    root.mkdir()
    (root / "A.lean").write_text("import B", encoding="utf-8")

    def scan(limit=None):
        with ScanMemory(tmp_path / "cache.sqlite") as cache:
            return ProjectScanner().scan(root, memory=cache, max_files=limit)

    assert not scan().imports
    (root / "B.lean").write_text("def b := 0", encoding="utf-8")
    assert [(e.source_path, e.target_path) for e in scan().imports] == [("A.lean", "B.lean")]
    subset = scan(1)
    assert subset.partial_index and not subset.imports
    assert len(scan().imports) == 1
    (root / "A.lean").write_text("-- import B", encoding="utf-8")
    assert not scan().imports

def test_declarations_ignore_comments_and_keep_namespaces():
    from menhir.infrastructure.project_scanner_lean_symbols import declarations

    source = '''namespace A.B
/- theorem fake : True := by trivial
/- lemma hidden : True := by trivial -/ -/
section X
@[aesop safe apply (rule_sets := [finiteness])] private theorem fin : True := by trivial
protected lemma D.«demo.one» : True := by trivial
end X
def x := "ignore
theorem quoted : True
"
theorem _root_.C.ok : True := by trivial
end A.B
lemma done : True := by trivial
'''
    assert [(x.name, x.parent, x.kind, x.line_no) for x in declarations("A.lean", source)] == [
        ("fin", "A.B", "theorem", 5),
        ("«demo.one»", "A.B.D", "lemma", 6),
        ("ok", "C", "theorem", 11),
        ("done", "", "lemma", 13),
    ]


def test_parallel_parity_cache_and_read_fence(tmp_path: Path, monkeypatch):
    from threading import get_ident

    from menhir.infrastructure import project_scanner as scanner
    from menhir.infrastructure import project_scanner_core as core
    from menhir.snapshot.observation import decode_observation, encode_observation, observation_to_scan

    root = tmp_path / "pkg"
    root.mkdir()
    (root / "lakefile.toml").write_text('name="demo"', encoding="utf-8")
    for i in range(24):
        (root / f"N{i}.lean").write_text(
            (f"import N{i-1}\n" if i else "") + f"namespace A\ntheorem t{i} : True := by trivial",
            encoding="utf-8",
        )
    monkeypatch.setenv("MENHIR_LEAN_READERS", "1")
    serial = ProjectScanner().scan(root)
    assert len(serial.symbols) == 24 and len(serial.imports) == 23
    before = scanner._read_text_for_scan
    reader_threads = set()
    owner = get_ident()

    def guarded(path):
        if str(path).endswith(".lean"):
            assert core._SCAN_ROOT.get() == root.resolve()
            assert path in core._SELECTED_FILES.get()
            reader_threads.add(get_ident())
        return before(path)

    monkeypatch.setattr(scanner, "_read_text_for_scan", guarded)
    monkeypatch.setenv("MENHIR_LEAN_READERS", "4")
    db = tmp_path / "outline.sqlite"
    parallel = ProjectScanner().scan(root, memory=ScanMemory(db))
    assert reader_threads and owner not in reader_threads
    assert parallel.symbols == serial.symbols and parallel.imports == serial.imports
    restored = observation_to_scan(decode_observation(encode_observation(parallel)), name="pkg", root_path=".")
    assert sorted(x.name for x in restored.symbols) == sorted(x.name for x in serial.symbols)
    assert restored.stack == "lean"
    reader_threads.clear()
    assert ProjectScanner().scan(root, memory=ScanMemory(db)).symbols == serial.symbols
    assert not reader_threads
    limited = ProjectScanner().scan(root, max_symbols=2)
    assert len(limited.symbols) == 2 and len(limited.imports) == 23
    assert len(ProjectScanner().scan(root, max_symbols=2, function_folders=["."]).symbols) == 24


def test_guarded_failure_aborts_parallel_scan(tmp_path: Path, monkeypatch):
    from menhir.infrastructure import project_scanner as scanner

    (tmp_path / "X.lean").write_text("theorem demo : True := by trivial", encoding="utf-8")
    original = scanner._read_text_for_scan

    def refuse(path):
        if str(path).endswith(".lean"):
            raise scanner.ScanReadError("changed in flight")
        return original(path)

    monkeypatch.setattr(scanner, "_read_text_for_scan", refuse)
    monkeypatch.setenv("MENHIR_LEAN_READERS", "2")
    with pytest.raises(scanner.ScanReadError):
        ProjectScanner().scan(tmp_path)


@pytest.mark.parametrize(("setting", "expected"), [("1", 1), ("0", 1), ("100", 8), ("bad", 4)])
def test_bounded_readers(monkeypatch, setting, expected):
    from menhir.infrastructure.project_scanner_lean import _reader_count

    monkeypatch.setenv("MENHIR_LEAN_READERS", setting)
    assert _reader_count() == expected


def test_lean_names_with_punctuation_do_not_collapse():
    from menhir.infrastructure.project_scanner_lean_symbols import declarations

    text = """theorem Fin.find?_isSome_iff : True
theorem Fin.find?_isNone_iff : True
lemma List.head!_eq : True"""
    assert [(d.parent, d.name) for d in declarations("F.lean", text)] == [
        ("Fin", "find?_isSome_iff"), ("Fin", "find?_isNone_iff"), ("List", "head!_eq"),
    ]
