"""Opt-in pytest session timing hook for Menhir's noticing layer.

When ``MENHIR_TEST_TIMING_LOG`` is set to a file path, records one compact,
identifier-only JSONL row per pytest session (suite label, duration_ms, exit
code, collected/passed/failed/skipped/error counts). No command lines, raw
filesystem paths, test names, or tracebacks are ever written.

Disabled by default (zero overhead when ``MENHIR_TEST_TIMING_LOG`` is unset).
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENV_TIMING_LOG = "MENHIR_TEST_TIMING_LOG"


def derive_suite_label(args: list[str]) -> str:
    """Derive a coarse, path-free suite label from pytest positional targets."""
    targets = [a for a in args if a and not a.startswith("-")]
    if not targets:
        return "full_suite"
    if len(targets) == 1:
        raw = targets[0].split("::", 1)[0].replace("\\", "/")
        name = raw.rstrip("/").split("/")[-1]
        name = name.removesuffix(".py")
        return name or "suite"
    return f"multi_{len(targets)}_targets"


class NoticingTimingPlugin:
    """Lightweight pytest plugin recording session-level duration and counts."""

    def __init__(self, log_path: Path, *, repo: str = "menhir") -> None:
        self.log_path = log_path
        self.repo = repo
        self._start_monotonic = time.monotonic()
        self._collected = 0
        self._passed = 0
        self._failed = 0
        self._skipped = 0
        self._errors = 0

    def pytest_collection_modifyitems(self, items: list[Any]) -> None:
        self._collected = len(items)

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.when == "call":
            if report.passed:
                self._passed += 1
            elif report.failed:
                self._failed += 1
            elif report.skipped:
                self._skipped += 1
        elif report.when in {"setup", "teardown"}:
            if report.failed:
                self._errors += 1
            elif report.when == "setup" and report.skipped:
                self._skipped += 1

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        # Skip xdist worker processes so only the controller records one row per run.
        if hasattr(session.config, "workerinput"):
            return
        duration_ms = max(0, int((time.monotonic() - self._start_monotonic) * 1000))
        now = datetime.now(timezone.utc)
        suite = derive_suite_label(list(session.config.args))
        record = {
            "run_id": f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}",
            "repo": self.repo,
            "suite": suite,
            "at": now.isoformat(),
            "duration_ms": duration_ms,
            "exit_code": int(exitstatus),
            "collected": self._collected,
            "passed": self._passed,
            "failed": self._failed,
            "skipped": self._skipped,
            "errors": self._errors,
        }
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(record, sort_keys=True) + "\n")
        except OSError:
            # Never break a test run if the timing sink is unwritable (e.g., read-only sandbox).
            pass


def maybe_register_timing_plugin(config: Any) -> None:
    """Register :class:`NoticingTimingPlugin` if ``MENHIR_TEST_TIMING_LOG`` is set."""
    raw_path = os.environ.get(ENV_TIMING_LOG, "").strip()
    if not raw_path:
        return
    if hasattr(config, "workerinput"):
        return
    config.pluginmanager.register(NoticingTimingPlugin(Path(raw_path)), name="menhir_noticing_timing")
