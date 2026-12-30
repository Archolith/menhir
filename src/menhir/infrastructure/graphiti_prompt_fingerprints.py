"""Fingerprints of the sources that render each prompt (#469 version migration, Phase 2).

A migration dry run compares an observation's fingerprints with the current build's to estimate
which recorded calls will be paid again. They never decide reuse: a recorded answer is reused
only when the request digest matches. A fingerprint may therefore over-attribute (a comment edit
in a shared helper marks every prompt that uses it) but must not miss a source that renders the
prompt.

A fingerprint covers the source text of each module that renders the prompt, with CRLF folded to
LF: a CRLF checkout of the same release renders the same prompts, and must not look changed.
Graphiti prompts (``group.method``) cover their group module, the shared prompt helpers, the
llm_client modules that add or render prompt text, Menhir's Graphiti adapter (retry text) and the
model profiles (instructions injected per model). Menhir
prompts cover the module that builds them and the model profiles. An unknown name covers every
known source.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

__all__ = [
    "MENHIR_PROMPT_SOURCES",
    "module_source_sha256",
    "prompt_fingerprint",
    "prompt_fingerprints",
    "prompt_sources",
]

FINGERPRINT_VERSION = "1"

_GRAPHITI_PROMPTS = "graphiti_core.prompts"
_GRAPHITI_SHARED = (
    _GRAPHITI_PROMPTS,
    f"{_GRAPHITI_PROMPTS}.lib",
    f"{_GRAPHITI_PROMPTS}.models",
    f"{_GRAPHITI_PROMPTS}.names",
    f"{_GRAPHITI_PROMPTS}.prompt_helpers",
    # Graphiti 1.0.1 also adds and renders prompt text outside ``prompts/``.
    # ``graphiti_core.prompts.snippets`` no longer exists (it hashed as ``missing``).
    "graphiti_core.llm_client.client",  # language instruction and attribute-extraction preamble
    "graphiti_core.llm_client.openai_generic_client",  # appends the language instruction to the system message Menhir sends
    "graphiti_core.llm_client.llm_runtime",  # resolves the builder (override or library) that renders each prompt
)
_GRAPHITI_ADAPTER = ("menhir.infrastructure.graphiti_llm_adapter",)
_PROFILES = ("menhir.infrastructure.model_profiles",)
_MENHIR_LLM = ("menhir.infrastructure.llm_prompts",)

#: Menhir prompt names (the request log's ``prompt_name``) -> the modules that build them.
MENHIR_PROMPT_SOURCES: dict[str, tuple[str, ...]] = {
    # These source and total character limits control which evidence reaches the prompt.
    "derived_rederive": (*_MENHIR_LLM, "menhir.domain.rederive_sources"),
    "anchored_time": ("menhir.infrastructure.anchored_time_resolver",),
    "anchored_time_attach": ("menhir.infrastructure.anchored_time_attach_client",),
    **{
        operation: _MENHIR_LLM
        for operation in (
            "compression",
            "rehydration",
            "contradiction_check",
            "identity_judgment",
            "edge_fact_repair",
        )
    },
}


@lru_cache(maxsize=None)
def module_source_sha256(module: str) -> str:
    """sha256 of a module's source with CRLF folded to LF; ``missing`` when it has no source."""
    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError):
        return "missing"
    origin = getattr(spec, "origin", None)
    if not origin or not str(origin).endswith(".py"):
        return "missing"
    return hashlib.sha256(Path(origin).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _graphiti_group_module(group: str) -> str | None:
    if not group.isidentifier():
        return None
    name = f"{_GRAPHITI_PROMPTS}.{group}"
    return name if module_source_sha256(name) != "missing" else None


def _graphiti_prompt_modules() -> tuple[str, ...]:
    try:
        spec = importlib.util.find_spec(_GRAPHITI_PROMPTS)
    except ImportError:
        return ()
    roots = list(getattr(spec, "submodule_search_locations", None) or [])
    names = sorted({p.stem for root in roots for p in Path(root).glob("*.py") if p.stem != "__init__"})
    return tuple(f"{_GRAPHITI_PROMPTS}.{n}" for n in names)


def _all_known_sources() -> tuple[str, ...]:
    menhir = {m for sources in MENHIR_PROMPT_SOURCES.values() for m in sources}
    return tuple(
        sorted({*_graphiti_prompt_modules(), *_GRAPHITI_SHARED, *_GRAPHITI_ADAPTER, *_PROFILES, *menhir})
    )


def prompt_sources(prompt_name: str) -> tuple[str, ...]:
    """The modules whose source renders ``prompt_name`` (every known module when unknown)."""
    if prompt_name in MENHIR_PROMPT_SOURCES:
        return tuple(sorted({*MENHIR_PROMPT_SOURCES[prompt_name], *_PROFILES}))
    group, dot, method = prompt_name.partition(".")
    module = _graphiti_group_module(group) if dot and method else None
    if module is not None:
        return tuple(sorted({module, *_GRAPHITI_SHARED, *_GRAPHITI_ADAPTER, *_PROFILES}))
    return _all_known_sources()


def prompt_fingerprint(prompt_name: str) -> str:
    sources = {m: module_source_sha256(m) for m in prompt_sources(prompt_name)}
    body = json.dumps({"v": FINGERPRINT_VERSION, "sources": sources}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def prompt_fingerprints(prompt_names: Iterable[str]) -> dict[str, str]:
    """``{name: fingerprint}`` for each non-empty name, sorted."""
    names = sorted({str(n) for n in prompt_names if n})
    return {n: prompt_fingerprint(n) for n in names}
