#!/usr/bin/env python3
"""Fold changelog fragments into the changelogs, verbatim.

    python scripts/changelog_fold.py            # fold both fragment directories
    python scripts/changelog_fold.py --check    # validate only, write nothing

Each change adds one file, `YYYY-MM-DD-<slug>.md`, to `changelog.d/` (feeds `CHANGELOG.md`) or
`.agent/changelog.d/` (feeds `.agent/CHANGELOG.md`). The file is the whole entry: a
`## YYYY-MM-DD - <description>` line, a blank line, then the body. Folding inserts the entries,
newest date first (ties by file name), before the first `## ` entry of the changelog and deletes
the fragments. Entry text is never rewritten. Every fragment is validated before anything is written.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TARGETS = (("changelog.d", "CHANGELOG.md"), (".agent/changelog.d", ".agent/CHANGELOG.md"))
HEADING = re.compile(r"^## (\d{4})-(\d{2})-(\d{2}) - \S.*$")
ENTRY_START = re.compile(r"^## ", re.MULTILINE)


@dataclass(frozen=True)
class Fragment:
    path: Path
    day: date
    text: str


def fragment_files(directory: Path) -> list[Path]:
    """Every `*.md` file directly in `directory`; a missing directory has none."""
    return sorted(directory.glob("*.md")) if directory.is_dir() else []


def parse_fragment(path: Path) -> Fragment:
    """Read and validate one fragment; raise ValueError naming the problem."""
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("not valid UTF-8") from exc
    text = text.replace("\r\n", "\n").rstrip()
    lines = text.split("\n")
    match = HEADING.match(lines[0])
    if match is None:
        raise ValueError("first line must match '## YYYY-MM-DD - <description>'")
    try:
        day = date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError as exc:
        raise ValueError(f"invalid date {match[1]}-{match[2]}-{match[3]}") from exc
    if sum(1 for line in lines if line.startswith("## ")) != 1:
        raise ValueError("must contain exactly one '## ' heading")
    if not "\n".join(lines[1:]).strip():
        raise ValueError("body after the heading is empty")
    return Fragment(path, day, text)


def collect(root: Path) -> tuple[dict[str, list[Fragment]], list[str]]:
    """Parse every fragment under `root`; returns fragments per target and error messages."""
    found: dict[str, list[Fragment]] = {}
    errors: list[str] = []
    for directory, target in TARGETS:
        parsed: list[Fragment] = []
        for path in fragment_files(root / directory):
            try:
                parsed.append(parse_fragment(path))
            except ValueError as exc:
                errors.append(f"{path.relative_to(root).as_posix()}: {exc}")
        parsed.sort(key=lambda f: (-f.day.toordinal(), f.path.name))
        found[target] = parsed
    return found, errors


def fold_text(changelog: str, fragments: list[Fragment]) -> str:
    """Insert the fragments before the first entry of `changelog`, leaving all else untouched."""
    block = "\n\n".join(f.text for f in fragments) + "\n"
    match = ENTRY_START.search(changelog)
    if match:
        return changelog[: match.start()] + block + "\n" + changelog[match.start() :]
    if not changelog.strip():
        return block
    return changelog.rstrip("\n") + "\n\n" + block


def run(root: Path, *, check: bool) -> int:
    found, errors = collect(root)
    for message in errors:
        print(f"invalid fragment {message}", file=sys.stderr)
    if errors:
        return 1
    for target, fragments in found.items():
        if check:
            print(f"{target}: {len(fragments)} fragment(s) valid")
            continue
        if fragments:
            path = root / target
            old = path.read_bytes().decode("utf-8") if path.exists() else ""
            path.write_bytes(fold_text(old, fragments).encode("utf-8"))
            for fragment in fragments:
                fragment.path.unlink()
        print(f"{target}: folded {len(fragments)} fragment(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="validate fragments, write nothing")
    parser.add_argument("--root", type=Path, default=REPO, help="repository root (default: this repo)")
    args = parser.parse_args(argv)
    return run(args.root, check=args.check)


if __name__ == "__main__":
    sys.exit(main())
