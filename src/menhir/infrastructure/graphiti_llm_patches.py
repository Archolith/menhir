"""Graphiti OpenAI-compatible response parsing and retry patches."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import importlib
import importlib.metadata
import json
import logging
import os
from time import monotonic, perf_counter
from typing import Any
from urllib.parse import urlsplit

from menhir.infrastructure.graphiti_helpers import (
    _build_graphiti_failure_details,
    _describe_openai_client_base_url,
    _extract_first_json_payload,
    _normalize_graphiti_json_payload,
    _raw_preview,
    check_graphiti_version,
    current_graphiti_session_key,
)
from menhir.infrastructure.observability import llm_operation_label

logger = logging.getLogger(__name__)

# Version guard - run once at import, matching the other patch modules (CF-87).
check_graphiti_version()

# ---------------------------------------------------------------------------
# Graphiti OpenAI-generic-client patch
# ---------------------------------------------------------------------------


#: Retry budget for the local-model-friendly retry loop below. Graphiti 0.28.x's
#: LLMClient base class exposed a MAX_RETRIES class attribute this patch used to read
#: (self.MAX_RETRIES); Graphiti 0.29 replaced that whole retry mechanism with an
#: internal tenacity-decorated _generate_response_with_retry that this patch does not
#: call (generate_response is overridden wholesale for the concise local-model retry
#: prompt), so the attribute no longer exists on the base class at all. Own the
#: constant here instead of reaching into graphiti internals that are free to change.
_LOCAL_MODEL_MAX_RETRIES = 3

#: Char-offset threshold for treating a JSONDecodeError as output truncation
#: rather than malformed output.  When the parser fails beyond this point the
#: model likely ran out of output tokens mid-JSON — retrying with the same
#: max_tokens will hit the same wall, so the retry loop escalates instead.
_TRUNCATION_CHAR_THRESHOLD = 500

#: Estimated-token ceiling for the ASSEMBLED request. Set at patch time from
#: MemorySettings.graphiti_request_max_estimated_tokens. 0 disables the check.
_MAX_REQUEST_ESTIMATED_TOKENS = 100000

#: Conservative fallback for code-heavy Graphiti prompts.  The old prose-oriented
#: value of 4 materially undercounted the failed code-heavy requests.
_CHARS_PER_TOKEN = 3

try:
    from graphiti_core.llm_client.config import ModelSize  # noqa
except ImportError:  # pragma: no cover - graphiti is always present in deployments
    ModelSize = None  # type: ignore[assignment,misc]

#: Prompts safe to route to the small tier. Edge dedupe (dedupe_edges.resolve_edge) and
#: node dedupe (dedupe_nodes.nodes) are deliberately NOT here: their correctness drives
#: consolidation outcomes, so they are A/B'd separately before joining the default.
_SMALL_MODEL_PROMPT_DEFAULTS: frozenset[str] = frozenset(
    {
        "extract_edges.extract_timestamps",
        "extract_edges.extract_timestamps_batch",
        "extract_edges.extract_attributes",
        "extract_nodes.extract_attributes",
    }
)


def _small_model_prompt_allowlist() -> frozenset[str]:
    """Prompt allowlist for small-tier routing, read from the env at CALL time.

    ``MENHIR_GRAPHITI_SMALL_MODEL_PROMPTS`` overrides the default as a comma-separated
    list; entries are stripped and empty entries ignored.
    """
    override = os.getenv("MENHIR_GRAPHITI_SMALL_MODEL_PROMPTS", "")
    if override.strip():
        entries = frozenset(entry.strip() for entry in override.split(",") if entry.strip())
        if entries:
            return entries
    return _SMALL_MODEL_PROMPT_DEFAULTS


class GraphitiRequestTooLargeError(RuntimeError):
    """The assembled extraction request exceeds the configured token ceiling.

    Raised BEFORE the API call so the failure names its own cause. Without it the
    provider returns a bare 400 that gets recorded as the episode's
    processing_error, and the operator sees "maximum context length" with no
    indication of which part of the payload was responsible.
    """


def _describe_request_size(messages: list[dict[str, str]]) -> tuple[int, list[tuple[int, str, int]]]:
    """Return (total_chars, per-message [(index, role, chars)] sorted largest first)."""
    per_message = [
        (index, str(message.get("role", "?")), len(str(message.get("content", ""))))
        for index, message in enumerate(messages)
    ]
    return sum(item[2] for item in per_message), sorted(per_message, key=lambda item: -item[2])


#: Endpoint -> (expires_at_monotonic, derived_ceiling_or_None). Keyed on the endpoint because the
#: wake sequence rotates base URLs per task, so one process legitimately talks to several.
_derived_ceilings: dict[str, tuple[float, int | None]] = {}

#: Re-probe this often. The ceiling is a fact about whichever model the scheduler currently has
#: loaded, and the scheduler can swap models under us -- so a value derived once at startup is a
#: fact that outlives its subject. Ten minutes bounds how long a stale ceiling can persist.
_DERIVED_CEILING_TTL_S = 600.0

#: Fraction of the model's window held back for the response. The ceiling bounds the REQUEST, but
#: the window has to hold request + completion, so spending all of it guarantees a rejection.
_CONTEXT_RESPONSE_RESERVE = 0.25


def _is_loopback(endpoint: str | None) -> bool:
    """True when `endpoint` addresses this machine.

    The probe below only runs against loopback. A remote OpenAI-compatible provider has no
    equivalent of llama.cpp's `/props`, so probing one would mean an unsolicited GET against a
    third-party API on every cache miss, to learn nothing.
    """
    if not endpoint:
        return False
    try:
        host = (urlsplit(endpoint).hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _n_ctx_from_props(payload: object) -> int | None:
    """Pull the context size out of a llama.cpp `/props` body.

    The key moved between llama.cpp versions -- newer builds nest it under
    `default_generation_settings`, older ones put `n_ctx` at the top level, and some report
    `ctx_size`. Reading only the current spelling would silently return None against a build one
    version away, which is indistinguishable from "no scheduler" and would disable the derivation
    without saying so.
    """
    if not isinstance(payload, dict):
        return None
    candidates: list[object] = [
        payload.get("n_ctx"),
        payload.get("ctx_size"),
    ]
    nested = payload.get("default_generation_settings")
    if isinstance(nested, dict):
        candidates.extend([nested.get("n_ctx"), nested.get("ctx_size")])
    for value in candidates:
        try:
            parsed = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            return parsed
    return None


async def _probe_endpoint_context_window(endpoint: str) -> int | None:
    """Ask the scheduler what context window the loaded model actually has."""
    parts = urlsplit(endpoint)
    root = f"{parts.scheme}://{parts.netloc}"
    try:
        from menhir.infrastructure.llama_endpoint import _shared_scheduler_http_client

        client = _shared_scheduler_http_client()
        response = await client.get(f"{root}/llama/props", timeout=2.0)
        response.raise_for_status()
        return _n_ctx_from_props(response.json())
    except Exception as exc:  # noqa: BLE001 - any failure means "cannot derive", never "no ceiling"
        logger.debug("Context-window probe failed for %s: %s", root, exc)
        return None


async def resolve_request_ceiling(endpoint: str | None) -> int:
    """Return the estimated-token ceiling to enforce for `endpoint`.

    CF-181 filed the dedupe batch-split as costing up to 2N-1 LLM round trips. The mechanism that
    is supposed to make those splits free already exists -- `_enforce_request_size` rejects an
    oversized payload BEFORE the API call -- but its ceiling was a fixed 100,000 with no
    relationship to whatever model is deployed. Measured on this host: the llama server runs at
    `LLAMA_CONTEXT_SIZE=32768`, so the ceiling sat at 3x the real window and could never fire
    first. Every split attempt therefore cost a real round trip to a local model, which is exactly
    the cost the finding is about.

    TWO SAFETY RULES, and both are deliberate:

    * **Derivation may only LOWER the configured ceiling, never raise it.** The setting is also a
      cost bound -- a 100,000-token request to a metered provider is expensive whether or not it
      fits -- so a model with a huge window must not be allowed to widen it.
    * **A configured ceiling of 0 means the check is disabled, and derivation must not re-enable
      it.** Turning a deliberate opt-out back on because a probe succeeded would be the mechanism
      overriding the operator.

    Any failure returns the configured value. The derivation is an improvement when it works and
    never a regression when it does not.
    """
    configured = _MAX_REQUEST_ESTIMATED_TOKENS
    if not configured or not _is_loopback(endpoint):
        return configured

    assert endpoint is not None
    now = monotonic()
    cached = _derived_ceilings.get(endpoint)
    if cached is not None and cached[0] > now:
        derived = cached[1]
    else:
        window = await _probe_endpoint_context_window(endpoint)
        derived = (
            None if window is None else max(1, int(window * (1.0 - _CONTEXT_RESPONSE_RESERVE)))
        )
        _derived_ceilings[endpoint] = (now + _DERIVED_CEILING_TTL_S, derived)
        if derived is not None and derived < configured:
            logger.info(
                "Graphiti request ceiling derived from endpoint: %s tokens "
                "(model window %s, configured ceiling %s) endpoint=%s",
                f"{derived:,}",
                f"{window:,}",
                f"{configured:,}",
                endpoint,
            )

    return configured if derived is None else min(configured, derived)


def _enforce_request_size(
    messages: list[dict[str, str]], model: str, endpoint: str | None,
    ceiling: int | None = None,
) -> int:
    """Log the assembled request size and reject it if it exceeds the ceiling.

    Returns the estimated token count so callers can log it on the success path. `ceiling` defaults
    to the configured module value; `resolve_request_ceiling` supplies a per-endpoint one. Kept as
    a parameter rather than read from the global so this stays a pure function of its inputs.
    """
    total_chars, per_message = _describe_request_size(messages)
    estimated_tokens = max(1, (total_chars + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN)
    effective_ceiling = _MAX_REQUEST_ESTIMATED_TOKENS if ceiling is None else ceiling

    if effective_ceiling and estimated_tokens > effective_ceiling:
        breakdown = ", ".join(
            f"[{index}] {role}={chars}c" for index, role, chars in per_message[:5]
        )
        logger.error(
            "Graphiti request REJECTED: assembled payload ~%s tokens exceeds ceiling %s "
            "(model=%s endpoint=%s messages=%s chars=%s). Largest messages: %s. "
            "The episode text is normally a tiny fraction of this — the overrun is in "
            "assembled context (candidate entities, previous episodes, schema).",
            f"{estimated_tokens:,}",
            f"{effective_ceiling:,}",
            model,
            endpoint,
            len(messages),
            f"{total_chars:,}",
            breakdown,
        )
        raise GraphitiRequestTooLargeError(
            f"Assembled extraction request is ~{estimated_tokens:,} estimated tokens, "
            f"over the {effective_ceiling:,} ceiling "
            f"(MEMORY_GRAPHITI_REQUEST_MAX_ESTIMATED_TOKENS). "
            f"{len(messages)} messages, {total_chars:,} chars; largest: {breakdown}. "
            f"Not sent — the provider would reject it as a context-length error."
        )

    return estimated_tokens


def _is_context_length_error(exc: Exception) -> bool:
    """Return True when a provider rejected the assembled request for context size."""

    code = str(getattr(exc, "code", "") or "").strip().lower()
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or code).strip().lower()
    if code == "context_length_exceeded":
        return True

    rendered = str(exc).lower()
    return "context_length_exceeded" in rendered or "maximum context length" in rendered


def _looks_like_truncation(exc: Exception) -> bool:
    """Return True if *exc* looks like a JSON parse failure caused by output truncation.

    Truncation errors are typically ``json.JSONDecodeError`` (wrapped in a
    ``ValueError`` by our parse layer) where the parser fails at a high char
    offset — the model started producing valid JSON but ran out of output
    tokens before closing it.  Low-offset failures are more likely malformed
    output (wrong schema, extra text before the JSON, etc.).
    """
    offset = _truncation_offset(exc)
    return offset is not None and offset >= _TRUNCATION_CHAR_THRESHOLD


def _truncation_offset(exc: Exception) -> int | None:
    """Extract the char offset from a JSONDecodeError buried in *exc*, or None."""
    # The parse layer wraps json.JSONDecodeError in a ValueError whose message
    # contains the original error text, e.g.:
    #   "Your response was not valid JSON (Expecting ',' delimiter: line 1 column 3110 (char 3109))."
    import re

    msg = str(exc)
    # Match "char NNNN" from json.JSONDecodeError representation
    m = re.search(r"\(char (\d+)\)", msg)
    if m:
        return int(m.group(1))
    # Also check if the exception itself is a JSONDecodeError (has .pos)
    cause = exc.__cause__ if exc.__cause__ else exc
    if hasattr(cause, "pos") and isinstance(cause.pos, int):  # type: ignore[union-attr]
        return cause.pos  # type: ignore[union-attr]
    return None


def _openai_strict_json_schema(response_model: type[Any]) -> dict[str, Any]:
    """Return the model schema in the strict subset accepted by OpenAI-compatible APIs.

    Pydantic permits unspecified object extras and defaulted properties. OpenAI structured
    outputs instead require every object to set ``additionalProperties: false`` and every
    declared property to appear in ``required``. OpenRouter forwards the same validation to
    Luna's OpenAI/Azure backends, so sending ``model_json_schema()`` unchanged is rejected before
    inference. Build a transformed copy for the wire contract; do not tighten the Pydantic model
    that parses local and non-strict provider responses.
    """

    def _strict(value: Any) -> Any:
        if isinstance(value, list):
            return [_strict(item) for item in value]
        if not isinstance(value, dict):
            return value

        result = {
            key: _strict(item)
            for key, item in value.items()
            if not (key == "default" and item is None)
        }
        if result.get("type") == "object":
            result["additionalProperties"] = False
            properties = result.get("properties")
            if isinstance(properties, dict):
                result["required"] = list(properties)
        return result

    schema = response_model.model_json_schema()
    if not isinstance(schema, dict):
        raise TypeError("response model JSON schema must be an object")
    return _strict(schema)


def _patch_graphiti_openai_generic_client(
    OpenAIGenericClient: type | None,
    max_request_estimated_tokens: int | None = None,
) -> None:
    """Patch Graphiti's OpenAI-compatible client to handle loose JSON output.

    ``OpenAIGenericClient`` is passed explicitly so this module does not need
    its own conditional import of graphiti_core.  ``max_request_estimated_tokens``
    sets the assembled-request ceiling; 0 disables the check.
    """

    global _MAX_REQUEST_ESTIMATED_TOKENS
    if max_request_estimated_tokens is not None:
        _MAX_REQUEST_ESTIMATED_TOKENS = max(0, int(max_request_estimated_tokens))

    if OpenAIGenericClient is None or getattr(OpenAIGenericClient, "_yawn_patched", False):
        return

    async def _generate_response(
        self,
        messages: list[Any],
        response_model: type[Any] | None = None,
        max_tokens: int = 2048,
        model_size: Any = None,
        prompt_name: str | None = None,
    ) -> dict[str, Any]:
        # ModelSize is imported once at module scope; when graphiti is absent it is None
        # and identity comparison is impossible, so fall back to the enum's value.
        if ModelSize is not None:
            _model_size_is_small = model_size is ModelSize.small
        else:
            _model_size_is_small = getattr(model_size, "value", None) == "small"
        model = self.model or "gpt-4.1-mini"
        if _model_size_is_small and prompt_name in _small_model_prompt_allowlist():
            # Direct attribute access, NOT getattr with a default: graphiti's
            # LLMClient.__init__ always assigns small_model, so a missing attribute means
            # this patch is bound to an unexpected class. A getattr default would report
            # that as "no small tier configured" and quietly bill every small-tier call to
            # the full model -- a config that looks applied and is not.
            small_model = self.small_model
            if isinstance(small_model, str) and small_model:
                model = small_model
        openai_messages: list[dict[str, str]] = []
        for message in messages:
            message.content = self._clean_input(message.content)
            if message.role == "user":
                openai_messages.append({"role": "user", "content": message.content})
            elif message.role == "system":
                openai_messages.append({"role": "system", "content": message.content})
        endpoint = _describe_openai_client_base_url(self.client)
        logger.info(
            "Graphiti OpenAI-compatible request begin model=%s endpoint=%s response_format=%s message_count=%s",
            model,
            endpoint,
            "json_object",
            len(openai_messages),
        )
        raw_result = ""
        response_status = None
        response_id = None
        try:
            _model_str = (model or "").lower()
            _is_deepseek = "deepseek" in (endpoint or "").lower() or "deepseek" in _model_str
            response_format: dict[str, Any] = {"type": "json_object"}
            # deepseek-v4-flash does NOT support the json_schema response_format (returns
            # 400 "This response_format type is unavailable now", with thinking on OR off).
            # It DOES support json_object and returns valid JSON, so keep json_object for
            # deepseek and only use structured json_schema outputs on models that allow it.
            if response_model is not None and not _is_deepseek:
                schema_name = getattr(response_model, "__name__", "structured_response")
                json_schema = _openai_strict_json_schema(response_model)
                response_format = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "schema": json_schema,
                        "strict": True,
                    },
                }
            elif response_model is not None and _is_deepseek:
                # deepseek uses plain json_object (no schema enforcement), so it does not
                # know the expected field shape and returns generic JSON that graphiti
                # parses into zero entities. Put the response_model's JSON Schema in the
                # prompt so the model emits a conforming object.
                try:
                    _schema_json = json.dumps(response_model.model_json_schema(), ensure_ascii=True)
                    openai_messages.append({
                        "role": "system",
                        "content": (
                            "Respond with ONLY a single JSON object that conforms exactly to this "
                            "JSON Schema (no markdown, no prose, no code fences):\n" + _schema_json
                        ),
                    })
                except (TypeError, ValueError):
                    logger.debug("Could not serialize response_model schema for deepseek prompt injection", exc_info=True)

            _effective_max_tokens = max_tokens if max_tokens else self.max_tokens
            request_started = perf_counter()
            # gpt-5* and o-series models require max_completion_tokens; older models use max_tokens
            _uses_completion_tokens = _model_str.startswith("gpt-5") or _model_str.startswith("o1") or _model_str.startswith("o3") or _model_str.startswith("o4")
            _token_kwargs: dict[str, Any] = (
                {"max_completion_tokens": _effective_max_tokens}
                if _uses_completion_tokens
                else {"max_tokens": _effective_max_tokens}
            )
            # deepseek-v4-flash "thinks" by default (~2.3x latency, ~3x output tokens),
            # which makes per-episode extraction overrun the ingest wait window. Graphiti
            # extraction needs no chain-of-thought, so disable thinking for deepseek.
            # {"type": "disabled"} is the only form the DeepSeek API accepts (boolean /
            # enable_thinking / reasoning_effort all fail). With json_object + thinking off,
            # extraction is ~1.1s and returns valid JSON.
            _extra: dict[str, Any] = {}
            if _is_deepseek:
                _extra["extra_body"] = {"thinking": {"type": "disabled"}}
            # Same problem as the DeepSeek case above, different provider vocabulary. Measured
            # 2026-09-08 on archolith-bench's 1-item date smoke: openai/gpt-5.6-luna via
            # OpenRouter spent 12,997 of 19,859 output tokens (65%) on reasoning, ran 2.1x the
            # wall clock of gpt-4o-mini, and cost 2.2x. Graphiti extraction asks for a JSON
            # object; it needs no chain-of-thought. OpenRouter's unified form is
            # {"reasoning": {"enabled": false}} -- verified to drive reasoning_tokens to 0,
            # where "effort": "minimal" only reduces them.
            #
            # OPT-IN, default off: this is read from the environment rather than applied to every
            # OpenRouter endpoint, because suppressing reasoning is a quality decision that
            # belongs to whoever configured the provider, not to a default. Promote it to
            # MemorySettings if it ever becomes policy rather than an experiment.
            elif "openrouter" in (endpoint or "").lower() and os.getenv(
                "MENHIR_GRAPHITI_DISABLE_REASONING", ""
            ).strip().lower() in {"1", "true", "yes"}:
                _extra["extra_body"] = {"reasoning": {"enabled": False}}
            # Plan item 1.5. Sticky routing, appended LAST and MERGED so it cannot clobber the
            # thinking/reasoning body set above -- those two branches are mutually exclusive
            # with each other but not with this, and an assignment here would have silently
            # re-enabled reasoning on the exact path that just disabled it.
            _session_key = current_graphiti_session_key()
            if _session_key and "openrouter" in (endpoint or "").lower():
                _body = dict(_extra.get("extra_body") or {})
                _body["session_id"] = _session_key
                _extra["extra_body"] = _body
            # Measure what is actually about to be sent. The pre-extraction guardrail
            # (graphiti_episode_max_estimated_tokens) only sees the episode text, which
            # is ~1% of this payload, so it cannot catch a context overrun.
            _ceiling = await resolve_request_ceiling(endpoint)
            _estimated_request_tokens = _enforce_request_size(
                openai_messages, model, endpoint, _ceiling
            )
            response = await self.client.chat.completions.create(
                model=model,
                messages=openai_messages,
                temperature=self.temperature,
                **_token_kwargs,
                response_format=response_format,  # type: ignore[arg-type]
                **_extra,
            )
            duration_ms = int((perf_counter() - request_started) * 1000)
            response_status = getattr(response, "status_code", None)
            response_id = getattr(response, "id", None)
            first_choice = response.choices[0] if getattr(response, "choices", []) else None
            message = getattr(first_choice, "message", None)
            raw_result = str(getattr(message, "content", "") or "")
            logger.info(
                "Graphiti OpenAI-compatible response received model=%s endpoint=%s status=%s id=%s duration_ms=%s request_tokens_est=%s payload_preview=%r",
                model,
                endpoint,
                response_status,
                response_id,
                duration_ms,
                _estimated_request_tokens,
                _raw_preview(raw_result, limit=240),
            )
            json_payload = _extract_first_json_payload(raw_result)
            try:
                parsed = json.loads(json_payload)
            except json.JSONDecodeError as exc:
                diagnostics = _build_graphiti_failure_details(
                    model=model,
                    endpoint=endpoint,
                    messages=openai_messages,
                    raw_result=raw_result,
                    response_status=response_status,
                    response_id=response_id,
                )
                logger.warning(
                    "Graphiti OpenAI-compatible response failed JSON decode model=%s endpoint=%s status=%s payload_preview=%r error=%s",
                    model,
                    endpoint,
                    response_status,
                    _raw_preview(raw_result, limit=240),
                    exc,
                )
                failure = ValueError(
                    f"Your response was not valid JSON ({exc}). "
                    f"You MUST respond with ONLY a valid JSON object — no extra text, "
                    f"no truncation, no markdown fences. Complete the full JSON output."
                )
                failure.menhir_failure_details = diagnostics  # type: ignore[attr-defined]
                raise failure from exc
            return _normalize_graphiti_json_payload(parsed)
        except ValueError as exc:
            if not hasattr(exc, "menhir_failure_details"):
                exc.menhir_failure_details = _build_graphiti_failure_details(  # type: ignore[attr-defined]
                    model=model,
                    endpoint=endpoint,
                    messages=openai_messages,
                    raw_result=raw_result,
                    response_status=response_status,
                    response_id=response_id,
                )
            logger.warning(
                "Graphiti OpenAI-compatible response parse failure model=%s endpoint=%s payload_preview=%r error=%s",
                model,
                endpoint,
                _raw_preview(raw_result, limit=240),
                exc,
            )
            raise
        except Exception as exc:
            logger.error("Error in generating LLM response: %s", exc)
            raise

    async def generate_response(
        self,
        messages: list[Any],
        response_model: type[Any] | None = None,
        max_tokens: int | None = None,
        model_size: Any = None,
        group_id: str | None = None,
        prompt_name: str | None = None,
        *,
        attribute_extraction: bool = False,
    ) -> dict[str, Any]:
        """Override the retry loop to use a tighter retry prompt for local models.

        The default graphiti retry template buries the instruction in verbose
        boilerplate ("The previous response attempt was invalid. Error type: …
        Error details: … Please try again…"), which wastes context tokens and
        confuses local Qwen3 models.  This replacement sends a concise,
        imperative retry message instead.
        """
        import openai as _openai

        try:
            from graphiti_core.llm_client.client import (
                RateLimitError,
                get_extraction_language_instruction,
            )
            from graphiti_core.prompts.models import Message
        except ImportError:
            from graphiti_core.llm_client.client import RateLimitError  # type: ignore[no-redef]

            class Message:  # type: ignore[no-redef]
                def __init__(self, role: str, content: str) -> None:
                    self.role = role
                    self.content = content

            def get_extraction_language_instruction(group_id: str | None) -> str:  # type: ignore[misc]
                return ""

        if max_tokens is None:
            max_tokens = self.max_tokens
        effective_max_tokens = max_tokens

        if attribute_extraction:
            apply_preamble = getattr(self, "_apply_attribute_extraction_preamble", None)
            if apply_preamble is None:
                # Caller asked for the strict attribute-extraction framing and we cannot
                # apply it. Returning quietly would send an unframed prompt that still
                # looks successful, so say so rather than degrade in silence.
                raise AttributeError(
                    "attribute_extraction=True but the client has no "
                    "_apply_attribute_extraction_preamble; graphiti's LLMClient provides it, "
                    "so this means the patch is bound to an unexpected class or the upstream "
                    "helper was renamed."
                )
            apply_preamble(messages, attribute_extraction)

        messages[0].content += get_extraction_language_instruction(group_id)

        retry_count = 0
        last_error: Exception | None = None

        with llm_operation_label(prompt_name):
            while retry_count <= _LOCAL_MODEL_MAX_RETRIES:
                try:
                    return await self._generate_response(
                        messages,
                        response_model,
                        max_tokens=effective_max_tokens,
                        model_size=model_size,
                        prompt_name=prompt_name,
                    )
                except RateLimitError:
                    raise
                except GraphitiRequestTooLargeError:
                    # Retrying cannot help: the retry prompt only makes the payload larger.
                    raise
                except (
                    _openai.APITimeoutError,
                    _openai.APIConnectionError,
                    _openai.InternalServerError,
                ):
                    raise
                except Exception as exc:
                    if _is_context_length_error(exc):
                        # The payload is deterministic. Retrying it unchanged only burns
                        # provider calls and makes the prompt larger with retry messages.
                        raise GraphitiRequestTooLargeError(
                            "Provider rejected the assembled Graphiti request because it exceeds "
                            "the model context window. The node-deduplication path may split and retry it."
                        ) from exc
                    last_error = exc
                    if retry_count >= _LOCAL_MODEL_MAX_RETRIES:
                        logger.error(
                            "Graphiti LLM max retries (%d) exceeded. Last error: %s",
                            _LOCAL_MODEL_MAX_RETRIES,
                            exc,
                        )
                        raise

                    retry_count += 1

                    # Detect output truncation: JSONDecodeError at a high char
                    # offset means the model ran out of output tokens mid-JSON.
                    # Retrying with the same limit hits the same wall.
                    _is_truncation = _looks_like_truncation(exc)

                    if _is_truncation and retry_count == 1:
                        # Escalation 1: double max_tokens — often enough for
                        # gpt-4o-mini which has 16K output capacity.
                        effective_max_tokens = min(effective_max_tokens * 2, 16384)
                        retry_prompt = (
                            f"Retry {retry_count}/{_LOCAL_MODEL_MAX_RETRIES}. "
                            f"Your previous response was truncated (output too long). "
                            f"Output ONLY a raw JSON object. "
                            f"Start immediately with {{ and end with }}. "
                            f"No thinking tags, no markdown fences, no extra text."
                        )
                        logger.warning(
                            "Graphiti LLM retry %d/%d: truncation detected (char %s), "
                            "escalating max_tokens %d -> %d",
                            retry_count,
                            _LOCAL_MODEL_MAX_RETRIES,
                            _truncation_offset(exc),
                            max_tokens,
                            effective_max_tokens,
                        )
                    elif _is_truncation and retry_count >= 2:
                        # Escalation 2: max_tokens already doubled — ask the
                        # model to limit its extraction scope.
                        effective_max_tokens = min(effective_max_tokens * 2, 16384)
                        retry_prompt = (
                            f"Retry {retry_count}/{_LOCAL_MODEL_MAX_RETRIES}. "
                            f"Your response was STILL truncated. You MUST fit "
                            f"the entire JSON in one response. Reduce the number "
                            f"of extracted entities and edges to the most important "
                            f"ones. Output ONLY a raw JSON object. "
                            f"Start immediately with {{ and end with }}. "
                            f"No thinking tags, no markdown fences, no extra text."
                        )
                        logger.warning(
                            "Graphiti LLM retry %d/%d: persistent truncation, "
                            "requesting reduced extraction (max_tokens=%d)",
                            retry_count,
                            _LOCAL_MODEL_MAX_RETRIES,
                            effective_max_tokens,
                        )
                    else:
                        # Non-truncation error: standard retry prompt
                        retry_prompt = (
                            f"Retry {retry_count}/{_LOCAL_MODEL_MAX_RETRIES}. "
                            f"Previous attempt failed: {exc}\n\n"
                            f"Output ONLY a raw JSON object. "
                            f"Start immediately with {{ and end with }}. "
                            f"No thinking tags, no markdown fences, no extra text."
                        )
                        logger.warning(
                            "Graphiti LLM retry %d/%d after error: %s",
                            retry_count,
                            _LOCAL_MODEL_MAX_RETRIES,
                            exc,
                        )

                    messages.append(Message(role="user", content=retry_prompt))

        raise last_error or Exception("Max retries exceeded with no specific error")

    OpenAIGenericClient._generate_response = _generate_response  # type: ignore[assignment]
    OpenAIGenericClient.generate_response = generate_response  # type: ignore[assignment]
    OpenAIGenericClient._yawn_patched = True  # type: ignore[attr-defined]
