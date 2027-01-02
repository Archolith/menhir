import json

from menhir.domain.impact import reverse_impact
from scripts.section_audit.__main__ import main
from scripts.section_audit.blast_radius import audit_adapter

from ._factory import OWNED, build_repo, commit_all, head_sha


def test_pinned_cli_reads_tree_and_refuses_unknown_path(tmp_path, capsys) -> None:
    root = build_repo(tmp_path)
    args = ["--root", str(root)]
    assert main([*args, "blast-radius", OWNED]) == 2
    pinned = [*args, "--ref", "HEAD", "blast-radius"]
    assert main([*pinned, OWNED]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["revision"] == head_sha(root)
    assert data["status"] == "complete"
    assert any(w["caller"] == "S1.3.5" for w in data["witnesses"])
    assert main([*pinned, "absent.py"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"


def test_export_round_trip(tmp_path, capsys) -> None:
    from menhir.mcp.tools.recall.impact_providers import AuditProvider, ImpactRequest

    root = build_repo(tmp_path)
    args = ["--root", str(root)]
    assert main([*args, "export-impact"]) == 2
    assert main([*args, "--ref", "HEAD", "export-impact"]) == 0
    (tmp_path / "links.json").write_text(capsys.readouterr().out, encoding="utf8")
    provider = AuditProvider(tmp_path, {"snapshot": "links.json"})
    request = ImpactRequest("sample", (OWNED, "absent.py"), head_sha(root), True)
    report = provider.inspect(request)
    assert report.status.startswith("partial")
    assert any("S1.3.5" in row and "owns" in row for row in report.details)


def test_optional_history_is_pinned_and_round_trips(tmp_path, capsys) -> None:
    from menhir.mcp.tools.recall.impact_providers import AuditProvider, ImpactRequest

    root = build_repo(tmp_path)
    revision = head_sha(root)
    with (root / OWNED).open("a") as stream:
        stream.write("# later change\n")
    commit_all(root, "later change")
    args = ["--root", str(root), "--ref", revision, "export-impact"]
    assert main(args) == 0
    assert "test_history" not in json.loads(capsys.readouterr().out)
    assert main([*args, "--test-history"]) == 0
    output = capsys.readouterr().out
    # The synthetic baseline follows the commit that created the source.
    assert json.loads(output)["test_history"][OWNED] == [1]
    (tmp_path / "links.json").write_text(output, encoding="utf8")
    provider = AuditProvider(tmp_path, {"snapshot": "links.json", "suggest_tests": True})
    report = provider.inspect(ImpactRequest("sample", (OWNED,), revision, True))
    assert any("Review suggestion: tests/test_owned.py" in line for line in report.details)


def test_distinct_roles_evidence_only_and_replaced_review() -> None:
    units = {
        "owner": {"owns": ["a"], "watches": ["a"], "tests": ["b"]},
        "watch": {"owns": [], "watches": ["a"], "tests": []},
        "extra": {"owns": [], "watches": [], "tests": []},
    }
    reviews = [
        {
            "unit": "watch",
            "review_uuid": "past",
            "evidence": {"files": [{"path": "b"}]},
        },
        {
            "unit": "watch",
            "review_uuid": "latest",
            "supersedes_review_uuid": "past",
            "evidence": {"files": []},
        },
        {
            "unit": "extra",
            "review_uuid": "active",
            "evidence": {"files": [{"path": "a"}]},
        },
    ]
    source = audit_adapter("sha", ["a", "b", "unrelated"], units, reviews)
    result = reverse_impact(source, "a")
    assert result["revision"] == "sha" and result["count"] == 3
    assert [w["path"][0]["relation"] for w in result["witnesses"]] == [
        "evidence",
        "owns, watches",
        "watches",
    ]
    assert reverse_impact(source, "b")["count"] == 1
    assert reverse_impact(source, "unrelated")["count"] == 0
    assert reverse_impact(source, "absent")["status"] == "unavailable"
