## 2026-12-24 - Feature: recall says when a stated value has changed since (#1672)

- `recall_memories`, `recall_context_memories`, `/api/recall` and `build_context` label a memory or source message whose text states a value that a later message changed: `user's rare coins owned: 20 on 1 Jan 2026, later 37 on 1 Feb`. At most three changes per recall are labelled, the ones closest to the question. The label says what was stated when, never that a memory is wrong. A question about a past date (`as_of`) gets no label.
- New output fields, present only when a value changed: `changed_values` on a result and on a source memory (sentences in the MCP tools, objects over REST), and `later_value` on a temporal fact.
- Up to two replaced facts per memory are now shown by default, marked `superseded_belief`, in the fact slots that current facts leave free. Before, they needed `include_invalidated=true`, which still adds the rest. Within a memory, the lines and facts that still hold come first.
- With a small token budget, `build_context` drops label text before anything else, so no memory, source message or note that fitted before is left out.
- A current fact on the inferred self is no longer dropped as a duplicate of a replaced fact on the anchored self.
- `MENHIR_RECALL_CHANGE_LABELS_ENABLED` (default true) turns all of this off and returns the output from before.
- `src/menhir/infrastructure/typed_assertion_change_reads.py`: the new read behind the labels (`GraphBackend.changed_values`, Neo4j and FalkorDB). It starts from the few messages behind the returned text, not from every message that mentions a memory.
- Agent-facing text: the `recall_memories` argument text describes the new fields, and one word of the server instructions changed. Connected clients see this only after they reconnect.
