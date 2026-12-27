"""Enforce the P1–P3 feature inventory using independent code and documentation evidence."""
from __future__ import annotations

from dataclasses import fields, make_dataclass, replace
from pathlib import Path
import re
from typing import get_type_hints

import pytest

from menhir.config import MemorySettings
from menhir.config.feature_flags import EXEMPT, FEATURES, RETIRED
from menhir.config import feature_flags
from tests._feature_flag_contract import (
    DYNAMIC_READS,
    SETTINGS_MODEL_PATHS,
    inspect_source,
    read_sources,
)

pytestmark = pytest.mark.unit
ROOT = Path(__file__).parents[1]
MODE_SUFFIXES = ("_mode", "_scope", "_policy", "_scale", "_strategy")


@pytest.fixture(scope="module")
def evidence():
    return inspect_source(read_sources(ROOT / "src/menhir"))


def inventory_errors(features, evidence, model_type=MemorySettings) -> list[str]:
    model = {f.name: f for f in fields(model_type)}
    annotations = get_type_hints(model_type)
    required = {name for name in model if annotations[name] is bool or
                annotations[name] is str and name.endswith(MODE_SUFFIXES)}
    errors = [f"missing setting {name}" for name in required - features.keys()]
    defaults = model_type()
    envs = {}
    for key, entry in features.items():
        if entry.setting:
            if key != entry.setting or entry.setting not in model:
                errors.append(f"unknown setting {key}")
                continue
            expected = getattr(defaults, entry.setting)
            if type(expected) is not type(entry.default) or expected != entry.default:
                errors.append(f"default drift {key}")
            if (entry.env_var, *entry.env_var_aliases) != evidence.bindings.get(entry.setting):
                errors.append(f"environment binding drift {key}")
        elif key != entry.env_var:
            errors.append(f"invalid env key {key}")
        for env in (entry.env_var, *entry.env_var_aliases):
            if env in envs:
                errors.append(f"duplicate environment binding {env}")
            envs[env] = key
        for prerequisite in entry.requires:
            if prerequisite not in features or prerequisite == key:
                errors.append(f"invalid requirement {key}")
        if entry.requires and not entry.requirement_scope:
            errors.append(f"unscoped requirement {key}")
        for prerequisite in entry.emission_requires:
            if prerequisite not in features:
                errors.append(f"invalid emission requirement {key}")
        if not entry.description or not entry.category:
            errors.append(f"missing metadata {key}")
    outside = {key for key, paths in evidence.reads.items() if paths - SETTINGS_MODEL_PATHS}
    errors += [f"unregistered env read {key}" for key in outside - envs.keys()]
    for key, entry in features.items():
        if entry.setting and entry.setting not in required and not any(
            name in outside for name in (entry.env_var, *entry.env_var_aliases)
        ):
            errors.append(f"dead legacy setting {key}")
        if not entry.setting and entry.env_var not in outside:
            errors.append(f"dead env control {key}")
        if not entry.setting and repr(entry.default) not in evidence.raw_defaults.get(entry.env_var, set()):
            errors.append(f"env-only absent-value drift {key}")
    for setting, names in evidence.legacy_bindings.items():
        if any(binding != evidence.bindings.get(setting) for binding in names):
            errors.append(f"legacy environment binding drift {setting}")
    errors += [f"unresolved env read {item}" for item in sorted(evidence.unresolved)]
    return errors


def documentation_errors(features, text: str) -> list[str]:
    documented = set(re.findall(r"^\s*(?:#\s*)?(MENHIR_[A-Z0-9_]+)\s*=", text, re.M))
    errors = []
    for key, entry in features.items():
        if not entry.documented and key not in EXEMPT:
            errors.append(f"unapproved documentation exemption {key}")
        if entry.documented:
            for env in (entry.env_var, *entry.env_var_aliases):
                if env not in documented:
                    errors.append(f"missing documentation {env}")
    return errors


def test_registry_matches_settings_and_environment_readers(evidence) -> None:
    assert len(feature_flags._SETTINGS) + len(feature_flags._ENV_ONLY) == len(FEATURES)
    assert inventory_errors(FEATURES, evidence) == []
    assert evidence.dynamic == DYNAMIC_READS.keys()


def test_every_control_is_documented_with_no_exemptions() -> None:
    assert EXEMPT == {}
    assert documentation_errors(FEATURES, (ROOT / ".env.example").read_text()) == []


def test_boolean_controls_have_consumer_references(evidence) -> None:
    missing = []
    for key, entry in FEATURES.items():
        if type(entry.default) is bool and entry.setting:
            alias = evidence.bridges.get(key)
            if key not in evidence.consumers and alias not in evidence.consumers:
                missing.append(key)
    assert missing == [], f"Missing consumer references: {missing}"


def test_retired_controls_have_no_live_settings_or_readers(evidence) -> None:
    model = {f.name for f in fields(MemorySettings)}
    for key, reason in RETIRED.items():
        assert re.match(r"\d{4}-\d{2}-\d{2}: .+", reason)
        assert key not in model | evidence.reads.keys() | evidence.consumers
        assert key not in FEATURES


@pytest.mark.parametrize("name,env", [
    ("personal_memory_event_history_enabled", "MENHIR_PERSONAL_MEMORY_EVENT_HISTORY_ENABLED"),
    ("personal_memory_event_history_authority_enabled",
     "MENHIR_PERSONAL_MEMORY_EVENT_HISTORY_AUTHORITY_ENABLED"),
    ("personal_memory_event_history_perceiver_version",
     "MENHIR_PERSONAL_MEMORY_EVENT_HISTORY_PERCEIVER_VERSION"),
])
def test_event_history_controls_are_retired(monkeypatch, name, env) -> None:
    # Fails if an archived event-history control returns as a setting/feature, or loses its
    # retirement reason (field and env names are both recorded).
    assert name not in FEATURES and env not in FEATURES
    assert name not in {f.name for f in fields(MemorySettings)}
    monkeypatch.setenv(env, "true")
    assert not hasattr(MemorySettings.from_env(), name)
    assert RETIRED[name].startswith("2026-10-28: event-history lane archived")
    assert RETIRED[env] == RETIRED[name]


@pytest.mark.parametrize("name,env,reason", [
    ("personal_memory_scalar_view_echo_drop_enabled",
     "MENHIR_PERSONAL_MEMORY_SCALAR_VIEW_ECHO_DROP_ENABLED",
     "2026-10-28: removed (#399 bucket 3; redundant with observation dedup in shard-1 repeats)"),
    ("frontier_diversity_gate", "MENHIR_FRONTIER_DIVERSITY_GATE",
     "2026-10-28: removed (#399 bucket 3; o500 A/B changed recall without a measurable gain)"),
    ("frontier_fact_relevance", "MENHIR_FRONTIER_FACT_RELEVANCE",
     "2026-10-28: removed (#399 bucket 3; o500 A/B changed recall without a measurable gain)"),
    ("frontier_fusion_admission_policy", "MENHIR_FRONTIER_FUSION_ADMISSION_POLICY",
     "2026-10-28: removed (#399 bucket 3; dead setting, never read by recall)"),
    ("frontier_verb_facets", "MENHIR_FRONTIER_VERB_FACETS",
     "2026-10-28: removed (#399 bucket 3; o500 A/B changed recall on 9 items with no flips)"),
    ("anchored_time_render_enabled", "MENHIR_ANCHORED_TIME_RENDER",
     "2026-10-29: removed (#400; at-tr-ku 211 A/B 198 vs 198, flips +4/-4)"),
    ("frontier_belief_gate", "MENHIR_FRONTIER_BELIEF_GATE",
     "2026-10-29: removed (#399 bucket 2; quality delta 0, p95 +12.6%)"),
    ("frontier_evidence_anchor", "MENHIR_FRONTIER_EVIDENCE_ANCHOR",
     "2026-10-29: removed (#399 bucket 2; 3 of 33,861 entities pass)"),
    ("frontier_source_memory_pools", "MENHIR_FRONTIER_SOURCE_MEMORY_POOLS",
     "2026-10-29: removed (#399 bucket 2; indistinguishable from no pools on AMA)"),
])
def test_bucket3_recall_flags_are_retired(monkeypatch, name, env, reason) -> None:
    # Fails if a removed recall flag returns as a setting/feature, or loses its retirement reason.
    assert name not in FEATURES and env not in FEATURES
    assert name not in {f.name for f in fields(MemorySettings)}
    monkeypatch.setenv(env, "true")
    assert not hasattr(MemorySettings.from_env(), name)
    assert RETIRED[name] == reason
    assert RETIRED[env] == reason


def test_known_interactions_and_observation_switches_are_recorded() -> None:
    # Scalar view authority is always on (#168 freeze): its dependents require the scalar lane itself.
    assert FEATURES["personal_memory_observation_dedup_enabled"].requires == (
        "personal_memory_scalar_state_enabled",)
    for key in ("frontier_shadow", "personal_memory_recall_audit_enabled",
                "personal_memory_consolidation_audit_enabled", "MENHIR_FRONTIER_TRACE"):
        assert FEATURES[key].observation_only is True
        assert FEATURES[key].recall_affecting is False


@pytest.mark.parametrize("fault", ["missing", "default", "env", "alias", "undocumented"])
def test_detectors_reject_inventory_and_documentation_regressions(evidence, fault: str) -> None:
    changed = dict(FEATURES)
    key = "record_detailed_revisions"
    if fault == "missing":
        del changed[key]
    else:
        changes = {"default": {"default": False}, "env": {"env_var": "MENHIR_TYPO"},
                   "alias": {"env_var_aliases": ("MENHIR_INVENTED_ALIAS",)},
                   "undocumented": {"documented": False}}[fault]
        changed[key] = replace(changed[key], **changes)
    assert inventory_errors(changed, evidence) or documentation_errors(changed, (ROOT / ".env.example").read_text())


def test_scanner_detects_literals_constants_import_aliases_and_new_dynamic_reads() -> None:
    evidence = inspect_source({"synthetic.py": '''import os as system
from os import getenv as read_env
KEY = "MENHIR_CONSTANT"
a = system.getenv("MENHIR_LITERAL", "")
b = read_env(KEY)
c = system.environ["MENHIR_SUBSCRIPT"]
d = system.getenv(compute_key())
def nested():
    from os import getenv as nested_read
    return nested_read(key="MENHIR_KEYWORD", default="")
'''})
    assert evidence.reads.keys() == {"MENHIR_CONSTANT", "MENHIR_LITERAL", "MENHIR_SUBSCRIPT", "MENHIR_KEYWORD"}
    assert evidence.unresolved == {("synthetic.py", "<module>", "compute_key()")}


def test_new_boolean_or_mode_fields_cannot_bypass_the_inventory(evidence) -> None:
    for name, annotation, default in (("new_enabled", bool, False),
                                      ("quoted_enabled", "'bool'", False), ("new_mode", str, "off")):
        changed_model = make_dataclass("ChangedSettings", [(name, annotation, default)],
                                       bases=(MemorySettings,), frozen=True)
        assert f"missing setting {name}" in inventory_errors(FEATURES, evidence, changed_model)


def test_new_environment_reads_and_removed_readers_are_detected(evidence) -> None:
    changed = inspect_source({"synthetic.py": 'import os\nx = os.getenv("MENHIR_NEW_FLAG")'})
    assert "unregistered env read MENHIR_NEW_FLAG" in inventory_errors(FEATURES, changed)
    changed.reads = {k: v for k, v in evidence.reads.items() if k != "MENHIR_FRONTIER_TRACE"}
    assert "dead env control MENHIR_FRONTIER_TRACE" in inventory_errors(FEATURES, changed)


def test_env_only_absent_default_drift_is_detected(evidence) -> None:
    changed = dict(FEATURES)
    changed["MENHIR_MCP_TIMEOUT"] = replace(changed["MENHIR_MCP_TIMEOUT"], default="999")
    assert "env-only absent-value drift MENHIR_MCP_TIMEOUT" in inventory_errors(changed, evidence)


def test_legacy_wrapper_cannot_silently_read_another_registered_control(evidence) -> None:
    changed = inspect_source({"synthetic.py":
        '_get_setting(settings, "oauth_enabled", "MENHIR_TRUSTED_PROXY", False)'})
    changed.bindings = evidence.bindings
    assert "legacy environment binding drift oauth_enabled" in inventory_errors(FEATURES, changed)


def test_documentation_detector_rejects_prose_only_mentions() -> None:
    entry = FEATURES["record_detailed_revisions"]
    assert documentation_errors({entry.setting: entry}, "Use MENHIR_RECORD_DETAILED_REVISIONS to opt out")
    assert documentation_errors({entry.setting: entry}, "# MENHIR_RECORD_DETAILED_REVISIONS=false") == []
