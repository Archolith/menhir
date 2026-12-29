"""Offline checks for the section audit's GitHub evidence fallback."""

import json
from pathlib import Path

import pytest

from scripts.section_audit import verification as v
from scripts.section_audit.__main__ import main
from scripts.section_audit.evidence import (
    compute_coverage,
    load_records,
    validate_records,
)
from scripts.section_audit.inventory import build_inventory
from scripts.section_audit.registry import load_registry

from ._factory import build_repo, commit_all, run_git, save_json, write_file

NODE = "tests/test_owned.py::test_owned"
SHA = "a" * 40
STAMP = "2026-12-27T17:42:19.1096746Z "
LOG = f'{STAMP}[command]"git.exe" log -1 --format=%H\r\n{STAMP}{SHA}\r\n{STAMP}[gw2] [ 72%] PASSED {NODE} \r\n'
JOB = "offline-shard (windows-latest, py3.12, 1/2)"
REPO = "Archolith/menhir"


@pytest.mark.parametrize(
    "log",
    [
        LOG.replace(NODE, NODE + "_extra"),
        LOG.replace(NODE, NODE + "[case]"),
        LOG.replace("PASSED", "SKIPPED"),
        LOG.replace("PASSED", "FAILED"),
        LOG.replace("PASSED", "XFAIL"),
        LOG + LOG.splitlines(keepends=True)[-1],
    ],
)
def test_no_credit_for_other_or_ambiguous_results(log: str) -> None:
    assert v._result(log, NODE) != (SHA, "PASSED")


def test_parallel_and_serial_results() -> None:
    serial = LOG.replace(f"[gw2] [ 72%] PASSED {NODE}", f"{NODE} PASSED [100%]")
    assert v._result(serial, NODE) == v._result(LOG, NODE) == (SHA, "PASSED")
    assert v._result(serial, NODE + "_other") is None


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = build_repo(tmp_path)
    run_git(root, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    write_file(root, v._WORKFLOW, "name: tests\n")
    write_file(
        root, "tests/test_owned.py", "import menhir.helper\ndef test_owned(): pass\n"
    )
    write_file(root, "src/menhir/helper.py", "from . import inner\n")
    write_file(root, "src/menhir/inner.py", "value = 1\n")
    write_file(root, "tests/conftest.py", "# fixture\n")
    write_file(root, "uv.lock", "locked\n")
    commit_all(root, "test inputs")
    return root


def snapshot(root: Path, local: str, capsys: pytest.CaptureFixture[str]) -> dict:
    args = [
        "--root",
        str(root),
        "--ref",
        "HEAD",
        "snapshot",
        "S1.3.5",
        "--audit",
        "A01",
        "--test",
        NODE,
        "--local-result",
        local,
    ]
    if local == "blocked":
        args += ["--ci-job", "offline-shard (windows-latest,"]
    assert main(args) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("local", ["pass", "fail"])
def test_local_never_searches(
    repo: Path,
    local: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(v, "_api", lambda _: pytest.fail("unexpected lookup"))
    record = snapshot(repo, local, capsys)
    (item,) = record["evidence"]["test_results"]
    assert item["result"] == local
    assert item.get("verification") == ("verified-local" if local == "pass" else None)


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "test",
        "dependency",
        "lock",
        "truncated",
        "offline",
        "job",
        "fork",
        "failure",
        "skipped",
        "assertion",
    ],
)
def test_ci_fallback(
    repo: Path,
    change: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    blobs = build_inventory(repo, ref="HEAD").blobs.copy()
    if change in ("test", "dependency", "lock"):
        del blobs[
            {
                "test": "tests/test_owned.py",
                "dependency": "src/menhir/inner.py",
                "lock": "uv.lock",
            }[change]
        ]

    def api(endpoint: str) -> str:
        if change == "offline":
            raise v.GitEvidenceError("unavailable")
        if "/workflows/" in endpoint:
            return json.dumps(
                {
                    "workflow_runs": [
                        {
                            "path": v._WORKFLOW,
                            "id": 5,
                            "head_repository": {
                                "full_name": "other/repo" if change == "fork" else REPO
                            },
                        }
                    ]
                }
            )
        if "/runs/5/jobs" in endpoint:
            return json.dumps(
                {
                    "jobs": [
                        {
                            "id": 7,
                            "name": "linux" if change == "job" else JOB,
                            "conclusion": "failure"
                            if change == "failure"
                            else "success",
                        }
                    ]
                }
            )
        if endpoint.endswith("/jobs/7/logs"):
            if change == "assertion":
                return LOG.replace("PASSED", "FAILED")
            return LOG.replace("PASSED", "SKIPPED") if change == "skipped" else LOG
        assert endpoint.endswith(f"/git/trees/{SHA}?recursive=1")
        return json.dumps(
            {
                "truncated": change == "truncated",
                "tree": [
                    {"type": "blob", "path": p, "sha": b} for p, b in blobs.items()
                ],
            }
        )

    monkeypatch.setattr(v, "_api", api)
    record = snapshot(repo, "blocked", capsys)
    (result,) = record["evidence"]["test_results"]
    assert record["verdicts"][0]["verdict"] == "not_run"
    if change == "assertion":
        assert result["result"] == "fail" and "verification" not in result
        return
    if change != "none":
        assert result["verification"] == "blocked" and result["result"] == "not_run"
        assert record["unknowns"]
        return
    assert result["verification"] == "verified-ci" and result["result"] == "pass"
    assert SHA in result["command"] and "/runs/5/job/7" in result["command"]
    assert "tests/conftest.py" in {f["path"] for f in record["evidence"]["files"]}
    record["reviewer"] = "Reviewer"
    record["verdicts"][0].update(verdict="pass", notes="Checked the contract")
    save_json(repo, f".agent/audit/records/{record['review_uuid']}.json", record)
    commit_all(repo, "file review")
    inv = build_inventory(repo)
    reg = load_registry(inv)
    loaded = load_records(inv)
    assert not validate_records(inv, reg, loaded)
    result["verification"] = "blocked"
    save_json(repo, f".agent/audit/records/{record['review_uuid']}.json", record)
    assert validate_records(inv, reg, load_records(inv))
    result["verification"] = "verified-ci"
    save_json(repo, f".agent/audit/records/{record['review_uuid']}.json", record)
    for state in ("current", "stale"):
        coverage = compute_coverage(inv, reg, loaded)
        unit = next(u for u in coverage["units"] if u["id"] == "S1.3.5")
        assert next(c for c in unit["cells"] if c["audit"] == "A01")["state"] == state
        write_file(repo, "src/menhir/inner.py", "value = 2\n")


@pytest.mark.parametrize(
    "log",
    [
        LOG.replace(SHA, "abc"),
        LOG + LOG,
        LOG.splitlines(keepends=True)[-1] + LOG,
    ],
)
@pytest.mark.parametrize("status", ["PASSED", "FAILED"])
def test_unattributed_outcome_stops_search(log: str, status: str) -> None:
    log = log.replace("PASSED", status)
    with pytest.raises(v.GitEvidenceError, match="unique checkout"):
        v._result(log, NODE)
    assert v._result(log, NODE + "_other") is None


def test_failure_survives_duplicate_outcomes() -> None:
    assert v._result(LOG + f"{STAMP}{NODE} FAILED [100%]\n", NODE) == (SHA, "FAILED")
    failed = LOG.replace("PASSED", "FAILED")
    assert v._result(failed + LOG.splitlines(keepends=True)[-1], NODE) == (
        SHA,
        "FAILED",
    )


def test_newer_unattributed_failure_blocks_older_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {"id": i, "path": v._WORKFLOW, "head_repository": {"full_name": REPO}}
        for i in (2, 1)
    ]

    def api(endpoint: str) -> str:
        if "/workflows/" in endpoint:
            return json.dumps({"workflow_runs": runs})
        if "/runs/" in endpoint:
            job_id = int(endpoint.split("/runs/")[1].split("/")[0])
            job = {
                "id": job_id,
                "name": JOB,
                "conclusion": "success" if job_id == 1 else "failure",
            }
            return json.dumps({"jobs": [job]})
        if endpoint.endswith("/jobs/2/logs"):
            return LOG.replace(SHA, "unknown").replace("PASSED", "FAILED")
        assert endpoint.endswith("/jobs/1/logs")
        return LOG

    monkeypatch.setattr(v, "_api", api)
    record = {
        "repository": REPO,
        "reviewed_commit": SHA,
        "evidence": {
            "files": [{"path": v._WORKFLOW, "blob": SHA}],
            "test_results": [],
            "configurations": [],
        },
        "unknowns": [],
    }
    v.attach_result(record, NODE, "blocked", JOB)
    assert record["evidence"]["test_results"][0]["verification"] == "blocked"
    assert "unique checkout" in record["unknowns"][0]
