"""Core env-value parsers and constants for the settings model."""

from __future__ import annotations

import json
import math
from typing import Any

from .settings_helpers import _parse_float


#: Startup reconciliation modes. An unrecognized value falls back to `audit`
#: rather than raising or silently disabling: a typo in an env var must not turn
#: drift detection off, and must not turn graph writes on.
ARTIFACT_RECONCILE_MODES: frozenset[str] = frozenset({"off", "audit", "safe_apply"})


#: MENHIR_LOOPBACK_PROFILE values (#439); menhir.mcp.local_profile gives them meaning.
LOOPBACK_PROFILES: tuple[str, ...] = ("default", "lean", "operator")


def _normalize_loopback_profile(raw: str | None) -> str:
    text = (raw or "").strip().lower() or "default"
    if text not in LOOPBACK_PROFILES:
        raise ValueError(
            f"MENHIR_LOOPBACK_PROFILE must be one of {list(LOOPBACK_PROFILES)}, got {raw!r}"
        )
    return text


def _normalize_reconcile_mode(raw: str) -> str:
    mode = (raw or "").strip().lower()
    return mode if mode in ARTIFACT_RECONCILE_MODES else "audit"


def parse_extra_body(raw: str, *, env_name: str) -> dict[str, Any]:
    """Parse a raw JSON-object env value into a dict; empty/whitespace means {}."""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{env_name} must be a JSON object: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{env_name} must be a JSON object, got {type(value).__name__}")
    return value


DEFAULT_FLEX_TIMEOUT_S = 900.0


def parse_flex_timeout_s(raw: str | None) -> float:
    """Parse MENHIR_OPENAI_FLEX_TIMEOUT_S; blank/None means the default."""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_FLEX_TIMEOUT_S
    message = f"MENHIR_OPENAI_FLEX_TIMEOUT_S must be a positive number of seconds, got {raw!r}"
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(message) from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(message)
    return value


def _parse_scalar_threshold(raw: str) -> float:
    """Parse a decimal or ratio such as ``2/3`` without the 0.67 rounding trap."""
    text = str(raw).strip()
    if "/" not in text:
        return _parse_float(text, env_var="MENHIR_PERSONAL_MEMORY_SCALAR_THRESHOLD")
    numerator, separator, denominator = text.partition("/")
    if not separator or not numerator.strip() or not denominator.strip():
        raise ValueError(
            "MENHIR_PERSONAL_MEMORY_SCALAR_THRESHOLD must be a decimal or ratio"
        )
    try:
        return float(numerator) / float(denominator)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(
            "MENHIR_PERSONAL_MEMORY_SCALAR_THRESHOLD must be a decimal or ratio"
        ) from exc


def _parse_secret_policy(raw: str) -> str:
    value = str(raw).strip().lower()
    if value not in ("redact", "refuse", "off"):
        raise ValueError("MENHIR_SECRET_POLICY must be 'redact', 'refuse' or 'off'")
    return value


def _parse_auto_mutation_mode(env_name: str, raw: str) -> str:
    value = str(raw).strip().lower()
    if value not in ("off", "propose", "on"):
        raise ValueError(f"{env_name} must be 'off', 'propose' or 'on'")
    return value


def _parse_entity_types_mode(raw: str) -> str:
    value = str(raw).strip().lower()
    if value not in ("off", "on"):
        raise ValueError("MENHIR_ENTITY_TYPES must be 'off' or 'on'")
    return value


def _parse_entity_mention_surfaces_mode(raw: str) -> str:
    value = str(raw).strip().lower()
    if value not in ("off", "on"):
        raise ValueError("MENHIR_ENTITY_MENTION_SURFACES must be 'off' or 'on'")
    return value


def _parse_identity_match_mode(raw: str) -> str:
    value = str(raw).strip().lower()
    if value not in ("off", "on"):
        raise ValueError("MENHIR_IDENTITY_MATCH must be 'off' or 'on'")
    return value


def _parse_entity_profile_recall(raw: str) -> bool:
    value = str(raw).strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("", "0", "false", "no", "off"):
        return False
    raise ValueError("MENHIR_ENTITY_PROFILE_RECALL must be 'off' or 'on'")


def _parse_fact_ended_by_mode(raw: str) -> str:
    value = str(raw).strip().lower()
    if value not in ("off", "on"):
        raise ValueError("MENHIR_FACT_ENDED_BY must be 'off' or 'on'")
    return value


def _parse_subject_relation_binding_mode(raw: str) -> str:
    value = str(raw).strip().lower()
    if value not in ("off", "on"):
        raise ValueError("MENHIR_SUBJECT_RELATION_BINDING must be 'off' or 'on'")
    return value
