"""Reusable runtime preflight checks for menhir."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from menhir.config import MemorySettings
from menhir.core.runtime_preflight_capabilities import RuntimeCapabilities
from menhir.core.runtime_preflight_env import check_expected_python_runtime, expected_venv_python
from menhir.core.runtime_preflight_providers import (
    CREDENTIAL_MISSING,
    CREDENTIAL_REJECTED,
    CREDENTIAL_UNVERIFIED,
    CREDENTIAL_VERIFIED,
    check_openai_provider_configuration,
)
from menhir.infrastructure import graph_backend
from menhir.infrastructure.embedding_dimensions import expected_graphiti_embedding_dimension
from menhir.infrastructure.neo4j_version import Neo4jServerTooOld
from menhir.infrastructure.graph_backend import (
    build_graph_backend,
    open_graph_store,
    probe_neo4j_connection,
)
from menhir.infrastructure.providers import ProviderConfig, ProviderKind

DEFAULT_TIMEOUT_SECONDS = 5
_STARTUP_POLL_INTERVAL = 3
_STARTUP_WAIT_SECONDS = 90

logger = logging.getLogger(__name__)


def _should_bypass_local_auth(base_url: str) -> bool:
    normalized = (base_url or "").strip().lower()
    return normalized.startswith("http://127.0.0.1") or normalized.startswith("http://localhost")


_TRUTHY = {"1", "true", "yes", "on"}


def venv_guard_applies() -> bool:
    """Return whether the project-venv interpreter guard should be enforced.

    The guard exists for the source-checkout case: a stray global interpreter picked up
    instead of the project ``.venv``. It is only meaningful when that ``.venv`` exists.
    A pip, pipx, or container install has no project ``.venv`` next to the package, so the
    guard is skipped there and ``check_graphiti_dependency`` carries the real concern.
    ``MENHIR_ALLOW_SYSTEM_PYTHON=1`` remains an explicit opt-out for a checkout that does
    carry a ``.venv`` but is deliberately run from another interpreter.
    """

    if os.getenv("MENHIR_ALLOW_SYSTEM_PYTHON", "").strip().lower() in _TRUTHY:
        return False
    return expected_venv_python().exists()


def check_graphiti_dependency() -> bool:
    """Validate that graphiti_core is importable in the active interpreter."""

    if importlib.util.find_spec("graphiti_core") is None:
        logger.error(
            "graphiti_core is not installed in the active interpreter: %s",
            Path(sys.executable).resolve(),
        )
        return False
    return True


NEO4J_OK = "ok"
NEO4J_UNAUTHORIZED = "unauthorized"
NEO4J_UNREACHABLE = "unreachable"
NEO4J_UNKNOWN = "unknown"
#: The server answered but is older than the supported minimum (or its version is unreadable).
NEO4J_UNSUPPORTED = "unsupported_version"

#: The refusal text (found version, needed version, upgrade pointer) behind ``NEO4J_UNSUPPORTED``.
_last_neo4j_detail: str = ""

#: Outcome of the most recent :func:`probe_neo4j` in this process. `collect_runtime_capabilities`
#: reads it instead of opening a second connection to learn *why* a check failed.
_last_neo4j_status: str = NEO4J_UNKNOWN


def probe_neo4j(uri: str, user: str, password: str) -> str:
    """Return ``ok`` / ``unauthorized`` / ``unsupported_version`` / ``unreachable`` for one attempt.

    The distinction matters for a first run: an unreachable server is worth waiting for (it
    may still be booting), a refused password never becomes right by waiting.
    """

    global _last_neo4j_status, _last_neo4j_detail
    _last_neo4j_detail = ""
    logger.info("Checking Neo4j at %s ...", uri)
    try:
        if not probe_neo4j_connection(uri, user, password):
            logger.error("Neo4j connectivity probe did not return the expected value.")
            _last_neo4j_status = NEO4J_UNREACHABLE
            return NEO4J_UNREACHABLE
        logger.info("Neo4j connectivity verified.")
        _last_neo4j_status = NEO4J_OK
        return NEO4J_OK
    except Neo4jServerTooOld as exc:
        logger.error("%s", exc)
        _last_neo4j_status = NEO4J_UNSUPPORTED
        _last_neo4j_detail = str(exc)
        return NEO4J_UNSUPPORTED
    except Exception as exc:  # pragma: no cover - external dependency behavior
        code = str(getattr(exc, "code", "") or "")
        if "Security.Unauthorized" in code or "AuthError" in type(exc).__name__:
            logger.error("Neo4j rejected the configured credentials: %s", exc)
            _last_neo4j_status = NEO4J_UNAUTHORIZED
            return NEO4J_UNAUTHORIZED
        logger.error("Neo4j connectivity failed: %s", exc)
        _last_neo4j_status = NEO4J_UNREACHABLE
        return NEO4J_UNREACHABLE


def last_neo4j_detail() -> str:
    """Refusal text from the latest probe that ended ``unsupported_version``."""

    return _last_neo4j_detail


def check_neo4j_connectivity(uri: str, user: str, password: str) -> bool:
    """Validate Neo4j reachable and queryable (one connection; see :func:`probe_neo4j`)."""

    return probe_neo4j(uri, user, password) == NEO4J_OK


#: Models the most recent :func:`check_llama_connectivity` call found absent from a hosted
#: endpoint's GET /models. Module-level for the same reason as ``_last_neo4j_status``: the
#: function's bool return cannot carry it, and re-probing to ask again would double the calls.
_last_unlisted_models: tuple[str, ...] = ()


def check_llama_connectivity(
    base_url: str,
    api_key: str,
    chat_model: str,
    embed_model: str,
) -> bool:
    """Validate an OpenAI-compatible endpoint and, where authoritative, its model list.

    ``GET /models`` is authoritative for a local server (llama.cpp, Ollama, LM Studio, vLLM):
    a model it does not list cannot be served, so a typo is caught here. Hosted gateways
    reachable at a non-loopback URL (OpenRouter, a proxy) often do not enumerate everything
    they route -- OpenRouter serves ``openai/text-embedding-3-small`` without listing it -- so
    there a missing name is a warning and the first real call is the verification.
    """

    import time as _time

    logger.info("Checking OpenAI-compatible endpoint at %s ...", base_url)
    headers = {"Content-Type": "application/json"}
    if api_key and not _should_bypass_local_auth(base_url):
        headers["Authorization"] = f"Bearer {api_key}"
    models_url = base_url.rstrip("/") + "/models"
    deadline = _time.monotonic() + _STARTUP_WAIT_SECONDS

    while True:
        try:
            request = Request(models_url, headers=headers, method="GET")
            with urlopen(request, timeout=DEFAULT_TIMEOUT_SECONDS) as response:
                payload = json.loads(response.read().decode("utf-8"))

            available = {
                str(item.get("id"))
                for item in payload.get("data", [])
                if isinstance(item, dict) and item.get("id")
            }

            missing = []
            for required in (chat_model, embed_model):
                if required and required not in available:
                    missing.append(required)

            if missing and _should_bypass_local_auth(base_url):
                logger.error("Local endpoint does not list required model(s): %s", ", ".join(missing))
                return False
            if missing:
                global _last_unlisted_models
                _last_unlisted_models = tuple(missing)
                # INFO, not WARNING: reaching here means the endpoint is NOT loopback (the
                # loopback case errored above), and a hosted gateway omitting a model it serves
                # is normal -- OpenRouter does it for every embedding model. Nothing is
                # actionable, and a WARNING here reads as a fault during an otherwise clean boot.
                logger.info(
                    "Endpoint %s does not list %s at GET /models; hosted gateways often omit models "
                    "they still serve, so this is verified on first call.",
                    base_url, ", ".join(missing),
                )
            else:
                logger.info("Endpoint connectivity and model checks passed.")
            return True

        except HTTPError as exc:
            if exc.code == 503 and _time.monotonic() < deadline:
                logger.info("Endpoint model still loading (503), retrying in %ds...", _STARTUP_POLL_INTERVAL)
                _time.sleep(_STARTUP_POLL_INTERVAL)
                continue
            logger.error("Endpoint connectivity failed: %s", exc)
            return False
        except (URLError, ValueError, json.JSONDecodeError) as exc:
            logger.error("Endpoint connectivity failed: %s", exc)
            return False


def probe_openai_credential(
    *,
    api_key: str,
    base_url: str = "https://api.openai.com/v1",
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """Ask the provider whether ``api_key`` is accepted, using the free ``GET /models`` call.

    Bills no tokens. Four outcomes, so neither a network problem nor an empty key masquerades
    as a bad key: ``missing`` (no key; no request is made), ``verified`` (2xx), ``rejected``
    (401/403 -- the key itself is wrong), ``unverified`` (timeout, DNS, TLS, 5xx, 429 -- nothing
    is known; startup proceeds as before).
    """

    if not api_key.strip():
        return CREDENTIAL_MISSING
    request = Request(
        base_url.rstrip("/") + "/models",
        headers={"Authorization": f"Bearer {api_key}"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=timeout_s) as response:
            status = getattr(response, "status", 200)
        return CREDENTIAL_VERIFIED if 200 <= int(status) < 300 else CREDENTIAL_UNVERIFIED
    except HTTPError as exc:
        if exc.code in (401, 403):
            return CREDENTIAL_REJECTED
        logger.warning("Cloud credential probe inconclusive (HTTP %s); continuing.", exc.code)
        return CREDENTIAL_UNVERIFIED
    except (URLError, OSError, ValueError) as exc:
        logger.warning("Cloud credential probe inconclusive (%s); continuing.", exc)
        return CREDENTIAL_UNVERIFIED


def collect_runtime_failures(
    settings: MemorySettings,
    *,
    require_venv: bool | None = None,
) -> list[str]:
    """Run runtime preflight checks and return human-readable failure messages.

    ``require_venv=None`` resolves via :func:`venv_guard_applies`.
    """

    return list(
        collect_runtime_capabilities(
            settings,
            require_venv=require_venv,
        ).failures
    )


def collect_runtime_capabilities(
    settings: MemorySettings,
    *,
    require_venv: bool | None = None,
) -> RuntimeCapabilities:
    """Run runtime preflight checks and return a capability snapshot.

    ``require_venv=None`` resolves via :func:`venv_guard_applies`, so ``serve`` and
    ``check`` make the same decision without each re-deriving it.
    """

    failures: list[str] = []

    if require_venv is None:
        require_venv = venv_guard_applies()
    venv_ready = True
    if require_venv:
        venv_ready = check_expected_python_runtime()
        if not venv_ready:
            failures.append("menhir must run from the project .venv interpreter.")

    graphiti_dependency_ready = check_graphiti_dependency()
    if not graphiti_dependency_ready:
        failures.append("graphiti_core is not installed in the active interpreter.")

    global _last_neo4j_status
    _last_neo4j_status = NEO4J_UNKNOWN
    backend_kind = graph_backend.selected_graph_backend(settings)
    expected_dim = expected_graphiti_embedding_dimension(settings)
    health: dict[str, object] | None = None
    if backend_kind == "falkor":
        falkor_path = graph_backend.resolve_falkor_db_path(settings)
        falkor_db = graph_backend.resolve_falkor_database(settings)
        try:
            neo4j_ready = graph_backend.probe_falkor_connection(
                falkor_path,
                database=falkor_db,
                expected_embedding_dim=expected_dim,
                health_out=(health_box := {}),
            )
        except graph_backend.GraphOperationNotImplemented:
            raise
        except Exception as exc:
            logger.error("Embedded FalkorDBLite probe failed at %s: %s", falkor_path, exc)
            neo4j_ready = False
            neo4j_status = NEO4J_UNREACHABLE
            _last_neo4j_status = NEO4J_UNREACHABLE
            failures.append(f"Embedded FalkorDBLite store check failed ({exc}).")
        else:
            health = health_box.get("health")
            neo4j_status = NEO4J_OK if neo4j_ready else NEO4J_UNREACHABLE
            _last_neo4j_status = neo4j_status
            if not neo4j_ready:
                failures.append(f"Embedded FalkorDBLite store check failed at {falkor_path}.")
    else:
        connection = graph_backend.neo4j_connection_options(settings)
        neo4j_ready = check_neo4j_connectivity(
            connection["uri"],
            connection["user"],
            connection["password"],
        )
        # One connection only: the probe behind check_neo4j_connectivity recorded why it failed.
        # A substituted check (tests) leaves this "unknown", which renders as the generic message.
        neo4j_status = NEO4J_OK if neo4j_ready else _last_neo4j_status
        if not neo4j_ready and neo4j_status == NEO4J_UNSUPPORTED:
            failures.append(_last_neo4j_detail)
        elif not neo4j_ready and neo4j_status == NEO4J_UNAUTHORIZED:
            failures.append("Neo4j rejected NEO4J_USER/NEO4J_PASSWORD (authentication failure).")
        elif not neo4j_ready:
            failures.append("Neo4j connectivity check failed.")

    if neo4j_ready:
        if expected_dim is not None:
            if health is None and backend_kind != "falkor":
                try:
                    # CF-173: share the read cached by the identical `serve` guard.
                    with open_graph_store(settings) as store:
                        health = build_graph_backend(store).embedding_dimension_health(expected_dim)
                except graph_backend.GraphOperationNotImplemented:
                    raise
                except Exception as exc:
                    logger.warning("Embedding dimension compatibility check failed: %s", exc)
            if health is not None:
                if health.get("wrong_assertion_count"):
                    # #1006: reporting only; the assertion backfill is bounded, so never a failure.
                    logger.warning(
                        "TypedAssertion embeddings with a different dimension: %s (expected_dim=%s, dims=%s)",
                        health["wrong_assertion_count"], expected_dim, health.get("assertion_dims"),
                    )
                if not health["ok"]:
                    failures.append(
                        "Stored graph embeddings do not match the current embedder "
                        f"(expected_dim={expected_dim}, wrong_entities={health['wrong_entity_count']}, "
                        f"wrong_communities={health['wrong_community_count']}, wrong_relationships={health['wrong_edge_count']}). "
                        f"Missing vectors: entities={health.get('null_entity_count', 0)}, "
                        f"communities={health.get('null_community_count', 0)}, "
                        f"relationships={health.get('null_edge_count', 0)}; "
                        f"mixed_dimensions={health.get('mixed', False)}. "
                        "Run scripts/repair_embedding_dimensions.py --apply before relying on semantic retrieval."
                    )

    graphiti_llm = ProviderConfig.for_graphiti_llm(settings)
    graphiti_embed = ProviderConfig.for_graphiti_embedder(settings)
    graphiti_reranker = ProviderConfig.for_graphiti_reranker(settings)

    preflight_len = len(failures)
    if not graphiti_llm.supports_graphiti_openai_contract():
        failures.append("Graphiti extraction provider must be openai or openai_compat.")
    if not graphiti_embed.supports_graphiti_openai_contract():
        failures.append("Graphiti embed provider must be openai or openai_compat.")
    if not graphiti_reranker.supports_graphiti_openai_contract():
        failures.append("Graphiti reranker provider must be openai or openai_compat.")
    if len(failures) > preflight_len:
        return RuntimeCapabilities(
            venv_ready=venv_ready,
            graphiti_dependency_ready=graphiti_dependency_ready,
            neo4j_ready=neo4j_ready,
            graphiti_llm_ready=False,
            embedder_ready=False,
            reranker_ready=False,
            failures=tuple(failures),
            neo4j_status=neo4j_status,
        )

    global _last_unlisted_models
    _last_unlisted_models = ()
    llama_base_url = (graphiti_llm.base_url or "").strip()
    embed_base_url = (graphiti_embed.base_url or "").strip()
    cloud_credential = "n/a"
    cloud_provider = next(
        (p for p in (graphiti_llm, graphiti_embed, graphiti_reranker) if p.kind is ProviderKind.OPENAI),
        None,
    )
    if cloud_provider is not None:
        cloud_credential = probe_openai_credential(
            api_key=cloud_provider.api_key, base_url=cloud_provider.base_url
        )
    if graphiti_llm.kind is ProviderKind.OPENAI:
        graphiti_llm_ready = check_openai_provider_configuration(
            api_key=graphiti_llm.api_key,
            chat_model=graphiti_llm.chat_model,
            embed_model="" if embed_base_url != llama_base_url else graphiti_embed.embed_model,
            credential_status=cloud_credential,
            require_chat_model=True,
        )
    else:
        graphiti_llm_ready = check_llama_connectivity(
            base_url=llama_base_url,
            api_key=graphiti_llm.api_key,
            chat_model=graphiti_llm.chat_model,
            embed_model="" if embed_base_url != llama_base_url else graphiti_embed.embed_model,
        )
    if not graphiti_llm_ready and cloud_credential == CREDENTIAL_MISSING:
        failures.append("OPENAI_API_KEY is empty; set it in .env.")
    elif not graphiti_llm_ready and cloud_credential == CREDENTIAL_REJECTED:
        failures.append("OpenAI rejected OPENAI_API_KEY (401/403) on GET /v1/models; set a valid key.")
    elif (
        not graphiti_llm_ready
        and graphiti_llm.kind is ProviderKind.OPENAI
        and not (graphiti_llm.chat_model or "").strip()
    ):
        failures.append("OPENAI_CHAT_MODEL is blank; set it (default gpt-4o-mini) or re-run `menhir setup --provider openai`.")
    elif not graphiti_llm_ready:
        failures.append(
            "Graphiti extraction connectivity/model check failed "
            f"(provider={graphiti_llm.kind.value}, "
            f"base_url={llama_base_url}, chat={graphiti_llm.chat_model}, "
            f"embed={graphiti_embed.embed_model})."
        )
    # NOTE: embedder_ready must never be optimistically True. A value meaning
    # "checked and healthy" must only be produced by a path that actually
    # performed a check; the old optimistic default reported ready with no check.
    if embed_base_url != llama_base_url:
        if graphiti_embed.kind is ProviderKind.OPENAI:
            embedder_ready = check_openai_provider_configuration(
                api_key=graphiti_embed.api_key,
                chat_model="",
                embed_model=graphiti_embed.embed_model,
                credential_status=cloud_credential,
            )
        else:
            embedder_ready = check_llama_connectivity(
                base_url=embed_base_url,
                api_key=graphiti_embed.api_key,
                chat_model="",
                embed_model=graphiti_embed.embed_model,
            )
    elif graphiti_embed.embed_model:
        embedder_ready = graphiti_llm_ready
    else:
        # No embed model is configured (`local_llm_embed_model` defaults to ""), so there is
        # nothing to check and nothing to connect to. Report NOT ready -- that is the honest
        # answer and it is what `reads_ready` should consume, since semantic reads cannot work
        # without an embedder.
        #
        # Deliberately NOT a `failures` entry. An unconfigured embedder is a deployment choice,
        # not a broken check, and `failures` gates startup: appending here would refuse to start
        # for configurations that run today. The defect in CF-138 was a flag that meant "checked
        # and healthy" being produced by a path that checked nothing -- not the absence of a
        # configured embedder.
        embedder_ready = False
    if not embedder_ready and graphiti_embed.embed_model:
        failures.append(
            "Graphiti embed connectivity/model check failed "
            f"(provider={graphiti_embed.kind.value}, embed_base_url={embed_base_url}, "
            f"embed={graphiti_embed.embed_model})."
        )
    reranker_base_url = (graphiti_reranker.base_url or "").strip()
    reranker_ready = True
    if reranker_base_url != llama_base_url:
        if graphiti_reranker.kind is ProviderKind.OPENAI:
            reranker_ready = check_openai_provider_configuration(
                api_key=graphiti_reranker.api_key,
                chat_model=graphiti_reranker.chat_model,
                embed_model="",
                credential_status=cloud_credential,
            )
        else:
            reranker_ready = check_llama_connectivity(
                base_url=reranker_base_url,
                api_key=graphiti_reranker.api_key,
                chat_model=graphiti_reranker.chat_model,
                embed_model="",
            )
    elif graphiti_reranker.chat_model:
        reranker_ready = graphiti_llm_ready
    if not reranker_ready:
        failures.append(
            "Graphiti reranker connectivity/model check failed "
            f"(provider={graphiti_reranker.kind.value}, reranker_base_url={reranker_base_url}, "
            f"model={graphiti_reranker.chat_model})."
        )

    return RuntimeCapabilities(
        venv_ready=venv_ready,
        graphiti_dependency_ready=graphiti_dependency_ready,
        neo4j_ready=neo4j_ready,
        graphiti_llm_ready=graphiti_llm_ready,
        embedder_ready=embedder_ready,
        reranker_ready=reranker_ready,
        failures=tuple(failures),
        cloud_credential=cloud_credential,
        neo4j_status=neo4j_status,
        unlisted_models=_last_unlisted_models,
    )
