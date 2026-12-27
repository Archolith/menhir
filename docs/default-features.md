# Turning off a feature that is on by default

Find the feature in the tables below, set its switch, then restart the backend and the stdio bridge.
Use an explicit `false` or `off`: a blank value means the default.

These defaults live in the code. A fresh install and an upgraded one get the same ones, and a
setting you leave out takes the default of the version you are running. See
[configuration across upgrades](post-install.md#configuration-across-upgrades-and-opt-outs).

Turning a feature off stops its work. It does not undo what the feature already wrote, and it is not
a database rollback. To go back to an earlier state of the data, restore a backup.

## Features with a switch

### Answers built from what you said

These read stored user statements in the background and call the chat model.
[Personal-memory readiness](personal-memory-readiness.md) says when their results appear.

| Feature | Turn it off with | What happens to data it already wrote | Known gaps |
|---|---|---|---|
| Current values ("scalar state"): keeps the latest value you stated and lets it lead recall | `MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED=false` | Stored values stay, but recall no longer treats them as current, and value history is hidden. Counting stops too. Turned back on, it reads what was captured in the meantime. | Does nothing without user statements (see [below](#why-a-feature-can-be-on-and-do-nothing)). [Source checks](personal-memory-readiness.md#known-limitation-source-grounding-by-scalar-kind) are English patterns; values stored before 0.3.1 are not rechecked. |
| Value history: earlier values of the same thing, for "what was it before" | `MENHIR_PERSONAL_MEMORY_SCALAR_HISTORY_ENABLED=false` | Stored history stays and is hidden from recall. Current values are not affected. | Advises only: it never replaces the current value. Needs current values on. |
| Counting: how many times you said something happened | `MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED=false` | Stored counts stay and are hidden from recall. | Does nothing without user statements. Some ordinary sentences about an event are still not counted ([#1772](https://github.com/Archolith/menhir/issues/1772)). |
| Approximate values: keeps "about 400,000" as a claim shown beside the current value | `MENHIR_PERSONAL_MEMORY_SCALAR_APPROXIMATE_ENABLED=false` | Only new ones stop. **Approximate values already stored are still shown.** | Never becomes the current value. |

### Who and when, decided as a memory is stored

| Feature | Turn it off with | What happens to data it already wrote | Known gaps |
|---|---|---|---|
| One identity for you ("canonical self"): facts from your own words attach to a single user entity | `MENHIR_CANONICAL_SELF_BINDING_MODE=off` | The entity and its facts stay. New memories can create ordinary "user" entities beside it. | The model decides who a sentence is about and can be wrong. "user" entities made before this was on are not merged into it. Read [rollback asymmetry](../.agent/workflows/canonical-self-migration-runbook.md) before rolling back a graph that was consolidated. |
| Separate identity for what agents say about you ("inferred self") | `MENHIR_INFERRED_SELF_MODE=off` | The entity and its facts stay, but recall stops treating them as being about you. New agent-written facts go to an ordinary "user" entity ([#343](https://github.com/Archolith/menhir/issues/343)). | Facts here come from agents, not from your words; recall labels them so. |
| Dates from wording such as "last Tuesday" ("anchored time") | `MENHIR_ANCHORED_TIME_RESOLVER=false` | Dates already written stay. A fact whose own end date has passed is labelled `expired_world` instead of `ended`. | Runs on user statements that contain a time expression, and calls the chat model as each one is stored. |

### Recall

These change only how results are ordered or shown. They write nothing to the graph.

| Feature | Turn it off with | What changes | Known gaps |
|---|---|---|---|
| Reranking with a small local model | `MENHIR_RECALL_RERANK_ENABLED=false` | Recall goes back to its built-in ordering, and the default limit of 7 results no longer applies. The downloaded model stays in the Hugging Face cache. | Until the first download finishes, or if the model cannot load, recall uses the built-in ordering. |
| Labels on a value that has changed since | `MENHIR_RECALL_CHANGE_LABELS_ENABLED=false` | Recall no longer says that a stated value was later replaced. | |
| Showing an identical statement once | `MENHIR_PERSONAL_MEMORY_OBSERVATION_DEDUP_ENABLED=false` | Repeated statements each appear. | Matches identical text only. |

### Code structure

| Feature | Turn it off with | What happens to data it already wrote | Known gaps |
|---|---|---|---|
| Filling in the functions of a very large repository in the background | `MENHIR_STRUCTURE_FILL_ENABLED=false` | Functions already filled in stay until you name folders again with `ingest_project`, which then keeps only those. | Takes time, memory and disk. See [very large repositories](post-install.md#6-give-agents-the-operating-contract). |

## Features without a switch

These are always on. Setting one of their old variables to `false` does nothing except log a warning at
startup.

| Feature | What you can do instead | Known gaps |
|---|---|---|
| Original messages listed next to ranked results (`source_memories`) | Pass `source_memory_limit=0` to `recall_memories` to leave them out of one call. | A long message is cut at 2000 characters. |
| Scope and conflict checks on ranked results ("Warden gate", "contradiction interrupt") | Nothing | They cover ranked results only, not `source_memories` or memories still being processed. |
| Reading time words in a question ("intent lens") and the built-in ordering ("Oracle ranking") | Nothing | With reranking on, the reranker sets the final order; the built-in ordering applies when it is off or unavailable. Whether they help questions about old versus current facts is not measured ([#345](https://github.com/Archolith/menhir/issues/345)). |
| Current values leading recall ("scalar authority") | Turn off current values. | Same as current values. |
| Agreement: 2 of 3 model readings must match before a value is stored | See [agreement settings](agreement-settings.md). | Agreement shows the model is consistent, not that it is right. |

## Why a feature can be on and do nothing

Current values, value history, approximate values and counting learn only from statements recorded as the
user's own. There are two sources: the
[turn-capture hook](post-install.md#recall-and-checkpoint-hooks), which setup offers and which is off
unless you accept it, and agents that pass `user_statement` to `add_memory`. With neither, these features
are on, produce nothing, and recall returns ordinary memories. Reporting that difference directly is
planned in [#1136](https://github.com/Archolith/menhir/issues/1136).

How much each default improves answers by itself has not been measured
([#1137](https://github.com/Archolith/menhir/issues/1137)). What was run is in
[release evidence](release-evidence.md).

Features that ship switched off, and the decision behind each default, are in the
[activation ledger](../.agent/default-off-features.md).
