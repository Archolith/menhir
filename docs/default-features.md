# Turning off a feature that is on by default

Find the feature in the tables below, set its switch, then restart the backend and the stdio bridge.
Use the exact value shown: for almost every switch a blank value means the default.

This page covers memory, recall and code-structure features.
[Other switches that are on](#other-switches-that-are-on) lists the rest, briefly.

These defaults live in the code. A fresh install and an upgraded one get the same ones, and a
setting you leave out takes the default of the version you are running. See
[configuration across upgrades](post-install.md#configuration-across-upgrades-and-opt-outs).

Turning a feature off stops its work. It does not undo what the feature already wrote, and it is not
a database rollback. To go back to an earlier state of the data, restore a backup.

## Features with a switch

### Answers built from what you said

These read stored user statements in the background. Current values and counting call the chat model;
value history does not.
[Personal-memory readiness](personal-memory-readiness.md) says when their results appear.

| Feature | Turn it off with | What happens to data it already wrote | Known gaps |
|---|---|---|---|
| Current values ("scalar state"): keeps the latest value you stated and can put it first in recall | `MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED=false` | Stored values stay in the database, but recall no longer shows them or their history. Counting stops too. Turned back on, it reads what was captured in the meantime. | Does nothing without user statements, and only captured messages can put a value first (see [below](#why-a-feature-can-be-on-and-do-nothing)). [Source checks](personal-memory-readiness.md#known-limitation-source-grounding-by-scalar-kind) are English patterns; values stored before 0.3.1 are not rechecked. |
| Value history: earlier values of the same thing, for "what was it before" | `MENHIR_PERSONAL_MEMORY_SCALAR_HISTORY_ENABLED=false` | Stored history stays and is hidden from recall. Current values are not affected. | Advises only: it never replaces the current value. Needs current values on. |
| Counting: how many times you said something happened | `MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED=false` | Totals disappear from recall. While current values are on, background passes then remove the stored totals. Numbers you stated yourself are not affected. The counted events stay stored, and turning counting back on rebuilds the totals. | Does nothing without user statements. A total is a lower bound and never leads recall. The first time it is on, and after an update to how it reads, it goes through stored statements again, which costs model calls. Some ordinary sentences about an event are still not counted ([#1772](https://github.com/Archolith/menhir/issues/1772)). |
| Approximate values: keeps "about 400,000" as a claim shown beside the current value | `MENHIR_PERSONAL_MEMORY_SCALAR_APPROXIMATE_ENABLED=false` | Only new ones stop. **Approximate values already stored are still shown.** | Never becomes the current value. |

### Who and when, decided as a memory is stored

| Feature | Turn it off with | What happens to data it already wrote | Known gaps |
|---|---|---|---|
| One identity for you ("canonical self"): facts from your captured messages attach to a single user entity | `MENHIR_CANONICAL_SELF_BINDING_MODE=off` | The entity and its facts stay. New memories can create ordinary "user" entities beside it. | Needs captured messages that are linked to a saved memory, and the hook setup offers does not make that link (see [below](#why-a-feature-can-be-on-and-do-nothing)). The model decides who a sentence is about and can be wrong. "user" entities made before this was on are not merged into it, and Menhir ships no migration that merges them. |
| Separate identity for what agents say about you ("inferred self") | `MENHIR_INFERRED_SELF_MODE=off` | The entity and its facts stay, but recall stops treating them as being about you. New agent-written facts go to an ordinary "user" entity ([#343](https://github.com/Archolith/menhir/issues/343)). | Facts here were written or passed on by agents, including your words sent as `user_statement`; recall labels them so. |
| Dates from wording such as "last Tuesday" ("anchored time") | `MENHIR_ANCHORED_TIME_RESOLVER=false` | Dates already written stay. A fact whose own end date has passed is labelled `expired_world` instead of `ended`. | Runs on user statements that contain a time expression, and calls the chat model as each one is stored. |

### Recall

These change only how results are ordered or shown. They write nothing to the graph.

| Feature | Turn it off with | What changes | Known gaps |
|---|---|---|---|
| Reranking with a small local model | `MENHIR_RECALL_RERANK_ENABLED=false` | Recall goes back to its built-in ordering, and the default limit of 7 results no longer applies. The downloaded model stays in the Hugging Face cache. | The first start downloads about 92 MB; `MENHIR_RECALL_RERANK_AUTO_DOWNLOAD=false` prevents that. Until it finishes, or if it fails, recall uses the built-in ordering. If you set `MENHIR_RECALL_RERANK_MODEL_DIR` and that model cannot load, the backend does not start. When even the best reranked result scores very low, recall adds a "No strong match" note and removes nothing; a stated value that leads the answer keeps the note away. |
| Labels on a value that has changed since | `MENHIR_RECALL_CHANGE_LABELS_ENABLED=false` | Recall no longer says that a stated value was later replaced, and replaced facts are left out unless you call `recall_memories` with `include_invalidated=true`. | Some changes are missed when the wording is unusual. Its effect on answers has not been measured. |
| Showing a value you stated several times once | `MENHIR_PERSONAL_MEMORY_OBSERVATION_DEDUP_ENABLED=false` | Each repeat appears. | Covers stated values only, and only when the text is identical. |

### Code structure

| Feature | Turn it off with | What happens to data it already wrote | Known gaps |
|---|---|---|---|
| Filling in the functions of a very large repository in the background | `MENHIR_STRUCTURE_FILL_ENABLED=false` | Functions already filled in stay until you name folders again with `ingest_project`, which then keeps only those. | Needs `MENHIR_STRUCTURE_WATCHER_ENABLED`, which is on. Takes time, memory and disk. See [very large repositories](post-install.md#6-give-agents-the-operating-contract). |

## Features without a switch

These are always on. Setting one of their old variables to `false` does nothing except log a warning at
startup.

| Feature | What you can do instead | Known gaps |
|---|---|---|
| Original messages listed next to ranked results (`source_memories`) | Pass `source_memory_limit=0` to `recall_memories` to leave them out of one call. | A long message is cut at 2000 characters (`MENHIR_FRONTIER_SOURCE_MEMORY_MAX_CHARS`), or 1000 in compact recall. |
| Scope and conflict checks on ranked results ("Warden gate", "contradiction interrupt") | Nothing | They cover ranked results only, not `source_memories`. |
| Reading time words in a question ("intent lens") and the built-in ordering ("Oracle ranking") | Nothing | With reranking on, the reranker sets the final order; the built-in ordering applies when it is off or unavailable (`MENHIR_RECALL_RANKING_STRATEGY` changes that). Whether they help questions about old versus current facts is not measured ([#345](https://github.com/Archolith/menhir/issues/345)). |
| Current values leading recall ("scalar authority") | Turn off current values. | Same as current values. |
| A message saved with `role="assistant"` is kept as written (apart from redacted credentials) but not turned into facts | Save the point as an ordinary memory, without that role | Menhir does not record the assistant's replies by itself. |
| Agreement: by default, 2 of 3 model readings must match before a value is stored | See [agreement settings](agreement-settings.md). | Agreement shows the model is consistent, not that it is right. |

## Other switches that are on

| Turn it off with | Default | What it does |
|---|---|---|
| `MENHIR_SECRET_POLICY=off` | `redact` | Replaces recognised credentials in memory text. Off stores them as given and returns them in recall; `get_entity_profile` still redacts them. See [privacy settings](your-data.md#privacy-settings). |
| `MENHIR_AUTO_MERGE_MODE=off` | `propose` | Records a proposal to merge two memories; merges nothing. A blank or `false` value is refused at startup. |
| `MENHIR_ARTIFACT_RECONCILE_MODE=off` | `audit` | Reports where tracked documents and their records differ; changes nothing. `false` does not turn it off. |
| `MENHIR_STRUCTURE_WATCHER_ENABLED=false` | `true` | Keeps the code index current. Off also stops the background fill. |
| `MENHIR_EXPERIENCE_COUNTER_ENABLED=false` | `true` | Runs the background experience counters. |
| `MENHIR_RECORD_DETAILED_REVISIONS=false` | `true` | Records the first revision of each entity taken from a memory. Later revisions are recorded either way. |

## Why a feature can be on and do nothing

Current values, value history, approximate values and counting learn only from statements recorded as the
user's own. There are two kinds:

- **Captured messages.** A turn-capture hook or plugin records what you type (Claude Code, Codex, OpenCode), or
  a client sends it to `POST /api/turn-evidence`. Setup offers the
  [Claude Code hook](post-install.md#recall-and-checkpoint-hooks); it is off unless you accept it. Only captured
  messages, or a candidate an operator approves, can put a value first in recall. The hook keeps a message only when it contains a number, a date or
  certain phrases, so some statements are never captured.
  - **Some things need the message linked to a saved memory.** Values about you ("I have 25 postcards") do not.
    Facts on your one identity do. So do values about anyone or anything else, unless Menhir already knows it by
    that exact name. Setup's hook does not make the link. The separate
    [capture and memory-admission scripts](../scripts/hooks/README.md) do, when the message and the memory are
    in the same namespace. Both use the default one unless you configure another. When Menhir
    refuses a link, the admission script records it in its failure log.
  - **Menhir trusts the client.** Any program that can write to Menhir can send a message marked as yours. With
    no key set, the default on a local install, that is any program on this computer.
- **Words an agent passes on** as `user_statement` when it saves a memory. Values from these are shown as
  advice next to ordinary results and never lead.

With neither, these features are on, produce nothing, and recall returns ordinary memories. Reporting that difference directly is
planned in [#1136](https://github.com/Archolith/menhir/issues/1136).

How much each default improves answers by itself has not been measured
([#1137](https://github.com/Archolith/menhir/issues/1137)). What was run is in
[release evidence](release-evidence.md).

Features that ship switched off, and the decision behind each default, are in the
[activation ledger](../.agent/default-off-features.md).

**Last checked:** 2026-12-26, by reading the code at `6742bc3b4`.
