"""Typed runtime settings model for menhir."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .settings_model_core import (  # noqa: F401  (re-exported facade surface)
    ARTIFACT_RECONCILE_MODES,
    DEFAULT_FLEX_TIMEOUT_S,
    LOOPBACK_PROFILES,
    _normalize_loopback_profile,
    _normalize_reconcile_mode,
    _parse_auto_mutation_mode,
    _parse_entity_types_mode,
    _parse_scalar_threshold,
    _parse_secret_policy,
    parse_extra_body,
    parse_flex_timeout_s,
)
from .settings_model_env import MemorySettingsEnvMixin
from .settings_model_validation import MemorySettingsValidationMixin

if TYPE_CHECKING:
    from menhir.domain.retrieval_tuning import RetrievalTuningConfig


@dataclass(frozen=True)
class MemorySettings(MemorySettingsValidationMixin, MemorySettingsEnvMixin):
    """Runtime settings used by menhir."""

    # Graph backend selection (#109): neo4j (default server) | falkor (embedded FalkorDBLite).
    # MENHIR_FALKOR_PATH must be an absolute path (after ~ expansion) when set.
    graph_backend: str = "neo4j"
    falkor_db_path: str = ""
    falkor_database: str = "menhir"

    # Neo4j
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_database: str = "neo4j"
    neo4j_user: str = "neo4j"
    neo4j_password: str = field(default="", repr=False)

    # Local LLM (llama.cpp / OpenAI-compatible)
    local_llm_base_url: str = "http://127.0.0.1:8081/v1"
    local_llm_api_key: str = field(default="not-needed", repr=False)
    local_llm_chat_model: str = "qwen3.5-35b-a3b"
    local_llm_embed_model: str = ""
    local_llm_embed_base_url: str = ""

    # OpenAI
    openai_api_key: str = field(default="", repr=False)
    openai_chat_model: str = "gpt-6-luna"
    openai_embed_model: str = "text-embedding-3-small"

    # Provider selection — applies to chat backend and all Graphiti components
    # Valid values: local | openai
    chat_provider: str = "local"
    graphiti_provider: str = "local"
    graphiti_embed_provider: str = ""   # inherits graphiti_provider when blank

    # CF-195: operator-settable component of the embedding-identity stamp.
    #
    # `view_embedder_version` stamps `<base_url>|<embed_model>`, which catches a model change and
    # an endpoint change but CANNOT catch a weight swap behind the same alias at the same URL --
    # the file changes, the embedding space changes, and nothing in the configuration moves. A
    # server-side digest would detect it automatically; llama-server exposing one is unverified,
    # so this is the operator's manual lever for the case they already know about.
    #
    # APPENDED to the stamp, never a replacement: an operator who set this to a constant would
    # otherwise collapse two genuinely different endpoints to one identity, which is a worse
    # failure than the one being fixed. Blank means "absent" and leaves the stamp byte-identical,
    # so merely defining the setting does not trigger a corpus-wide re-embed.
    #
    # Changing it re-embeds the whole observation corpus on the next backfill. That is the point,
    # and it is not free -- set it only when the weights really did change.
    embed_version_override: str = ""
    graphiti_reranker_provider: str = ""  # inherits graphiti_provider when blank

    # Graphiti tuning
    graphiti_add_episode_timeout_seconds: float = 300.0
    graphiti_episode_max_estimated_tokens: int = 12000
    #: Guardrail on the ASSEMBLED extraction request, not the episode text.  The
    #: episode is a tiny fraction of what actually gets sent (context, candidate
    #: entities, schema), so graphiti_episode_max_estimated_tokens cannot catch a
    #: request that overruns the model's context window.  This one can.
    graphiti_request_max_estimated_tokens: int = 100000

    # LLM generation
    llm_max_tokens: int = 4096

    # M6 sidecar expansion
    record_detailed_revisions: bool = True
    revision_retention_days: int = 14
    # CF-171: retention for the telemetry sidecar, tiered by role. The high-volume observability
    # tables (lifecycle_events at ~30 rows/ingest, mcp_events, episode_task_events,
    # lifecycle_actions) answer "what happened just now"; the diagnostic tables are what someone
    # reads investigating a defect weeks later, so a single short window would delete the history
    # needed to correlate a recurring failure. 0 disables pruning for that tier entirely.
    # `merge_audit` and `conflict_resolutions` are never time-pruned --
    # see TelemetryLifecycleStoreMixin._RETENTION_TIERS.
    telemetry_observability_retention_days: int = 30
    telemetry_diagnostic_retention_days: int = 90

    # M6 LLM budget caps
    #
    # OWNER RULING 2026-08-23: 50 -> 5000, interim. The 50 dated to the initial public release
    # (7274cccb, 2026-08-10) and was never calibrated against anything -- unlike the per-job cap
    # below, which CF-234 measured. Three things were wrong with it:
    #
    #   1. It sat BELOW the size of a single job. Against CF-234's own per-job measurement
    #      (p50 14, p90 45, p95 59, p99 84, max 140), a p95 job could not finish inside a fresh
    #      window at all, and the per-job cap of 100 was unreachable -- the two caps contradicted
    #      each other.
    #   2. Embeddings share this counter. `view_embedder` announces kind="embedding" into the
    #      same window as chat, so cheap embedding calls evict expensive extraction calls from a
    #      guard that exists to bound runaway CHAT fan-out.
    #   3. It was refusing work while the comments claimed enforcement was off. Only
    #      `providers.py` passes report_only; the graphiti client wrapper, `sync_llm` and
    #      `view_embedder` do not, and the flag defaults to False -- so those paths enforced.
    #
    # 26 episodes were marked FAILED and left unrecallable by this between 2026-08-20 and
    # 2026-08-23, which is exactly the outcome `providers.py` predicted in writing: a refusal has
    # no handler and falls into `_process_episode`'s generic `except Exception`.
    #
    # 5000 is deliberately a ceiling that normal work cannot reach, not a calibrated value. It
    # keeps a runaway bound in place while removing a throttle that was deleting memories. The
    # real fix is still open and is NOT this number: budget refusals need a requeue handler
    # rather than terminal failure, embeddings need to stop counting against a chat guard, and
    # the window should then be set from measured traffic the way CF-234 set the per-job cap.
    max_llm_calls_per_session_window: int = 5000
    llm_session_window_seconds: int = 900
    # CF-234, CALIBRATED 2026-08-21 from 5,016 real chat calls across 244 enrichment jobs in
    # `llm_usage_events` (owner ruling: measure it, do not arbitrarily raise it).
    #
    #   per job:  p50 14   p90 45   p95 59   p99 84   max 140
    #
    # The previous default of 10 sat BELOW the median: it would have refused **62.3% of real
    # jobs** mid-enrichment. That is the failure the ruling named -- "a control that doesn't
    # match reality" -- and in report-only mode it made the warning fire so often that the signal
    # was worthless.
    #
    # 100 is chosen as a RUNAWAY guard, which is what CF-79 filed this for: it sits above p99
    # (84) so normal work never trips it, and refuses 2 of 244 observed jobs (0.8%) -- the 140-
    # and 108-call outliers. Raising further to 150 would refuse nothing at all and stop being a
    # control.
    #
    # Enforcement remains OFF (report_only). Turning it on still needs the landing zone this
    # entry describes: an `LlmBudgetExceeded` handler that requeues rather than failing the
    # episode. Recalibrating first is what makes the report-only signal worth reading.
    max_llm_calls_per_enrichment_job: int = 100

    # Enrichment concurrency: max episodes extracting at once, serialized per namespace.
    # 1 == single-flight (required for memory-sensitive LOCAL models); raise for cloud
    # providers (e.g. the LongMemEval OpenAI build) to parallelize the drain.
    ingest_concurrency: int = 1

    # Conflict suppression
    conflict_cooldown_days: int = 0  # 0 = permanent suppression; >0 = re-check after N days

    # Structure watcher
    structure_watcher_interval_s: float = 1800.0
    structure_watcher_enabled: bool = True
    # Fill in the functions that a scan of a large project left out, some folders at a time.
    structure_fill_enabled: bool = True

    # Artifact corpus reconciliation at startup: off | audit | safe_apply.
    # Defaults to `audit` -- drift is reported, nothing is mutated. `safe_apply`
    # is an operator choice after the one-time repair and the fixture suite pass,
    # never a default, because it lets a process write to the graph on boot.
    artifact_reconcile_mode: str = "audit"
    artifact_reconcile_repo: str = ""
    artifact_reconcile_repository: str = ""

    # Experience-counter maintenance job (telemetry -> QuantState counters). Env-toggleable so the
    # job can be paused independently of the rest of the scheduler (it can be an expensive fold +
    # per-counter embedding pass). MENHIR_EXPERIENCE_COUNTER_ENABLED=false removes it from the loop.
    experience_counter_enabled: bool = True

    # Verifier sync job (graph-native verifiers -> re-derive config/status registers from their
    # source of truth and flag referencing beliefs on change). Default off — opt in per box.
    verifier_sync_enabled: bool = False
    verifier_sync_interval_s: float = 300.0

    # Deterministic canonical-self binding rollout. "off" preserves pre-change behavior exactly;
    # "observe" evaluates and records the decision without rewriting the payload; "enforce" binds.
    # Default enforce since #169 (owner decision 2026-10-19). A proven self bypasses graphiti dedup
    # entirely, a durable-write-semantics change; set "off" to opt out (safe while no consolidation
    # migration has run, see workflows/canonical-self-migration-runbook.md).
    canonical_self_binding_mode: str = "enforce"

    # Two-tier self identity: off | observe | enforce. Agent-inferred "user-inferred" node.
    # Default enforce since #343 (owner decision 2026-10-21): episodes that cannot reach the
    # anchored speaker marker bind to the inferred self instead of forking "user"; set "off" to opt out.
    inferred_self_mode: str = "enforce"

    # #469 replay capture: bind a candidate-universe capture around each ingest replay unit, scan
    # exactly (no ANN) inside it, seed extracted uuids from the twin, and stamp the publish
    # sequence, capture status and universe digest on the twin. Default off; with it off nothing
    # changes except Graphiti's declared prompt attributes.
    graphiti_replay_capture: bool = False

    # Typed entity extraction (E1): off | on. Default off; with it off Graphiti
    # extraction is called exactly as before, with it on Menhir entity kinds are
    # passed as entity_types where the installed Graphiti accepts them.
    entity_types_mode: str = "off"

    # Mention surfaces (E2a): off | on. Default off; with it on, record the names
    # each entity was called by on the episode's MENTIONS edge as a surfaces property.
    entity_mention_surfaces_mode: str = "off"

    # Identity match (off | on). Default off. Effective only when typed entities AND mention
    # surfaces are both on; otherwise behaviour is identical to today (no graph reads).
    identity_match_mode: str = "off"

    # Entity profile recall: carry the stored entity kind into candidate metadata and results.
    # Default off; requires MENHIR_ENTITY_TYPES=on, which is what writes the kind. Off leaves
    # recall output byte-identical.
    entity_profile_recall_enabled: bool = False

    # Fact ended-by (E2c): off | on. Default off; with it on, record which stored fact ended a
    # fact (ended_by_reason / ended_by_episode / ended_by_edge) on the ended RELATES_TO edge.
    fact_ended_by_mode: str = "off"

    # Subject relation binding (E2d part 3): off | on. Default off; with it on, a typed-scalar
    # subject that is a relation said ("my brother") binds to the entity an episode called by that
    # relation. Only matters when mention surfaces are recorded (MENHIR_ENTITY_MENTION_SURFACES),
    # which is what stores the relation on the surface.
    subject_relation_binding_mode: str = "off"

    # Anchored-time switch: one extra LLM call per user turn with a temporal cue, overlaying
    # valid_at on extracted edges. It also runs the blind attach check on each resolver time and
    # records world-end expiry (#168 freeze: folded in, one switch). Default on; set false to opt out.
    anchored_time_resolver_enabled: bool = True
    #: Model for the resolver call; empty means the ingest chat model.
    anchored_time_resolver_model: str = ""
    anchored_time_resolver_timeout_s: float = 120.0
    #: Model for the blind attach check (a second model call must quote the same words with the
    #: right relation before a resolver time is written; runs with the resolver); empty means the resolver's model.
    anchored_time_attach_model: str = ""
    #: Separate OpenAI-compatible endpoint for the resolver and attach check; empty = the ingest client.
    #: Requires anchored_time_resolver_model when the resolver is enabled.
    anchored_time_base_url: str = ""
    anchored_time_api_key: str = field(default="not-needed", repr=False)
    #: Raw JSON object merged into resolver/attach request extra_body; empty = nothing added.
    anchored_time_extra_body: str = ""

    # Personal-memory consolidation job (scalar, event-history and counting lanes over dirty
    # namespaces). The counter lane (personal_memory_consolidation_enabled) was removed 2026-10-28.
    personal_memory_consolidation_interval_s: float = 300.0
    personal_memory_consolidation_k: int = 3
    personal_memory_consolidation_call_budget: int = 300
    # Completion-token cap for the consolidation extractor. The extractor must emit EVERY claim it
    # found in ONE JSON array, so this bounds claims-per-call, not prose length -- and a cut-off array
    # never closes, so exceeding it does not lose the tail, it loses the WHOLE response (unparseable
    # -> zero rows). At threshold=1.0 that is worse than it sounds: the lost sample scores `absent`
    # against every claim the other samples found, vetoing all of them.
    #
    # Was 512 (the `make_sync_chat` default, never overridden). Measured on the LME corpus, 19
    # namespaces x k=3 at an 8000 budget: demand p50 ~330, max 761, and 3/19 namespaces (16%) exceed
    # 512. Raised to 2048 = 2.7x the observed max.
    #
    # Demand tracks ROWS EMITTED, not input size -- the worst namespace measured (761 tokens) has
    # BELOW-median input and is 4x smaller than the largest, which needs 597. Do not re-tune this
    # against episode counts or prose volume.
    #
    # A cap costs nothing when unused: billing is on actual completion tokens, so headroom is free.
    # Prefer generous. This does NOT make truncation impossible, only unlikely -- the caller must
    # still treat an unparseable response as a lost sample rather than an abstention.
    #
    # Raised 2048 -> 8192 on 2026-09-09. Every figure above was measured on NON-REASONING models,
    # where completion tokens are all content. On a reasoning model the reasoning tokens are billed
    # and counted inside the SAME max_tokens ceiling, so the effective content budget is whatever
    # reasoning leaves behind. Measured on date-smoke cc5ded98, k=3, identical input:
    #     gpt-4o-mini   output 403 / 372 / 349   reasoning 0 / 0 / 0        -> 0 truncated
    #     gpt-5.6-luna  output 1809 / 2048 / 1970 reasoning 1384 / 1969 / 1552
    # The middle Luna sample hit 2048 EXACTLY -- the cap -- leaving 79 tokens for the JSON array.
    # It truncated, parsed as `malformed_json`, and became a lost sample, which then scored `absent`
    # against every claim the other two samples found. Agreement could not exceed 2/3 and the whole
    # namespace committed nothing. Exactly the failure this comment block already predicted.
    #
    # 8192 is chosen against Luna's reasoning demand (observed up to 1969, and UNKNOWN above that
    # because the cap censored it) plus the content demand above, with the same generous margin the
    # 2048 figure used. Do not tune this against content demand alone while any configured model
    # emits reasoning tokens.
    personal_memory_consolidation_max_tokens: int = 8192
    # Ask the provider to skip reasoning for the consolidation extractor. OPT-IN, and it must stay
    # opt-in: this travels as `extra_body={"reasoning": {"enabled": false}}`, which OpenRouter
    # understands and api.openai.com rejects outright, so defaulting it on would 400 every native
    # OpenAI deployment. Typed-scalar perception is mechanical schema-filling -- gpt-4o-mini does it
    # in ~370 completion tokens with no reasoning at all, while gpt-5.6-luna spent 516-1552 reasoning
    # tokens per sample on the same input. Reasoning is also charged and counted inside
    # `personal_memory_consolidation_max_tokens`, so it is what pushed a k-sample into truncation.
    # Turning it off is therefore both a cost and a headroom lever -- but it is UNMEASURED against
    # perception recall, which is the thing k-sample agreement actually depends on. Measure before
    # adopting.
    personal_memory_consolidation_disable_reasoning: bool = False
    # Dedicated chat model for the consolidation extractor ONLY (empty = use the global chat provider
    # model). gpt-4o-mini @ k=3 recovers known-good measures where gpt-4.1-nano abstains (see
    # .agent/archive/plans/phase3-extractor-matrix-results.md); set this rather than the global model so
    # Graphiti enrichment stays on the cheaper model.
    personal_memory_consolidation_chat_model: str = ""
    #: Raw JSON object merged into the personal-memory chat request's extra_body (e.g. a local
    #: server's chat_template_kwargs); empty = nothing added.
    personal_memory_consolidation_chat_extra_body: str = ""
    #: Per-request timeout (seconds) for the personal-memory chat; 0 = the sync-chat default (30 s).
    #: One call reads a page of up to 500 turns, and replies of 48 s were seen on real namespaces. A
    #: timeout fails the namespace and its page is sent (and paid for) again on the next run.
    #: Raise it for a slow local server.
    personal_memory_consolidation_chat_timeout_s: float = 120.0
    # ScalarStateView typed-scalar shadow path (Piece C.4.3), gated inside the same consolidation job.
    # When on, the job also extracts typed
    # scalars, binds them to resolved entities, and persists :TypedAssertion + rebuilds ScalarStateViews
    # (behind the fresh-only activation gate). Runs on its OWN :ScalarConsolidationWatermark cursor, so
    # enabling it backfills historical namespaces. The perceiver version stamps the cursor + assertions;
    # bumping it revisits history so a newer perceiver can correct prior claims.
    personal_memory_scalar_state_enabled: bool = True
    # v2: deterministic when-discipline (temporal resolver + hedged-value abstention). assertion_key
    # omits valid_at/time_basis and the idempotent rewrite never rewrites temporal fields, so corrected
    # grounding only lands as a NEW interpreted assertion — a version bump makes it supersede v1 by
    # strict rank rather than silently no-op on the stored row.
    personal_memory_scalar_state_perceiver_version: str = "v2"
    # Step 7 current-state-only authority canary. Always on (#168 freeze) while
    # personal_memory_scalar_state_enabled is on (config/authority_gates). While the scalar lane
    # is off, stored scalar_state Views (and legacy counters) are hidden from ranked recall, so a
    # frozen View cannot appear. With the lane on, a View can lead or advise, but it hides no older
    # fact: HIDE_REPLACED_MEMORIES in menhir.domain.scalar_view_suppression is off (#1672).
    # Default on since 2026-10-28 (#399 bucket 3: no item worse across six o500 shard-1 runs; recall only).
    personal_memory_observation_dedup_enabled: bool = True
    # 0 = off; else min (1+cos)/2 per verdict slot. 0.675 (raw cosine 0.35): on o500 the gate-off
    # lane emitted verdicts that shared no word with the question for 72% of blocks (#168).
    personal_memory_scalar_verdict_min_similarity: float = 0.675
    # Which raw scalar observations enter the ranked list: all | gated | off (see retrieval_tuning).
    # "gated" (o500, #383): .694 vs .670 for "all"; multi-session +7.5 pts.
    personal_memory_scalar_observation_recall: str = "gated"
    # Attribute, scope and subject reconciliation in the k-sample consistency gate are always on
    # (#168 freeze); the consolidation job and scheduler knobs `scalar_reconcile_*` default on.
    # Agreement required by the typed-scalar gate only. Default 2/3 is the lenient-agreement policy:
    # at k=3 two agreeing samples commit. The env value also accepts ratio syntax (`2/3`) so
    # operators do not accidentally use
    # 0.67, which is GREATER than two thirds and therefore still requires all three votes at k=3.
    # Settings exposure is not activation: scalar-state remains independently default-off.
    # Defaults changed 2026-09 for new installs; existing namespaces flipping these should bump
    # `personal_memory_scalar_state_perceiver_version`.
    personal_memory_scalar_threshold: float = 2 / 3
    # Consolidation audit trail. OFF by default and behavior-neutral: when on, the consolidation job
    # emits a structured, replayable lifecycle event at each decision point (perception, binding /
    # pending-repair, scalar fold outcome, View write/retire/supersede, reconcile, counters, merges,
    # lifecycle promote/demote/delete) to the telemetry lifecycle_events store under
    # component='consolidation_audit'. Emission is best-effort and can never raise into the caller, so
    # toggling it changes only what is recorded, never what consolidation does. Events keep ids,
    # counts, outcomes, fixed reason codes and exception class names, never memory values or text, so
    # they do not show which value was accepted or rejected. Details saved by older versions are
    # cleared once on the first open with this version. Read it back with the
    # get_consolidation_audit ops tool or menhir.infrastructure.consolidation_audit helpers.
    personal_memory_consolidation_audit_enabled: bool = False
    # Recall audit trail. OFF by default and behavior-neutral: when on, the recall path emits
    # structured, replayable events for the authority verdicts it adds to a result. The Step 7
    # suppression events are not emitted while HIDE_REPLACED_MEMORIES is off (#1672). Events go to
    # the telemetry lifecycle_events store under component='recall_audit'. Emission is best-effort and
    # can never raise into recall, so toggling it changes only what is recorded, never what recall
    # returns. Events keep ids, counts, outcomes, fixed reason codes and exception class names, never
    # memory values or text; details saved by older versions are cleared once on the first open with
    # this version. Read it back with menhir.infrastructure.audit_trail.RECALL or the inspect script.
    personal_memory_recall_audit_enabled: bool = False
    # ScalarHistory projection: advisory, slot-keyed, ordered assertion history Views. When on, the projection coordinator also builds scalar_history Views alongside
    # scalar_state, and the recall path includes a dedicated advisory history lane. When off,
    # stored scalar_history Views are excluded from generic recall (real rollback, not leakage).
    # Disabling scalar-state also hides stored scalar_history Views at recall time.
    # See `.agent/archive/plans/menhir-scalar-history-projection-plan.md`.
    # Default on since 2026-10-28 (#399 bucket 3: o500 A/B neutral to slightly positive, no LLM cost).
    personal_memory_scalar_history_enabled: bool = True
    # #519: keep a hedged single number as an `approximate` claim (shown beside the View, never its
    # value) instead of dropping it. Default on since #562 (o500 hedge-subset A/B: 22/26 -> 24/26,
    # no losses); changes the scalar perception prompt.
    personal_memory_scalar_approximate_enabled: bool = True
    # ADR 0011 consolidation evaluation receipt on fully read user turns (default off).
    personal_memory_scalar_evaluation_receipts_enabled: bool = False
    personal_memory_counting_enabled: bool = True
    personal_memory_counting_perceiver_version: str = "v1"
    personal_memory_counting_lease_seconds: int = 900

    # Benchmark mode — when true, disables the background scheduler,
    # consolidation/decay, and orphan recovery so the store is never mutated
    # mid-measurement (LongMemEval Mode B isolation). Ingest + recall still work.
    benchmark_mode: bool = False

    # Frontier retrieval settings, mapped into a RetrievalTuningConfig at the recall entry
    # point via retrieval_tuning(). Oracle ranking, the intent lens, the Warden gate (with its
    # contradiction guard), and the source-memory lane are always on since #172/#173/#168 and
    # have no deploy-level toggle here (per-request knobs remain on RetrievalTuningConfig).
    # ``frontier_shadow`` defaults OFF (opt-in observe-only trace via MENHIR_FRONTIER_SHADOW).
    frontier_shadow: bool = False          # observe-only oracle/warden pass (trace)
    # Source-memory recall lane: additive section of raw episode memories (cosine over
    # n.content_embedding), NEXT TO the ranked results, never fused into them. Always on since
    # the #168 freeze, with the ingest-side episode-content embedding step.
    frontier_source_memory_limit: int = 10          # section size (1..50; validated in RetrievalTuningConfig)
    frontier_source_memory_max_chars: int = 2000  # per-memory content cap (100..4000)
    frontier_source_memory_session_window: int = 0  # +-N adjacent turns around top-1 hit (#1057; 0..5)
    frontier_source_memory_neighbor_max_chars: int = 800  # per-neighbor content cap (100..4000)
    # Cross-encoder recall rerank (default on). It orders the first recall_rerank_top_n candidates
    # in place of the RRF rank floor. The model comes from recall_rerank_model_dir or, when that is
    # unset, a pinned download into the Hugging Face cache (recall_rerank_auto_download).
    recall_rerank_enabled: bool = True
    # Label returned text whose stated value changed since, and show what still holds first (#1672).
    recall_change_labels_enabled: bool = True
    recall_rerank_model_dir: str = ""
    recall_rerank_auto_download: bool = True
    # Download cache for the pinned model; "" = huggingface_hub's default (HF_HOME / HF_HUB_CACHE).
    recall_rerank_cache_dir: str = ""
    recall_rerank_device: str = "auto"  # auto | cpu | cuda
    recall_rerank_top_n: int = 50  # 1..200
    recall_rerank_max_results: int = 7  # 1..200; cap when rerank ran and no caller limit was specified
    recall_rerank_threads: int = 0  # 0..256; 0 = auto (capped at the cgroup CPU quota)
    recall_ranking_strategy: str = "reranker_only"  # reranker_only | oracle_only | oracle_combined

    # HTTP server
    api_host: str = "127.0.0.1"
    api_port: int = 8100
    api_key: str = field(default="", repr=False)
    operator_key: str = field(default="", repr=False)  # MENHIR_OPERATOR_KEY — Claude, Codex, human operator
    agent_key: str = field(default="", repr=False)     # MENHIR_AGENT_KEY — Qwen, Gemini, Reasonix
    readonly_key: str = field(default="", repr=False)  # MENHIR_READONLY_KEY — dashboards, read integrations
    allow_insecure_remote_no_auth: bool = False  # MENHIR_ALLOW_INSECURE_REMOTE_NO_AUTH
    client_tokens_enabled: bool = False  # MENHIR_CLIENT_TOKENS_ENABLED — enforced per-client token tier

    # MENHIR_CLIENT_NAMESPACES — pin a client to a namespace, server-side.
    # Format: "client-name=namespace,other-client=other-namespace".
    # A pinned client's reads AND writes are FORCED into its namespace: the value
    # overrides any namespace the caller passes, so an untrusted or unreliable
    # client (e.g. a game-chat bot driven by a small model, which cannot be
    # trusted to pass the right argument) can never touch the default graph.
    # Empty (the default) preserves existing behavior for every client.
    client_namespaces: dict[str, str] = field(default_factory=dict)

    # MENHIR_CLIENT_TOOLS — restrict a client to a fixed allowlist of tools,
    # server-side. Format: "client-name=tool1|tool2,other-client=toolA|toolB"
    # (clients comma-separated, a client's tools '|'-separated).
    # A listed client sees ONLY its allowed tools in tools/list and is refused
    # if it tries to invoke any other tool. This is the tool-surface analogue of
    # client_namespaces: a small-model client (e.g. a game-chat bot) is handed a
    # tiny, purpose-built toolset instead of the full catalog, which it cannot
    # navigate and wastes prompt budget on. Composes with (does not replace) the
    # per-tier catalog filter. Empty (the default) leaves every client
    # unrestricted, preserving existing behavior.
    client_tools: dict[str, frozenset[str]] = field(default_factory=dict)

    # MENHIR_LOOPBACK_PROFILE -- the MCP tools an unauthenticated local agent gets (#439):
    # "default" is the core and curate profiles without add_candidate;
    # "lean" is the 10-tool coding-agent subset (cuts tool-schema token overhead);
    # "operator" is every tool.
    loopback_profile: str = "default"

    # MENHIR_KNOWN_CLIENTS -- comma-separated client names that are RECOGNIZED but carry no
    # restriction. Exists because "known" and "restricted" are different facts, and CF-32's
    # refusal needs the first without implying the second.
    #
    # Under static-key auth the caller supplies its own client name, so once ANY per-client
    # restriction is configured an unrecognized name must be refused rather than treated as
    # unrestricted -- otherwise a shared-key holder simply names itself something unconfigured
    # and the restriction becomes opt-in by the party it restricts. But the only registries that
    # existed were client_namespaces and client_tools, and adding a name to either RESTRICTS it.
    # Registering an ordinary client like `claude-code` would have forced a namespace pin on it
    # as a side effect of making it recognized.
    #
    # Empty (the default) is unchanged behavior, and this list is consulted only when some
    # restriction is configured somewhere -- a deployment with no restrictions has nothing to
    # evade and refuses nothing.
    known_clients: frozenset[str] = frozenset()

    # HTTP process snapshot
    startup_scope: str = "full"
    # Production selects the public route surface. Candidate-readonly is the
    # mutation-fenced pre-cutover proof target.
    runtime_mode: str = "production"
    client_policy_path: str = ""
    client_policy_digest: str = ""
    cors_origins: tuple[str, ...] = ()
    instance_id: str = ""
    release_id: str = ""
    source_fence_key_id: str = ""
    source_fence_token: str = field(default="", repr=False)
    # Source-only Ed25519 private key. This path is configured only on the old
    # authority and is deliberately absent from target Compose/backup state.
    source_fence_private_key_path: str = ""
    privacy_redact: bool = False
    secret_policy: str = "redact"
    telemetry_record_recall_queries: bool = False

    # Startup saga recovery. "observe" (default) classifies the PREPARED backlog and logs one
    # summary, mutating nothing; "off" skips the pass entirely; "live" (CF-20c) takes the
    # reconciliation gate, runs the preflight, and replays abandoned rows before any local writer
    # is admitted.
    #
    # "live" is deliberately NOT the default and never becomes one by upgrading. Whether replay is
    # safe is a property of the DEPLOYMENT, not of the code -- what is in this journal, and whether
    # this host can be trusted to prove a writer is dead -- so it stays an explicit per-deployment
    # act taken after a clean preflight. In live mode a failed preflight or a not-write-ready run
    # is FATAL to startup: an instance that cannot clear its backlog must admit no writers.
    saga_reconcile_startup_mode: str = "observe"

    # Automatic mutation switches (off | propose | on), independent of each other. Merging two
    # memories and deleting a memory on policy (TTL expiry, decay, orphan episodes) run only when
    # "on"; "propose" records a pending action instead and "off" does nothing. Operator-requested
    # erasure, unmerge and derived-data rebuilds are not covered. Read per process, restart to change.
    auto_merge_mode: str = "propose"
    auto_delete_mode: str = "off"

    # OAuth resource server + embedded authorization server
    oauth_enabled: bool = False
    oauth_public_base_url: str = ""
    oauth_resource: str = ""
    oauth_audiences: tuple[str, ...] = ()
    oauth_issuer: str = ""
    oauth_jwks_uri: str = ""
    oauth_authorization_servers: tuple[str, ...] = ()
    oauth_as_enabled: bool = False
    oauth_scopes_supported: tuple[str, ...] = ("menhir:read", "menhir:write", "menhir:admin")
    oauth_read_scopes: tuple[str, ...] = ("menhir:read",)
    oauth_write_scopes: tuple[str, ...] = ("menhir:write",)
    oauth_admin_scopes: tuple[str, ...] = ("menhir:admin",)
    oauth_jwks_cache_ttl_s: int = 300
    oauth_http_timeout_s: float = 5.0
    oauth_clock_skew_s: int = 60
    oauth_allowed_algorithms: tuple[str, ...] = ("RS256",)
    oauth_as_dir: str = ""
    oauth_signing_key_path: str = ""
    oauth_refresh_retry_keyring_path: str = ""
    oauth_as_code_ttl_s: float = 120.0
    oauth_as_access_ttl_s: int = 3600
    oauth_as_consent_secret: str = field(default="", repr=False)
    oauth_as_consent_ttl_s: float = 300.0
    oauth_as_session_ttl_s: float = 600.0
    oauth_as_register_rate: int = 20
    oauth_as_register_window_s: int = 600
    oauth_as_approve_rate: int = 10
    oauth_as_approve_window_s: int = 300
    oauth_as_max_clients: int = 1000
    oauth_as_stale_client_max_age_s: int = 86400
    # Refresh-token grant for the embedded AS. OFF by default: enabling it adds
    # offline-access tokens to the token endpoint, so it is an explicit operator choice.
    # TTL bounds refresh-token lifetime in seconds (default 30 days); must be > 0.
    oauth_as_refresh_tokens_enabled: bool = False
    # Explicitly permit refresh issuance after owner consent even when a client
    # omits the conventional offline_access scope. OFF by default.
    oauth_as_refresh_without_offline_access_enabled: bool = False
    oauth_as_refresh_ttl_s: int = 2592000
    # Exact refresh retries inside this short window receive the already-issued response instead
    # of triggering family-wide replay revocation. This covers a response lost at the public
    # proxy boundary and concurrent calls by one public client. Zero preserves strict rotation.
    oauth_as_refresh_retry_grace_s: float = 0.0
    trusted_proxy: bool = False
    trusted_proxy_peers: tuple[str, ...] = ("127.0.0.1", "::1")

    # Backend-first MCP client mode
    backend_url: str = ""
    mcp_client_user_id: str = "claude-code"
    mcp_client_id: str = ""
    mcp_client_name: str = "claude-code"

    # Langfuse
    langfuse_host: str = ""
    langfuse_public_key: str = field(default="", repr=False)
    langfuse_secret_key: str = field(default="", repr=False)

    def retrieval_tuning(self) -> "RetrievalTuningConfig":
        """Build the RetrievalTuningConfig from the active recall settings.

        Graduated lanes (oracle ranking, intent lens, Warden gate, source-memory lane,
        cross-encoder rerank) are on by default; ``frontier_shadow`` defaults OFF and enables
        the observe-only assertion trace when set.
        """
        from menhir.domain.retrieval_tuning import RetrievalTuningConfig

        return RetrievalTuningConfig(
            scalar_verdict_min_similarity=self.personal_memory_scalar_verdict_min_similarity,
            scalar_observation_recall=self.personal_memory_scalar_observation_recall,
            enable_assertion_shadow=self.frontier_shadow,
            source_memory_limit=self.frontier_source_memory_limit,
            source_memory_max_chars=self.frontier_source_memory_max_chars,
            source_memory_session_window=self.frontier_source_memory_session_window,
            source_memory_neighbor_max_chars=self.frontier_source_memory_neighbor_max_chars,
            enable_anchored_time_expiry=self.anchored_time_resolver_enabled,
            enable_observation_dedup=self.personal_memory_observation_dedup_enabled,
            enable_change_labels=self.recall_change_labels_enabled,
            enable_cross_encoder_rerank=self.recall_rerank_enabled,
            rerank_top_n=self.recall_rerank_top_n,
            rerank_max_results=self.recall_rerank_max_results,
            ranking_strategy=self.recall_ranking_strategy,
        )
