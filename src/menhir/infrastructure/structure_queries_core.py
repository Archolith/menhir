"""Shared constants and helpers for the structure-query writer modules.

Part of menhir.infrastructure.structure_queries; re-exported by that facade.
"""

from __future__ import annotations

import logging
import re
import shlex
from typing import Any
from uuid import (
    UUID,
    uuid5,
)

from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.structure_paths import normalize_query_path
from menhir.domain.utils import (
    source_confidence_for,
    symbol_structure_path,
)
from menhir.infrastructure.project_scanner import SymbolEntry


# Kept under the original logger name after the split into topic modules.
logger = logging.getLogger("menhir.infrastructure.structure_queries")

#: Rows blast_radius returns before it reports truncation (#683).
_FUNCTION_CALLER_CAP = 30
_RELATED_MEMORY_CAP = 10


_TEST_FILE_NAME = re.compile(
    r"^(test_.+\.py|.+_test\.py|.+_test\.go|.+\.(test|spec)\.(ts|tsx|js|jsx))$"
)
#: Runners that take no file arguments: they run their stack root's suite.
_SUITE_RUNNERS = frozenset({"cargo test", "mvn test"})


def _is_suite_runner(runner: str) -> bool:
    # Gradle task paths (`./gradlew :app:test`) select a sub-project, not files.
    return runner in _SUITE_RUNNERS or runner.startswith(("./gradlew", "gradle "))


def _test_selection(test_path: str) -> str | None:
    """What to run for a test-role file reached through imports (#681).

    A test file runs itself; a `conftest.py` affects every test beneath it, so its directory
    runs; any other helper under tests/ selects nothing itself -- the tests importing it are
    reached by the same traversal.
    """
    name = test_path.rsplit("/", 1)[-1]
    if _TEST_FILE_NAME.match(name):
        return test_path
    if name == "conftest.py":
        parent = test_path.rsplit("/", 1)[0] if "/" in test_path else ""
        return f"{parent}/" if parent else "./"
    return None


def _runner_by_extension(test_path: str) -> str:
    """Fallback for graphs written before the scanner stamped runners."""
    if test_path.endswith((".py", "/")):
        return "pytest"
    return ""


def _cd(stack_root: str, body: str) -> str:
    if stack_root in ("", "."):
        return body
    return f"cd {shlex.quote(stack_root.rstrip('/'))} && {body}"


def _quoted_task_runner(runner: str) -> str:
    """Gradle takes the test task as one argument: a task path with a space must be quoted."""
    for wrapper in ("./gradlew ", "gradle "):
        if runner.startswith(wrapper):
            return wrapper + shlex.quote(runner[len(wrapper):])
    return runner


def _command_for(stack_root: str, runner: str, tests: list[str]) -> str:
    """One runnable command: from the stack root, with (shell-quoted) paths relative to it."""
    prefix = "" if stack_root in ("", ".") else stack_root.rstrip("/") + "/"

    def rel(path: str) -> str:
        if path == "./":
            return "."
        return path[len(prefix):] if prefix and path.startswith(prefix) else path

    if _is_suite_runner(runner):
        body = _quoted_task_runner(runner)
    elif runner == "go test":
        # Go selects packages (directories), never files.
        dirs = sorted(
            {"./" + rel(t).rsplit("/", 1)[0] if "/" in rel(t) else "." for t in tests}
        )
        body = "go test " + " ".join(shlex.quote(d) for d in dirs)
    else:
        body = f"{runner} " + " ".join(shlex.quote(rel(t)) for t in sorted(tests))
    return _cd(stack_root, body)


def _suite_command(stack_root: str, runner: str) -> str:
    """The whole suite at one stack root, for when no specific test was selected."""
    if runner == "go test":
        body = "go test ./..."
    elif runner == "npm test --":
        body = "npm test"
    else:
        body = _quoted_task_runner(runner)
    return _cd(stack_root, body)


def _parenthesised_cd(command: str) -> str:
    """A bare `cd` line would move the shell for every line after it in the same block."""
    if not command.startswith("cd "):
        return command
    return f"({command})"


def _join_test_commands(commands: list[str], notes: list[str] | None = None) -> str:
    """Join command lines into one shell block, keeping each `cd` line's directory change local.

    A trailing note travels beside its command and is appended only after the command has been
    parenthesised: a quoted stack root may itself contain `  # `, so the joined line cannot be
    split on that separator afterwards (F13).
    """
    if notes is None:
        notes = [""] * len(commands)
    if len(commands) > 1:
        commands = [_parenthesised_cd(command) for command in commands]
    return "\n".join(f"{command}{note}" for command, note in zip(commands, notes))


def _normalize_structure_path(path: str) -> str:
    """Stored `structure_path` spelling of a caller path, with no project root known.

    Kept as the one entry point older code and tests use; it is `normalize_query_path`, so there
    is a single normalizer and the coverage check cannot drift from the traversal (#679).
    """
    return normalize_query_path(path)



def _scrub_signature(signature: str) -> str:
    """Redact recognised credentials in a symbol signature before it is stored.

    The scanner already elides text literals from defaults; this covers signatures that reach
    the writer another way (caller-built structure payloads), including unquoted tokens, and
    follows the configured policy (``refuse`` raises, ``off`` stores as given).
    """
    if not signature:
        return signature
    return str(ensure_scrubbed(signature))


def _set_properties(record: dict[str, Any], keys: tuple[str, ...]) -> dict[str, str]:
    """Return the optional node properties that are actually set, as strings.

    Neo4j returns an unset property as a PRESENT key whose value is ``None``, so
    ``str(record.get(key, default))`` yields the truthy string ``"None"`` and defeats every
    downstream ``or default`` fallback. Scanner-indexed documents carry no ``document_type``,
    which is how generated Beacon manifests came to publish ``role: None`` (PR #125 F1). An unset
    property is therefore omitted, never stringified; readers apply their own documented default.
    """
    return {key: str(record[key]) for key in keys if record.get(key) is not None}


#: The source label every node written by the project scanner carries.
STRUCTURE_SOURCE = "project-scan"

#: Derived, never restated. This module used to name SOURCE_CONFIDENCE_STRUCTURAL directly, which is
#: how it silently drifted from `source_confidence_for` -- both were right in isolation and disagreed
#: with each other for 48,781 production entities. Deriving it means the two cannot part again.
STRUCTURE_SOURCE_CONFIDENCE = source_confidence_for(STRUCTURE_SOURCE)

# Frozen namespace for project identities that exist only because another project's scan named
# them. These ids are placeholders until the project is scanned directly and its settled identity
# overwrites the inferred one. A namespace constant (rather than NAMESPACE_URL at each call site)
# makes the allocation contract explicit and prevents the CALLS and CONTAINS_REPO writers from
# drifting into independent identity spaces.
_INFERRED_PROJECT_ID_NAMESPACE = UUID("b872ff47-dd11-5845-9702-6e0eef2730fd")


def _inferred_project_id(project_name: str) -> str:
    """Return the stable placeholder identity shared by every inferred-project writer."""
    return str(uuid5(_INFERRED_PROJECT_ID_NAMESPACE, project_name))


# Both inferred edge writers splice in this exact prefix. New targets MERGE on the live composite
# uniqueness constraint, so concurrent writers all contend for one (project_id, path) key. The
# legacy lookup is a compatibility bridge: once a direct scan has replaced the placeholder id with
# the settled id, later inferred edges must reuse that row rather than recreate the placeholder.
_INFERRED_PROJECT_TARGET_CYPHER = """
            OPTIONAL MATCH (legacy:Entity {
                structure_project: $target_name,
                structure_path: '.',
                structure_role: 'project'
            })
            WITH head(collect(legacy)) AS existing
            CALL {
                WITH existing
                WITH existing WHERE existing IS NOT NULL
                RETURN existing AS target
                UNION
                WITH existing
                WITH existing WHERE existing IS NULL
                MERGE (target:Entity {
                    structure_project_id: $target_project_id,
                    structure_path: '.'
                })
                ON CREATE SET
                    target.uuid = $uuid,
                    target.identity_source = 'inferred',
                    target.content = $target_name,
                    target.type = 'SEMANTIC',
                    target.scope = 'PERSISTENT',
                    target.source = 'project-scan',
                    target.source_confidence = $sc_inferred,
                    target.user_flagged = false,
                    target.group_id = '',
                    target.session_id = $session_id,
                    target.user_id = $user_id,
                    target.created_at = $now,
                    target.last_accessed = $now
                RETURN target
            }
            SET target.structure_project = $target_name,
                target.structure_role = 'project',
                target.name = $target_name,
                target.structure_project_id = coalesce(
                    target.structure_project_id, $target_project_id
                ),
                target.identity_source = coalesce(target.identity_source, 'inferred')
            WITH target
"""

_ENTITY_DEFAULTS: dict[str, Any] = {
    "type": "SEMANTIC",
    "scope": "PERSISTENT",
    "source": STRUCTURE_SOURCE,
    "source_confidence": STRUCTURE_SOURCE_CONFIDENCE,
    "user_flagged": False,
    "group_id": "",
    "summary": "",
}

# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _symbol_path(sym: SymbolEntry) -> str:
    """Compute the fully qualified structure_path for a symbol node.

    Delegates to the shared `domain.utils.symbol_structure_path` (SSOT-12) so
    this and `project_scanner._sym_path` can never independently drift.
    """
    return symbol_structure_path(sym.file_path, sym.name, sym.parent)
