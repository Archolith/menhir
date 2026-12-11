"""Typed runtime settings model for menhir."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import math
import os
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from .settings_helpers import (
    _getenv,
    _parse_float,
    _parse_int,
    assert_bind_safe,
    is_loopback_host,
    parse_bool_env,
    parse_client_namespaces,
    parse_client_tools,
    parse_csv_env,
)

if TYPE_CHECKING:
    from menhir.domain.retrieval_tuning import RetrievalTuningConfig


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


@dataclass(frozen=True)
class MemorySettings:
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
    #: Raise it for a slow local server.
    personal_memory_consolidation_chat_timeout_s: float = 0.0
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
    # is off, a current scalar_state View is context only and NEVER suppresses an overlapping
    # graph fact in recall. With the lane on, a View may suppress an older overlapping fact ONLY if all six
    # authority gates pass (current-state query + resolved subject + exact slot + grounded evidence +
    # unambiguous current View + complete overlap proof); every other case stays advisory. The
    # decision is computed by menhir.domain.scalar_view_authority.decide_view_authority.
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
    # toggling it changes only what is recorded, never what consolidation does. Read it back with the
    # get_consolidation_audit ops tool or menhir.infrastructure.consolidation_audit helpers.
    personal_memory_consolidation_audit_enabled: bool = False
    # Recall audit trail. OFF by default and behavior-neutral: when on, the recall path emits a
    # structured, replayable event at each Step 7 View-authority suppression decision (query intent,
    # candidate set, suppressible-provenance rows, per-gate advisory reason, final suppressed set) to
    # the telemetry lifecycle_events store under component='recall_audit'. Emission is best-effort and
    # can never raise into recall, so toggling it changes only what is recorded, never what recall
    # returns. Read it back with menhir.infrastructure.audit_trail.RECALL or the inspect script.
    personal_memory_recall_audit_enabled: bool = False
    # ScalarHistory projection: advisory, slot-keyed, ordered assertion history Views. When on, the projection coordinator also builds scalar_history Views alongside
    # scalar_state, and the recall path includes a dedicated advisory history lane. When off,
    # stored scalar_history Views are excluded from generic recall (real rollback, not leakage).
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
    explorer_enabled: bool = False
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

    def __post_init__(self) -> None:
        """Validate bounds on critical numeric settings."""
        if self.graphiti_add_episode_timeout_seconds <= 0:
            raise ValueError(f"graphiti_add_episode_timeout_seconds must be > 0, got {self.graphiti_add_episode_timeout_seconds}")
        if not self.anchored_time_resolver_timeout_s > 0:
            raise ValueError(
                f"anchored_time_resolver_timeout_s must be > 0, got {self.anchored_time_resolver_timeout_s}"
            )
        parse_extra_body(self.anchored_time_extra_body, env_name="MENHIR_ANCHORED_TIME_EXTRA_BODY")
        parse_extra_body(
            self.personal_memory_consolidation_chat_extra_body,
            env_name="MENHIR_PERSONAL_MEMORY_CHAT_EXTRA_BODY",
        )
        parse_flex_timeout_s(os.getenv("MENHIR_OPENAI_FLEX_TIMEOUT_S"))
        if not self.personal_memory_consolidation_chat_timeout_s >= 0:
            raise ValueError(
                "personal_memory_consolidation_chat_timeout_s must be >= 0, got "
                f"{self.personal_memory_consolidation_chat_timeout_s}"
            )
        if (
            self.anchored_time_resolver_enabled
            and self.anchored_time_base_url
            and not self.anchored_time_resolver_model
        ):
            raise ValueError(
                "MENHIR_ANCHORED_TIME_BASE_URL requires MENHIR_ANCHORED_TIME_MODEL "
                "(the ingest model name must not be sent to a different server)"
            )
        if self.api_port < 1 or self.api_port > 65535:
            raise ValueError(f"api_port must be 1-65535, got {self.api_port}")
        if self.max_llm_calls_per_session_window < 0:
            raise ValueError(f"max_llm_calls_per_session_window must be >= 0, got {self.max_llm_calls_per_session_window}")
        if self.max_llm_calls_per_enrichment_job < 0:
            raise ValueError(f"max_llm_calls_per_enrichment_job must be >= 0, got {self.max_llm_calls_per_enrichment_job}")
        if self.ingest_concurrency < 1:
            raise ValueError(f"ingest_concurrency must be >= 1, got {self.ingest_concurrency}")
        if self.llm_session_window_seconds < 1:
            raise ValueError(f"llm_session_window_seconds must be >= 1, got {self.llm_session_window_seconds}")
        if not 0 < self.personal_memory_scalar_threshold <= 1:
            raise ValueError(
                "personal_memory_scalar_threshold must be > 0 and <= 1, "
                f"got {self.personal_memory_scalar_threshold}"
            )
        if self.startup_scope not in {
            "full", "production", "auth-only", "http-only", "no-backend"
        }:
            raise ValueError(f"startup_scope is invalid: {self.startup_scope!r}")
        if self.runtime_mode not in {"production", "candidate-readonly"}:
            raise ValueError(f"runtime_mode is invalid: {self.runtime_mode!r}")
        if self.runtime_mode == "candidate-readonly" and self.startup_scope != "production":
            raise ValueError(
                "runtime_mode='candidate-readonly' requires startup_scope='production'"
            )
        positive_oauth_numbers = {
            "oauth_jwks_cache_ttl_s": self.oauth_jwks_cache_ttl_s,
            "oauth_http_timeout_s": self.oauth_http_timeout_s,
            "oauth_as_code_ttl_s": self.oauth_as_code_ttl_s,
            "oauth_as_access_ttl_s": self.oauth_as_access_ttl_s,
            "oauth_as_consent_ttl_s": self.oauth_as_consent_ttl_s,
            "oauth_as_session_ttl_s": self.oauth_as_session_ttl_s,
            "oauth_as_register_rate": self.oauth_as_register_rate,
            "oauth_as_register_window_s": self.oauth_as_register_window_s,
            "oauth_as_approve_rate": self.oauth_as_approve_rate,
            "oauth_as_approve_window_s": self.oauth_as_approve_window_s,
            "oauth_as_max_clients": self.oauth_as_max_clients,
            "oauth_as_refresh_ttl_s": self.oauth_as_refresh_ttl_s,
        }
        for name, value in positive_oauth_numbers.items():
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and > 0, got {value}")
        if self.oauth_clock_skew_s < 0:
            raise ValueError(f"oauth_clock_skew_s must be >= 0, got {self.oauth_clock_skew_s}")
        if self.oauth_as_stale_client_max_age_s < 0:
            raise ValueError(
                "oauth_as_stale_client_max_age_s must be >= 0, "
                f"got {self.oauth_as_stale_client_max_age_s}"
            )
        if not 0 <= self.oauth_as_refresh_retry_grace_s <= 60:
            raise ValueError(
                "oauth_as_refresh_retry_grace_s must be between 0 and 60 seconds, "
                f"got {self.oauth_as_refresh_retry_grace_s}"
            )
        if not self.oauth_allowed_algorithms or any(
            algorithm.lower() == "none" for algorithm in self.oauth_allowed_algorithms
        ):
            raise ValueError("oauth_allowed_algorithms must be non-empty and cannot include 'none'")
        if self.trusted_proxy and not self.trusted_proxy_peers:
            raise ValueError("trusted_proxy requires at least one trusted_proxy_peers entry")
        from .oauth import validate_permission_scope_config

        validate_permission_scope_config(
            scopes_supported=self.oauth_scopes_supported,
            read_scopes=self.oauth_read_scopes,
            write_scopes=self.oauth_write_scopes,
            admin_scopes=self.oauth_admin_scopes,
        )
        if self.oauth_as_enabled and not self.oauth_public_base_url:
            raise ValueError(
                "oauth_public_base_url is required when the embedded authorization server is enabled"
            )
        if self.oauth_as_enabled:
            normalized_base_url = self.oauth_public_base_url.strip().rstrip("/")
            object.__setattr__(self, "oauth_public_base_url", normalized_base_url)
            parsed = urlparse(normalized_base_url)
            host = (parsed.hostname or "").strip().lower()
            if parsed.username is not None or parsed.password is not None:
                raise ValueError("oauth_public_base_url must not contain credentials")
            if parsed.query or parsed.fragment:
                raise ValueError(
                    "oauth_public_base_url must not contain a query string or fragment"
                )
            if parsed.scheme != "https" and not (
                parsed.scheme == "http" and is_loopback_host(host)
            ):
                raise ValueError(
                    "oauth_public_base_url must use HTTPS for the embedded authorization "
                    "server (loopback HTTP is allowed for local development)"
                )
        if self.startup_scope == "production":
            expected_base = self.oauth_public_base_url.strip().rstrip("/")
            expected_resource = f"{expected_base}/mcp-http"
            expected_jwks = f"{expected_base}/.well-known/jwks.json"
            if not self.oauth_enabled or not self.oauth_as_enabled:
                raise ValueError(
                    "production startup requires both OAuth resource-server and "
                    "authorization-server support"
                )
            if not expected_base.startswith("https://"):
                raise ValueError("production OAuth authority must use an HTTPS origin")
            if self.oauth_resource != expected_resource:
                raise ValueError(
                    "production OAuth resource must exactly match the public /mcp-http URL"
                )
            if self.oauth_issuer != expected_base:
                raise ValueError(
                    "production OAuth issuer must exactly match the public origin"
                )
            if self.oauth_jwks_uri != expected_jwks:
                raise ValueError(
                    "production OAuth JWKS URI must exactly match the public origin"
                )
            if not self.privacy_redact:
                raise ValueError("production startup requires privacy redaction")
            if not self.client_policy_path:
                raise ValueError("production startup requires an immutable client policy")
            if not self.oauth_signing_key_path:
                raise ValueError(
                    "production startup requires an explicit OAuth signing key path"
                )
            if not Path(self.oauth_signing_key_path).is_absolute():
                raise ValueError("production OAuth signing key path must be absolute")
            if self.oauth_as_refresh_retry_grace_s > 0:
                if not self.oauth_refresh_retry_keyring_path:
                    raise ValueError(
                        "production durable refresh retry requires an explicit keyring path"
                    )
                if not Path(self.oauth_refresh_retry_keyring_path).is_absolute():
                    raise ValueError(
                        "production refresh retry keyring path must be absolute"
                    )
            if (
                len(self.client_policy_digest) != 64
                or any(ch not in "0123456789abcdef" for ch in self.client_policy_digest)
            ):
                raise ValueError(
                    "production client policy digest must be a lowercase SHA-256 digest"
                )
        # Single source of truth: resolve the auth mode and enforce bind safety
        # through one path (assert_bind_safe -> resolve_auth_mode). Local import
        # avoids a circular import (menhir.api.oauth imports is_loopback_host).
        assert_bind_safe(self)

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
            enable_cross_encoder_rerank=self.recall_rerank_enabled,
            rerank_top_n=self.recall_rerank_top_n,
            rerank_max_results=self.recall_rerank_max_results,
            ranking_strategy=self.recall_ranking_strategy,
        )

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
            startup_scope=_getenv("MENHIR_STARTUP_SCOPE", default=cls.startup_scope).strip().lower(),
            runtime_mode=_getenv("MENHIR_RUNTIME_MODE", default=cls.runtime_mode).strip().lower(),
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
                "MENHIR_AUTO_MERGE_MODE", _getenv("MENHIR_AUTO_MERGE_MODE", default=cls.auto_merge_mode)
            ),
            auto_delete_mode=_parse_auto_mutation_mode(
                "MENHIR_AUTO_DELETE_MODE", _getenv("MENHIR_AUTO_DELETE_MODE", default=cls.auto_delete_mode)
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
                _getenv("MENHIR_OAUTH_SCOPES_SUPPORTED", default=",".join(cls.oauth_scopes_supported))
            ),
            oauth_read_scopes=parse_csv_env(
                _getenv("MENHIR_OAUTH_READ_SCOPES", default=",".join(cls.oauth_read_scopes))
            ),
            oauth_write_scopes=parse_csv_env(
                _getenv("MENHIR_OAUTH_WRITE_SCOPES", default=",".join(cls.oauth_write_scopes))
            ),
            oauth_admin_scopes=parse_csv_env(
                _getenv("MENHIR_OAUTH_ADMIN_SCOPES", default=",".join(cls.oauth_admin_scopes))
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
                _getenv("MENHIR_OAUTH_ALLOWED_ALGORITHMS", default=",".join(cls.oauth_allowed_algorithms))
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
                _getenv("MENHIR_TRUSTED_PROXY_PEERS", default=",".join(cls.trusted_proxy_peers))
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
