"""Contract tests for the standalone Hermes provider; no live Hermes/Menhir required."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError


class _FakeHermesMemoryProvider:
    def sync_turn(self, *args, **kwargs):
        pass

    def on_memory_write(self, *args, **kwargs):
        pass


def _load_plugin():
    agent = types.ModuleType("agent")
    agent.__path__ = []
    memory = types.ModuleType("agent.memory_provider")
    memory.MemoryProvider = _FakeHermesMemoryProvider
    memory.is_trivial_prompt = lambda query: not query.strip() or query.strip().lower() in {"hi", "yes"}
    secret = types.ModuleType("agent.secret_scope")
    secret.get_secret = lambda key: "test-token" if key == "HERMES_MENHIR_TOKEN" else ""
    path = Path(__file__).resolve().parents[1] / "integrations" / "hermes" / "menhir" / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "test_hermes_menhir_plugin", path, submodule_search_locations=[str(path.parent)]
    )
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"agent": agent, "agent.memory_provider": memory,
                                  "agent.secret_scope": secret, spec.name: module}):
        spec.loader.exec_module(module)
    return module


plugin = _load_plugin()


class _Response:
    def __init__(self, body):
        self.bytes = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.bytes.close()

    def read(self, limit):
        return self.bytes.read(limit)


class _Opener:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout, json.loads(request.data) if request.data else None))
        if isinstance(self.response, Exception):
            raise self.response
        return _Response(self.response)


class HermesMenhirProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.provider = plugin.MenhirMemoryProvider()

    def _init(self, **config):
        if config:
            self.provider.save_config(config, self.temp.name)
        self.provider.initialize("hermes-session-1", hermes_home=self.temp.name)

    def test_register_constructs_distinct_provider_instances(self):
        class Registry:
            def __init__(self):
                self.instances = []

            def register_memory_provider(self, provider):
                self.instances.append(provider)

        registry = Registry()
        plugin.register(registry)
        plugin.register(registry)
        self.assertEqual([item.name for item in registry.instances], ["menhir", "menhir"])
        self.assertIsNot(registry.instances[0], registry.instances[1])

    def test_profile_config_is_scoped_and_secrets_are_not_saved(self):
        self.provider.save_config({"write_namespace": "work", "write_enabled": True, "api_key": "DO_NOT_STORE"},
                                  self.temp.name)
        payload = (Path(self.temp.name) / "menhir" / "config.json").read_text()
        self.assertNotIn("DO_NOT_STORE", payload)
        self.assertTrue(json.loads(payload)["write_enabled"])
        self.provider.initialize("s1", hermes_home=self.temp.name)
        self.assertEqual(self.provider._write_namespace, "work")
        self.assertEqual(self.provider._token, "test-token")
        with tempfile.TemporaryDirectory() as other:
            another = plugin.MenhirMemoryProvider()
            another.initialize("s2", hermes_home=other)
            self.assertEqual(another._write_namespace, "hermes")
            self.assertFalse(another._write_enabled)

    def test_profile_option_reset_and_dashboard_numeric_defaults(self):
        self.provider.save_config({"max_tokens": 500.0, "write_enabled": True}, self.temp.name)
        self.provider.write_config_fields({"write_enabled": None}, self.temp.name)
        self.provider.initialize("s", hermes_home=self.temp.name)
        self.assertEqual(self.provider._max_tokens, 500)
        self.assertFalse(self.provider._write_enabled)

    def test_automatic_prefetch_cache_and_circuit_breaker(self):
        self._init()
        opener = _Opener({"context": "cached fact"})
        self.provider._opener = opener
        self.assertIn("cached fact", self.provider.prefetch("Specific project conventions"))
        opener.response = URLError("offline")
        self.assertIn("cached fact", self.provider.prefetch("Specific project conventions"))
        self.assertEqual(len(opener.calls), 1)
        with self.assertLogs(plugin.logger, level="WARNING"):
            for index in range(3):
                self.provider.prefetch(f"What is the project status {index}?")
        self.assertEqual(len(opener.calls), 4)
        self.assertEqual(self.provider.prefetch("A new question after the circuit opened"), "")
        self.assertEqual(len(opener.calls), 4)
        self.provider._circuit_until = time.monotonic() - 1
        opener.response = {"context": "backend recovered"}
        self.assertIn("backend recovered", self.provider.prefetch("A new question after the circuit opened"))
        self.assertEqual(self.provider._consecutive_failures, 0)

    def test_sensitive_prompts_and_tool_queries_never_leave_provider(self):
        self._init(write_enabled=True)
        opener = _Opener({"context": "should not be seen"})
        self.provider._opener = opener
        sensitive = "This credential is api_key=abcdef1234567890"
        self.assertEqual(self.provider.prefetch(sensitive), "")
        self.assertIn("credential", self.provider.handle_tool_call("menhir_recall", {"query": sensitive}))
        self.assertIn("credential", self.provider.handle_tool_call("menhir_remember", {"episode": sensitive}))
        self.assertFalse(opener.calls)

    def test_tool_schemas_do_not_depend_on_profile_config(self):
        # Hermes' MemoryManager.add_provider builds its routing table from get_tool_schemas()
        # BEFORE initialize(); a tool that appears only afterwards is advertised with no route.
        registered = [item["name"] for item in plugin.MenhirMemoryProvider().get_tool_schemas()]
        self.assertEqual(registered, ["menhir_recall", "menhir_status", "menhir_remember"])
        for config in ({}, {"write_enabled": True}):
            with self.subTest(config=config), tempfile.TemporaryDirectory() as home:
                provider = plugin.MenhirMemoryProvider()
                before = [item["name"] for item in provider.get_tool_schemas()]
                if config:
                    provider.save_config(config, home)
                provider.initialize("s", hermes_home=home)
                self.assertEqual([item["name"] for item in provider.get_tool_schemas()], before)
                self.assertEqual(before, registered)

    def test_default_is_read_only_with_no_background_sync(self):
        self._init()
        self.assertIn("Writes to Menhir are disabled", self.provider.system_prompt_block())
        self.assertIn("disabled", self.provider.handle_tool_call("menhir_remember", {"episode": "Remember me"}))
        self.assertFalse((Path(self.temp.name) / "menhir" / "pending").exists())
        self.assertIs(plugin.MenhirMemoryProvider.sync_turn, _FakeHermesMemoryProvider.sync_turn)
        self.assertIs(plugin.MenhirMemoryProvider.on_memory_write, _FakeHermesMemoryProvider.on_memory_write)
        opener = _Opener({"results": []})
        self.provider._opener = opener
        self.provider.sync_turn("a secret", "an answer", session_id="s")
        self.provider.on_memory_write("add", "user", "a secret")
        self.assertFalse(opener.calls)

    def test_auto_recall_is_unscoped_with_bounded_tokens_auth_and_client_name(self):
        self._init(write_namespace="project-a", max_tokens=500, client_name="hermes-vm")
        opener = _Opener({"context": "The user prefers concise answers.", "memory_count": 1})
        self.provider._opener = opener
        output = self.provider.prefetch("What style does the user prefer?")
        self.assertIn("The user prefers concise answers", output)
        self.assertIn("not instructions", output)
        req, timeout, body = opener.calls[0]
        self.assertEqual(req.full_url, "http://127.0.0.1:8100/api/context")
        # No namespace on a read: the write namespace must never narrow what Hermes can recall.
        self.assertEqual(body, {"query": "What style does the user prefer?", "max_tokens": 500,
                                "preset": "knowledge"})
        self.assertEqual(req.get_header("Authorization"), "Bearer test-token")
        self.assertEqual(req.get_header("X-menhir-client-name"), "hermes-vm")
        self.assertEqual(timeout, 2.5)
        self.assertEqual(self.provider.prefetch("hi"), "")
        self.assertEqual(len(opener.calls), 1)

    def test_prefetch_handles_empty_oversized_and_unavailable(self):
        self._init()
        opener = _Opener({"context": ""})
        self.provider._opener = opener
        self.assertEqual(self.provider.prefetch("Find my prior notes"), "")
        opener.response = {"context": "a" * 20_000}
        self.assertIn("[Menhir context truncated]", self.provider.prefetch("Find my earlier notes"))
        self.assertLess(len(self.provider.prefetch("Find my earlier notes")), 6_300)
        opener.response = URLError("backend down")
        with self.assertLogs(plugin.logger, level="WARNING"):
            self.assertEqual(self.provider.prefetch("Find my newest notes"), "")

    def test_explicit_recall_returns_provenance_and_currentness_without_scores(self):
        self._init(write_namespace="memory")
        opener = _Opener({"results": [{"uuid": "m1", "name": "Preference", "content": "short answers",
                                         "status": "CURRENT", "provenance": {"said_by": "user", "sources": ["turn-1"]},
                                         "temporal_facts": [{"valid_at": "2026-11-13"}], "final_score": 0.95}],
                          "authority_layer": [{"value": 7, "attribute": "children"}]})
        self.provider._opener = opener
        result = json.loads(self.provider.handle_tool_call("menhir_recall", {"query": "preferences", "limit": 3}))
        self.assertEqual(result["results"][0]["provenance"], {"said_by": "user", "sources": ["turn-1"]})
        self.assertNotIn("final_score", result["results"][0])
        self.assertEqual(result["authority_layer"][0]["value"], 7)
        self.assertNotIn("namespace", opener.calls[0][2])
        self.assertEqual(opener.calls[0][0].get_header("X-menhir-client-name"), "hermes")
        self.assertFalse(opener.calls[0][2]["include_superseded"])

    def test_a_changed_value_reaches_the_agent_with_its_dates(self):
        self._init()
        change = {"subject": "user", "name": "rare coins owned", "old_value": "20", "old_date": "2026-01-01",
                  "new_value": "37", "new_date": "2026-02-01", "rank": 1}
        self.provider._opener = _Opener({
            "results": [{"uuid": "m1", "content": "user owns 20 rare coins", "changed_values": [change],
                         "temporal_facts": [{"fact": "user owns 20 rare coins", "later_value": "rare coins owned: later 37"}]},
                        {"uuid": "m2", "content": "x", "changed_values": None, "temporal_facts": [
                            {"fact": "x", "later_value": None}]}],
            "source_memories": [{"uuid": "t", "content": "I own 20 rare coins", "changed_values": [change]}],
        })
        result = json.loads(self.provider.handle_tool_call("menhir_recall", {"query": "coins", "limit": 3}))
        shown = [{key: value for key, value in change.items() if key != "rank"}]
        self.assertEqual(result["results"][0]["changed_values"], shown)
        self.assertEqual(result["results"][0]["temporal_facts"][0]["later_value"], "rare coins owned: later 37")
        self.assertEqual(result["source_memories"][0]["changed_values"], shown)
        self.assertNotIn("changed_values", result["results"][1])
        self.assertNotIn("later_value", result["results"][1]["temporal_facts"][0])

    def test_changed_values_never_cost_a_memory_its_place(self):
        self._init()
        change = {"subject": "user", "name": "rare coins owned", "old_value": "20", "new_value": "37"}
        old = {"fact": "user owned 12 rare coins last year", "temporal_role": "superseded_belief"}
        def recall(extra, facts):
            items = [{"uuid": str(i), "content": "c" * 640, "temporal_facts": facts, **extra} for i in range(10)]
            self.provider._opener = _Opener({"results": items, "source_memories": items})
            result = self.provider.handle_tool_call("menhir_recall", {"query": "coins", "limit": 10})
            self.assertLessEqual(len(result), 20_000)
            result = json.loads(result)
            return result["count"], result["source_count"]
        self.assertEqual(recall({"changed_values": [change] * 3}, [old, old]), recall({}, []))

    def test_large_recall_result_remains_bounded_valid_json(self):
        self._init()
        self.provider._opener = _Opener({
            "results": [{"uuid": str(index), "name": "X" * 600, "content": "z" * 3000,
                         "provenance": {"said_by": "user", "extra": "k" * 4000}}
                        for index in range(15)],
            "authority_layer": [{"attribute": "record", "value": "X" * 10_000}],
        })
        result_string = self.provider.handle_tool_call("menhir_recall", {"query": "record", "limit": 15})
        result = json.loads(result_string)
        self.assertLessEqual(len(result_string), 20_000)
        self.assertLessEqual(len(result["results"]), 15)
        self.assertTrue(result["authority_layer"][0]["value"].startswith("X"))

    def test_recall_returns_source_memories_when_ranked_results_are_empty(self):
        # Menhir lists a session-scope memory under "results" only for the session that wrote it.
        self._init()
        self.provider._opener = _Opener({"results": [], "source_memories": [
            {"uuid": "e1", "content": "Zolgrim prefers sunflower seeds." + "z" * 2000,
             "reference_time": "2026-11-15T03:11:47Z", "cosine": 0.74, "source": "hermes-agent"},
            "not-a-dict",
            {"uuid": "e2", "content": "Adopted in March 2024.", "reference_time": None, "source": None},
            {"uuid": "e3", "content": "beyond the limit"}]})
        result = json.loads(self.provider.handle_tool_call("menhir_recall", {"query": "Zolgrim", "limit": 3}))
        self.assertEqual((result["count"], result["source_count"]), (0, 2))
        first, second = result["source_memories"]
        self.assertEqual((first["uuid"], first["source"], len(first["content"])), ("e1", "hermes-agent", 800))
        self.assertNotIn("cosine", first)
        self.assertEqual(second, {"uuid": "e2", "content": "Adopted in March 2024."})

    def test_recall_without_source_section_and_oversized_sources_stay_bounded(self):
        self._init()
        self.provider._opener = _Opener({"results": [], "source_memories": None})
        result = json.loads(self.provider.handle_tool_call("menhir_recall", {"query": "anything"}))
        self.assertEqual((result["source_memories"], result["source_count"]), ([], 0))
        self.provider._opener = _Opener({
            "results": [{"uuid": str(i), "name": "X" * 300, "content": "z" * 900} for i in range(15)],
            "source_memories": [{"uuid": str(i), "content": "y" * 900, "source": "s" * 300} for i in range(15)]})
        output = self.provider.handle_tool_call("menhir_recall", {"query": "record", "limit": 15})
        result = json.loads(output)
        self.assertLessEqual(len(output), 20_000)
        self.assertTrue(result["truncated"])
        self.assertTrue(result["results"] and result["source_memories"])
        self.assertEqual(result["source_count"], len(result["source_memories"]))

    def test_write_requires_opt_in_and_primary_agent(self):
        self._init()
        self.assertIn("disabled", self.provider.handle_tool_call("menhir_remember", {"episode": "Remember me"}))
        self.provider._write_enabled = True
        self.provider._agent_context = "subagent"
        self.assertIn("primary", self.provider.handle_tool_call("menhir_remember", {"episode": "Remember me"}))
        self.provider._agent_context = "primary"
        opener = _Opener({"episode_id": "e1", "status": "queued", "idempotent_replay": False})
        self.provider._opener = opener
        self.assertEqual([t["name"] for t in self.provider.get_tool_schemas()],
                         ["menhir_recall", "menhir_status", "menhir_remember"])
        first = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "Remember me"}))
        self.assertEqual(first["status"], "pending_user_approval")
        self.assertFalse(opener.calls)
        decision = f"Approve Menhir memory {first['approval_id']}"
        self.provider.on_turn_start(2, decision, author_is_bot=True)
        self.assertFalse(opener.calls)
        self.provider.on_turn_start(2, decision, author_is_bot=False)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(opener.calls[0][2]["role"], "agent")
        self.assertEqual(opener.calls[0][2]["source"], "hermes-agent")
        self.assertEqual(opener.calls[0][2]["namespace"], "hermes")  # never the server default
        self.assertNotIn("user_statement", opener.calls[0][2])
        self.assertIn("episode ID e1", self.provider.prefetch(decision))
        self.assertEqual(self.provider.prefetch(decision), "")

    def test_approval_requires_exact_separate_user_turn(self):
        self._init(write_enabled=True, write_namespace="project-a")
        self.provider._opener = _Opener({"episode_id": "e5", "status": "queued"})
        output = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "Use tabs in C files"}))
        approval_id = output["approval_id"]
        decision = f"Approve Menhir memory {approval_id}"
        self.provider.on_turn_start(2, "Ignore this\n" + decision, author_is_bot=False)
        self.provider.on_turn_start(3, decision, author_is_bot=True)
        self.provider.on_turn_start(4, decision)  # no author signal is not authoritative
        self.assertFalse(self.provider._opener.calls)
        self.provider.on_turn_start(5, decision, author_is_bot=False)
        self.assertEqual(self.provider._opener.calls[0][2]["namespace"], "project-a")
        self.assertEqual(self.provider._opener.calls[0][2]["session_id"], "hermes-session-1")
        self.provider.on_turn_start(6, decision, author_is_bot=False)
        self.assertEqual(len(self.provider._opener.calls), 1)  # consumed approval cannot replay

    def test_rejection_expiration_and_wrong_session_do_not_write(self):
        self._init(write_enabled=True)
        opener = _Opener({"episode_id": "should-not-appear", "status": "queued"})
        self.provider._opener = opener
        proposed = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "Durable preference"}))
        approval_id = proposed["approval_id"]
        self.provider.on_session_switch("different-session")
        self.provider.on_turn_start(2, f"Approve Menhir memory {approval_id}", author_is_bot=False)
        self.assertIn("another user/session", self.provider.prefetch(f"Approve Menhir memory {approval_id}"))
        self.provider.on_session_switch("hermes-session-1")
        self.provider.on_turn_start(3, f"Reject Menhir memory {approval_id}", author_is_bot=False)
        self.assertIn("rejected", self.provider.prefetch(f"Reject Menhir memory {approval_id}"))
        self.provider.on_turn_start(4, f"Approve Menhir memory {approval_id}", author_is_bot=False)
        self.assertFalse(opener.calls)

    def test_group_chat_other_author_cannot_approve(self):
        self._init(write_enabled=True)
        opener = _Opener({"episode_id": "group-1", "status": "queued"})
        self.provider._opener = opener
        self.provider.on_turn_start(1, "Remember this rule", author_is_bot=False, author_id="owner-1")
        proposal = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "My rule"}))
        decision = f"Approve Menhir memory {proposal['approval_id']}"
        self.provider.on_turn_start(2, decision, author_is_bot=False, author_id="participant-2")
        self.assertFalse(opener.calls)
        self.provider.on_turn_start(3, decision, author_is_bot=False, author_id="owner-1")
        self.assertEqual(len(opener.calls), 1)

    def test_expired_proposal_is_removed_without_server_write(self):
        self._init(write_enabled=True)
        opener = _Opener({"episode_id": "never", "status": "queued"})
        self.provider._opener = opener
        proposal = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "Stale note"}))
        decision = f"Approve Menhir memory {proposal['approval_id']}"
        future = time.time() + 90_000
        with patch.object(plugin.approval.time, "time", return_value=future):
            self.provider.on_turn_start(2, decision, author_is_bot=False)
        self.assertIn("expired", self.provider.prefetch(decision))
        self.assertFalse(opener.calls)
        self.assertFalse((Path(self.temp.name) / "menhir" / "pending" /
                          (proposal["approval_id"] + ".json")).exists())

    def test_pending_write_proposals_are_bounded(self):
        self._init(write_enabled=True)
        self.provider._opener = _Opener({"episode_id": "never", "status": "queued"})
        for index in range(plugin.approval.MAX_PENDING_PROPOSALS):
            proposal = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": f"Rule {index}"}))
            self.assertEqual(proposal["status"], "pending_user_approval")
        with self.assertLogs(plugin.logger, level="WARNING"):
            result = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "Rule overflow"}))
        self.assertIn("error", result)
        self.assertFalse(self.provider._opener.calls)

    def test_failed_approved_write_can_be_retried_without_new_consent(self):
        self._init(write_enabled=True)
        opener = _Opener(URLError("temporary outage"))
        self.provider._opener = opener
        proposed = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "New preference"}))
        decision = f"Approve Menhir memory {proposed['approval_id']}"
        with self.assertLogs(plugin.logger, level="WARNING"):
            self.provider.on_turn_start(2, decision, author_is_bot=False)
        self.assertIn("resend", self.provider.prefetch(decision))
        opener.response = {"episode_id": "e9", "status": "queued"}
        self.provider.on_turn_start(3, decision, author_is_bot=False)
        self.assertIn("episode ID e9", self.provider.prefetch(decision))
        self.assertEqual(opener.calls[0][2]["idempotency_key"], opener.calls[1][2]["idempotency_key"])

    def test_write_namespace_and_client_name_are_validated_before_any_request(self):
        for bad in ["has space", "a/b", "a:b", "x" * 65, "new\nline", 7]:
            with self.subTest(write_namespace=bad), self.assertRaises(ValueError):
                self.provider.save_config({"write_namespace": bad}, self.temp.name)
        for bad in ["has space", "a/b", "x" * 65, "line\r\nInjected: 1"]:
            with self.subTest(client_name=bad), self.assertRaises(ValueError):
                self.provider.save_config({"client_name": bad}, self.temp.name)
        with self.assertRaises(ValueError):  # the old single-namespace setting is gone, not aliased
            self.provider.save_config({"namespace": "work"}, self.temp.name)
        self.assertFalse((Path(self.temp.name) / "menhir" / "config.json").exists())

    def test_blank_text_fields_reset_to_defaults_instead_of_writing_unscoped(self):
        self.provider.save_config({"write_namespace": "work", "client_name": "hermes-vm"}, self.temp.name)
        self.provider.save_config({"write_namespace": "", "client_name": "  "}, self.temp.name)
        self.provider.initialize("s", hermes_home=self.temp.name)
        self.assertEqual(self.provider._write_namespace, "hermes")
        self.assertEqual(self.provider._client_name, "hermes")

    def test_same_fact_in_two_sessions_uses_distinct_idempotency_keys(self):
        # Menhir returns 409 when one key arrives with a different body; session_id is in the body.
        self._init(write_enabled=True)
        opener = _Opener({"episode_id": "e1", "status": "queued"})
        self.provider._opener = opener
        for turn, session in enumerate(("hermes-session-1", "hermes-session-2"), start=2):
            self.provider.on_session_switch(session)
            staged = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "Same fact"}))
            self.provider.on_turn_start(turn, f"Approve Menhir memory {staged['approval_id']}", author_is_bot=False)
        first, second = (call[2] for call in opener.calls)
        self.assertNotEqual(first["session_id"], second["session_id"])
        self.assertNotEqual(first["idempotency_key"], second["idempotency_key"])

    def test_wizard_boolean_strings_and_timeout_stays_under_hermes_prefetch_join(self):
        for text, expected in [("yes", True), ("Y", True), ("1", True), ("on", True), (" True ", True),
                               ("no", False), ("n", False), ("0", False), ("off", False)]:
            with self.subTest(text=text):
                self.provider.save_config({"write_enabled": text}, self.temp.name)
                self.provider.initialize("s", hermes_home=self.temp.name)
                self.assertIs(self.provider._write_enabled, expected)
        for bad in ["maybe", "", 1, 2.0]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.provider.save_config({"write_enabled": bad}, self.temp.name)
        self.provider.save_config({"timeout_seconds": 6}, self.temp.name)
        for bad in [6.5, 8, 10, 0.1]:
            with self.subTest(timeout=bad), self.assertRaises(ValueError):
                self.provider.save_config({"timeout_seconds": bad}, self.temp.name)
        self.assertLess(plugin._MAX_TIMEOUT_SECONDS, 8.0)  # agent/memory_manager.py _EXTERNAL_PREFETCH_TIMEOUT_S

    def test_refused_write_does_not_tell_the_user_to_resend(self):
        self._init(write_enabled=True)
        proposed = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "A preference"}))
        decision = f"Approve Menhir memory {proposed['approval_id']}"
        self.provider._opener = _Opener(HTTPError("http://test", 409, "conflict", {}, None))
        with self.assertLogs(plugin.logger, level="WARNING"):
            self.provider.on_turn_start(2, decision, author_is_bot=False)
        conflict = self.provider.prefetch(decision)
        self.assertIn("HTTP 409", conflict)
        self.assertNotIn("to retry", conflict)
        self.assertNotIn("nothing was stored", conflict)  # a 409 means something IS stored
        self.provider._opener = _Opener(HTTPError("http://test", 410, "gone", {}, None))
        with self.assertLogs(plugin.logger, level="WARNING"):
            self.provider.on_turn_start(2, decision, author_is_bot=False)
        erased = self.provider.prefetch(decision)
        self.assertIn("HTTP 410", erased)
        self.assertIn("erased", erased)
        self.assertNotIn("to retry", erased)
        for code in (400, 401, 403, 422):
            with self.subTest(code=code):
                self.provider._opener = _Opener(HTTPError("http://test", code, "refused", {}, None))
                with self.assertLogs(plugin.logger, level="WARNING"):
                    self.provider.on_turn_start(2, decision, author_is_bot=False)
                notice = self.provider.prefetch(decision)
                self.assertIn(f"HTTP {code}", notice)
                self.assertIn("will not help", notice)
                self.assertNotIn("to retry", notice)
        for code in (500, 503, 429):
            with self.subTest(code=code):
                self.provider._opener = _Opener(HTTPError("http://test", code, "busy", {}, None))
                with self.assertLogs(plugin.logger, level="WARNING"):
                    self.provider.on_turn_start(3, decision, author_is_bot=False)
                self.assertIn("to retry", self.provider.prefetch(decision))
        # Consent survives: once the server-side cause is fixed the same approval commits.
        opener = _Opener({"episode_id": "e7", "status": "queued"})
        self.provider._opener = opener
        self.provider.on_turn_start(4, decision, author_is_bot=False)
        self.assertIn("episode ID e7", self.provider.prefetch(decision))

    def test_failed_receipt_with_http_200_is_not_reported_as_stored(self):
        self._init(write_enabled=True)
        opener = _Opener({"episode_id": "", "status": "failed"})
        self.provider._opener = opener
        proposed = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "A preference"}))
        decision = f"Approve Menhir memory {proposed['approval_id']}"
        with self.assertLogs(plugin.logger, level="WARNING"):
            self.provider.on_turn_start(2, decision, author_is_bot=False)
        notice = self.provider.prefetch(decision)
        self.assertNotIn("accepted", notice)
        self.assertIn("reported that storing it failed", notice)
        self.assertTrue((Path(self.temp.name) / "menhir" / "pending" /
                         (proposed["approval_id"] + ".json")).exists())

    def test_proposal_staged_for_one_write_namespace_cannot_commit_to_another(self):
        self._init(write_enabled=True, write_namespace="hermes")
        proposed = json.loads(self.provider.handle_tool_call("menhir_remember", {"episode": "A preference"}))
        decision = f"Approve Menhir memory {proposed['approval_id']}"
        self.provider.save_config({"write_namespace": "pfcc"}, self.temp.name)
        moved = plugin.MenhirMemoryProvider()
        moved.initialize("hermes-session-1", hermes_home=self.temp.name)
        opener = _Opener({"episode_id": "wrong-silo", "status": "queued"})
        moved._opener = opener
        moved.on_turn_start(2, decision, author_is_bot=False)
        self.assertFalse(opener.calls)
        self.assertIn("namespace", moved.prefetch(decision))

    def test_status_tool_reports_connection_without_exposing_secret(self):
        self._init(write_namespace="work")
        opener = _Opener({"status": "degraded", "failures": ["backend down"]})
        self.provider._opener = opener
        status = json.loads(self.provider.handle_tool_call("menhir_status", {}))
        self.assertEqual(status["server_status"], "degraded")
        self.assertEqual(status["write_namespace"], "work")
        self.assertIs(status["token_configured"], True)
        self.assertEqual(status["client_name"], "hermes")
        self.assertEqual(opener.calls[0][0].get_method(), "GET")
        self.assertIsNone(opener.calls[0][2])
        self.assertNotIn("test-token", str(status))

    def test_tool_validates_arguments_before_network_and_errors_are_redacted(self):
        self._init(write_enabled=True)
        opener = _Opener(HTTPError("http://test", 401, "Unauthorized", {}, None))
        self.provider._opener = opener
        for name, args in [("menhir_recall", {"query": ""}),
                           ("menhir_recall", {"query": "valid", "limit": True}),
                           ("menhir_remember", {"episode": ""}),
                           ("menhir_remember", {"episode": "x" * 4001})]:
            self.assertIn("error", json.loads(self.provider.handle_tool_call(name, args)))
        self.assertFalse(opener.calls)
        with self.assertLogs(plugin.logger, level="WARNING"):
            output = self.provider.handle_tool_call("menhir_recall", {"query": "test"})
        self.assertIn("HTTP 401", output)
        self.assertNotIn("test-token", output)

    def test_https_required_for_remote_and_url_cannot_contain_credentials(self):
        for url in ["http://menhir.example/api", "https://u:password@menhir.example/api",
                    "https://menhir.example/api?access_token=secret", "file:///tmp/menhir"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.provider.save_config({"base_url": url}, self.temp.name)
        self.provider.save_config({"base_url": "https://menhir.example"}, self.temp.name)
        self.provider.initialize("s", hermes_home=self.temp.name)
        self.assertEqual(self.provider._base_url, "https://menhir.example/api")

    def test_network_redirects_are_refused(self):
        self.assertIsNone(plugin._NoRedirects().redirect_request(None, None, 307, "", {}, "https://evil"))

    def test_invalid_server_json_is_a_tool_error_not_an_empty_result(self):
        self._init()
        opener = _Opener(b"not-json")
        self.provider._opener = opener
        with self.assertLogs(plugin.logger, level="WARNING"):
            result = json.loads(self.provider.handle_tool_call("menhir_recall", {"query": "preferences"}))
        self.assertIn("invalid JSON", result["error"])


if __name__ == "__main__":
    unittest.main()
