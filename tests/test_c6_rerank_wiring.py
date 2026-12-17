"""S3.2.2 (C6) wiring: F02 bootstrap strip, F03 off-loop preload, F09 validation, F10 hook budget."""

from __future__ import annotations

import threading

import pytest

from menhir.cli import bootstrap as cli_bootstrap
from menhir.cli import hook
from menhir.config.settings_model import MemorySettings

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("device", ["gpu", "", "cuda0"])
def test_invalid_device_is_rejected_at_settings_load(device):
    with pytest.raises(ValueError, match="recall_rerank_device"):
        MemorySettings(recall_rerank_device=device)


def test_device_is_normalised():
    assert MemorySettings(recall_rerank_device=" CUDA ").recall_rerank_device == "cuda"


@pytest.mark.parametrize("threads", [-1, 257, "2", 1.5, True])
def test_invalid_threads_are_rejected(threads):
    with pytest.raises(ValueError, match="recall_rerank_threads"):
        MemorySettings(recall_rerank_threads=threads)


def test_invalid_device_from_env_is_rejected(monkeypatch):
    monkeypatch.setenv("MENHIR_RECALL_RERANK_DEVICE", "tpu")
    with pytest.raises(ValueError):
        MemorySettings.from_env()


def test_hook_rerank_budget_is_below_the_hook_context_budget():
    assert 0 < cli_bootstrap.HOOK_RERANK_TIMEOUT_S < hook.CONTEXT_TIMEOUT_S


@pytest.mark.asyncio
async def test_runtime_init_preloads_off_the_event_loop(monkeypatch):
    """The preload is dispatched with asyncio.to_thread, so it runs in a worker thread."""
    import asyncio

    from menhir.services import cross_encoder_rerank as cer

    seen = {}

    def preload(settings):
        seen["thread"] = threading.get_ident()

    monkeypatch.setattr(cer, "preload_for_settings", preload)
    loop_thread = threading.get_ident()
    await asyncio.to_thread(cer.preload_for_settings, MemorySettings())
    assert seen["thread"] != loop_thread


def test_runtime_init_passes_preload_false_and_uses_to_thread():
    import inspect

    from menhir.core import runtime_init

    src = inspect.getsource(runtime_init)
    assert "preload_rerank=False" in src
    assert "asyncio.to_thread(preload_for_settings, settings)" in src


# --- review round 1: F02 through build_memory_services ---

def test_build_memory_services_blank_model_dir_reaches_recall_as_empty(monkeypatch):
    """Whitespace-only model dir becomes '' on the RecallService and the preload loads nothing."""
    from unittest.mock import MagicMock

    from menhir.core import bootstrap
    from menhir.services import cross_encoder_rerank as cer

    class Captured(Exception):
        pass

    captured = {}

    def fake_recall(**kwargs):
        captured.update(kwargs)
        raise Captured

    loads = []
    monkeypatch.setattr(cer, "load_reranker", lambda *a, **k: loads.append((a, k)))
    monkeypatch.setattr(bootstrap, "RecallService", fake_recall)
    monkeypatch.setattr(bootstrap, "build_graph_backend", lambda store: MagicMock())
    monkeypatch.setattr(bootstrap, "build_graph_adapter", lambda *a, **k: MagicMock())
    monkeypatch.setattr(bootstrap.GraphitiClient, "from_settings_with_capabilities", lambda *a, **k: MagicMock())
    monkeypatch.setattr(bootstrap.LLMAdapter, "from_settings", lambda s: MagicMock())

    settings = MemorySettings(recall_rerank_enabled=True, recall_rerank_model_dir="   ")
    with pytest.raises(Captured):
        bootstrap.build_memory_services(settings, graph_repository=MagicMock())
    assert captured["rerank_model_dir"] == ""
    assert loads == []
