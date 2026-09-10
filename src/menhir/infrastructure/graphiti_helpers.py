"""Pure utility helpers for Graphiti JSON parsing and diagnostics."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import importlib.metadata
import json
import logging
import re
from typing import Any, Iterator

logger = logging.getLogger(__name__)

SYNTHETIC_FACT_PREFIX = "[synthetic] "

#: Single declaration of the graphiti-core version the three patch modules are
#: validated against. Consumed by `check_graphiti_version`, which every patch
#: module runs at import time so a dependency bump is re-audited instead of
#: silently misbehaving (CF-87).
_EXPECTED_GRAPHITI_PREFIX = "0.29."


def check_graphiti_version() -> None:
    """Warn once if the installed graphiti-core version is outside the tested range."""
    try:
        version = importlib.metadata.version("graphiti-core")
    except importlib.metadata.PackageNotFoundError:
        return  # graphiti not installed - patches will no-op via ImportError guards
    if not version.startswith(_EXPECTED_GRAPHITI_PREFIX):
        logger.warning(
            "graphiti-core %s detected - patches were written for %sx. "
            "Patches may silently misbehave; re-audit before relying on them.",
            version,
            _EXPECTED_GRAPHITI_PREFIX,
        )


def _extract_first_json_payload(raw: str) -> str:
    """Return the first decodable JSON object/array from a model response.

    A fenced code block is preferred when present, regardless of any preamble
    before it. Otherwise the text is scanned from left to right: at each offset
    holding a ``{`` or ``[`` a raw JSON decode is attempted, and the first
    payload that decodes cleanly is returned.
    """

    text = raw.strip()
    if not text:
        raise ValueError(
            "You returned an empty response. You MUST respond with a valid JSON object. "
            "Do not return blank/empty output. Produce the requested JSON now."
        )

    fence_match = re.search(r"```(?:json)?\s*(.*?)```", text, re.IGNORECASE | re.DOTALL)
    if fence_match:
        text = fence_match.group(1).strip()

    decoder = json.JSONDecoder()
    for offset, char in enumerate(text):
        if char not in {"{", "["}:
            continue
        try:
            _, consumed = decoder.raw_decode(text, offset)
        except ValueError:  # JSONDecodeError subclasses ValueError
            continue
        return text[offset : offset + consumed]
    return text


def _raw_preview(raw: str, limit: int = 500) -> str:
    """Return a single-line preview of raw model output for diagnostics."""

    rendered = " ".join(str(raw or "").split())
    if len(rendered) <= limit:
        return rendered
    return rendered[: limit - 3] + "..."


def _messages_preview(messages: list[dict[str, str]], limit: int = 1200) -> str:
    """Render a compact prompt preview for failure diagnostics."""

    parts: list[str] = []
    for message in messages:
        role = str(message.get("role") or "unknown").strip()
        content = _raw_preview(str(message.get("content") or ""), limit=240)
        parts.append(f"{role}: {content}")
    preview = " | ".join(parts)
    if len(preview) <= limit:
        return preview
    return preview[: limit - 3] + "..."


def _describe_openai_client_base_url(client: Any) -> str:
    """Resolve a readable base URL for OpenAI-compatible client objects."""

    if client is None:
        return "unknown"
    for attr in ("base_url", "_base_url", "base_url_url"):
        raw = getattr(client, attr, None)
        if raw:
            return str(raw)
    return str(client.__class__.__name__)


def _build_graphiti_edge_fact(edge_payload: dict[str, Any]) -> tuple[str, bool] | None:
    """Derive a usable edge fact when the model omits Graphiti's required field.

    Returns ``(fact_text, is_synthetic)`` or None if no fact can be derived.

    ``fact`` and ``relationship`` are treated as MODEL-ASSERTED: both name the edge's own
    relationship text, and ``relationship`` is the key-variant spelling local models emit for it
    (see ``test_normalize_graphiti_json_payload_prefers_alternate_edge_text_before_synthesizing``,
    which defines that tolerance).

    ``description`` and ``summary`` are BORROWED: they describe a thing, not the relation between
    two things, so promoting one into an edge's ``fact`` asserts as the relation's fact something
    the model stated about a node. Those return synthetic so the storage boundary stamps
    ``fact_source`` honestly instead of "original", and so the existing repair path gets a chance
    to produce a real relation fact.
    """

    _MODEL_ASSERTED_FACT_KEYS = ("fact", "relationship")
    for candidate_key in ("fact", "relationship", "description", "summary"):
        candidate = str(edge_payload.get(candidate_key) or "").strip()
        if candidate:
            return candidate, candidate_key not in _MODEL_ASSERTED_FACT_KEYS

    source = str(edge_payload.get("source_entity_name") or "").strip()
    target = str(edge_payload.get("target_entity_name") or "").strip()
    relation_type = str(edge_payload.get("relation_type") or "").strip()
    if not source or not target or not relation_type:
        return None

    relation_phrase = relation_type.replace("_", " ").strip().lower()
    if not relation_phrase:
        return None
    return f"{source} {relation_phrase} {target}", True


def _normalize_graphiti_json_payload(payload: Any) -> Any:
    """Apply lightweight key normalization before Graphiti validation."""

    if isinstance(payload, dict):
        normalized: dict[str, Any] = {}
        resolved_name = payload.get("name") or payload.get("entity_name") or payload.get("entity")
        for key, value in payload.items():
            if key in {"entity_name", "entity"}:
                continue
            new_key = key
            if key == "type" and "entity_type_id" not in payload:
                new_key = "entity_type_id"
            normalized[new_key] = _normalize_graphiti_json_payload(value)
        if resolved_name:
            normalized["name"] = _normalize_graphiti_json_payload(resolved_name)
        if (
            "fact" not in normalized
            and "source_entity_name" in normalized
            and "target_entity_name" in normalized
            and "relation_type" in normalized
        ):
            fact_result = _build_graphiti_edge_fact(normalized)
            if fact_result is not None:
                fact_text, is_synthetic = fact_result
                normalized["fact"] = (SYNTHETIC_FACT_PREFIX + fact_text) if is_synthetic else fact_text
        # Ensure critical string fields are never None — Graphiti calls
        # .replace() on these and crashes with NoneType if they're null.
        for str_field in ("name", "fact"):
            if str_field in normalized and normalized[str_field] is None:
                normalized[str_field] = ""
        return normalized
    if isinstance(payload, list):
        return [_normalize_graphiti_json_payload(item) for item in payload]
    return payload


def _build_graphiti_failure_details(
    *,
    model: str,
    endpoint: str,
    messages: list[dict[str, str]],
    raw_result: str,
    response_status: Any,
    response_id: Any,
) -> dict[str, Any]:
    """Capture the high-signal request/response context for parse failures."""

    return {
        "graphiti_model": model,
        "graphiti_endpoint": endpoint,
        "graphiti_message_count": len(messages),
        "graphiti_prompt_preview": _messages_preview(messages),
        "graphiti_raw_response_preview": _raw_preview(raw_result, limit=1200),
        "graphiti_raw_response_length": len(str(raw_result or "")),
        "graphiti_response_status": response_status,
        "graphiti_response_id": response_id,
    }


def strip_synthetic_prefix(fact: str) -> str:
    """Remove the synthetic marker prefix if present."""
    if fact.startswith(SYNTHETIC_FACT_PREFIX):
        return fact[len(SYNTHETIC_FACT_PREFIX):]
    return fact


# ---------------------------------------------------------------------------
# Per-episode provider session key (plan item 1.5)
# ---------------------------------------------------------------------------

#: Opaque routing key for the episode currently being ingested, or None outside one.
#:
#: OpenRouter derives a sticky-routing key by HASHING THE MESSAGES when the caller supplies
#: none. Every Graphiti call for one episode sends different messages -- a dedupe prompt per
#: edge, a timestamp batch, node resolutions -- so each one hashes to a different key and may
#: land on a different provider endpoint, none of which holds the warm prefix cache the
#: previous call just populated. A stable per-episode key makes them prefer one endpoint.
_graphiti_session_key: ContextVar[str | None] = ContextVar(
    "menhir_graphiti_session_key", default=None
)

#: OpenRouter rejects a session_id longer than this.
_SESSION_KEY_MAX_LEN = 256


def derive_graphiti_session_key(episode_uuid: str) -> str:
    """Return an OPAQUE routing key for ``episode_uuid``.

    Hashed, not passed through. The value is sent to a third-party router and appears in its
    logs, so it must carry no namespace, user id, session id, or episode content -- only
    enough stability to keep one episode's calls on one endpoint. A truncated SHA-256 gives
    that and is well inside OpenRouter's 256-character limit.
    """
    return hashlib.sha256(episode_uuid.encode("utf-8")).hexdigest()[:32]


@contextmanager
def graphiti_session_key(key: str | None) -> Iterator[None]:
    """Bind an opaque provider routing key for the duration of one episode's Graphiti work.

    A None or empty key is a no-op that leaves any outer key in place.
    """
    if not key:
        yield
        return
    if len(key) > _SESSION_KEY_MAX_LEN:
        # Truncating would silently produce a key that collides with other episodes sharing a
        # prefix, which is worse than not routing stickily at all.
        raise ValueError(
            f"graphiti session key is {len(key)} chars; OpenRouter accepts at most "
            f"{_SESSION_KEY_MAX_LEN}. Derive it with derive_graphiti_session_key()."
        )
    token = _graphiti_session_key.set(key)
    try:
        yield
    finally:
        _graphiti_session_key.reset(token)


def current_graphiti_session_key() -> str | None:
    """Return the routing key bound for the current episode, or None."""
    return _graphiti_session_key.get()


# ---------------------------------------------------------------------------
# Graphiti runtime fingerprint (extraction plan Phase 0 item 2)
# ---------------------------------------------------------------------------

#: Functions whose source text defines the behaviour every call-count measurement depends on.
#: `resolve_extracted_edge` is named by the plan: it owns the zero-candidate fast path, the
#: per-edge dedupe call, and the timestamp recovery, so its body IS the call-count contract.
_FINGERPRINTED_FUNCTIONS: tuple[tuple[str, str], ...] = (
    ("graphiti_core.utils.maintenance.edge_operations", "resolve_extracted_edge"),
    ("graphiti_core.utils.maintenance.edge_operations", "resolve_extracted_edges"),
)


def _source_digest(module_path: str, function_name: str) -> tuple[str, str]:
    """Return (digest, resolved_file) for a function's CURRENT source text.

    Returns an explicit ``unavailable:<reason>`` marker rather than omitting the entry. A
    fingerprint with a field silently missing compares equal to nothing and unequal to
    nothing -- it would make two different runtimes look comparable, which is the failure this
    whole item exists to prevent.
    """
    try:
        import importlib
        import inspect

        module = importlib.import_module(module_path)
        function = getattr(module, function_name)
        # __wrapped__ is followed deliberately: if Menhir (or anything else) has wrapped this
        # function, the DECORATOR is the behaviour in force, so hashing the original would
        # report an unpatched runtime while a patched one is running.
        source = inspect.getsource(function)
        resolved = inspect.getsourcefile(function) or "<unknown>"
        return hashlib.sha256(source.encode("utf-8")).hexdigest()[:16], resolved
    except Exception as exc:  # noqa: BLE001 - a fingerprint must describe its own gaps
        return f"unavailable:{type(exc).__name__}", f"unavailable:{type(exc).__name__}"


def graphiti_runtime_fingerprint() -> dict[str, str]:
    """Identify the Graphiti runtime actually in force, for benchmark artifacts.

    A version string alone is not an identity. Menhir replaces Graphiti internals at import
    time, so two runs on the same `graphiti-core` version can behave differently; and if Menhir
    ever pins to a fork commit (see `menhir-graphiti-soft-fork-migration.md`), the version
    string stops identifying behaviour altogether and the SOURCE DIGEST becomes the only honest
    identifier.

    Emit this into every benchmark artifact. A measured call count is a claim about a specific
    runtime, and rev 1 of the call-reduction plan made line-level claims with no version at all
    -- an error a source hash would have caught immediately.
    """
    try:
        version = importlib.metadata.version("graphiti-core")
    except Exception as exc:  # noqa: BLE001
        version = f"unavailable:{type(exc).__name__}"

    fingerprint: dict[str, str] = {"graphiti_core_version": version}
    for module_path, function_name in _FINGERPRINTED_FUNCTIONS:
        digest, resolved = _source_digest(module_path, function_name)
        fingerprint[f"{function_name}_sha256"] = digest
        fingerprint[f"{function_name}_file"] = resolved
    return fingerprint


def log_graphiti_runtime_fingerprint() -> dict[str, str]:
    """Log the fingerprint once and return it."""
    fingerprint = graphiti_runtime_fingerprint()
    logger.info("Graphiti runtime fingerprint: %s", json.dumps(fingerprint, sort_keys=True))
    return fingerprint
