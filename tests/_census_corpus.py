"""Shared parsed-source corpus for census tests.

Many census tests walk ``src/menhir/**/*.py``, read each file and ``ast.parse`` it. Done per test
that is ~1,000 files parsed dozens of times. This module parses the tree once per process (so once
per xdist worker) on first use and hands every test the same ``(source text, ast.Module)`` pairs.

Contract:
  * keys are POSIX paths relative to ``src/menhir`` (``"domain/utils.py"``);
  * the file set is exactly ``sorted(SRC_ROOT.rglob("*.py"))``, nothing filtered;
  * the source is ``Path.read_text(encoding="utf-8")`` and the tree is ``ast.parse(source)``;
  * nothing is cached on disk, and ``clear()`` drops the in-process cache.

The trees are SHARED. A test must not mutate them (no ``ast.fix_missing_locations`` on a corpus
tree, no ``NodeTransformer`` in place); ``copy.deepcopy`` first when a test needs to.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "menhir"


@lru_cache(maxsize=1)
def corpus() -> dict[str, tuple[str, ast.Module]]:
    """``relative path -> (source text, parsed module)`` for every ``src/menhir/**/*.py``."""
    out: dict[str, tuple[str, ast.Module]] = {}
    for path in sorted(SRC_ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        out[path.relative_to(SRC_ROOT).as_posix()] = (source, ast.parse(source))
    return out


@lru_cache(maxsize=1)
def _by_source() -> dict[str, ast.Module]:
    return {source: tree for source, tree in corpus().values()}


def parse(source: str) -> ast.Module:
    """``ast.parse(source)``, returning the shared tree when ``source`` is a corpus file's exact text.

    For helpers that take source text (``find_mutation_calls(source, rel)``): the helper keeps its
    signature and tests that feed it synthetic source still get a fresh parse.
    """
    tree = _by_source().get(source)
    return tree if tree is not None else ast.parse(source)


def clear() -> None:
    corpus.cache_clear()
    _by_source.cache_clear()


def iter_sources() -> Iterator[tuple[str, str, ast.Module]]:
    """``(relative path, source, tree)`` in sorted path order."""
    for rel, (source, tree) in corpus().items():
        yield rel, source, tree


def iter_trees() -> Iterator[tuple[str, ast.Module]]:
    for rel, (_source, tree) in corpus().items():
        yield rel, tree


def get_source(rel: str) -> str:
    return corpus()[rel][0]


def get_tree(rel: str) -> ast.Module:
    return corpus()[rel][1]


def abs_path(rel: str) -> Path:
    return SRC_ROOT / rel
