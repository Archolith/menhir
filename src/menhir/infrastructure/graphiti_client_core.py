"""Fork import guard, shared constants, and client helper functions.

Part of menhir.infrastructure.graphiti_client; re-exported by that facade.
"""

from __future__ import annotations

import logging
from typing import Any

import asyncio
import contextlib
import inspect
from menhir.infrastructure.providers import DEFAULT_REQUEST_TIMEOUT_S


# Kept under the original logger name after the split into topic modules.
logger = logging.getLogger("menhir.infrastructure.graphiti_client")

_ENTITY_TYPES_UNSUPPORTED_WARNED = False
# entity_role values of the canonical ('self') and inferred ('inferred_self') self tiers.
_SELF_ENTITY_ROLES = frozenset({"self", "inferred_self"})
#: The Graphiti fork this package requires; every guard message names it from this constant.
REQUIRED_GRAPHITI_FORK = "archolith-graphiti-core==0.32.1.post7"

try:
    from graphiti_core import Graphiti
    from graphiti_core.cross_encoder.client import CrossEncoderClient
    from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
    from graphiti_core.embedder.client import EmbedderClient
    from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
    from graphiti_core.llm_client.config import LLMConfig
except ModuleNotFoundError as exc:  # pragma: no cover - import guard
    Graphiti = Any  # type: ignore[assignment]
    EmbedderClient = object  # type: ignore[assignment,misc]
    CrossEncoderClient = object  # type: ignore[assignment,misc]
    OpenAIRerankerClient = None  # type: ignore[assignment]
    OpenAIEmbedder = None  # type: ignore[assignment]
    OpenAIEmbedderConfig = None  # type: ignore[assignment]
    LLMConfig = None  # type: ignore[assignment]
    _GRAPHITI_IMPORT_ERROR = exc
except ImportError as exc:
    # Both upstream and the fork install into graphiti_core. A later upstream
    # install may overwrite fork files and fail during graphiti_core.__init__,
    # before our adapter can check the required symbol.
    if "GraphitiRequestTooLargeError" not in str(exc):
        # CF-305: uninstalling upstream after both were installed leaves a broken shared package
        # ("cannot import name 'Graphiti' from 'graphiti_core'"); name the repair, not just the symbol.
        if "graphiti_core" not in f"{exc} {getattr(exc, 'name', '') or ''}":
            raise
        raise ImportError(
            f"graphiti_core is broken or incomplete ({exc}). Menhir requires "
            f"{REQUIRED_GRAPHITI_FORK}, which shares the graphiti_core package with "
            "upstream graphiti-core. Use a fresh virtual environment or uninstall both "
            "graphiti-core distributions before reinstalling Menhir (see docs/post-install.md)."
        ) from exc
    raise ImportError(
        "graphiti_core is missing GraphitiRequestTooLargeError. Menhir requires "
        f"{REQUIRED_GRAPHITI_FORK}; an older graphiti-core install may have "
        "overwritten the fork's shared graphiti_core files. Use a fresh virtual environment "
        "or uninstall both graphiti-core distributions before reinstalling Menhir "
        "(see docs/post-install.md)."
    ) from exc
else:
    _GRAPHITI_IMPORT_ERROR = None

# Imported after the fork guard above so a mixed graphiti_core install fails
# with the guard's diagnostic instead of a raw ImportError from this module.
from menhir.infrastructure.graphiti_extraction_policy import MenhirEdgeExpiryHook  # noqa: E402

#: How long an embed refused for "probe in flight" waits for that probe's outcome (#640): the
#: probe is one embed request, which the provider client already bounds by this timeout.
EMBED_PROBE_WAIT_S = DEFAULT_REQUEST_TIMEOUT_S

def _self_bind_reserved_uuids(receipt: Any) -> frozenset[str]:
    """The reserved self uuids the extraction hook may put on an extracted node (#469 D5).

    Only a declared self-subject endpoint or an inferred endpoint lets the bind rewrite a node
    uuid (``proves_self_subject``); a trusted-turn identity alone never does. The bind assigns
    only the namespace's canonical or inferred self uuid (ADR 0010), both derived by the shared
    domain functions, so these are the uuids the seeded reseed must leave in place.
    """
    if receipt is None:
        return frozenset()
    from menhir.domain.self_identity import (
        inferred_self_uuid_for_namespace,
        self_uuid_for_namespace,
    )

    reserved: set[str] = set()
    for name in ("self_subject_endpoint", "inferred_subject_endpoint"):
        endpoint = getattr(receipt, name, None)
        if endpoint is not None:
            reserved.add(self_uuid_for_namespace(endpoint.namespace))
            reserved.add(inferred_self_uuid_for_namespace(endpoint.namespace))
    return frozenset(reserved)


@contextlib.contextmanager
def _quiet_equivalent_index_errors():
    """Kept for callers/tests; the filter itself is now installed process-wide by
    ``configure_logging`` (see ``logging_config.EquivalentIndexFilter``)."""

    from menhir.infrastructure.logging_config import install_graphiti_equivalent_index_filter

    install_graphiti_equivalent_index_filter()
    yield


def _is_vector_dimension_mismatch_error(exc: Exception) -> bool:
    """Return True when Neo4j or Falkor rejects mismatched embedding dimensions."""

    text = str(exc).lower()
    return (
        "vector.similarity.cosine" in text
        and "dimension" in text
    ) or "do not have the same number of dimensions" in text or "vector dimension mismatch" in text


def _schedule_client_close(client: Any) -> asyncio.Task | None:
    """Schedule `aclose()` on a replaced OpenAI/httpx client if a loop is running.

    The three base-URL rebind paths are synchronous, so they cannot `await aclose()`. When an
    event loop is running we schedule the async close on it and return the task so the caller
    can hold a strong reference (an unreferenced task can be garbage-collected mid-flight).
    Returns None when there is nothing to close or no loop is running, in which case the caller
    leaves the close out rather than blocking or leaking an un-awaited coroutine.
    """
    if client is None:
        return None
    inner = getattr(client, "_inner", client)
    http_client = getattr(inner, "_client", None)
    if http_client is None:
        return None
    aclose = getattr(http_client, "aclose", None)
    if aclose is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return loop.create_task(aclose())


FORK_HOOK_PARAMETERS = (
    "single_episode_extraction_hook",
    "identity_gate_hook",
    "candidate_filter_hook",
    "node_pre_resolution_hook",
    "edge_expiry_hook",
    "edge_invalidation_hook",
    "preserved_edge_attributes",
    "batch_edge_dedupe",
)


#: ``Graphiti.add_episode`` parameters of the fork that Menhir relies on: the publish fence and
#: its reserved twin uuid, the resolution trace, seeded uuids and the prompt attribute mode.
FORK_PUBLISH_PARAMETERS = (
    "publish_fence",
    "new_episode_uuid",
    "resolution_trace",
    "uuid_seed",
    "uuid_seed_preserve",
    "prompt_attributes",
)


def _signature_params(fn: Any) -> dict[str, inspect.Parameter] | None:
    """Parameters of ``fn``; ``None`` for a ``**kwargs`` test double; ``{}`` when unreadable."""
    try:
        params = dict(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return None
    return params


def require_graphiti_fork_hooks(graphiti_cls: Any) -> None:
    """Refuse an installed ``graphiti_core`` whose ``Graphiti`` lacks the fork's hook parameters.

    CF-305: the fork and upstream ``graphiti-core`` share one import package, so an upstream
    install over the fork leaves no hooks and ``Graphiti(...)`` would raise a bare ``TypeError``.
    Erasure P4: an ``add_episode`` without the publish fence could publish an erased memory, so
    an older fork is refused here, at client construction, rather than at the first publish.
    A ``**kwargs`` constructor marks a test double (both checks are skipped); an unreadable
    signature counts as missing.
    """
    params = _signature_params(getattr(graphiti_cls, "__init__", None))
    if params is None:
        return
    missing = [name for name in FORK_HOOK_PARAMETERS if name not in params]
    publish = _signature_params(getattr(graphiti_cls, "add_episode", None))
    if publish is not None:
        missing += [f"add_episode({name})" for name in FORK_PUBLISH_PARAMETERS if name not in publish]
    if missing:
        raise RuntimeError(
            "The installed graphiti_core is not the required Archolith fork: Graphiti has no "
            f"{', '.join(missing)} parameter. Upstream graphiti-core shares the graphiti_core "
            "import package and may have replaced or shadowed archolith-graphiti-core, or the "
            "fork predates the publish fence. Fix: reinstall the fork in a clean virtual "
            "environment (uninstall graphiti-core and archolith-graphiti-core, then install "
            f"{REQUIRED_GRAPHITI_FORK})."
        )


def edge_expiry_hook_kwargs(enabled: bool, graphiti_cls: Any) -> dict[str, Any]:
    """``Graphiti(...)`` kwargs for anchored-time expiry (MENHIR_ANCHORED_TIME_RESOLVER): none when off.

    With the switch on, an installed fork without ``edge_expiry_hook`` would silently keep
    expiring ended facts, so startup refuses it instead.
    """
    if not enabled:
        return {}
    try:
        params = inspect.signature(graphiti_cls.__init__).parameters
    except (TypeError, ValueError):
        params = {}
    if "edge_expiry_hook" not in params:
        raise RuntimeError(
            f"MENHIR_ANCHORED_TIME_RESOLVER=true requires {REQUIRED_GRAPHITI_FORK} or later "
            "(Graphiti(edge_expiry_hook=...)); the installed graphiti_core has no "
            "edge_expiry_hook. Reinstall Menhir's pinned dependencies or turn the flag off."
        )
    return {"edge_expiry_hook": MenhirEdgeExpiryHook()}


def preserved_edge_attributes_kwargs(
    resolver_enabled: bool, expiry_enabled: bool, graphiti_cls: Any
) -> dict[str, Any]:
    """``Graphiti(...)`` kwargs that keep the anchored-time contract on duplicate restatements.

    P3c: the contract properties and the world-end stamp survive a resolved duplicate, so a
    restatement does not drop them and the expiry hook can read the stamp. With expiry on, a
    fork without ``preserved_edge_attributes`` could expire a stored ended fact, so startup
    refuses it; with only the resolver on, it warns and carries on.
    """
    if not resolver_enabled and not expiry_enabled:
        return {}
    try:
        params = inspect.signature(graphiti_cls.__init__).parameters
    except (TypeError, ValueError):
        params = {}  # unknown signature counts as missing: refuse with expiry on
    if "preserved_edge_attributes" not in params:
        if expiry_enabled:
            raise RuntimeError(
                f"MENHIR_ANCHORED_TIME_RESOLVER=true requires {REQUIRED_GRAPHITI_FORK} or later "
                "(Graphiti(preserved_edge_attributes=...)); without it a restatement "
                "can expire a stored ended fact. Reinstall Menhir's pinned dependencies or "
                "turn the flag off."
            )
        logger.warning(
            "Installed graphiti_core has no preserved_edge_attributes; the anchored-time "
            "contract may be dropped by restatements. Upgrade to "
            f"{REQUIRED_GRAPHITI_FORK} or later."
        )
        return {}
    from menhir.infrastructure.anchored_time_persist import PRESERVED_EDGE_ATTRIBUTES

    return {"preserved_edge_attributes": PRESERVED_EDGE_ATTRIBUTES}
