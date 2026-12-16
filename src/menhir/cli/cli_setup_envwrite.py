"""Env-file upserts and generated file headers.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

from pathlib import Path
from menhir.cli.cli_setup_env import _split_env_line, _format_env_value
from menhir.cli.cli_setup_falkor import _atomic_write_text

def _find_quoted_value_end(lines: list[str], start_i: int, raw_value: str) -> int:
    """Return the ending line index for a quoted (possibly multiline) dotenv value."""
    stripped = raw_value.lstrip()
    if not stripped or stripped[0] not in ('"', "'"):
        return start_i
    quote = stripped[0]
    segment = stripped[1:]
    idx = start_i
    while True:
        j = 0
        while j < len(segment):
            ch = segment[j]
            if quote == '"' and ch == "\\":
                j += 2
                continue
            if ch == quote:
                return idx
            j += 1
        idx += 1
        if idx >= len(lines):
            return len(lines) - 1
        segment = lines[idx]


def _scan_env_entries(
    lines: list[str],
) -> tuple[dict[str, list[tuple[int, int]]], dict[str, int]]:
    """Map active keys to their (start, end) line spans and commented keys to their first line.

    Lines inside multiline quoted values are skipped so embedded ``KEY=value`` or ``# KEY=value``
    text is never mistaken for a top-level assignment.
    """
    active_spans: dict[str, list[tuple[int, int]]] = {}
    commented_idx: dict[str, int] = {}
    i = 0
    while i < len(lines):
        parsed = _split_env_line(lines[i])
        if parsed is None:
            i += 1
            continue
        prefix, key, raw_value = parsed
        if prefix == "":
            end_i = _find_quoted_value_end(lines, i, raw_value)
            active_spans.setdefault(key, []).append((i, end_i))
            i = end_i + 1
            continue
        if prefix == "#" and key not in commented_idx:
            commented_idx[key] = i
        i += 1
    return active_spans, commented_idx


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
    - ``None`` values mean *ensure present*: an existing active entry with a non-empty
      value is left untouched, otherwise ``KEY=`` is written so the operator sees what
      to fill in. Secrets therefore never get overwritten by re-running setup.
    - ``preserve_nonempty`` fills missing or blank defaults while retaining operator values.
    """

    from dotenv import dotenv_values

    # Validate all requested values up front before mutating anything on disk (#1204).
    formatted_updates: dict[str, str | None] = {
        key: None if desired is None else _format_env_value(desired, key=key)
        for key, desired in updates.items()
    }

    lines = env_path.read_text(encoding="utf-8").split("\n") if env_path.exists() else [""]
    parsed_effective = dotenv_values(env_path, interpolate=False) if env_path.is_file() else {}
    changes: list[str] = []
    active_spans, commented_idx = _scan_env_entries(lines)

    drop_indices: set[int] = set()
    for key, desired in updates.items():
        formatted = formatted_updates[key]
        if key in active_spans:
            spans = active_spans[key]
            last_start, last_end = spans[-1]
            eff_raw = parsed_effective.get(key)
            if eff_raw is None:
                _, _, current_raw = _split_env_line(lines[last_start])  # type: ignore[misc]
                effective_current = current_raw.strip().strip("'\"")
            else:
                effective_current = str(eff_raw).strip()
            if desired is None or (preserve_nonempty and effective_current):
                continue  # Keep ensure-present entries and explicit operator choices.
            if effective_current != desired or len(spans) > 1:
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
