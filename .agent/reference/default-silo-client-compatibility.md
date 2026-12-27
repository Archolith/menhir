---
artifact_schema: 1
artifact_uuid: 7837e610-1aba-473c-9db9-3774bd7854f8
artifact_type: investigation
artifact_status: COMPLETE
---

# Default silo: what clients actually send

Snapshot: Menhir `0ff704235daec227f406c5542c0825932b958360` (2026-12-17).
This is sender-side evidence for the default-silo plan's Stage 1 scope and policy gate, not a new
request contract or a rollout approval. [#1400](https://github.com/Archolith/menhir/pull/1400)
separately covers server-side pin and transport behavior; this inventory does
not depend on its changes.

## Observed senders

“Absent” means the key was not serialized; `null` and `""` are wire values.
A query parameter can be absent or empty; it cannot encode JSON null. Tests use
synthetic inputs and recording transports; “verified” below describes sender
behavior, not graph selection or deployment usage.

| Client / entry point | Omitted or unset | Empty and explicit scope | Evidence |
| --- | --- | --- | --- |
| **Published** [`archolith-menhir-client==0.1.0`](https://pypi.org/project/archolith-menhir-client/0.1.0/) and current in-tree Python SDK | An omitted namespace and Python `None` both remove the key. | Explicit empty and whitespace-only values survive, as do literal `default` and case-sensitive named values. These calls go to the internal backend, not the named REST endpoints. | Verified against the published wheel for `recall`, `recall_history`, `recall_timeline`, `build_context` and `get_scalar_view_items`; see artifact receipt below. Current [SDK source](../../client/src/menhir_client/_client.py) and [tests](../../client/tests/test_client.py) are separate evidence. |
| Bundled stdio-to-HTTP [`BackendClient`](../../src/menhir/core/backend_client_ops_recall.py) | Its recall/history/timeline and scalar drill-down delegates put their default `None` into JSON as null; they do not omit the key. | An explicitly supplied `""` is forwarded by these delegates. This is the client boundary; a particular MCP tool can already have collapsed empty to `None` before it calls the delegate. | Source trace from delegates through [`_request`](../../src/menhir/core/backend_client.py); see #1400 for a recording test on the bundled client. |
| Official Python MCP SDK, hand-supplied args | A missing `namespace` key stays absent at the SDK/JSON-RPC boundary. | A supplied empty, whitespace-only, alias or named string stays present. The actual `recall_memories` schema advertises optional **string** with default `""`. A sender that materializes that schema default sends the same JSON as one intentionally choosing empty. | Verified with SDK 1.28.1, the registered Menhir tool schema, and a recording MCP server over memory streams. Default materialization was a simulated caller, not an observed deployed generator. |
| [Claude Code hook](../../src/menhir/cli/hook.py) via [`BackendContextBuilder`](../../src/menhir/cli/_backend_context.py) | No `--workspace` or an empty one: unpinned flagged lookup omits namespace; TODO, temporal, and context calls send null. | A named workspace goes into TODO, temporal, and context scope; unpinned flagged lookup sends the workspace separately and still omits namespace. A configured `default` pin supplies literal `default` to all four while leaving the flagged workspace intact. | Verified through the actual CLI command with captured internal-backend HTTP requests; the in-process hook path has no JSON serialization. |
| [Hermes memory provider](../../integrations/hermes/menhir/__init__.py) | Automatic `/api/context` and manual `/api/recall` omit namespace; the provider has no read namespace input here. | An approved `/api/memory` write supplies the configured nonblank write namespace. Do not infer a read pin from this write setting. | [Existing loopback sender test](../../tests/test_hermes_memory_provider_http.py) with a temporary synthetic profile; provider-internal context caching is keyed by session and query, not a selectable storage scope. |
| [Archolith Bench HTTP client](https://github.com/Archolith/archolith-bench/blob/d100f6d19d41600dc70669df6d67aae57dc7a635/archolith_bench/clients/menhir_client.py#L858) | The helper generates nonempty named groups. Flagged bootstrap omits namespace and sends workspace as a separate query parameter. | `recall` and `recall_raw` require the group and put it in the REST body; bootstrap context requires its namespace in the body; scalar drill-down puts it in the query, including an explicitly empty parameter. | Verified against that checked-in revision with an HTTP recording transport, including generated named, explicit empty, whitespace, alias and mixed case. No benchmark jobs or teardown ran. |
| [Claude Code, Codex and OpenCode TurnEvidence producers](../../scripts/hooks/menhir_turn_evidence_common.py) | A missing or blank `MENHIR_TURN_NAMESPACE` sends JSON null; the working directory is never used. | The shared producer always includes `namespace` in its `/api/turn-evidence` JSON body. Nonblank overrides are trimmed; no omitted or blank namespace is generated. `MENHIR_CLIENT_NAME`, when set, is sent as `x-menhir-client-name`, so a server pin overrides both (client-token and OAuth servers take the name from the credential instead). | Source trace of the common producer and synthetic [Codex](../../tests/test_codex_turn_evidence.py) and [OpenCode](../../tests/test_opencode_turn_evidence.py) hook tests. This is separate from the CLI context hook and does not describe the hosts’ MCP clients. |
| [Explorer Recall Lab UI](../../src/menhir/explorer/static/recall-lab.js) | The textbox starts blank; whitespace is trimmed and sent as JSON null. | Typing literal `default` sends `default`. The [lab request model](../../src/menhir/explorer/recall_lab.py) independently normalizes empty/whitespace to `None`. | Source trace only; no browser or deployed lab service exercised. |

Since [#1428](https://github.com/Archolith/menhir/pull/1428), an unpinned server answers
`POST /api/bootstrap/context` with 409 when `namespace` is set only in the body and the
`X-Menhir-Namespace` header (or server pin) used for `GET /api/bootstrap/flagged` differs. The Bench
revision above sends the namespace only in the body, so its bootstrap-hygiene run needs to send the
matching header on both calls.

## Generated and external clients

- The named REST OpenAPI components tested for recall, context, and timeline
  describe optional, nullable strings with no empty-string default. Raw internal
  dispatch uses an operation name plus a generic JSON object, not a generated
  per-operation namespace model. [Server wiring](../../src/menhir/api/server.py)
  exposes OpenAPI on non-production surfaces, not the production surface.
- The tracked repository has one hand-maintained standalone client package and
  its own release workflow. No published first-party OpenAPI-generated SDK or
  checked-in OpenAPI generator was found in Menhir's package/release files or
  repository scan. This is not a claim about tooling used downstream.
- The [public MCP setup examples](../../README.md) describe connecting a client,
  not what Claude Code, Codex, ChatGPT connectors, other MCP hosts, or generated
  wrappers actually send for an unused argument. Their deployments, versions,
  cached tool catalogs, external scripts, and older or modified packages are
  unverified. No private profiles, production traffic or credentials were read.

- The empty default is not exclusive to recall: the [MCP delete_memory signature](../../src/menhir/mcp/tools/ingest/delete_memory.py) also defaults its namespace
  to empty. This is source evidence only; no destructive operation was invoked.
  Do not generalize read-side policy to these tools.

## Recommendation and decision gate

**Keep legacy wire behavior; keep `default` the explicit, portable client
spelling.** Canonical empty *storage* is independent of public empty-input
semantics. Leave omitted, null, empty, pin and header precedence alone on
existing routes/tools. This is a recommendation for the owner to rule on: it
would defer the plan’s public-input rule to accept explicitly supplied empty
or whitespace as default. The physical storage change itself does not require
changing what existing clients mean with empty input. A default declared in an
MCP schema and an intentionally supplied blank can become identical requests;
this inventory does not establish that a deployed generator does so.

If accepting an explicit blank at the public boundary is required, choose an
**opt-in, read-only versioned contract** (or a separate explicit scope field),
not an in-place flip of an optional string. Capture presence before SDK/schema
defaulting, keep old clients on the old path, and leave delete targets, pin
authorization and config syntax untouched. The opt-in must be explicit at the protocol boundary; presence can only be
trusted if wrappers preserve it. For example, a dedicated scope field can
represent default without depending on blank-string intent.

Before activating any new public blank-input semantics, collect representative, synthetic serialization
receipts for the supported external hosts/generators and older client versions;
compare omitted, null, blank, alias and named values through the adapter and
query binding. Check pinned/unpinned authorization independently. Keep a
logical scope key independent of physical aliases, and verify cache invalidation,
receipts and already-issued cursors across old/new versions. No production
observation, migration or contract change is authorized by this note.

## Reproduce locally

Run [the client wire tests](../../tests/test_namespace_client_compatibility.py)
and [the standalone SDK tests](../../client/tests/test_client.py). These do not
download historical artifacts.

For the published artifact and Bench checks, obtain
[`archolith_menhir_client-0.1.0-py3-none-any.whl`](https://pypi.org/project/archolith-menhir-client/0.1.0/#files)
and a local Archolith Bench repository containing the pinned commit. With
Python 3.12+, Git and HTTPX installed, run:

```text
python scripts/probe_namespace_client_artifacts.py --wheel <wheel-file> --bench-repo <bench-repo>
```

The probe checks both content hashes, loads the wheel directly (not the in-tree
SDK), obtains the exact Bench file with local `git show`, and uses only mock HTTP
transports. No sockets, services, graph data or credentials are required.

The wheel’s SHA-256 is
`d6b32d1f598613c1674826e46a5086ce1f41640dfb218531fb54a87f0b48b6cb`.
[PyPI’s publish-attestation receipt](https://pypi.org/integrity/archolith-menhir-client/0.1.0/archolith_menhir_client-0.1.0-py3-none-any.whl/provenance)
identifies `Archolith/menhir`’s `publish-client.yml` workflow and its in-toto
subject matches that hash. Separately, the release tag `client-v0.1.0` resolves
to `9c9f7a5e415f923657e447d18d21ac6b6d7217f7`. A matching hash alone does not
validate the signature or prove a reproducible build from the tag.
