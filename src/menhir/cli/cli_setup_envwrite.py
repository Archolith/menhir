"""Env-file upserts and generated file headers.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

from dotenv.parser import parse_stream

from menhir.cli.cli_setup_env import _split_env_line, _format_env_value
from menhir.cli.cli_setup_falkor import _atomic_write_text


def _scan_env_entries(
    text: str,
) -> tuple[dict[str, list[tuple[int, int]]], dict[str, int], dict[str, str | None], set[int]]:
    """Use dotenv's own binding boundaries, including its recovery after syntax errors."""
    active_spans: dict[str, list[tuple[int, int]]] = {}
    commented_idx: dict[str, int] = {}
    effective: dict[str, str | None] = {}
    invalid: set[int] = set()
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
    return active_spans, commented_idx, effective, invalid


def upsert_env_keys(
    env_path: Path, updates: dict[str, str | None], *, preserve_nonempty: bool = False,
) -> list[str]:
    """Set keys in a dotenv file, preserving every other line. Returns the changes made.

    - Active ``KEY=`` or ``export KEY=`` entries (including multiline quoted values) are rewritten
      in place (only when the effective parsed value differs); earlier duplicate active entries for
      the same key are removed so ``python-dotenv`` reads the written value unambiguously.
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

    # Validate all requested values up front before mutating anything on disk (#1204).
    formatted_updates: dict[str, str | None] = {
        key: None if desired is None else _format_env_value(desired, key=key)
        for key, desired in updates.items()
    }

    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    lines = text.split("\n")
    changes: list[str] = []
    active_spans, commented_idx, parsed_effective, invalid = _scan_env_entries(text)

    drop_indices: set[int] = set()
    for key, desired in updates.items():
        formatted = formatted_updates[key]
        if key in active_spans:
            spans = active_spans[key]
            last_start, last_end = spans[-1]
            effective_current = parsed_effective.get(key) or ""
            if desired is None or (preserve_nonempty and (effective_current or last_start in invalid)):
                continue  # Do not replace an operator's malformed setting with a default.
            if effective_current != desired or len(spans) > 1 or last_start in invalid:
                if any(start in invalid and start != end for start, end in spans):
                    raise ValueError(
                        f"Cannot safely update {key}: repair its malformed multiline .env entry first."
                    )
                assert formatted is not None
                lines[last_start] = f"{key}={formatted}"
                for extra_i in range(last_start + 1, last_end + 1):
                    drop_indices.add(extra_i)
                for dup_start, dup_end in spans[:-1]:
                    for dup_i in range(dup_start, dup_end + 1):
                        drop_indices.add(dup_i)
                changes.append(f"set {key}")
            continue
        rendered = "" if formatted is None else formatted
        if key in commented_idx:
            lines[commented_idx[key]] = f"{key}={rendered}"
            changes.append(f"enabled {key}")
            continue
        if lines and lines[-1] == "":
            lines.insert(len(lines) - 1, f"{key}={rendered}")
        else:
            lines.append(f"{key}={rendered}")
        changes.append(f"added {key}")

    if changes:
        final_lines = [line for i, line in enumerate(lines) if i not in drop_indices]
        _atomic_write_text(env_path, "\n".join(final_lines))
    return changes


_GENERATED_ENV_HEADER = """# Menhir configuration, generated by `menhir setup` outside a source checkout.
# Full annotated template: https://github.com/Archolith/menhir/blob/main/.env.example
# `menhir check` names every key still needed.
"""


_GENERATED_COMPOSE = """services:
  neo4j:
    image: neo4j:5-community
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
