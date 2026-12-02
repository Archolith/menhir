# archolith-menhir-client

A small async Python client for a running [Menhir](https://github.com/Archolith/menhir) server.
It depends only on `httpx` and imports nothing from Menhir, so an application, bench harness or
agent can call Menhir without installing the server and its graph stack.

```bash
pip install archolith-menhir-client   # once released; until then: pip install ./client
```

```python
from menhir_client import MenhirClient

async with MenhirClient("http://127.0.0.1:8100", api_key="...", client_name="my-agent") as menhir:
    await menhir.add_memory("Chose Postgres over SQLite for the job queue: we need row locks.",
                            namespace="my-project")
    hits = await menhir.recall("why Postgres for the queue?", namespace="my-project")
    context = await menhir.build_context("job queue design", namespace="my-project", max_tokens=1500)
    todo = await menhir.add_todo("Add a lock-timeout test", namespace="my-project")
```

## What it covers

The client covers the operations behind Menhir's `core` tool profile, the set an everyday agent
needs:

| Area | Methods |
| --- | --- |
| Recall and context | `recall`, `recall_history`, `recall_timeline`, `build_context`, `get_scalar_view_items` |
| Reads | `read_flagged_memories`, `get_memory`, `get_receipts`, `query_structure` |
| Writes | `add_memory` |
| Todos | `add_todo`, `list_todos`, `get_todo`, `close_todo`, `close_stale_todos` |

Curation, operator and admin tools (conflict review, deletion, scheduler control, ingest) are
not in the client. Use the MCP server or the `menhir` CLI for those.

Every method returns the server's JSON as plain dicts and lists. A refused or failed request
raises `MenhirError`, with `status_code` and `detail`.

## Authentication and identity

- `api_key` is sent as a bearer token. Reads need a `readonly` key or better; `add_memory` and
  the todo writes need an `agent` key. No method needs an operator key.
- `client_name`, `client_id` and `user_id` are sent as Menhir's identity headers, only when
  given. A server can pin a client name to a namespace; a pin wins over the `namespace`
  argument.
- Each client instance uses one session id, generated unless you pass `session_id`.

## Compatibility

- **0.x is experimental.** Method names and arguments may change between minor versions until
  1.0. Pin a minor version (`archolith-menhir-client~=0.1.0`).
- The client calls Menhir's internal backend endpoint (`/api/internal/backend/{operation}`).
  `menhir_client.CLIENT_OPERATIONS` lists the operation each method calls.
- Menhir's own test suite checks this client against the server on every change: each operation
  must exist, accept every argument the client sends, and receive every argument it requires.
  A server change that breaks the client fails Menhir's CI before release.
- Use a client release with the Menhir release it was published alongside, or a later Menhir
  0.x. Calling an operation the server does not have raises `MenhirError`.

## Development

```bash
pip install -e ./client pytest pytest-asyncio
pytest client/tests
```

The cross-check against the server lives in Menhir's `tests/test_menhir_client_contract.py`.
