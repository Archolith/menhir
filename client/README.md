# archolith-menhir-client

A small async Python client for a running [Menhir](https://github.com/Archolith/menhir) server.
It depends only on `httpx` and imports nothing from Menhir, so an application, bench harness or
agent can call Menhir without installing the server and its graph stack.

```bash
pip install archolith-menhir-client
```

```python
from menhir_client import MenhirClient

async with MenhirClient("http://127.0.0.1:8100", api_key="...") as menhir:
    await menhir.add_memory("Chose Postgres over SQLite for the job queue: we need row locks.",
                            namespace="my-project")
    hits = await menhir.recall("why Postgres for the queue?", namespace="my-project")
    context = await menhir.build_context("job queue design", namespace="my-project", max_tokens=1500)
    todo = await menhir.add_todo("Add a lock-timeout test", namespace="my-project")
```

## What it covers

The client covers the recall, read, write and todo operations of Menhir's `core` tool profile,
the set an everyday agent needs:

| Area | Methods |
| --- | --- |
| Recall and context | `recall`, `recall_history`, `recall_timeline`, `build_context`, `get_scalar_view_items` |
| Reads | `read_flagged_memories`, `get_memory`, `get_receipts`, `query_structure` |
| Writes | `add_memory` |
| Todos | `add_todo`, `list_todos`, `get_todo`, `close_todo`, `close_stale_todos` |

Three `core` tools are not in the client: `recall_context_memories` and `get_client_context`,
which compose several calls inside the MCP server, and `get_beacon_evidence`. Curation, operator
and admin tools (conflict review, deletion, scheduler control, ingest) are not in it either. Use
the MCP server or the `menhir` CLI for those.

`recall` matches the `recall_memories` tool: it includes this session's own memories that are
not promoted yet, once they are processed. A memory just written with `add_memory` appears
after it is processed; until then the `note` field says how many are still waiting. Pass
`include_session=False` for promoted knowledge only. Other defaults match the MCP tools too,
except `recall`'s `limit`, which defaults to the server's.

Every method returns the server's JSON as plain dicts and lists, unformatted (for example,
`read_flagged_memories` returns the raw rows). Any failure raises `MenhirError`:

- `status_code` is the HTTP status, or `None` for a network error or a reply that is not JSON.
- `detail` says why; `code` and `request_id` are set when the server sent them.
- A redirect is an error too, not followed: a redirected POST loses its body. Point `base_url`
  at the address the server redirects to.
- `add_memory` raises with `code="write_failed"` when the server answers that the write failed.

## Authentication and identity

- `api_key` is sent as a bearer token. Reads need a `readonly` key or better; `add_memory` and
  the todo writes need an `agent` key. No method needs an operator key.
- With one of the server's static API keys, `client_name`, `client_id`, `user_id` and the
  session id are sent as Menhir's identity headers and the server uses them. Each client
  instance has one session id, generated unless you pass `session_id`.
- With a per-client token or OAuth, the server ignores those headers and uses the identity it
  registered for the token. Recall then filters session memories by the server's session id,
  not the one `add_memory` sends, so a just-written memory may not be found until it is promoted.
- **Client restrictions.** A server can pin a client name to a namespace or give it a tool
  allowlist. Once a deployment configures any of these, a static-key caller must send a
  `client_name` the server knows, or every request is refused (403, `unknown_client`).
  - For a pinned client the pin wins over the `namespace` argument, and three methods that are
    not scoped to a namespace are refused (403): `get_receipts`, `close_todo` and
    `query_structure`.
  - A client with a tool allowlist is refused every method here, because the backend endpoint
    cannot apply a tool allowlist. Use the MCP endpoint for such a client.

## Compatibility

- **0.x is experimental.** Method names and arguments may change between minor versions until
  1.0. Pin a minor version (`archolith-menhir-client~=0.1.0`).
- The client calls Menhir's internal backend endpoint (`/api/internal/backend/{operation}`).
  `menhir_client.CLIENT_OPERATIONS` lists the operation each method calls.
- Menhir's own test suite checks this client against the server on every change: each operation
  must exist, accept every argument name the client sends, and receive every argument it
  requires; the sample `query_structure` params must match that query's arguments. It checks
  names, not value types or the shape of responses. A server change that renames or removes
  something the client uses fails Menhir's CI before release.
- The client has its own version and is released on its own `client-vX.Y.Z` tags, from the
  same repository as the server. Each client release is tested against the server code at the
  commit it is tagged from; the GitHub release for that tag names the commit.
- Use a client release with a Menhir release made from the same commit or later, within 0.x.
  Calling an operation the server does not have raises `MenhirError`.

## Development

```bash
pip install -e ./client pytest pytest-asyncio
pytest client/tests
```

The cross-check against the server lives in Menhir's `tests/test_menhir_client_contract.py`.
