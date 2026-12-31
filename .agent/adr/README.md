# Architecture Decision Records

Menhir architecture decisions and proposals, in sequence:

| ADR | Status | Decision |
|---|---|---|
| [0001](0001-conversation-turn-capture-surface.md) | Accepted target; implementation followed | Capture selective user-authored evidence as `:TurnEvidence`, separate from memory. |
| 0002 | Moved to private `Archolith/menhir-deploy` | Production ingress ownership. |
| [0003](0003-event-fold-view-projection-boundary.md) | Accepted retrospectively | Preserve evidence and derive rebuildable Views through deterministic folds. |
| [0004](0004-single-runtime-owner-and-backend-first-access.md) | Accepted retrospectively; amended 2026-12-18 | `menhir serve` owns the runtime; MCP and REST use the backend contract. Amendment: one scheduler holds a SQLite lease, losing it revokes in-flight Neo4j work, and long passes run as background jobs. |
| [0005](0005-core-enforced-namespace-isolation.md) | Accepted retrospectively | Enforce configured namespace isolation below transport-specific code. |
| [0006](0006-recoverable-sagas-for-cross-store-mutations.md) | Accepted retrospectively | Journal cross-store mutation intent before side effects and reconcile interrupted work. |
| [0007](0007-evidence-gated-default-off-feature-activation.md) | Accepted; amended 2026-12-18 | Activate high-impact features only after evidence and an explicit owner decision. Amendment: benched experiments leave `main` for archive branches and `feature_flags.RETIRED`. |
| [0008](0008-separate-identity-embodiment-and-locator.md) | Accepted retrospectively | Keep semantic identity separate from embodiments, locators, and declarations. |
| [0009](0009-source-bound-admission-authority.md) | Accepted core contract; adoption open | Cap claims by exact source grants and domain-owned authority semantics. |
| [0010](0010-deterministic-canonical-self-identity.md) | Accepted target; activation open | Give each logical namespace one evidence-bound deterministic human identity. |
| [0011](0011-deterministic-versioned-replayable-ingestion.md) | Accepted target; implementation open | Version ingestion stages, preserve compatible work, and require graph migration readiness before release. |
| [0012](0012-store-first-extract-later.md) | Accepted retrospectively | Store the raw episode before any model call; extraction and everything derived from it are downstream and rebuildable. |
| [0013](0013-retire-dont-delete.md) | Accepted; automatic retirement open | Retire old memories (visibility only, reversible); delete only junk and must-not-keep content. |
| [0014](0014-scrub-credentials-at-intake.md) | Accepted | Scrub recognised credentials at intake, before storage, queue, embedding or LLM; redact by default. |
| [0015](0015-human-facts-not-ended-by-non-human-sources.md) | Accepted retrospectively | A non-human source never ends a stored fact first written by a human source; fail closed. |
| [0016](0016-scan-where-the-checkout-lives.md) | Accepted; receive mode default off | Clients scan their checkout and send structure; the server validates and publishes for hosted repositories. |
| [0017](0017-namespaces-organize-not-isolate.md) | Accepted; corrects 0005's framing | A namespace organizes memory and scopes recall; it is not tenancy or an access boundary. |
| [0018](0018-erasure-fences-every-writer.md) | Accepted retrospectively | An erase seals a per-namespace fence that every writer of memory text checks in its own transaction; a lint keeps writers registered. |
| [0019](0019-shared-facts-re-derived-after-erase.md) | Accepted retrospectively; amended 2026-12-21 | Facts other memories support survive an erase, hidden until re-derived from the remaining sources; unknown provenance is reported. Amendment: dependent Views also lose their text (ADR 0028, open). |
| [0020](0020-erasure-keeps-no-copy.md) | Accepted retrospectively; amended 2026-12-21 | The erase record holds ids only; sidecar content is blanked, compacted out of the file and blocked from being written back. Amendment: digests of erased retry keys are kept (ADR 0028, open). |
| [0021](0021-one-logical-default-silo.md) | Accepted; staged, not cut over | The default silo keeps the logical name `default` and moves to one stored spelling, an explicit empty string; public input is unchanged. |
| [0022](0022-neo4j-for-meaning-sqlite-for-operations.md) | Accepted retrospectively | Neo4j holds meaning and the extraction queue; SQLite holds operational history, the scheduler lease and the saga journal. |
| [0023](0023-built-in-oauth-exact-rights-per-client.md) | Accepted retrospectively | One auth mode per request; an opt-in embedded OAuth server; each client gets exact scopes, tier cap and tools from a digest-bound policy. |
| [0024](0024-oracles-observe-wardens-guard-mutators-write.md) | Accepted retrospectively | Oracles score read-only, Wardens admit/flag/attenuate/refuse with the strictest verdict winning, and only the write path changes memory. |
| [0025](0025-view-authority-six-gates.md) | Accepted retrospectively; amended 2026-12-24 and 2026-12-31 | A typed View leads only on a user or trusted foundation. Hiding an older fact, through six provenance-linked gates, was turned off and then deleted. |
| [0026](0026-graphiti-soft-fork-with-native-hooks.md) | Accepted retrospectively; Graphiti 1.x move open | Graphiti changes go natively into the Archolith fork, released and adopted by a pin bump; Menhir never patches `graphiti_core`. |
| [0027](0027-falkordblite-opt-in-embedded-graph-backend.md) | Accepted; parity with Neo4j open | Neo4j stays the default; FalkorDBLite is opt-in on Linux and WSL2, runs through the same seams, and is not forked. |
| [0028](0028-one-write-admission-for-erased-sources.md) | Accepted; extends 0018, amends 0019 and 0020; implementation open | Every writer of text from an erasable source passes one admission, and an erase records retry keys so a late retry cannot restore the text. |
| [0029](0029-score-recall-by-correctness-and-tokens.md) | Accepted; bench reporting open | Report percent correct with memory tokens, and rank recall settings by percent correct minus a fixed price per 1,000 memory tokens. |

ADRs record durable decisions and their tradeoffs. Live operational shape remains in
[`../architecture.md`](../architecture.md), exact graph/storage contracts in
[`../data_models.md`](../data_models.md), and procedures in [`../workflows/`](../workflows/).

When a decision changes, add or correct an ADR explicitly; do not make an old accepted decision
silently mean something different. ADR 0002 is the model for recording a factual correction.
