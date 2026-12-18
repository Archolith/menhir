"""Reproduce historical client namespace receipts using local artifacts and no sockets."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import patch
from zipimport import zipimporter

import httpx

_WHEEL_SHA256 = "d6b32d1f598613c1674826e46a5086ce1f41640dfb218531fb54a87f0b48b6cb"
_BENCH_SOURCE = (
    "d100f6d19d41600dc70669df6d67aae57dc7a635:archolith_bench/clients/menhir_client.py"
)
_BENCH_SHA256 = "49cbe552b329162c3f3c0e4d58f4cc87b8de06e49036cca541b13b0d65e59b18"
_URL = "http://namespace-probe.invalid"
_QUERY = "What color are the sample labels?"
_VIEW = "00000000-0000-4000-8000-000000000001"
_SCOPES = ("", "  ", "default", "MixedCaseProject")


def _require_digest(data: bytes, expected: str, label: str) -> None:
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"{label} differs from the recorded snapshot")


async def _probe_wheel(wheel: Path) -> None:
    with patch.object(sys, "path", [str(wheel), *sys.path]):
        import menhir_client

    loader = menhir_client.__spec__.loader
    if not isinstance(loader, zipimporter) or Path(loader.archive) != wheel:
        raise ValueError("menhir_client must be loaded directly from the verified wheel")

    observed = []

    def record(request: httpx.Request) -> httpx.Response:
        observed.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
        sdk = menhir_client.MenhirClient(_URL, http_client=http)
        for method, args, base_kwargs in (
            ("recall", (_QUERY,), {}),
            ("recall_history", (_QUERY,), {}),
            ("recall_timeline", (), {"query": _QUERY}),
            ("build_context", (_QUERY,), {}),
            ("get_scalar_view_items", (_VIEW,), {}),
        ):
            send = getattr(sdk, method)
            await send(*args, **base_kwargs)
            await send(*args, **base_kwargs, namespace=None)
            for scope in _SCOPES:
                await send(*args, **base_kwargs, namespace=scope)
            assert len(observed) == 2 + len(_SCOPES), observed
            for verb, path, _body in observed:
                assert (verb, path) == ("POST", f"/api/internal/backend/{method}")
            assert all("namespace" not in body for _, _, body in observed[:2]), observed
            assert tuple(body["namespace"] for _, _, body in observed[2:]) == _SCOPES, observed
            observed.clear()


def _probe_bench(repo: Path) -> None:
    source = subprocess.check_output(["git", "-C", str(repo), "show", _BENCH_SOURCE])
    _require_digest(source, _BENCH_SHA256, "Bench source")
    module = ModuleType("bench_namespace_probe")
    exec(compile(source, _BENCH_SOURCE, "exec"), vars(module))

    observed = []

    def record(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else dict(request.url.params)
        observed.append((request.method, request.url.path, payload))
        return httpx.Response(200, json={})

    http = httpx.Client(transport=httpx.MockTransport(record))
    with patch.object(module.httpx, "Client", return_value=http), module.HttpMenhirClient(_URL) as bench:
        generated = bench.new_group()
        assert len(generated) == 32 and all(c in "0123456789abcdef" for c in generated)
        for scope in (generated, *_SCOPES):
            bench.recall(scope, _QUERY)
            bench.recall_raw(scope, _QUERY)
            bench.get_scalar_view_items(scope, _VIEW)
            bench.bootstrap_flagged("probe", "SampleWorkspace")
            bench.bootstrap_context("probe", "SampleWorkspace", scope)
            assert [(verb, path) for verb, path, _ in observed] == [
                ("POST", "/api/recall"),
                ("POST", "/api/recall"),
                ("GET", f"/api/scalar-views/{_VIEW}/items"),
                ("GET", "/api/bootstrap/flagged"),
                ("POST", "/api/bootstrap/context"),
            ], observed
            assert "namespace" not in observed[3][2], observed
            assert observed[3][2]["workspace"] == "SampleWorkspace", observed
            assert all(observed[i][2]["namespace"] == scope for i in (0, 1, 2, 4)), observed
            observed.clear()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=Path, help="Downloaded 0.1.0 client wheel")
    parser.add_argument("--bench-repo", required=True, type=Path, help="Local Git repo containing the pinned Bench commit")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without Python optimization so assertions are active")
    wheel = args.wheel.resolve(strict=True)
    _require_digest(wheel.read_bytes(), _WHEEL_SHA256, "Wheel")
    asyncio.run(_probe_wheel(wheel))
    _probe_bench(args.bench_repo)
    print("Exact wheel and Bench namespace serialization verified (mock transports only).")


if __name__ == "__main__":
    main()
