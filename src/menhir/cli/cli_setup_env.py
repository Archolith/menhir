"""Env line parsing and interactive-stdin detection.

Part of menhir.cli.setup; re-exported by that facade.
"""

from __future__ import annotations

import sys

from dotenv.variables import Variable, parse_variables


def _split_env_line(line: str) -> tuple[str, str, str] | None:
    """Return (prefix, key, value) for ``KEY=value``, ``export KEY=value``, or ``# KEY=value`` lines, else None."""

    stripped = line.lstrip()
    prefix = ""
    if stripped.startswith("#"):
        prefix = "#"
        stripped = stripped[1:].lstrip()
    if stripped.startswith("export ") and "=" in stripped[7:]:
        stripped = stripped[7:].lstrip()
    if "=" not in stripped:
        return None
    key, _, value = stripped.partition("=")
    key = key.strip()
    if not key or not all(ch.isalnum() or ch == "_" for ch in key):
        return None
    return prefix, key, value


def _format_env_value(value: str, *, key: str | None = None) -> str:
    """Format a dotenv value so runtime python-dotenv (interpolate=True) round-trips it verbatim.

    Rejects values containing ``${...}`` interpolation sequences, which python-dotenv expands even
    inside single quotes and therefore cannot represent literally.
    """

    if not value:
        return ""
    if any(isinstance(atom, Variable) for atom in parse_variables(value)):
        target = f" for {key}" if key else ""
        raise ValueError(
            f"Cannot write literal '${{...}}' interpolation sequence{target} to .env: "
            "python-dotenv expands '${...}' at runtime even when quoted. "
            "Set this variable in the process environment instead, or avoid literal '${...}'."
        )
    needs_quotes = any(
        ch.isspace() or ch in {"#", '"', "'", "$", "`", "\\", "=", "\r", "\n"} for ch in value
    )
    if not needs_quotes:
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _is_interactive_stdin() -> bool:
    """True when stdin is attached to an interactive terminal."""

    return sys.stdin.isatty()
