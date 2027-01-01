"""Declarative feature/control inventory. Metadata only; settings remain the runtime authority.

Settings entries snapshot code defaults. Env-only defaults describe the raw read's absent
value, before consumer-specific fallbacks; their descriptions name those fallbacks.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeatureFlag:
    setting: str
    env_var: str
    default: bool | str | int | float | tuple[str, ...] | None
    category: str
    description: str
    recall_affecting: bool
    env_var_aliases: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    requirement_scope: str = ""
    emission_requires: tuple[str, ...] = ()
    version_bump: bool = False
    observation_only: bool = False
    documented: bool = True


# Boolean and mode snapshots, plus settings also read by legacy environment wrappers.
_SETTINGS = (
    ('record_detailed_revisions', 'MENHIR_RECORD_DETAILED_REVISIONS', True, 'runtime',
        'Retain detailed revision provenance.', False, ()),
    ('structure_watcher_enabled', 'MENHIR_STRUCTURE_WATCHER_ENABLED', True, 'runtime',
        'Enable background structural watching.', False, ()),
    ('structure_fill_enabled', 'MENHIR_STRUCTURE_FILL_ENABLED', True, 'runtime',
        'Fill in the functions of large projects in the background.', False, ()),
    ('artifact_reconcile_mode', 'MENHIR_ARTIFACT_RECONCILE_MODE', 'audit', 'runtime',
        'Configure artifact reconcile mode.', False, ()),
    ('experience_counter_enabled', 'MENHIR_EXPERIENCE_COUNTER_ENABLED', True, 'runtime',
        'Enable background experience counters.', False, ()),
    ('verifier_sync_enabled', 'MENHIR_VERIFIER_SYNC_ENABLED', False, 'runtime', 'Enable verifier sync enabled.',
        False, ()),
    ('canonical_self_binding_mode', 'MENHIR_CANONICAL_SELF_BINDING_MODE', 'enforce', 'runtime',
        'Configure canonical self binding mode.', True, ()),
    ('inferred_self_mode', 'MENHIR_INFERRED_SELF_MODE', 'enforce', 'runtime',
        'Configure agent-inferred user-inferred self node mode (off | observe | enforce).', True, ()),
    ('graphiti_replay_capture', 'MENHIR_GRAPHITI_REPLAY_CAPTURE', False, 'runtime',
        'Replay capture (#469): capture the candidate universe of each ingest unit, scan exactly, seed extracted uuids and stamp publish_seq, status and universe digest on the twin.', False, ()),
    ('entity_types_mode', 'MENHIR_ENTITY_TYPES', 'off', 'runtime',
        'Typed entity extraction (off | on): pass Menhir entity kinds to Graphiti extraction.', True, ()),
    ('entity_mention_surfaces_mode', 'MENHIR_ENTITY_MENTION_SURFACES', 'off', 'runtime',
        'Mention surfaces (off | on): record the names each entity was called by on the episode\'s MENTIONS edge.', False, ()),
    ('identity_match_mode', 'MENHIR_IDENTITY_MATCH', 'off', 'runtime',
        'Identity match (off | on): score a person mention against person candidates and keep a low-band mention as a new entity with a merge proposal on its surface. Effective only with MENHIR_ENTITY_TYPES=on and MENHIR_ENTITY_MENTION_SURFACES=on.', False, ()),
    ('entity_profile_recall_enabled', 'MENHIR_ENTITY_PROFILE_RECALL', False, 'runtime',
        'Entity profile recall: adds compact profiles of the top typed entities to recall results and build_context. Requires MENHIR_ENTITY_TYPES=on; off leaves recall output unchanged.', True, ()),
    ('fact_ended_by_mode', 'MENHIR_FACT_ENDED_BY', 'off', 'runtime',
        'Fact ended-by (off | on): record which stored fact ended a fact, as ended_by_* properties on the ended edge.', False, ()),
    ('subject_relation_binding_mode', 'MENHIR_SUBJECT_RELATION_BINDING', 'off', 'runtime',
        'Subject relation binding (off | on): bind a typed-scalar subject that is a relation said ("my brother") to the entity an episode called by that relation. Only matters when mention surfaces are recorded (MENHIR_ENTITY_MENTION_SURFACES), which stores the relation on the surface.', False, ()),
    ('anchored_time_resolver_enabled', 'MENHIR_ANCHORED_TIME_RESOLVER', True, 'runtime',
        'Anchored time: resolve valid_at on edges from user turns with temporal cues, blind-check each time before it is written, and keep world-ended facts live (labelled ended).', True, ()),
    ('personal_memory_consolidation_disable_reasoning', 'MENHIR_PERSONAL_MEMORY_CONSOLIDATION_DISABLE_REASONING',
        False, 'personal_memory', 'Request consolidation reasoning suppression where supported.', False, ()),
    ('personal_memory_scalar_state_enabled', 'MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED', True,
        'personal_memory', 'Run the scalar-state lane from the consolidation scheduler (LLM calls); set false to stop it.', True, ()),
    ('personal_memory_observation_dedup_enabled', 'MENHIR_PERSONAL_MEMORY_OBSERVATION_DEDUP_ENABLED',
        True, 'personal_memory', 'Inject one observation per identical stated text; counted occurrences are never merged.', True, ()),
    ('personal_memory_consolidation_audit_enabled', 'MENHIR_PERSONAL_MEMORY_CONSOLIDATION_AUDIT_ENABLED', False,
        'personal_memory', 'Enable personal memory consolidation audit enabled.', False, ()),
    ('personal_memory_recall_audit_enabled', 'MENHIR_PERSONAL_MEMORY_RECALL_AUDIT_ENABLED', False,
        'personal_memory', 'Record recall audit decisions.', False, ()),
    ('personal_memory_scalar_history_enabled', 'MENHIR_PERSONAL_MEMORY_SCALAR_HISTORY_ENABLED', True,
        'personal_memory', 'Enable personal memory scalar history enabled.', True, ()),
    ('personal_memory_scalar_approximate_enabled', 'MENHIR_PERSONAL_MEMORY_SCALAR_APPROXIMATE_ENABLED', True,
        'personal_memory', 'Keep a hedged single number ("about 400,000", "close to 1300") as an approximate claim shown beside the View instead of dropping it; never sets the View value.', True, ()),
    ('personal_memory_scalar_evaluation_receipts_enabled', 'MENHIR_PERSONAL_MEMORY_SCALAR_EVALUATION_RECEIPTS_ENABLED', False,
        'personal_memory', 'Stamp each user turn every scalar extraction sample read in full with the perceiver version, in the same statement that advances the scalar cursor (ADR 0011 consolidation receipt). Writes structural fields only; no extra LLM calls.', False, ()),
    ('personal_memory_counting_enabled', 'MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED', True,
        'personal_memory', 'Count single happenings ("went to yoga") as scalar occurrences after the scalar phase (LLM calls from the scheduler); builds on scalar state.', True, ()),
    ('recall_change_labels_enabled', 'MENHIR_RECALL_CHANGE_LABELS_ENABLED', True, 'retrieval',
        'Say in recall that a stated value has changed since, with the later value and both dates, and show what still holds before what was replaced.', True, ()),
    ('recall_rerank_enabled', 'MENHIR_RECALL_RERANK_ENABLED', True, 'retrieval',
        'Order the first recall candidates with a local ONNX cross-encoder instead of the RRF rank floor; the model comes from MENHIR_RECALL_RERANK_MODEL_DIR or a pinned auto download.', True, ()),
    ('recall_ranking_strategy', 'MENHIR_RECALL_RANKING_STRATEGY', 'reranker_only', 'retrieval',
        'How recall orders candidates once the reranker is available: reranker_only | oracle_only | oracle_combined.', True, ()),
    ('recall_rerank_auto_download', 'MENHIR_RECALL_RERANK_AUTO_DOWNLOAD', True, 'retrieval',
        'With no MENHIR_RECALL_RERANK_MODEL_DIR, a long-running server downloads the pinned rerank model into the Hugging Face cache in the background; hooks only use a cached copy.', True, ()),
    ('benchmark_mode', 'MENHIR_BENCHMARK_MODE', False, 'runtime', 'Enable benchmark mode.', False, ()),
    ('frontier_shadow', 'MENHIR_FRONTIER_SHADOW', False, 'frontier', 'Enable frontier shadow.', False, ()),
    ('allow_insecure_remote_no_auth', 'MENHIR_ALLOW_INSECURE_REMOTE_NO_AUTH', False, 'auth',
        'Explicitly permit a remote no-auth bind.', False, ()),
    ('client_tokens_enabled', 'MENHIR_CLIENT_TOKENS_ENABLED', False, 'auth', 'Enable per-client bearer tokens.',
        False, ()),
    ('startup_scope', 'MENHIR_STARTUP_SCOPE', 'full', 'runtime', 'Configure startup scope.', False, ()),
    ('runtime_mode', 'MENHIR_RUNTIME_MODE', 'production', 'runtime', 'Configure runtime mode.', False, ()),
    ('privacy_redact', 'MENHIR_PRIVACY_REDACT', False, 'telemetry', 'Enable privacy redact.', False, ()),
    ('secret_policy', 'MENHIR_SECRET_POLICY', 'redact', 'runtime',
        'Credential handling on memory writes and recall output: redact, refuse, or off (store and return credentials as given).', False, ()),
    ('telemetry_record_recall_queries', 'MENHIR_TELEMETRY_RECORD_RECALL_QUERIES', False, 'telemetry',
        'Record recall query text and ordered result ids in the telemetry sidecar for evaluation sets.', False, ()),
    ('saga_reconcile_startup_mode', 'MENHIR_SAGA_RECONCILE_STARTUP_MODE', 'observe', 'saga',
        'Configure saga reconcile startup mode.', False, ()),
    ('auto_merge_mode', 'MENHIR_AUTO_MERGE_MODE', 'propose', 'lifecycle',
        'Automatic merging of two memories: off, propose (record a pending action, merge nothing) or on.', False, ()),
    ('auto_delete_mode', 'MENHIR_AUTO_DELETE_MODE', 'off', 'lifecycle',
        'Automatic deletion (TTL expiry, decay, orphan episodes): off, propose (record a pending action) or on. No LLM approval yet.', False, ()),
    ('oauth_enabled', 'MENHIR_OAUTH_ENABLED', False, 'auth', 'Enable oauth enabled.', False, ()),
    ('oauth_as_enabled', 'MENHIR_OAUTH_AS_ENABLED', False, 'auth', 'Enable oauth as enabled.', False, ()),
    ('oauth_as_refresh_tokens_enabled', 'MENHIR_OAUTH_AS_REFRESH_TOKENS_ENABLED', False, 'auth',
        'Enable oauth as refresh tokens enabled.', False, ()),
    ('oauth_as_refresh_without_offline_access_enabled', 'MENHIR_OAUTH_AS_REFRESH_WITHOUT_OFFLINE_ACCESS_ENABLED',
        False, 'auth', 'Permit refresh tokens without offline_access consent.', False, ()),
    ('trusted_proxy', 'MENHIR_TRUSTED_PROXY', False, 'auth', 'Enable trusted proxy.', False, ()),
    ('loopback_profile', 'MENHIR_LOOPBACK_PROFILE', 'default', 'auth',
        'MCP tools offered to a keyless local agent: default (core + curate) or operator (every tool).', False, ()),
    ('oauth_as_dir', 'MENHIR_OAUTH_AS_DIR', '', 'auth', 'Configure oauth as dir.', False, ()),
    ('oauth_as_code_ttl_s', 'MENHIR_OAUTH_AS_CODE_TTL_S', 120.0, 'auth', 'Configure oauth as code ttl s.', False, ()),
    ('oauth_as_stale_client_max_age_s', 'MENHIR_OAUTH_AS_STALE_CLIENT_MAX_AGE_S', 86400, 'auth',
        'Configure oauth as stale client max age s.', False, ()),
    ('oauth_as_max_clients', 'MENHIR_OAUTH_AS_MAX_CLIENTS', 1000, 'auth', 'Configure oauth as max clients.', False,
        ()),
    ('oauth_as_consent_secret', 'MENHIR_OAUTH_AS_CONSENT_SECRET', '', 'auth', 'Configure oauth as consent secret.',
        False, ()),
    ('oauth_as_consent_ttl_s', 'MENHIR_OAUTH_AS_CONSENT_TTL_S', 300.0, 'auth', 'Configure oauth as consent ttl s.',
        False, ()),
    ('oauth_as_session_ttl_s', 'MENHIR_OAUTH_AS_SESSION_TTL_S', 600.0, 'auth', 'Configure oauth as session ttl s.',
        False, ()),
    ('operator_key', 'MENHIR_OPERATOR_KEY', '', 'auth', 'Configure operator key.', False, ()),
    ('oauth_public_base_url', 'MENHIR_PUBLIC_BASE_URL', '', 'auth', 'Configure oauth public base url.', False, ()),
    ('trusted_proxy_peers', 'MENHIR_TRUSTED_PROXY_PEERS', ('127.0.0.1', '::1'), 'auth',
        'Configure trusted proxy peers.', False, ()),
    ('oauth_as_refresh_ttl_s', 'MENHIR_OAUTH_AS_REFRESH_TTL_S', 2592000, 'auth',
        'Configure oauth as refresh ttl s.', False, ()),
    ('oauth_audiences', 'MENHIR_OAUTH_AUDIENCE', (), 'auth', 'Configure oauth audiences.', False,
        ('MENHIR_OAUTH_AUDIENCES',)),
    ('oauth_authorization_servers', 'MENHIR_AUTHORIZATION_SERVERS', (), 'auth',
        'Configure oauth authorization servers.', False, ()),
    ('oauth_resource', 'MENHIR_OAUTH_RESOURCE', '', 'auth', 'Configure oauth resource.', False,
        ('MENHIR_MCP_RESOURCE',)),
    ('oauth_issuer', 'MENHIR_OAUTH_ISSUER', '', 'auth', 'Configure oauth issuer.', False, ()),
    ('oauth_jwks_uri', 'MENHIR_OAUTH_JWKS_URI', '', 'auth', 'Configure oauth jwks uri.', False, ()),
    ('oauth_scopes_supported', 'MENHIR_OAUTH_SCOPES_SUPPORTED', ('menhir:read', 'menhir:write', 'menhir:admin'),
        'auth', 'Configure oauth scopes supported.', False, ()),
    ('oauth_read_scopes', 'MENHIR_OAUTH_READ_SCOPES', ('menhir:read',), 'auth', 'Configure oauth read scopes.',
        False, ()),
    ('oauth_write_scopes', 'MENHIR_OAUTH_WRITE_SCOPES', ('menhir:write',), 'auth', 'Configure oauth write scopes.',
        False, ()),
    ('oauth_admin_scopes', 'MENHIR_OAUTH_ADMIN_SCOPES', ('menhir:admin',), 'auth', 'Configure oauth admin scopes.',
        False, ()),
    ('oauth_jwks_cache_ttl_s', 'MENHIR_OAUTH_JWKS_CACHE_TTL_S', 300, 'auth', 'Configure oauth jwks cache ttl s.',
        False, ()),
    ('oauth_http_timeout_s', 'MENHIR_OAUTH_HTTP_TIMEOUT_S', 5.0, 'auth', 'Configure oauth http timeout s.', False,
        ()),
    ('oauth_clock_skew_s', 'MENHIR_OAUTH_CLOCK_SKEW_S', 60, 'auth', 'Configure oauth clock skew s.', False, ()),
    ('oauth_allowed_algorithms', 'MENHIR_OAUTH_ALLOWED_ALGORITHMS', ('RS256',), 'auth',
        'Configure oauth allowed algorithms.', False, ()),
    ('instance_id', 'MENHIR_INSTANCE_ID', '', 'runtime', 'Configure instance id.', False, ()),
)

_ENV_ONLY = (
    ('MENHIR_CONSOLE_SCHEME', None, 'runtime', 'Console color scheme; absent chooses by terminal/background.'),
    ('MENHIR_LOG_DIR', None, 'telemetry', 'Log directory override; absent uses runtime log location.'),
    ('MENHIR_TURN_NAMESPACE', None, 'runtime',
        'Turn-capture hook namespace when the hook has no --workspace; absent uses the default silo.'),
    ('MENHIR_SNAPSHOT_RECEIVE_MODE', None, 'runtime', 'Snapshot receive mode; absent resolves to off.'),
    ('MENHIR_INGEST_ALLOWED_ROOTS', '', 'runtime', 'Allowed ingest roots; empty refuses every non-operator ingest.'),
    ('MENHIR_ALLOW_SYSTEM_PYTHON', '', 'runtime', 'Explicit system-interpreter opt-in; empty is disabled.'),
    ('MENHIR_BENCH_ACTIVE_RUN_ID', None, 'telemetry', 'Optional benchmark run correlation identifier.'),
    ('MENHIR_EMBEDDING_CACHE_MAX_SIZE', None, 'runtime', 'Embedding cache capacity; absent or invalid uses 512.'),
    ('MENHIR_STRUCTURE_MAX_FILES', None, 'runtime',
        'Lowers the file cap of a structure scan; absent or invalid keeps 150,000.'),
    ('MENHIR_LEAN_READERS', '4', 'runtime',
        'Concurrent Lean file readers from one to eight. Absent or invalid uses four.'),
    ('MENHIR_GRAPHITI_DISABLE_REASONING', '', 'runtime',
        'Optional provider reasoning suppression; empty is disabled.'),
    ('MENHIR_LOG_LEVEL', None, 'telemetry', 'Log severity override; absent uses configured logger level.'),
    ('MENHIR_HOST_PID_NAMESPACE_VERIFIABLE', '', 'saga', 'Permit local PID liveness evidence; empty is disabled.'),
    ('MENHIR_SAGA_ALL_WRITERS_GATE_AWARE', '', 'saga',
        'Operator claim that all writers honor saga gates; empty is disabled.'),
    ('MENHIR_STATE_DIR', '', 'runtime', 'State path override; empty uses legacy workspace or ~/.menhir.'),
    ('MENHIR_MCP_TELEMETRY_DB', '', 'telemetry', 'Telemetry SQLite path override; empty uses the state directory.'),
    ('MENHIR_ALLOW_INSECURE_BACKEND_URL', '', 'auth',
        'Permit insecure non-loopback backend transport; empty is disabled.'),
    ('MENHIR_FRONTIER_TRACE', '', 'frontier', 'Optional retrieval diagnostics; empty is disabled.'),
    ('MENHIR_TELEMETRY_BUSY_TIMEOUT_S', '5', 'telemetry', 'SQLite busy timeout in seconds; raw absent default is 5.'),
    ('MENHIR_MCP_TIMEOUT', '120', 'runtime', 'MCP timeout in seconds; raw absent default is 120.'),
    ('MENHIR_REMOTE_TOOL_SEARCH', None, 'runtime',
        'Remote MCP lists the pinned tools plus search_tools and call_tool; absent is off. The X-Menhir-Tool-Search header or ?tool_search= wins per request.'),
    ('MENHIR_RECALL_COMPACT', '', 'frontier', 'Compact recall output, also asks for at most 5 source memories cut to 1000 chars each (an explicit source_memory_limit keeps its count); suggested for chat clients; empty keeps full output.'),
    ('MENHIR_OPENAI_SERVICE_TIER', '', 'runtime',
        'OpenAI service tier on the OpenAI endpoint (e.g. flex); empty sends no tier.'),
    ('MENHIR_OPENAI_FLEX_TIMEOUT_S', None, 'runtime', 'Per-request timeout under the flex tier; absent uses 900; must be a positive number (checked at startup).'),
    ('MENHIR_OPENAI_RATE_LIMIT_MAX_ATTEMPTS', None, 'runtime',
        'Attempts per OpenAI call on 429 backoff; absent or invalid uses 6.'),
    ('MENHIR_OPENAI_RATE_LIMIT_MAX_WAIT_S', None, 'runtime',
        'Longest single 429 backoff sleep in seconds; absent or invalid uses 60.'),
    ('MENHIR_RELEASE_COMMIT', '', 'runtime',
        'Build metadata (not a feature flag): release git SHA reported by /readyz to a caller with a valid token; empty or invalid reports unknown.'),
    ('MENHIR_ENRICHMENT_P95_TARGET_SECONDS', None, 'telemetry',
        'Enrichment p95 target graded by get_memory_stats; absent or invalid uses 120, 0 turns the grade off.'),
    ('MENHIR_GRAPH_BACKEND', '', 'runtime',
        'Graph backend selector (neo4j or falkor); empty defaults to neo4j.'),
    ('MENHIR_FALKOR_PATH', '', 'runtime',
        'Embedded FalkorDBLite .rdb file path when MENHIR_GRAPH_BACKEND=falkor; empty defaults under MENHIR_STATE_DIR or ~/.menhir.'),
)

_REQUIRES = {
    "personal_memory_observation_dedup_enabled": ("personal_memory_scalar_state_enabled",),
    "personal_memory_counting_enabled": ("personal_memory_scalar_state_enabled",),
    "entity_profile_recall_enabled": ("entity_types_mode",),
}
# These describe scoped prerequisites/data producers; they do not impose runtime validation.
_REQUIREMENT_SCOPE = {
    "personal_memory_observation_dedup_enabled": "Dedup only acts on observations the scalar view authority lane injects.",
    "personal_memory_counting_enabled": "The counting lane runs after the scalar phase and reads scalar state.",
    "entity_profile_recall_enabled": "The entity kind is only written when typed entity extraction is on.",
}
_VERSIONED: frozenset[str] = frozenset()
_OBSERVATION = frozenset({"frontier_shadow",
    "personal_memory_consolidation_audit_enabled", "personal_memory_recall_audit_enabled",
    "MENHIR_FRONTIER_TRACE",
    "MENHIR_BENCH_ACTIVE_RUN_ID"})

FEATURES = {
    setting: FeatureFlag(setting, env, default, category, description, recall,
        env_var_aliases=aliases, requires=_REQUIRES.get(setting, ()),
        requirement_scope=_REQUIREMENT_SCOPE.get(setting, ""),
        version_bump=setting in _VERSIONED, observation_only=setting in _OBSERVATION)
    for setting, env, default, category, description, recall, aliases in _SETTINGS
}
FEATURES.update({
    env: FeatureFlag("", env, default, category, description,
        recall_affecting=False,
        observation_only=env in _OBSERVATION)
    for env, default, category, description in _ENV_ONLY
})

# Undocumented inventory exceptions. Growth needs a deliberate reviewed change to the test ratchet.
EXEMPT: dict[str, str] = {}
RETIRED = {
    "frontier_brief_builder": "2026-10-01: replaced by the on-demand recall_timeline tool",
    "MENHIR_FRONTIER_BRIEF_BUILDER": "2026-10-01: replaced by the on-demand recall_timeline tool",
    "frontier_oracle_ranking": "2026-10-20: oracle ranking is always on (#172)",
    "MENHIR_FRONTIER_ORACLE_RANKING": "2026-10-20: oracle ranking is always on (#172)",
    "frontier_intent_lens": "2026-10-20: intent lens is always on (#172)",
    "MENHIR_FRONTIER_INTENT_LENS": "2026-10-20: intent lens is always on (#172)",
    "count_anchor_hint_enabled": "2026-10-27: always on (#168 freeze)",
    "MENHIR_COUNT_ANCHOR_HINT_ENABLED": "2026-10-27: always on (#168 freeze)",
    "stale_lead_demotion_enabled": "2026-10-27: always on (#168 freeze)",
    "MENHIR_STALE_LEAD_DEMOTION_ENABLED": "2026-10-27: always on (#168 freeze)",
    "frontier_warden_gate": "2026-10-27: always on (#168 freeze)",
    "MENHIR_FRONTIER_WARDEN_GATE": "2026-10-27: always on (#168 freeze)",
    "frontier_contradiction_interrupt": "2026-10-27: always on (#168 freeze)",
    "MENHIR_FRONTIER_CONTRADICTION_INTERRUPT": "2026-10-27: always on (#168 freeze)",
    "frontier_fact_said_time": "2026-10-27: always on (#168 freeze)",
    "MENHIR_FRONTIER_FACT_SAID_TIME": "2026-10-27: always on (#168 freeze)",
    "frontier_source_memories": "2026-10-27: always on (#168 freeze)",
    "MENHIR_FRONTIER_SOURCE_MEMORIES": "2026-10-27: always on (#168 freeze)",
    "frontier_source_memory_spread": "2026-10-27: always on (#168 freeze)",
    "MENHIR_FRONTIER_SOURCE_MEMORY_SPREAD": "2026-10-27: always on (#168 freeze)",
    "edge_invalidation_statement_order": "2026-10-27: always on (#168 freeze)",
    "MENHIR_EDGE_INVALIDATION_STATEMENT_ORDER": "2026-10-27: always on (#168 freeze)",
    "personal_memory_scalar_reconcile_attribute": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_SCALAR_RECONCILE_ATTRIBUTE": "2026-10-27: always on (#168 freeze)",
    "personal_memory_scalar_reconcile_scope": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_SCALAR_RECONCILE_SCOPE": "2026-10-27: always on (#168 freeze)",
    "personal_memory_scalar_reconcile_subject": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_SCALAR_RECONCILE_SUBJECT": "2026-10-27: always on (#168 freeze)",
    "personal_memory_scalar_view_authority_enabled": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_SCALAR_VIEW_AUTHORITY_ENABLED": "2026-10-27: always on (#168 freeze)",
    "personal_memory_scalar_view_freshness_gate": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_SCALAR_VIEW_FRESHNESS_GATE": "2026-10-27: always on (#168 freeze)",
    "personal_memory_consolidation_sum_grounding": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_SUM_GROUNDING": "2026-10-27: always on (#168 freeze)",
    "personal_memory_counting_extract_v2": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_COUNTING_EXTRACT_V2": "2026-10-27: always on (#168 freeze)",
    "personal_memory_counting_match_enabled": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_COUNTING_MATCH_ENABLED": "2026-10-27: always on (#168 freeze)",
    "personal_memory_counting_recall_authority_only": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_COUNTING_RECALL_AUTHORITY_ONLY": "2026-10-27: always on (#168 freeze)",
    "personal_memory_counting_wording_enabled": "2026-10-27: always on (#168 freeze)",
    "MENHIR_PERSONAL_MEMORY_COUNTING_WORDING_ENABLED": "2026-10-27: always on (#168 freeze)",
    "assistant_turns_store_only_enabled": "2026-10-27: always on (#168 freeze)",
    "personal_memory_scalar_canonical_self": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_PERSONAL_MEMORY_SCALAR_CANONICAL_SELF": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_ASSISTANT_TURNS_STORE_ONLY_ENABLED": "2026-10-27: always on (#168 freeze)",
    "anchored_time_attach_enabled": "2026-10-27: folded into MENHIR_ANCHORED_TIME_RESOLVER (#168 freeze)",
    "MENHIR_ANCHORED_TIME_ATTACH": "2026-10-27: folded into MENHIR_ANCHORED_TIME_RESOLVER (#168 freeze)",
    "anchored_time_expiry_enabled": "2026-10-27: folded into MENHIR_ANCHORED_TIME_RESOLVER (#168 freeze)",
    "MENHIR_ANCHORED_TIME_EXPIRY": "2026-10-27: folded into MENHIR_ANCHORED_TIME_RESOLVER (#168 freeze)",
    "MENHIR_FRONTIER_ORACLE_SUBSET": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "frontier_similarity_scale": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_FRONTIER_SIMILARITY_SCALE": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "frontier_fact_edges": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_FRONTIER_FACT_EDGES": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "frontier_fact_edge_mode": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_FRONTIER_FACT_EDGE_MODE": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "frontier_content_vector": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_FRONTIER_CONTENT_VECTOR": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "frontier_content_vector_replace_name": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_FRONTIER_CONTENT_VECTOR_REPLACE_NAME": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "frontier_content_vector_k": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_FRONTIER_CONTENT_VECTOR_K": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "frontier_content_vector_weight": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_FRONTIER_CONTENT_VECTOR_WEIGHT": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "frontier_bm25": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_FRONTIER_BM25": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "personal_memory_scalar_view_collapse_enabled": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_PERSONAL_MEMORY_SCALAR_VIEW_COLLAPSE_ENABLED": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "personal_memory_scalar_deterministic_shadow": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_SCALAR_DETERMINISTIC_SHADOW": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "personal_memory_scalar_deterministic_router": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_PERSONAL_MEMORY_SCALAR_DETERMINISTIC_ROUTER": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "personal_memory_scalar_deterministic_classes": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_PERSONAL_MEMORY_SCALAR_DETERMINISTIC_CLASSES": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "shadow_context_composition": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_SHADOW_CONTEXT_COMPOSITION": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "shadow_composition_timeout_s": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "MENHIR_SHADOW_COMPOSITION_TIMEOUT_S": "2026-10-27: removed; archived on archive/bucket1-features-2026-10-27",
    "personal_memory_consolidation_enabled": "2026-10-28: consolidation counter lane removed (#168; duplicate of the counting lane)",
    "MENHIR_PERSONAL_MEMORY_CONSOLIDATION_ENABLED": "2026-10-28: consolidation counter lane removed (#168; duplicate of the counting lane)",
    "personal_memory_consolidation_verify_retries": "2026-10-28: consolidation counter lane removed (#168; duplicate of the counting lane)",
    "MENHIR_PERSONAL_MEMORY_VERIFY_RETRIES": "2026-10-28: consolidation counter lane removed (#168; duplicate of the counting lane)",
    "personal_memory_event_history_enabled": "2026-10-28: event-history lane archived (#399 bucket 3; neutral A/B, fail-closed authority regressed)",
    "MENHIR_PERSONAL_MEMORY_EVENT_HISTORY_ENABLED": "2026-10-28: event-history lane archived (#399 bucket 3; neutral A/B, fail-closed authority regressed)",
    "personal_memory_event_history_authority_enabled": "2026-10-28: event-history lane archived (#399 bucket 3; neutral A/B, fail-closed authority regressed)",
    "MENHIR_PERSONAL_MEMORY_EVENT_HISTORY_AUTHORITY_ENABLED": "2026-10-28: event-history lane archived (#399 bucket 3; neutral A/B, fail-closed authority regressed)",
    "personal_memory_event_history_perceiver_version": "2026-10-28: event-history lane archived (#399 bucket 3; neutral A/B, fail-closed authority regressed)",
    "MENHIR_PERSONAL_MEMORY_EVENT_HISTORY_PERCEIVER_VERSION": "2026-10-28: event-history lane archived (#399 bucket 3; neutral A/B, fail-closed authority regressed)",
    "personal_memory_scalar_view_echo_drop_enabled": "2026-10-28: removed (#399 bucket 3; redundant with observation dedup in shard-1 repeats)",
    "MENHIR_PERSONAL_MEMORY_SCALAR_VIEW_ECHO_DROP_ENABLED": "2026-10-28: removed (#399 bucket 3; redundant with observation dedup in shard-1 repeats)",
    "frontier_diversity_gate": "2026-10-28: removed (#399 bucket 3; o500 A/B changed recall without a measurable gain)",
    "MENHIR_FRONTIER_DIVERSITY_GATE": "2026-10-28: removed (#399 bucket 3; o500 A/B changed recall without a measurable gain)",
    "frontier_fact_relevance": "2026-10-28: removed (#399 bucket 3; o500 A/B changed recall without a measurable gain)",
    "MENHIR_FRONTIER_FACT_RELEVANCE": "2026-10-28: removed (#399 bucket 3; o500 A/B changed recall without a measurable gain)",
    "frontier_fusion_admission_policy": "2026-10-28: removed (#399 bucket 3; dead setting, never read by recall)",
    "MENHIR_FRONTIER_FUSION_ADMISSION_POLICY": "2026-10-28: removed (#399 bucket 3; dead setting, never read by recall)",
    "frontier_verb_facets": "2026-10-28: removed (#399 bucket 3; o500 A/B changed recall on 9 items with no flips)",
    "MENHIR_FRONTIER_VERB_FACETS": "2026-10-28: removed (#399 bucket 3; o500 A/B changed recall on 9 items with no flips)",
    "anchored_time_render_enabled": "2026-10-29: removed (#400; at-tr-ku 211 A/B 198 vs 198, flips +4/-4)",
    "MENHIR_ANCHORED_TIME_RENDER": "2026-10-29: removed (#400; at-tr-ku 211 A/B 198 vs 198, flips +4/-4)",
    "frontier_belief_gate": "2026-10-29: removed (#399 bucket 2; quality delta 0, p95 +12.6%)",
    "MENHIR_FRONTIER_BELIEF_GATE": "2026-10-29: removed (#399 bucket 2; quality delta 0, p95 +12.6%)",
    "frontier_evidence_anchor": "2026-10-29: removed (#399 bucket 2; 3 of 33,861 entities pass)",
    "MENHIR_FRONTIER_EVIDENCE_ANCHOR": "2026-10-29: removed (#399 bucket 2; 3 of 33,861 entities pass)",
    "frontier_source_memory_pools": "2026-10-29: removed (#399 bucket 2; indistinguishable from no pools on AMA)",
    "MENHIR_FRONTIER_SOURCE_MEMORY_POOLS": "2026-10-29: removed (#399 bucket 2; indistinguishable from no pools on AMA)",
    "explorer_enabled": "2026-12-27: removed with the web explorer",
    "MENHIR_EXPLORER_ENABLED": "2026-12-27: removed with the web explorer",
    "MENHIR_BENCH_RESULTS_ROOT": "2026-12-27: removed with the web explorer",
}

# Retired switches that used to add something an operator would miss. Turning one on warns at
# startup; leaving one off is what the server does now, so it is silent.
_REMOVED_SURFACES = {
    "MENHIR_EXPLORER_ENABLED": (
        "the web explorer was removed and /explorer is not served. "
        "Review candidates with the list_candidates and review_candidate tools"
    ),
}

_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def warn_retired_settings_set_false(environ: Mapping[str, str] | None = None) -> list[str]:
    """Log one startup warning naming retired settings explicitly set to false. Warn only.

    Only names are logged, never values. Returns the sorted names warned about.
    """
    env = os.environ if environ is None else environ
    names = sorted(
        key
        for key, value in env.items()
        if key.upper() in RETIRED
        and key.upper().startswith("MENHIR_")
        and key.upper() not in _REMOVED_SURFACES
        and str(value).strip().lower() in _FALSE_VALUES
    )
    if names:
        logger.warning(
            "Retired settings are set to false and are ignored (the behaviour is no longer switchable): %s",
            ", ".join(names),
        )
    return names


def warn_removed_surfaces_enabled(environ: Mapping[str, str] | None = None) -> list[str]:
    """Log one startup warning per switch still turned on for a surface that was removed.

    Only names are logged, never values. Returns the sorted names warned about.
    """
    env = os.environ if environ is None else environ
    names = sorted(
        key
        for key, value in env.items()
        if key.upper() in _REMOVED_SURFACES
        and str(value).strip()
        and str(value).strip().lower() not in _FALSE_VALUES
    )
    for name in names:
        logger.warning("%s is ignored: %s.", name, _REMOVED_SURFACES[name.upper()])
    return names
