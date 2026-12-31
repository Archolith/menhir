"""Source-level Lean declaration outlines. No file is compiled or evaluated."""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator

from menhir.infrastructure.project_scanner_core import SymbolEntry

# Keep line numbers and columns while discarding nested comments and strings.
_MARK = re.compile(r'--[^\n]*|/-|"(?:[^"\\]|\\.)*+"|«[^»\n]*»', re.DOTALL)
_BLOCK = re.compile(r"/-|-/")
_NAME = r"(?:«[^»\n]+»|[^\W\d][\w'?!\u0300-\u036f\u2080-\u2089]*)"
_QUALIFIED = re.compile(_NAME + r"(?:\." + _NAME + r")*")
_COMMAND = re.compile(
    r"(?m)^[ \t]*(?:@\[(?:[^\[\]\n]|\[[^\]\n]*\])*\][ \t]*)*"
    r"(?:(?:public|private|protected|noncomputable|unsafe|scoped|local|meta)[ \t]+)*"
    r"(namespace|section|end|theorem|lemma)(?=[ \t\r\n]|$)[ \t]*"
)


def _mask(text: str) -> str:
    output = []
    pos = 0
    while mark := _MARK.search(text, pos):
        output.append(text[pos:mark.start()])
        pos = mark.end()
        if mark[0].startswith("«"):
            output.append(mark[0])
            continue
        if mark[0] == "/-":
            depth = 1
            for token in _BLOCK.finditer(text, pos):
                depth += 1 if token[0] == "/-" else -1
                if depth == 0:
                    pos = token.end()
                    break
            else:
                pos = len(text)
        output.append(re.sub(r"[^\n]+", " ", text[mark.start():pos]))
    output.append(text[pos:])
    return "".join(output)


def _update_scopes(scopes: list[tuple[str, str]], kind: str, ident: str) -> None:
    """Track open namespaces and sections, including qualified end commands."""
    if kind == "namespace":
        scopes.extend(("namespace", p[0]) for p in re.finditer(_NAME, ident))
    elif kind == "section":
        scopes.append((kind, ident))
    elif not ident:
        if scopes:
            scopes.pop()
    else:
        for part in reversed(re.findall(_NAME, ident)):
            if scopes and scopes[-1][1] == part:
                scopes.pop()


def declarations(path: str, source: str) -> Iterator[SymbolEntry]:
    """Record named theorem/lemma commands and their lexical namespace."""
    source = source.removeprefix("\ufeff")
    text = _mask(source)
    starts = [m.start() for m in _COMMAND.finditer(text) if m[1] in ("theorem", "lemma")]
    if not starts:
        return
    # Include module context, but do not taint a sibling with a previous proof's edit.
    header = hashlib.sha256(source[:starts[0]].rstrip().encode())
    ends = iter([*starts[1:], len(source)])
    scopes: list[tuple[str, str]] = []
    seen: set[str] = set()
    previous = 0
    line = 1
    for command in _COMMAND.finditer(text):
        kind = command[1]
        start = command.end()
        if kind in ("theorem", "lemma"):
            end = next(ends)
            while start < len(text) and text[start].isspace():
                start += 1
        match = _QUALIFIED.match(text, start)
        ident = match[0] if match else ""
        if kind not in ("theorem", "lemma"):
            _update_scopes(scopes, kind, ident)
            continue
        if not match:
            continue
        line += text.count("\n", previous, command.start())
        previous = command.start()
        parts = re.findall(_NAME, ident)
        name = parts.pop()
        if parts and parts[0] == "_root_":
            parts.pop(0)
        else:
            parts = [n for tag, n in scopes if tag == "namespace"] + parts
        parent = ".".join(parts)
        key = parent + "." + name
        if key in seen:
            # Distinguish repeated private names rather than merging two source declarations.
            parent = f"{parent}@{line}"
        seen.add(key)
        digest = header.copy()
        digest.update(b"\0")
        digest.update(source[command.start():end].strip().encode())
        yield SymbolEntry(path, name, kind, line, f"{kind} {ident}", "", parent, proof_hash=digest.hexdigest())
