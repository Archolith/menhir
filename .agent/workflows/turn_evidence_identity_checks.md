---
description: Historical TurnEvidence key compatibility checks before the default-silo cutover
---

# TurnEvidence historical identity checks

- `python -m pytest -q tests/test_turn_evidence_historical_identity.py`
  checks byte-exact synthetic values for both repository entry points. The
  writer is intercepted before any graph statement, so this checks the key,
  operation ID, intended stamp and fence bindings and the fake receipt.
- `python -m pytest -q tests/domain/test_turn_evidence_historical_namespace_seeds.py`
  checks only in-memory seed candidates. It does not derive a key or call a writer.

Neither test exercises backend matching, existing records, concurrency or
erasure.

## Current contract

The [Neo4j writer](../../src/menhir/infrastructure/turn_evidence_repository_record.py)
and [Falkor writer](../../src/menhir/infrastructure/falkor_backend/turn_evidence.py)
hash the raw namespace argument for identity, separately from the stored stamp
and logical fence. At this boundary today:

| Input | Bytes of the namespace seed | Stamp bound on create | Logical fence |
| --- | --- | --- | --- |
| Omitted or null | Empty bytes | `default` | `default` |
| Explicit empty | Empty bytes | Empty string | `default` |
| Literal `default` | `default` | `default` | `default` |
| Ordinary named input | Original bytes | Original string | Logical name |

Do not generalize this table to endpoint validation. In particular, whitespace
that reaches this lower-level writer is not trimmed for the hash or stamp,
even when the fence normalizer resolves it to the logical default.

- These are the **namespace-scoped** key formats introduced in `349a2007`.
  The later #170 change (`aa9081ac`) stamped an unnamed write as `default`
  without changing the key seed; a missing stamp on an older row does not
  imply another seed. The initial public tree (`7274cccb`) used a four-field
  derived digest and passed a supplied key through directly. These tests do
  not cover that earlier format or establish that such rows exist in a target
  store. Treat unknown format as unknown, not an extra candidate.
- The derived digest uses SHA-256 over source kind, session ID, working
  directory, prompt identity and raw namespace, with a NUL after each field
  encoded as UTF-8 with replacement. Omitted source kind defaults to
  `unknown`; absent session ID and working directory contribute empty fields.
  A nonblank trimmed prompt ID wins; otherwise the writer's full trimmed and
  scrubbed text is used before the 8,000-character storage cap. Separate prompt
  IDs keep identical text distinct. The content fingerprint is not the turn key.
- A nonempty caller-supplied key takes the other path: hash the raw namespace
  bytes, a NUL and the original supplied key encoded the same way, with no
  trailing NUL or trimming of the key. Omitted, null and empty keys take the
  derived path. The operation ID is `turn-evidence:<digest>`.
  Do not pass an already-scoped stored key back as though it were the original
  caller-supplied key.
- The [shared writer](../../src/menhir/infrastructure/base/graph_writes.py)
  matches on the persisted `turn_key`. The match returns the existing
  `turn_id` and receive time. The writer can backfill missing occurrence
  time without changing identity and does not restamp a matched row. The
  snapshot/replay writers that copy stored properties by `turn_id` bypass
  this live-write key derivation and are outside this proof. Both schema
  definitions require `turn_key` uniqueness; in Neo4j, `turn_id` has a
  lookup index, not a uniqueness constraint. Confirm stable IDs independently
  during a restore or migration, rather than relying on key uniqueness.

## Before Stage 2 can reuse a historical key

1. Inventory which requests carried a stable prompt ID, used the text
   fallback, or carried a supplied key. Opaque hashes, a stored text preview,
   the content fingerprint and the current namespace stamp do not establish
   the original seed. Do not treat unknown request provenance as omission.
2. The [pure namespace-seed builder](../../src/menhir/domain/namespace.py)
   has no runtime consumers. It does not verify provenance: a future caller
   must supply a verified concrete logical silo, original repository namespace
   argument and key-format cohort. A verified null repository argument means an
   observed omission or null, not that the argument was lost. For logical
   default with an input of null, `""` or `"default"`, it returns the
   unordered set of exact historical seed strings `""` and `"default"`.
   For an exact named silo in the existing alphanumeric/dash/underscore
   namespace grammar, it returns only the matching original namespace. It
   accepts plain strings without padding, case-folding or value coercion.
   Missing proof returns `UNVERIFIED`; pre-scoping format, malformed or
   mismatched values and padded/whitespace-only arguments return `UNSUPPORTED`.
   Neither result contains candidates. This does not change how a current
   writer handles inputs, how keys are hashed, or how any scope is resolved.
   The separate historical strings do not depend on live membership, read
   aliases, locks or the proposed writer stamp.
3. Require a verified existing identity and all durable references before
   reuse. A candidate set is not a lookup or replay policy: it cannot select
   a match or a key for a new record. Missing provenance, multiple
   candidate matches, erased history and concurrent alias retries need
   separate cutover evidence and review. These offline vectors do not select
   a winner, establish a new seed for new records, or authorize a production
   writer, lock or physical stamp change.

Existing relative idempotency, prompt-ID, named-scope and caller-supplied
checks are in [test_turn_evidence.py](../../tests/test_turn_evidence.py).
The new tests pin bytes and the write boundary; they do not replace those
checks or the later disposable-backend gate.
