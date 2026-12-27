"""Stop a local run of the whole suite before it starts; the full suite belongs to CI.

Required because agents kept running every test locally after a small change, which takes many
minutes and duplicates what CI does on push. A run is "full" when it names no test file, node or
-k selection. CI and xdist workers are never stopped; MENHIR_FULL_SUITE_LOCAL=1 lets it through.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

BYPASS = "MENHIR_FULL_SUITE_LOCAL"

MESSAGE = (
    "This would run the FULL Menhir test suite locally. Should you be running all of it here, or "
    "letting CI do it? The merge queue runs the full suite before anything reaches main; locally, "
    "run only the tests for what you changed (python scripts/select_tests.py --base origin/main). If you really need everything here, rerun "
    f"with {BYPASS}=1."
)


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() not in ("", "0", "false", "no")


def is_full_local_run(
    args: Sequence[str],
    *,
    rootdir: Path,
    invocation_dir: Path,
    env: Mapping[str, str],
    keyword: str = "",
) -> bool:
    """True when this is a local, non-bypassed run of the whole suite."""
    if _truthy(env.get("CI")) or _truthy(env.get("GITHUB_ACTIONS")):
        return False
    if env.get("PYTEST_XDIST_WORKER") or _truthy(env.get(BYPASS)):
        return False
    if keyword.strip():
        return False  # -k narrows the run
    whole = {rootdir.resolve(), (rootdir / "tests").resolve()}
    for arg in args:
        if "::" in arg:
            return False
        path = Path(arg)
        if not path.is_absolute():
            path = invocation_dir / path
        if path.resolve() not in whole:
            return False
    return True
