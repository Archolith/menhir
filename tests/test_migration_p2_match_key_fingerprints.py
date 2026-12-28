"""#469 version migration Phase 2: the answer-neutral match key and per-prompt fingerprints."""

from __future__ import annotations

import json
import sys

import pytest

from menhir.domain.graphiti_observation import GraphitiObservation
from menhir.infrastructure import graphiti_prompt_fingerprints as fp
from menhir.infrastructure.graphiti_observation_store import build_observation
from menhir.infrastructure.graphiti_request_log import (
    ANSWER_NEUTRAL_REQUEST_FIELDS,
    GraphitiRequestLog,
    sent_request_digest,
)

BASE = "https://api.openai.com/v1"
REQUEST = {
    "model": "gpt-6-luna",
    "messages": [{"role": "user", "content": "hi"}],
    "max_completion_tokens": 100,
    "response_format": {"type": "json_object"},
    "service_tier": "default",
}


def test_the_answer_neutral_fields_are_the_tier_and_the_transport_timeout():
    assert ANSWER_NEUTRAL_REQUEST_FIELDS == {"service_tier", "timeout"}


def test_a_tier_or_timeout_change_keeps_the_digest():
    base = sent_request_digest(REQUEST, BASE)
    assert sent_request_digest({**REQUEST, "service_tier": "flex", "timeout": 900}, BASE) == base
    assert sent_request_digest({k: v for k, v in REQUEST.items() if k != "service_tier"}, BASE) == base


@pytest.mark.parametrize(
    "change",
    [
        {"model": "gpt-6-sol"},
        {"messages": [{"role": "user", "content": "hello"}]},
        {"max_completion_tokens": 101},
        {"response_format": {"type": "text"}},
        {"reasoning_effort": "low"},
        {"extra_body": {"x": 1}},
    ],
)
def test_any_other_field_changes_the_digest(change):
    assert sent_request_digest({**REQUEST, **change}, BASE) != sent_request_digest(REQUEST, BASE)


def test_the_endpoint_stays_in_the_digest():
    assert sent_request_digest(REQUEST, "http://localhost:8080/v1") != sent_request_digest(REQUEST, BASE)


def test_requests_that_differ_only_in_tier_share_one_ordinal_sequence():
    log = GraphitiRequestLog(retain_bodies=True)
    a = sent_request_digest(REQUEST, BASE)
    b = sent_request_digest({**REQUEST, "service_tier": "flex"}, BASE)
    assert [log.record(prompt_name="p", model="m", digest=d, response={}) for d in (a, b)] == [0, 1]


def _log_with(*names: str) -> GraphitiRequestLog:
    log = GraphitiRequestLog(retain_bodies=True)
    for i, name in enumerate(names):
        log.record(prompt_name=name, model="m", digest=f"d{i}", response={"i": i})
    return log


def test_the_observation_names_each_attempts_prompt_and_fingerprints_it():
    observation, _vectors, _subjects = build_observation(
        _log_with("extract_nodes.extract_message", "identity_judgment", ""),
        None, namespace="ns", source_episode_uuid="ep", capture_id="c",
    )
    assert [a.prompt_name for a in observation.chat_attempts] == [
        "extract_nodes.extract_message", "identity_judgment", "",
    ]
    assert set(observation.prompt_fingerprints) == {"extract_nodes.extract_message", "identity_judgment"}
    assert observation.prompt_fingerprints["identity_judgment"] == fp.prompt_fingerprint("identity_judgment")


def test_an_observation_from_before_phase_2_still_parses():
    observation, _v, _s = build_observation(
        _log_with("identity_judgment"), None, namespace="ns", source_episode_uuid="ep", capture_id="c",
    )
    payload = json.loads(observation.canonical_bytes())
    payload.pop("prompt_fingerprints")
    for attempt in payload["chat_attempts"]:
        attempt.pop("prompt_name")
    old = GraphitiObservation.model_validate(payload)
    assert old.prompt_fingerprints == {} and old.chat_attempts[0].prompt_name == ""


def test_a_graphiti_prompt_covers_its_group_the_shared_helpers_the_adapter_and_the_profiles():
    sources = fp.prompt_sources("extract_nodes.extract_message")
    assert {
        "graphiti_core.prompts.extract_nodes",
        "graphiti_core.prompts.lib",
        "graphiti_core.prompts.prompt_helpers",
        # 1.0.1: prompts.snippets is gone; text is also added by the llm_client modules.
        "graphiti_core.llm_client.client",
        "graphiti_core.llm_client.openai_generic_client",
        "graphiti_core.llm_client.llm_runtime",
        "menhir.infrastructure.graphiti_llm_adapter",
        "menhir.infrastructure.model_profiles",
    } <= set(sources)
    assert "graphiti_core.prompts.snippets" not in sources
    assert "graphiti_core.prompts.dedupe_nodes" not in sources


def test_a_menhir_prompt_covers_its_builder_and_the_profiles():
    sources = set(fp.prompt_sources("identity_judgment"))
    assert sources == {
        "menhir.infrastructure.llm_prompts",
        "menhir.infrastructure.model_profiles",
    }
    assert "menhir.infrastructure.providers" not in sources
    assert "menhir.infrastructure.llm" not in sources
    assert set(fp.prompt_sources("anchored_time")) == {
        "menhir.infrastructure.anchored_time_resolver",
        "menhir.infrastructure.model_profiles",
    }


def test_providers_or_llm_transport_edits_do_not_change_identity_judgment_fingerprint(monkeypatch):
    before = fp.prompt_fingerprint("identity_judgment")
    real = fp.module_source_sha256

    def edited(module: str) -> str:
        if module in ("menhir.infrastructure.providers", "menhir.infrastructure.llm"):
            return "edited"
        return real(module)

    monkeypatch.setattr(fp, "module_source_sha256", edited)
    assert fp.prompt_fingerprint("identity_judgment") == before

    monkeypatch.setattr(
        fp,
        "module_source_sha256",
        lambda m: "edited" if m == "menhir.infrastructure.llm_prompts" else real(m),
    )
    assert fp.prompt_fingerprint("identity_judgment") != before


@pytest.mark.parametrize("operation", ["identity_judgment", "contradiction_check", "derived_rederive"])
def test_same_model_policy_edit_changes_rendered_prompt_and_fingerprint(monkeypatch, operation):
    from menhir.infrastructure import llm_prompts as prompts

    def render():
        if operation == "derived_rederive":
            return prompts.build_derived_rederive_prompt(
                kind="fact", name="relation", sources=["source"], source_times=None, chat_model="Qwen3"
            )[1]
        build = (
            prompts.build_identity_judgment_prompt
            if operation == "identity_judgment"
            else prompts.build_contradiction_prompt
        )
        return build(name_a="a", content_a="one", name_b="b", content_b="two", chat_model="Qwen3")[1]

    before = fp.prompt_fingerprint(operation)
    original = render()
    assert original.startswith("/no_think\n")
    policy_module = prompts._thinking_prefix.__module__
    real_hash = fp.module_source_sha256
    # Simulate the same policy edit in memory and on disk (fingerprints hash source files).
    monkeypatch.setattr(prompts, "_thinking_prefix", lambda model: "")
    monkeypatch.setattr(
        fp, "module_source_sha256", lambda m: "edited" if m == policy_module else real_hash(m)
    )
    assert render() == original.removeprefix("/no_think\n")
    assert fp.prompt_fingerprint(operation) != before


def test_evidence_limit_changes_only_invalidate_rederive_among_menhir_prompts(monkeypatch):
    names = list(fp.MENHIR_PROMPT_SOURCES)
    before = fp.prompt_fingerprints(names)
    real_hash = fp.module_source_sha256
    monkeypatch.setattr(
        fp, "module_source_sha256",
        lambda m: "edited" if m == "menhir.domain.rederive_sources" else real_hash(m),
    )
    after = fp.prompt_fingerprints(names)
    assert {name for name in names if before[name] != after[name]} == {"derived_rederive"}


def test_an_unknown_prompt_covers_every_known_source():
    everything = set(fp.prompt_sources("no_such_prompt"))
    assert set(fp.prompt_sources("dedupe_nodes.nodes")) <= everything
    assert set(fp.prompt_sources("anchored_time_attach")) <= everything
    assert fp.prompt_sources("nosuchgroup.method") == fp.prompt_sources("no_such_prompt")


def test_no_module_in_the_fixed_source_tuples_hashes_as_missing():
    """The fixed tuples name modules by hand; one that no longer exists (graphiti's removed
    ``prompts.snippets``) would hash as ``missing`` and silently stop covering anything."""
    fixed = {
        *fp._GRAPHITI_SHARED,
        *fp._GRAPHITI_ADAPTER,
        *fp._PROFILES,
        *fp._MENHIR_LLM,
        *(m for sources in fp.MENHIR_PROMPT_SOURCES.values() for m in sources),
    }
    missing = sorted(m for m in fixed if fp.module_source_sha256(m) == "missing")
    assert missing == []


def test_every_source_module_exists():
    for name in fp.prompt_sources("no_such_prompt"):
        assert fp.module_source_sha256(name) != "missing", name


def test_a_shared_helper_edit_changes_every_graphiti_prompt_but_not_menhir_prompts(monkeypatch):
    names = ["extract_nodes.extract_message", "dedupe_edges.resolve_edge", "identity_judgment"]
    before = {n: fp.prompt_fingerprint(n) for n in names}
    real = fp.module_source_sha256

    def edited(module: str) -> str:
        return "edited" if module == "graphiti_core.prompts.prompt_helpers" else real(module)

    monkeypatch.setattr(fp, "module_source_sha256", edited)
    after = {n: fp.prompt_fingerprint(n) for n in names}
    assert after["extract_nodes.extract_message"] != before["extract_nodes.extract_message"]
    assert after["dedupe_edges.resolve_edge"] != before["dedupe_edges.resolve_edge"]
    assert after["identity_judgment"] == before["identity_judgment"]


def test_a_group_edit_changes_only_that_groups_prompts(monkeypatch):
    before = {n: fp.prompt_fingerprint(n) for n in ("dedupe_nodes.nodes", "extract_nodes.extract_message")}
    real = fp.module_source_sha256
    monkeypatch.setattr(
        fp, "module_source_sha256",
        lambda m: "edited" if m == "graphiti_core.prompts.dedupe_nodes" else real(m),
    )
    assert fp.prompt_fingerprint("dedupe_nodes.nodes") != before["dedupe_nodes.nodes"]
    assert fp.prompt_fingerprint("extract_nodes.extract_message") == before["extract_nodes.extract_message"]


def test_a_crlf_checkout_has_the_same_source_fingerprint(tmp_path, monkeypatch):
    body = 'PROMPT = """line one\nline two\n"""\n'
    (tmp_path / "p469_lf_mod.py").write_bytes(body.encode())
    (tmp_path / "p469_crlf_mod.py").write_bytes(body.replace("\n", "\r\n").encode())
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        assert fp.module_source_sha256("p469_lf_mod") == fp.module_source_sha256("p469_crlf_mod")
        assert fp.module_source_sha256("p469_no_such_module") == "missing"
    finally:
        for name in ("p469_lf_mod", "p469_crlf_mod"):
            sys.modules.pop(name, None)
