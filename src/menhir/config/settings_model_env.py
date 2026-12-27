"""Environment loading mixin for ``MemorySettings``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .settings_helpers import (
    _getenv,
    _parse_float,
    _parse_int,
    parse_bool_env,
    parse_client_namespaces,
    parse_client_tools,
    parse_csv_env,
)
from .settings_model_core import (
    _normalize_loopback_profile,
    _normalize_reconcile_mode,
    _parse_auto_mutation_mode,
    _parse_entity_mention_surfaces_mode,
    _parse_entity_profile_recall,
    _parse_entity_types_mode,
    _parse_fact_ended_by_mode,
    _parse_identity_match_mode,
    _parse_scalar_threshold,
    _parse_secret_policy,
    _parse_subject_relation_binding_mode,
)

if TYPE_CHECKING:
    from .settings_model import MemorySettings


class MemorySettingsEnvMixin:
    """Provides ``from_env`` for ``MemorySettings``."""

    @classmethod
    def from_env(cls) -> "MemorySettings":
        """Load settings from environment variables."""
        return cls(
            # Graph backend selection
            graph_backend=_getenv("MENHIR_GRAPH_BACKEND", default=cls.graph_backend).strip().lower(),
            falkor_db_path=_getenv("MENHIR_FALKOR_PATH", default=cls.falkor_db_path).strip(),
            falkor_database=_getenv("MENHIR_FALKOR_DATABASE", default=cls.falkor_database).strip() or cls.falkor_database,
            # Neo4j
            neo4j_uri=_getenv("NEO4J_URI", default=cls.neo4j_uri),
            neo4j_database=_getenv("NEO4J_DATABASE", default=cls.neo4j_database),
            neo4j_user=_getenv("NEO4J_USER", default=cls.neo4j_user),
            neo4j_password=_getenv("NEO4J_PASSWORD", default=cls.neo4j_password),
            # Local LLM — LOCAL_LLM_* is canonical; LLAMA_* accepted for backward compat
            local_llm_base_url=_getenv("LOCAL_LLM_BASE_URL", "LLAMA_BASE_URL", default=cls.local_llm_base_url),
            local_llm_api_key=_getenv("LOCAL_LLM_API_KEY", "LLAMA_API_KEY", default=cls.local_llm_api_key),
            local_llm_chat_model=_getenv("LOCAL_LLM_CHAT_MODEL", "LLAMA_CHAT_MODEL", default=cls.local_llm_chat_model),
            local_llm_embed_model=_getenv("LOCAL_LLM_EMBED_MODEL", "LLAMA_EMBED_MODEL", default=cls.local_llm_embed_model),
            local_llm_embed_base_url=_getenv("LOCAL_LLM_EMBED_BASE_URL", "LLAMA_EMBED_BASE_URL", default=cls.local_llm_embed_base_url),
            # OpenAI
            openai_api_key=_getenv("OPENAI_API_KEY", default=cls.openai_api_key),
            openai_chat_model=_getenv("OPENAI_CHAT_MODEL", default=cls.openai_chat_model),
            openai_embed_model=_getenv("OPENAI_EMBED_MODEL", default=cls.openai_embed_model),
            # Provider selection
            chat_provider=_getenv("LLM_CHAT_PROVIDER", "MEMORY_CHAT_PROVIDER", default=cls.chat_provider),
            # GRAPHITI_PROVIDER is accepted as a final alias: it is the intuitive name
            # people reach for, and silently ignoring it (the canonical var is
            # GRAPHITI_LLM_PROVIDER) caused extraction to run on the wrong model.
            # graphiti_embed_provider / graphiti_reranker_provider inherit this when blank.
            graphiti_provider=_getenv("GRAPHITI_LLM_PROVIDER", "MEMORY_GRAPHITI_PROVIDER", "GRAPHITI_PROVIDER", default=cls.graphiti_provider),
            graphiti_embed_provider=_getenv("GRAPHITI_EMBED_PROVIDER", "MEMORY_GRAPHITI_EMBED_PROVIDER", default=cls.graphiti_embed_provider),
            embed_version_override=_getenv("MENHIR_EMBED_VERSION", default=cls.embed_version_override),
            graphiti_reranker_provider=_getenv("GRAPHITI_RERANKER_PROVIDER", "MEMORY_GRAPHITI_RERANKER_PROVIDER", default=cls.graphiti_reranker_provider),
            # Graphiti tuning
            graphiti_add_episode_timeout_seconds=_parse_float(
                _getenv("MEMORY_GRAPHITI_ADD_EPISODE_TIMEOUT_SECONDS", "GRAPHITI_ADD_EPISODE_TIMEOUT_SECONDS", default=str(cls.graphiti_add_episode_timeout_seconds)),
                env_var="MEMORY_GRAPHITI_ADD_EPISODE_TIMEOUT_SECONDS",
            ),
            graphiti_episode_max_estimated_tokens=_parse_int(
                _getenv("MEMORY_GRAPHITI_EPISODE_MAX_ESTIMATED_TOKENS", "GRAPHITI_EPISODE_MAX_ESTIMATED_TOKENS", default=str(cls.graphiti_episode_max_estimated_tokens)),
                env_var="MEMORY_GRAPHITI_EPISODE_MAX_ESTIMATED_TOKENS",
            ),
            graphiti_request_max_estimated_tokens=_parse_int(
                _getenv("MEMORY_GRAPHITI_REQUEST_MAX_ESTIMATED_TOKENS", "GRAPHITI_REQUEST_MAX_ESTIMATED_TOKENS", default=str(cls.graphiti_request_max_estimated_tokens)),
                env_var="MEMORY_GRAPHITI_REQUEST_MAX_ESTIMATED_TOKENS",
            ),
            # LLM generation
            llm_max_tokens=_parse_int(
                _getenv("LLM_MAX_TOKENS", default=str(cls.llm_max_tokens)),
                env_var="LLM_MAX_TOKENS",
            ),
            # Langfuse
            langfuse_host=_getenv("LANGFUSE_HOST", "LANGFUSE_BASE_URL", default=cls.langfuse_host),
            langfuse_public_key=_getenv("LANGFUSE_PUBLIC_KEY", default=cls.langfuse_public_key),
            langfuse_secret_key=_getenv("LANGFUSE_SECRET_KEY", default=cls.langfuse_secret_key),
            # M6 sidecar expansion
            record_detailed_revisions=parse_bool_env(_getenv("MENHIR_RECORD_DETAILED_REVISIONS", default=str(cls.record_detailed_revisions))),
            revision_retention_days=_parse_int(
                _getenv("MENHIR_REVISION_RETENTION_DAYS", default=str(cls.revision_retention_days)),
                env_var="MENHIR_REVISION_RETENTION_DAYS",
            ),
            # M6 LLM budget caps
            max_llm_calls_per_session_window=_parse_int(
                _getenv("MENHIR_MAX_LLM_CALLS_PER_SESSION_WINDOW", default=str(cls.max_llm_calls_per_session_window)),
                env_var="MENHIR_MAX_LLM_CALLS_PER_SESSION_WINDOW",
                minimum=1,
            ),
            llm_session_window_seconds=_parse_int(
                _getenv("MENHIR_LLM_SESSION_WINDOW_SECONDS", default=str(cls.llm_session_window_seconds)),
                env_var="MENHIR_LLM_SESSION_WINDOW_SECONDS",
            ),
            max_llm_calls_per_enrichment_job=_parse_int(
                _getenv("MENHIR_MAX_LLM_CALLS_PER_JOB", default=str(cls.max_llm_calls_per_enrichment_job)),
                env_var="MENHIR_MAX_LLM_CALLS_PER_JOB",
                minimum=1,
            ),
            ingest_concurrency=_parse_int(
                _getenv("MENHIR_INGEST_CONCURRENCY", default=str(cls.ingest_concurrency)),
                env_var="MENHIR_INGEST_CONCURRENCY",
                minimum=1,
            ),
            # Structure watcher
            structure_watcher_interval_s=_parse_float(
                _getenv("MENHIR_STRUCTURE_WATCHER_INTERVAL_S", default=str(cls.structure_watcher_interval_s)),
                env_var="MENHIR_STRUCTURE_WATCHER_INTERVAL_S",
                minimum=1.0,
            ),
            structure_watcher_enabled=parse_bool_env(_getenv("MENHIR_STRUCTURE_WATCHER_ENABLED", default=str(cls.structure_watcher_enabled))),
            structure_fill_enabled=parse_bool_env(
                _getenv("MENHIR_STRUCTURE_FILL_ENABLED", default=str(cls.structure_fill_enabled))
            ),
            artifact_reconcile_mode=_normalize_reconcile_mode(
                _getenv("MENHIR_ARTIFACT_RECONCILE_MODE", default=cls.artifact_reconcile_mode)
            ),
            artifact_reconcile_repo=_getenv("MENHIR_ARTIFACT_RECONCILE_REPO", default="") or "",
            artifact_reconcile_repository=_getenv(
                "MENHIR_ARTIFACT_RECONCILE_REPOSITORY", default=""
            ) or "",
            experience_counter_enabled=parse_bool_env(_getenv("MENHIR_EXPERIENCE_COUNTER_ENABLED", default=str(cls.experience_counter_enabled))),
            verifier_sync_enabled=parse_bool_env(_getenv("MENHIR_VERIFIER_SYNC_ENABLED", default=str(cls.verifier_sync_enabled))),
            verifier_sync_interval_s=_parse_float(
                _getenv("MENHIR_VERIFIER_SYNC_INTERVAL_S", default=str(cls.verifier_sync_interval_s)),
                env_var="MENHIR_VERIFIER_SYNC_INTERVAL_S",
                minimum=1.0,
            ),
            canonical_self_binding_mode=_getenv("MENHIR_CANONICAL_SELF_BINDING_MODE", default=cls.canonical_self_binding_mode),
            inferred_self_mode=_getenv("MENHIR_INFERRED_SELF_MODE", default=cls.inferred_self_mode),
            graphiti_replay_capture=parse_bool_env(
                _getenv("MENHIR_GRAPHITI_REPLAY_CAPTURE", default=str(cls.graphiti_replay_capture))
            ),
            entity_types_mode=_parse_entity_types_mode(
                _getenv("MENHIR_ENTITY_TYPES", default=cls.entity_types_mode)
            ),
            entity_mention_surfaces_mode=_parse_entity_mention_surfaces_mode(
                _getenv("MENHIR_ENTITY_MENTION_SURFACES", default=cls.entity_mention_surfaces_mode)
            ),
            identity_match_mode=_parse_identity_match_mode(
                _getenv("MENHIR_IDENTITY_MATCH", default=cls.identity_match_mode)
            ),
            entity_profile_recall_enabled=_parse_entity_profile_recall(
                _getenv("MENHIR_ENTITY_PROFILE_RECALL", default=str(cls.entity_profile_recall_enabled))
            ),
            fact_ended_by_mode=_parse_fact_ended_by_mode(
                _getenv("MENHIR_FACT_ENDED_BY", default=cls.fact_ended_by_mode)
            ),
            subject_relation_binding_mode=_parse_subject_relation_binding_mode(
                _getenv("MENHIR_SUBJECT_RELATION_BINDING", default=cls.subject_relation_binding_mode)
            ),
            anchored_time_resolver_enabled=parse_bool_env(_getenv("MENHIR_ANCHORED_TIME_RESOLVER", default=str(cls.anchored_time_resolver_enabled))),
            anchored_time_resolver_model=(_getenv("MENHIR_ANCHORED_TIME_MODEL", default=cls.anchored_time_resolver_model) or "").strip(),
            anchored_time_resolver_timeout_s=_parse_float(
                _getenv("MENHIR_ANCHORED_TIME_TIMEOUT_S", default=str(cls.anchored_time_resolver_timeout_s)),
                env_var="MENHIR_ANCHORED_TIME_TIMEOUT_S",
            ),
            anchored_time_attach_model=(_getenv("MENHIR_ANCHORED_TIME_ATTACH_MODEL", default=cls.anchored_time_attach_model) or "").strip(),
            anchored_time_base_url=(_getenv("MENHIR_ANCHORED_TIME_BASE_URL", default=cls.anchored_time_base_url) or "").strip(),
            anchored_time_api_key=_getenv("MENHIR_ANCHORED_TIME_API_KEY", default=cls.anchored_time_api_key),
            anchored_time_extra_body=(_getenv("MENHIR_ANCHORED_TIME_EXTRA_BODY", default=cls.anchored_time_extra_body) or "").strip(),
            personal_memory_consolidation_interval_s=_parse_float(
                _getenv("MENHIR_PERSONAL_MEMORY_CONSOLIDATION_INTERVAL_S", default=str(cls.personal_memory_consolidation_interval_s)),
                env_var="MENHIR_PERSONAL_MEMORY_CONSOLIDATION_INTERVAL_S",
                minimum=1.0,
            ),
            personal_memory_consolidation_k=_parse_int(
                _getenv("MENHIR_PERSONAL_MEMORY_CONSOLIDATION_K", default=str(cls.personal_memory_consolidation_k)),
                env_var="MENHIR_PERSONAL_MEMORY_CONSOLIDATION_K",
                minimum=1,
            ),
            personal_memory_consolidation_call_budget=_parse_int(
                _getenv("MENHIR_PERSONAL_MEMORY_CONSOLIDATION_CALL_BUDGET", default=str(cls.personal_memory_consolidation_call_budget)),
                env_var="MENHIR_PERSONAL_MEMORY_CONSOLIDATION_CALL_BUDGET",
                minimum=1,
            ),
            personal_memory_consolidation_max_tokens=_parse_int(
                _getenv("MENHIR_PERSONAL_MEMORY_CONSOLIDATION_MAX_TOKENS", default=str(cls.personal_memory_consolidation_max_tokens)),
                env_var="MENHIR_PERSONAL_MEMORY_CONSOLIDATION_MAX_TOKENS",
            ),
            personal_memory_consolidation_disable_reasoning=parse_bool_env(_getenv("MENHIR_PERSONAL_MEMORY_CONSOLIDATION_DISABLE_REASONING", default=str(cls.personal_memory_consolidation_disable_reasoning))),
            personal_memory_consolidation_chat_model=_getenv("MENHIR_PERSONAL_MEMORY_CHAT_MODEL", default=cls.personal_memory_consolidation_chat_model),
            personal_memory_consolidation_chat_extra_body=(_getenv("MENHIR_PERSONAL_MEMORY_CHAT_EXTRA_BODY", default=cls.personal_memory_consolidation_chat_extra_body) or "").strip(),
            personal_memory_consolidation_chat_timeout_s=_parse_float(
                _getenv("MENHIR_PERSONAL_MEMORY_CHAT_TIMEOUT_S", default=str(cls.personal_memory_consolidation_chat_timeout_s)),
                env_var="MENHIR_PERSONAL_MEMORY_CHAT_TIMEOUT_S",
            ),
            personal_memory_scalar_state_enabled=parse_bool_env(_getenv("MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED", default=str(cls.personal_memory_scalar_state_enabled))),
            personal_memory_scalar_state_perceiver_version=_getenv("MENHIR_PERSONAL_MEMORY_SCALAR_STATE_PERCEIVER_VERSION", default=cls.personal_memory_scalar_state_perceiver_version),
            personal_memory_observation_dedup_enabled=parse_bool_env(_getenv("MENHIR_PERSONAL_MEMORY_OBSERVATION_DEDUP_ENABLED", default=str(cls.personal_memory_observation_dedup_enabled))),
            personal_memory_scalar_verdict_min_similarity=_parse_float(_getenv("MENHIR_PERSONAL_MEMORY_SCALAR_VERDICT_MIN_SIMILARITY", default=str(cls.personal_memory_scalar_verdict_min_similarity)), env_var="MENHIR_PERSONAL_MEMORY_SCALAR_VERDICT_MIN_SIMILARITY", minimum=0.0),
            personal_memory_scalar_observation_recall=_getenv("MENHIR_PERSONAL_MEMORY_SCALAR_OBSERVATION_RECALL", default=cls.personal_memory_scalar_observation_recall).strip().lower(),
            personal_memory_scalar_threshold=_parse_scalar_threshold(
                _getenv(
                    "MENHIR_PERSONAL_MEMORY_SCALAR_THRESHOLD",
                    default=str(cls.personal_memory_scalar_threshold),
                )
            ),
            personal_memory_consolidation_audit_enabled=parse_bool_env(_getenv("MENHIR_PERSONAL_MEMORY_CONSOLIDATION_AUDIT_ENABLED", default=str(cls.personal_memory_consolidation_audit_enabled))),
            personal_memory_recall_audit_enabled=parse_bool_env(_getenv("MENHIR_PERSONAL_MEMORY_RECALL_AUDIT_ENABLED", default=str(cls.personal_memory_recall_audit_enabled))),
            personal_memory_scalar_history_enabled=parse_bool_env(_getenv("MENHIR_PERSONAL_MEMORY_SCALAR_HISTORY_ENABLED", default=str(cls.personal_memory_scalar_history_enabled))),
            personal_memory_scalar_approximate_enabled=parse_bool_env(_getenv(
                "MENHIR_PERSONAL_MEMORY_SCALAR_APPROXIMATE_ENABLED",
                default=str(cls.personal_memory_scalar_approximate_enabled),
            )),
            personal_memory_scalar_evaluation_receipts_enabled=parse_bool_env(_getenv(
                "MENHIR_PERSONAL_MEMORY_SCALAR_EVALUATION_RECEIPTS_ENABLED",
                default=str(cls.personal_memory_scalar_evaluation_receipts_enabled),
            )),
            personal_memory_counting_enabled=parse_bool_env(_getenv(
                "MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED",
                default=str(cls.personal_memory_counting_enabled),
            )),
            personal_memory_counting_perceiver_version=_getenv(
                "MENHIR_PERSONAL_MEMORY_COUNTING_PERCEIVER_VERSION",
                default=cls.personal_memory_counting_perceiver_version,
            ),
            personal_memory_counting_lease_seconds=max(1, int(_getenv(
                "MENHIR_PERSONAL_MEMORY_COUNTING_LEASE_SECONDS",
                default=str(cls.personal_memory_counting_lease_seconds),
            ))),
            # Benchmark mode (LongMemEval Mode B isolation)
            benchmark_mode=parse_bool_env(_getenv("MENHIR_BENCHMARK_MODE", default=str(cls.benchmark_mode))),
            # Frontier portions (default off)
            frontier_shadow=parse_bool_env(_getenv("MENHIR_FRONTIER_SHADOW", default=str(cls.frontier_shadow))),
            frontier_source_memory_limit=_parse_int(
                _getenv("MENHIR_FRONTIER_SOURCE_MEMORY_LIMIT", default=str(cls.frontier_source_memory_limit)),
                env_var="MENHIR_FRONTIER_SOURCE_MEMORY_LIMIT",
                minimum=1,
                maximum=50,
            ),
            recall_change_labels_enabled=parse_bool_env(
                _getenv("MENHIR_RECALL_CHANGE_LABELS_ENABLED", default=str(cls.recall_change_labels_enabled))),
            recall_rerank_enabled=parse_bool_env(_getenv("MENHIR_RECALL_RERANK_ENABLED", default=str(cls.recall_rerank_enabled))),
            recall_rerank_model_dir=_getenv("MENHIR_RECALL_RERANK_MODEL_DIR", default=cls.recall_rerank_model_dir).strip(),
            recall_rerank_auto_download=parse_bool_env(_getenv("MENHIR_RECALL_RERANK_AUTO_DOWNLOAD", default=str(cls.recall_rerank_auto_download))),
            recall_rerank_cache_dir=_getenv("MENHIR_RECALL_RERANK_CACHE_DIR", default=cls.recall_rerank_cache_dir).strip(),
            recall_rerank_device=_getenv("MENHIR_RECALL_RERANK_DEVICE", default=cls.recall_rerank_device).strip().lower(),
            recall_ranking_strategy=_getenv("MENHIR_RECALL_RANKING_STRATEGY", default=cls.recall_ranking_strategy).strip().lower(),
            recall_rerank_top_n=_parse_int(
                _getenv("MENHIR_RECALL_RERANK_TOP_N", default=str(cls.recall_rerank_top_n)),
                env_var="MENHIR_RECALL_RERANK_TOP_N",
                minimum=1,
                maximum=200,
            ),
            recall_rerank_max_results=_parse_int(
                _getenv("MENHIR_RECALL_RERANK_MAX_RESULTS", default=str(cls.recall_rerank_max_results)),
                env_var="MENHIR_RECALL_RERANK_MAX_RESULTS",
                minimum=1,
                maximum=200,
            ),
            recall_rerank_threads=_parse_int(
                _getenv("MENHIR_RECALL_RERANK_THREADS", default=str(cls.recall_rerank_threads)),
                env_var="MENHIR_RECALL_RERANK_THREADS",
                minimum=0,
                maximum=256,
            ),
            frontier_source_memory_max_chars=_parse_int(
                _getenv("MENHIR_FRONTIER_SOURCE_MEMORY_MAX_CHARS", default=str(cls.frontier_source_memory_max_chars)),
                env_var="MENHIR_FRONTIER_SOURCE_MEMORY_MAX_CHARS",
                minimum=100,
                maximum=4000,
            ),
            frontier_source_memory_session_window=_parse_int(
                _getenv(
                    "MENHIR_FRONTIER_SOURCE_MEMORY_SESSION_WINDOW",
                    default=str(cls.frontier_source_memory_session_window),
                ),
                env_var="MENHIR_FRONTIER_SOURCE_MEMORY_SESSION_WINDOW",
                minimum=0,
                maximum=5,
            ),
            frontier_source_memory_neighbor_max_chars=_parse_int(
                _getenv(
                    "MENHIR_FRONTIER_SOURCE_MEMORY_NEIGHBOR_MAX_CHARS",
                    default=str(cls.frontier_source_memory_neighbor_max_chars),
                ),
                env_var="MENHIR_FRONTIER_SOURCE_MEMORY_NEIGHBOR_MAX_CHARS",
                minimum=100,
                maximum=4000,
            ),
            # HTTP server
            api_host=_getenv("MENHIR_API_HOST", default=cls.api_host),
            api_port=_parse_int(
                _getenv("MENHIR_API_PORT", default=str(cls.api_port)),
                env_var="MENHIR_API_PORT",
            ),
            api_key=_getenv("MENHIR_API_KEY", default=cls.api_key),
            operator_key=_getenv("MENHIR_OPERATOR_KEY", default=cls.operator_key),
            agent_key=_getenv("MENHIR_AGENT_KEY", default=cls.agent_key),
            readonly_key=_getenv("MENHIR_READONLY_KEY", default=cls.readonly_key),
            allow_insecure_remote_no_auth=parse_bool_env(_getenv("MENHIR_ALLOW_INSECURE_REMOTE_NO_AUTH", default=str(cls.allow_insecure_remote_no_auth))),
            client_tokens_enabled=parse_bool_env(_getenv("MENHIR_CLIENT_TOKENS_ENABLED", default=str(cls.client_tokens_enabled))),
            telemetry_observability_retention_days=int(
                _getenv("MENHIR_TELEMETRY_OBSERVABILITY_RETENTION_DAYS", default="30") or 30
            ),
            telemetry_diagnostic_retention_days=int(
                _getenv("MENHIR_TELEMETRY_DIAGNOSTIC_RETENTION_DAYS", default="90") or 90
            ),
            client_namespaces=parse_client_namespaces(_getenv("MENHIR_CLIENT_NAMESPACES", default="")),
            client_tools=parse_client_tools(_getenv("MENHIR_CLIENT_TOOLS", default="")),
            loopback_profile=_normalize_loopback_profile(_getenv("MENHIR_LOOPBACK_PROFILE", default="")),
            known_clients=frozenset(
                part.strip().lower()
                for part in (_getenv("MENHIR_KNOWN_CLIENTS", default="") or "").split(",")
                if part.strip()
            ),
            startup_scope=_getenv("MENHIR_STARTUP_SCOPE", default=cls.startup_scope, keep_empty=True).strip().lower(),
            runtime_mode=_getenv("MENHIR_RUNTIME_MODE", default=cls.runtime_mode, keep_empty=True).strip().lower(),
            client_policy_path=_getenv(
                "MENHIR_CLIENT_POLICY_PATH", default=cls.client_policy_path
            ).strip(),
            client_policy_digest=_getenv(
                "MENHIR_CLIENT_POLICY_DIGEST", default=cls.client_policy_digest
            ).strip().lower(),
            cors_origins=parse_csv_env(_getenv("MENHIR_CORS_ORIGINS", default="")),
            instance_id=_getenv("MENHIR_INSTANCE_ID", default=cls.instance_id).strip(),
            release_id=_getenv("MENHIR_RELEASE_ID", default=cls.release_id).strip(),
            source_fence_key_id=_getenv(
                "MENHIR_SOURCE_FENCE_KEY_ID", default=cls.source_fence_key_id
            ).strip(),
            source_fence_token=_getenv(
                "MENHIR_SOURCE_FENCE_TOKEN", default=cls.source_fence_token
            ),
            source_fence_private_key_path=_getenv(
                "MENHIR_SOURCE_FENCE_PRIVATE_KEY_PATH",
                default=cls.source_fence_private_key_path,
            ).strip(),
            explorer_enabled=parse_bool_env(_getenv("MENHIR_EXPLORER_ENABLED", default=str(cls.explorer_enabled))),
            privacy_redact=parse_bool_env(_getenv("MENHIR_PRIVACY_REDACT", default=str(cls.privacy_redact))),
            secret_policy=_parse_secret_policy(_getenv("MENHIR_SECRET_POLICY", default=cls.secret_policy)),
            telemetry_record_recall_queries=parse_bool_env(
                _getenv("MENHIR_TELEMETRY_RECORD_RECALL_QUERIES", default=str(cls.telemetry_record_recall_queries))
            ),
            saga_reconcile_startup_mode=_getenv(
                "MENHIR_SAGA_RECONCILE_STARTUP_MODE",
                default=cls.saga_reconcile_startup_mode,
            ).strip().lower(),
            auto_merge_mode=_parse_auto_mutation_mode(
                "MENHIR_AUTO_MERGE_MODE",
                _getenv("MENHIR_AUTO_MERGE_MODE", default=cls.auto_merge_mode, keep_empty=True),
            ),
            auto_delete_mode=_parse_auto_mutation_mode(
                "MENHIR_AUTO_DELETE_MODE",
                _getenv("MENHIR_AUTO_DELETE_MODE", default=cls.auto_delete_mode, keep_empty=True),
            ),
            oauth_enabled=parse_bool_env(_getenv("MENHIR_OAUTH_ENABLED", default=str(cls.oauth_enabled))),
            oauth_public_base_url=_getenv("MENHIR_PUBLIC_BASE_URL", default=cls.oauth_public_base_url).rstrip("/"),
            oauth_resource=_getenv("MENHIR_OAUTH_RESOURCE", "MENHIR_MCP_RESOURCE", default=cls.oauth_resource).strip(),
            oauth_audiences=parse_csv_env(
                _getenv("MENHIR_OAUTH_AUDIENCE", "MENHIR_OAUTH_AUDIENCES", default="")
            ),
            oauth_issuer=_getenv("MENHIR_OAUTH_ISSUER", default=cls.oauth_issuer).strip(),
            oauth_jwks_uri=_getenv("MENHIR_OAUTH_JWKS_URI", default=cls.oauth_jwks_uri).strip(),
            oauth_authorization_servers=parse_csv_env(
                _getenv("MENHIR_AUTHORIZATION_SERVERS", default="")
            ),
            oauth_as_enabled=parse_bool_env(
                _getenv("MENHIR_OAUTH_AS_ENABLED", default=str(cls.oauth_as_enabled))
            ),
            oauth_scopes_supported=parse_csv_env(
                _getenv(
                    "MENHIR_OAUTH_SCOPES_SUPPORTED",
                    default=",".join(cls.oauth_scopes_supported),
                    keep_empty=True,
                )
            ),
            oauth_read_scopes=parse_csv_env(
                _getenv(
                    "MENHIR_OAUTH_READ_SCOPES",
                    default=",".join(cls.oauth_read_scopes),
                    keep_empty=True,
                )
            ),
            oauth_write_scopes=parse_csv_env(
                _getenv(
                    "MENHIR_OAUTH_WRITE_SCOPES",
                    default=",".join(cls.oauth_write_scopes),
                    keep_empty=True,
                )
            ),
            oauth_admin_scopes=parse_csv_env(
                _getenv(
                    "MENHIR_OAUTH_ADMIN_SCOPES",
                    default=",".join(cls.oauth_admin_scopes),
                    keep_empty=True,
                )
            ),
            oauth_jwks_cache_ttl_s=_parse_int(
                _getenv("MENHIR_OAUTH_JWKS_CACHE_TTL_S", default=str(cls.oauth_jwks_cache_ttl_s)),
                env_var="MENHIR_OAUTH_JWKS_CACHE_TTL_S",
            ),
            oauth_http_timeout_s=_parse_float(
                _getenv("MENHIR_OAUTH_HTTP_TIMEOUT_S", default=str(cls.oauth_http_timeout_s)),
                env_var="MENHIR_OAUTH_HTTP_TIMEOUT_S",
            ),
            oauth_clock_skew_s=_parse_int(
                _getenv("MENHIR_OAUTH_CLOCK_SKEW_S", default=str(cls.oauth_clock_skew_s)),
                env_var="MENHIR_OAUTH_CLOCK_SKEW_S",
            ),
            oauth_allowed_algorithms=parse_csv_env(
                _getenv(
                    "MENHIR_OAUTH_ALLOWED_ALGORITHMS",
                    default=",".join(cls.oauth_allowed_algorithms),
                    keep_empty=True,
                )
            ),
            oauth_as_dir=_getenv("MENHIR_OAUTH_AS_DIR", default=cls.oauth_as_dir).strip(),
            oauth_signing_key_path=_getenv(
                "MENHIR_OAUTH_SIGNING_KEY_PATH",
                default=cls.oauth_signing_key_path,
            ).strip(),
            oauth_refresh_retry_keyring_path=_getenv(
                "MENHIR_OAUTH_REFRESH_RETRY_KEYRING_PATH",
                default=cls.oauth_refresh_retry_keyring_path,
            ).strip(),
            oauth_as_code_ttl_s=_parse_float(
                _getenv("MENHIR_OAUTH_AS_CODE_TTL_S", default=str(cls.oauth_as_code_ttl_s)),
                env_var="MENHIR_OAUTH_AS_CODE_TTL_S",
            ),
            oauth_as_access_ttl_s=_parse_int(
                _getenv("MENHIR_OAUTH_AS_ACCESS_TTL_S", default=str(cls.oauth_as_access_ttl_s)),
                env_var="MENHIR_OAUTH_AS_ACCESS_TTL_S",
            ),
            oauth_as_consent_secret=_getenv(
                "MENHIR_OAUTH_AS_CONSENT_SECRET", default=cls.oauth_as_consent_secret
            ),
            oauth_as_consent_ttl_s=_parse_float(
                _getenv("MENHIR_OAUTH_AS_CONSENT_TTL_S", default=str(cls.oauth_as_consent_ttl_s)),
                env_var="MENHIR_OAUTH_AS_CONSENT_TTL_S",
            ),
            oauth_as_session_ttl_s=_parse_float(
                _getenv("MENHIR_OAUTH_AS_SESSION_TTL_S", default=str(cls.oauth_as_session_ttl_s)),
                env_var="MENHIR_OAUTH_AS_SESSION_TTL_S",
            ),
            oauth_as_register_rate=_parse_int(
                _getenv("MENHIR_OAUTH_AS_REGISTER_RATE", default=str(cls.oauth_as_register_rate)),
                env_var="MENHIR_OAUTH_AS_REGISTER_RATE",
            ),
            oauth_as_register_window_s=_parse_int(
                _getenv("MENHIR_OAUTH_AS_REGISTER_WINDOW_S", default=str(cls.oauth_as_register_window_s)),
                env_var="MENHIR_OAUTH_AS_REGISTER_WINDOW_S",
            ),
            oauth_as_approve_rate=_parse_int(
                _getenv("MENHIR_OAUTH_AS_APPROVE_RATE", default=str(cls.oauth_as_approve_rate)),
                env_var="MENHIR_OAUTH_AS_APPROVE_RATE",
            ),
            oauth_as_approve_window_s=_parse_int(
                _getenv("MENHIR_OAUTH_AS_APPROVE_WINDOW_S", default=str(cls.oauth_as_approve_window_s)),
                env_var="MENHIR_OAUTH_AS_APPROVE_WINDOW_S",
            ),
            oauth_as_max_clients=_parse_int(
                _getenv("MENHIR_OAUTH_AS_MAX_CLIENTS", default=str(cls.oauth_as_max_clients)),
                env_var="MENHIR_OAUTH_AS_MAX_CLIENTS",
            ),
            oauth_as_stale_client_max_age_s=_parse_int(
                _getenv(
                    "MENHIR_OAUTH_AS_STALE_CLIENT_MAX_AGE_S",
                    default=str(cls.oauth_as_stale_client_max_age_s),
                ),
                env_var="MENHIR_OAUTH_AS_STALE_CLIENT_MAX_AGE_S",
            ),
            oauth_as_refresh_tokens_enabled=parse_bool_env(_getenv(
                "MENHIR_OAUTH_AS_REFRESH_TOKENS_ENABLED",
                default=str(cls.oauth_as_refresh_tokens_enabled),
            )),
            oauth_as_refresh_without_offline_access_enabled=parse_bool_env(_getenv(
                "MENHIR_OAUTH_AS_REFRESH_WITHOUT_OFFLINE_ACCESS_ENABLED",
                default=str(cls.oauth_as_refresh_without_offline_access_enabled),
            )),
            oauth_as_refresh_ttl_s=_parse_int(
                _getenv(
                    "MENHIR_OAUTH_AS_REFRESH_TTL_S",
                    default=str(cls.oauth_as_refresh_ttl_s),
                ),
                env_var="MENHIR_OAUTH_AS_REFRESH_TTL_S",
            ),
            oauth_as_refresh_retry_grace_s=_parse_float(
                _getenv(
                    "MENHIR_OAUTH_AS_REFRESH_RETRY_GRACE_S",
                    default=str(cls.oauth_as_refresh_retry_grace_s),
                ),
                env_var="MENHIR_OAUTH_AS_REFRESH_RETRY_GRACE_S",
            ),
            trusted_proxy=parse_bool_env(
                _getenv("MENHIR_TRUSTED_PROXY", default=str(cls.trusted_proxy))
            ),
            trusted_proxy_peers=parse_csv_env(
                _getenv(
                    "MENHIR_TRUSTED_PROXY_PEERS",
                    default=",".join(cls.trusted_proxy_peers),
                    keep_empty=True,
                )
            ),
            backend_url=_getenv("MENHIR_BACKEND_URL", default=cls.backend_url),
            mcp_client_user_id=_getenv("MENHIR_MCP_CLIENT_USER_ID", default=cls.mcp_client_user_id),
            mcp_client_id=_getenv("MENHIR_CLIENT_ID", default=cls.mcp_client_id),
            mcp_client_name=_getenv("MENHIR_CLIENT_NAME", default=cls.mcp_client_name),
            # Conflict suppression
            conflict_cooldown_days=_parse_int(
                _getenv("MENHIR_CONFLICT_COOLDOWN_DAYS", default=str(cls.conflict_cooldown_days)),
                env_var="MENHIR_CONFLICT_COOLDOWN_DAYS",
            ),
        )
