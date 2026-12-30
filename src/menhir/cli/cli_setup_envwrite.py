"""Env-file upserts and generated file headers.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

from dotenv.parser import parse_stream
from dotenv.variables import Variable, parse_variables

from menhir.cli.cli_setup_env import _split_env_line, _format_env_value
from menhir.cli.cli_setup_falkor import _atomic_write_text


def _scan_env_entries(
    text: str,
) -> tuple[
    dict[str, list[tuple[int, int]]],
    dict[str, int],
    dict[str, str | None],
    set[int],
    list[tuple[int, str, str | None]],
]:
    """Use dotenv's own binding boundaries, including its recovery after syntax errors.

    The last element lists ``(start_line, key, value)`` for every active binding in file order,
    so callers can tell which bindings a duplicate removal would expose to interpolation.
    """
    active_spans: dict[str, list[tuple[int, int]]] = {}
    commented_idx: dict[str, int] = {}
    effective: dict[str, str | None] = {}
    invalid: set[int] = set()
    bindings: list[tuple[int, str, str | None]] = []
    for binding in parse_stream(StringIO(text)):
        raw = binding.original.string
        entry = raw.lstrip()
        if not entry:
            continue
        # The parser includes preceding whitespace, including blank lines, in the binding.
        start = binding.original.line - 1 + raw[:len(raw) - len(entry)].count("\n")
        end = start + entry.removesuffix("\n").count("\n")
        if binding.key is not None:
            active_spans.setdefault(binding.key, []).append((start, end))
            effective[binding.key] = binding.value
            bindings.append((start, binding.key, binding.value))
            continue
        parsed = _split_env_line(entry.split("\n", 1)[0])
        if parsed is None:
            continue
        prefix, key, _ = parsed
        if prefix == "#":
            commented_idx.setdefault(key, start)
        elif binding.error:
            active_spans.setdefault(key, []).append((start, end))
            invalid.add(start)
    return active_spans, commented_idx, effective, invalid, bindings


def _earlier_duplicates_are_interpolated(
    bindings: list[tuple[int, str, str | None]],
    key: str,
    spans: list[tuple[int, int]],
) -> bool:
    """True when a binding between the first and last *key* entry references ``${key}``.

    ``python-dotenv`` resolves ``${...}`` while walking the file in order, so dropping those
    earlier duplicates would silently rewire such a reference to the last entry's value (#1378).
    """
    first_start, last_start = spans[0][0], spans[-1][0]
    return any(
        first_start <= start < last_start
        and value is not None
        and any(isinstance(atom, Variable) and atom.name == key for atom in parse_variables(value))
        for start, _owner, value in bindings
    )


def upsert_env_keys(
    env_path: Path, updates: dict[str, str | None], *, preserve_nonempty: bool = False,
) -> list[str]:
    """Set keys in a dotenv file, preserving every other line. Returns the changes made.

    - Active ``KEY=`` or ``export KEY=`` entries (including multiline quoted values) are rewritten
      in place (only when the effective parsed value differs); earlier duplicate active entries for
      the same key are removed so ``python-dotenv`` reads the written value unambiguously, unless
      such a duplicate is still referenced by an intervening ``${KEY}`` interpolation, which would
      otherwise silently resolve to a different value (#1378).
    - A commented ``# KEY=`` line is uncommented in place.
    - A missing key is appended.
    - Values with spaces, comments, quotes, newlines, or ``$`` are quoted so they round-trip
      verbatim through runtime ``python-dotenv``; literal ``${...}`` interpolation sequences are
      rejected before any file mutation.
    - ``None`` values mean *ensure present*: leave existing entries untouched or insert
      ``KEY=`` for a missing key, so setup does not overwrite operator credentials.
    - An explicit update can replace a malformed one-line entry. Ambiguous multiline
      entries must be repaired manually to avoid discarding other settings.
    - ``preserve_nonempty`` fills missing or blank defaults while retaining operator values.
    """

    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    planned_text, changes = plan_env_text(text, updates, preserve_nonempty=preserve_nonempty)
    if changes:
        _atomic_write_text(env_path, planned_text)
    return changes


def _verify_planned_text(
    original_effective: dict[str, str | None],
    updates: dict[str, str | None],
    changed_keys: set[str],
    planned_text: str,
) -> None:
    """Refuse a plan whose reparsed bindings would not read back safely (#1378)."""
    _, _, planned_effective, _, _ = _scan_env_entries(planned_text)
    for key in changed_keys:
        desired = updates[key]
        if key not in planned_effective:
            raise ValueError(f"Cannot safely update {key}: .env would no longer parse that key.")
        if desired is not None and planned_effective[key] != desired:
            raise ValueError(f"Cannot safely update {key}: .env would read a different value.")
        if desired is None and planned_effective[key]:
            raise ValueError(f"Cannot safely update {key}: .env would read a non-empty value.")
    for key, value in original_effective.items():
        if key in changed_keys:
            continue
        if key not in planned_effective or planned_effective[key] != value:
            raise ValueError(f"Cannot safely update .env: would lose or change {key}.")


def plan_env_text(
    text: str, updates: dict[str, str | None], *, preserve_nonempty: bool = False,
) -> tuple[str, list[str]]:
    """Plan ``updates`` over dotenv *text*; return the new text and the changes it makes.

    The same rules as :func:`upsert_env_keys`, applied to text instead of a file.
    """

    # Validate all requested values up front before mutating anything on disk (#1204).
    formatted_updates: dict[str, str | None] = {
        key: None if desired is None else _format_env_value(desired, key=key)
        for key, desired in updates.items()
    }

    lines = text.split("\n")
    changes: list[str] = []
    changed_keys: set[str] = set()
    active_spans, commented_idx, parsed_effective, invalid, bindings = _scan_env_entries(text)

    drop_indices: set[int] = set()
    for key, desired in updates.items():
        formatted = formatted_updates[key]
        if key in active_spans:
            spans = active_spans[key]
            last_start, last_end = spans[-1]
            effective_current = parsed_effective.get(key)
            if desired is None or (preserve_nonempty and (effective_current or last_start in invalid)):
                continue  # Do not replace an operator's malformed setting with a default.
            if effective_current != desired or len(spans) > 1 or last_start in invalid:
                if any(start in invalid and start != end for start, end in spans):
                    raise ValueError(
                        f"Cannot safely update {key}: repair its malformed multiline .env entry first."
                    )
                keep_duplicates = len(spans) > 1 and _earlier_duplicates_are_interpolated(
                    bindings, key, spans
                )
                if keep_duplicates and effective_current == desired and last_start not in invalid:
                    continue  # Already read as desired; dropping duplicates would rewire ${KEY}.
                assert formatted is not None
                lines[last_start] = f"{key}={formatted}"
                for extra_i in range(last_start + 1, last_end + 1):
                    drop_indices.add(extra_i)
                if not keep_duplicates:
                    for dup_start, dup_end in spans[:-1]:
                        for dup_i in range(dup_start, dup_end + 1):
                            drop_indices.add(dup_i)
                changes.append(f"set {key}")
                changed_keys.add(key)
            continue
        rendered = "" if formatted is None else formatted
        if key in commented_idx:
            lines[commented_idx[key]] = f"{key}={rendered}"
            changes.append(f"enabled {key}")
            changed_keys.add(key)
            continue
        if lines and lines[-1] == "":
            lines.insert(len(lines) - 1, f"{key}={rendered}")
        else:
            lines.append(f"{key}={rendered}")
        changes.append(f"added {key}")
        changed_keys.add(key)

    final_lines = [line for i, line in enumerate(lines) if i not in drop_indices]
    planned_text = "\n".join(final_lines)
    if changes:
        _verify_planned_text(parsed_effective, updates, changed_keys, planned_text)
    return planned_text, changes


_GENERATED_ENV_HEADER = """# Menhir configuration, generated by `menhir setup` outside a source checkout.
# Full annotated template: https://github.com/Archolith/menhir/blob/main/.env.example
# `menhir check` names every key still needed.
"""


_GENERATED_COMPOSE = """services:
  neo4j:
    image: neo4j:2026.11.0-community
    container_name: menhir-neo4j
    environment:
      NEO4J_AUTH: neo4j/password
      NEO4J_PLUGINS: '["apoc"]'
    ports:
      - "7474:7474"   # Browser UI
      - "7687:7687"   # Bolt protocol
    volumes:
      - neo4j_data:/data

volumes:
  neo4j_data:
"""
