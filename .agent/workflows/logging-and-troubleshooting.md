# Logging And Troubleshooting

Reference for `menhir` logs, request ids, and API error handling.

## Logging model

`menhir` now uses centralized Python `dictConfig` logging plus project-local rotating log files.
Uvicorn access records use Uvicorn's positional-record-aware formatter; raw
`logging.Formatter` cannot populate `client_addr`, `request_line`, or `status_code`.

Code anchor:

- `src/menhir/infrastructure/logging_config.py`

## Log files

All current backend logs live under:

- `projects/menhir/logs/`

Primary files:

- `server.log`
  - main application lifecycle and info/warning output
- `server.err.log`
  - warning/error-heavy stream
- `server.access.log`
  - HTTP access log
- `launcher.log`
  - PowerShell backend launcher decisions and readiness probes

## What to check first

### Backend did not start

Check:

```powershell
Get-Content .\logs\launcher.log -Tail 50
Get-Content .\logs\server.err.log -Tail 50
```

### Backend is up but behavior is wrong

Check:

```powershell
Get-Content .\logs\server.log -Tail 80
Get-Content .\logs\server.err.log -Tail 80
```

For oversized ingest episodes, `Failed to create raw-capture for oversized episode <id>`
is a warning that the fallback recallable entity could not be saved. The original episode
remains stored and is marked `FAILED`; the separate preflight rejection warning still reports
why enrichment was refused. Use the episode ID and capture error to investigate the storage failure.

`Event-fold counter embedding failed` and `Event-fold timeline embedding failed` warnings
identify the subject, namespace, and embedding error (plus the measure for a counter).
The derived result is still saved without an embedding, so retrieval falls back to keywords.
Successful embedding and intentionally omitted embedding do not emit these warnings.

### HTTP request behavior

Check:

```powershell
Get-Content .\logs\server.access.log -Tail 80
```

## Request ids

Every HTTP request gets a request id.

Effects:

- response header: `x-request-id`
- API error envelopes include `request_id`
- exception logging includes the same request id

Use the request id to correlate:

- client-visible error
- access log entry
- application error log entry

## Background write errors (`x-menhir-bg-warnings`)

Fire-and-forget structural writes (`ingest_project` background re-scans) report errors through a sideband header rather than raising immediately.

If a background write fails, the next MCP tool call will:

1. Receive an HTTP response with `x-menhir-bg-warnings: ["...error message..."]`
2. `BackendClient` reads the header and stores warnings in a client-side queue
3. `BaseTool.execute` drains the queue and appends `[background-error] ...` lines to the tool output, or adds a `background_errors` list when the output is a JSON object

The deprecated `x-yawn-bg-warnings` spelling is emitted with the same value during
the compatibility window so older backend clients continue to surface warnings.

If you see `[background-error]` lines or `background_errors` in a tool response, they refer to a previous background write — not the current operation. Check `server.log` for the full traceback.

## API error envelope

HTTP errors now use a unified JSON shape:

```json
{
  "error": "validation_error",
  "detail": "...",
  "code": "validation_error",
  "request_id": "..."
}
```

Common cases:

- auth failures
- `HTTPException`
- validation failures
- unhandled 500s

500 responses should no longer leak raw exception text to clients.

## Logging failures without leaking user data

Exception messages can echo recall query text, memory content or graph data (node ids, facts,
driver error text that quotes a query). On any path that handles that data:

- Do not log `str(exc)` or `repr(exc)`, and do not use `logger.exception(...)` or
  `exc_info=True`: both print the message of every exception in the chain.
- Pass `exc_info=withheld_exc_info(exc)` from `menhir.domain.query_privacy` instead. It keeps
  the original stack frames and replaces every message with the exception class chain, for
  example `WithheldMessageError: RuntimeError <- OSError`.
- Name a query with `query_ref(query)` (`sha256:<12 hex> len=<n>`), never its text. The hash
  joins to `recall_query_log.query_sha256`.
- Add data-free fields that make the line useful: the operation, counts, reason codes, and a
  Neo4j status code such as `Neo.TransientError.Transaction.DeadlockDetected` when the error
  carries one. Accept only codes that match `Neo.<Classification>.<Category>.<Title>`; a `code`
  attribute on another library's error can hold anything.

Example (`src/menhir/services/recall_support_frontier.py`):

```python
except Exception as exc:
    logger.error(
        "Frontier apply failed query=%s -> degrading to ScoringService order: %s",
        query_ref(query), exc.__class__.__name__, exc_info=withheld_exc_info(exc),
    )
```

Testing: raise a private marker through a module constant (`raise RuntimeError(MARKER)`), then
assert `MARKER not in caplog.text` and that the traceback and class chain are present. Write the
marker through a name, not a literal: the logged traceback includes each frame's source line.

Limits of `withheld_exc_info`:

- An `ExceptionGroup` is logged by its own class name only, not the types of the errors inside.
- Only the outer exception's frames are shown, not the frames where a chained cause was raised.
- Tracebacks print source lines, so a literal written in a `raise` line appears in the log.
  Runtime values never do.
- Class names are bare, without their module.
- An exception that was never raised has no stack, so only the class chain is logged.

## Noise reduction rules

Current logging intentionally suppresses routine noise from:

- `httpx`
- `httpcore`
- `neo4j`
- `neo4j.notifications`
- `posthog`
- `urllib3`

Routine Graphiti wake/request chatter was also reduced.

Important tradeoff:

- repetitive wake chatter is lower signal now
- real backend/scheduler degradation should still surface at warning/error level

## Launcher-specific troubleshooting

`start-server.ps1` now:

- waits for `/api/ready`
- resolves the real listening PID from the socket listener
- rewrites `.server.pid` once ready
- clears `launcher.log` and `server.err.log` at fresh launch

If startup feels flaky:

```powershell
.\scripts\start-server.ps1 restart
Get-Content .\logs\launcher.log -Tail 80
```

Useful launcher log messages:

- `start launching`
- `start launched pid=...`
- `readiness ok status=200`
- `start ready pid=...`
- `wait timed_out`
- `listener lookup failed`

## Common troubleshooting patterns

### Ready endpoint is down

Check:

1. launcher status
2. `launcher.log`
3. `server.err.log`

### MCP cannot connect

Check:

1. backend readiness at `/api/ready`
2. `MENHIR_BACKEND_URL`
3. MCP client config actually loading the intended `.env`

### Queue/enrichment issue

Use MCP tools/resources first:

- `list_enrichment_queue`
- `get_episode_trace`
- `memory://system/processing-queue`

Then correlate with:

- `server.log`
- `server.err.log`

### Auth or validation failure

Capture:

- HTTP status
- JSON error envelope
- `request_id`

Then search that request id in logs.
