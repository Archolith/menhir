"""First-ten-minutes stand-in for two agent sessions: each phase is a separate stdio MCP process.

Usage (inside the harness container, Menhir venv active):
  python ftm_client.py tools          # step 8: tool count and schema size
  python ftm_client.py write          # step 5: session A stores a preference, a decision, 3 failures
  python ftm_client.py recall         # steps 6-7: new session B recalls them
Env: MENHIR_BACKEND_URL, MENHIR_AGENT_KEY (passed through to the bridge as the README shows).
"""
import asyncio
import json
import os
import sys
import time

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

NS = "ftm"


def transport():
    env = {k: os.environ[k] for k in ("MENHIR_BACKEND_URL", "MENHIR_AGENT_KEY", "PATH", "HOME") if k in os.environ}
    return StdioTransport(command=sys.executable, args=["-m", "menhir.mcp.server"], env=env)


def text(result):
    parts = getattr(result, "content", None) or []
    return "\n".join(getattr(p, "text", "") for p in parts)


async def tools():
    async with Client(transport()) as c:
        ts = await c.list_tools()
        schema = sum(len(json.dumps(t.inputSchema)) + len(t.description or "") for t in ts)
        print(f"TOOLS count={len(ts)} schema_chars={schema} approx_tokens={schema // 4}")
        print("TOOL_NAMES " + ",".join(sorted(t.name for t in ts)))


async def write():
    async with Client(transport()) as c:
        items = [
            ("We use Postgres 16 for the billing project.", "2026-11-30T10:00:00Z"),
            ("I prefer tabs over spaces in this repo.", "2026-11-30T10:01:00Z"),
            ("The deploy failed again.", "2026-11-30T11:00:00Z"),
            ("The deploy failed again.", "2026-11-30T12:00:00Z"),
            ("The deploy failed again.", "2026-11-30T13:00:00Z"),
        ]
        for body, at in items:
            t0 = time.time()
            r = await c.call_tool("add_memory", {"text": body, "namespace": NS, "valid_at": at})
            print(f"WRITE {time.time() - t0:.1f}s {body!r} -> {text(r)[:160]!r}")


async def recall():
    async with Client(transport()) as c:
        for q in ("What database are we on for billing?", "How many times has the deploy failed?"):
            t0 = time.time()
            r = await c.call_tool("recall_memories", {"query": q, "namespace": NS})
            out = text(r)
            print(f"RECALL {time.time() - t0:.1f}s {q!r}")
            print(out[:3000])
            print("-----")


if __name__ == "__main__":
    asyncio.run({"tools": tools, "write": write, "recall": recall}[sys.argv[1]]())
