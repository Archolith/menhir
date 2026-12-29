"""Compose a host's blind writes into one atomic FalkorDBLite command.

FalkorDBLite has no multi-statement rollback transaction, so a Neo4j-shaped callback that
issues several statements cannot be replayed statement-by-statement: a failure halfway would
leave the earlier writes committed. The backend's established answer (see
``project_publication_statement``) is to capture the statements and issue them as ONE native
command, where a failed postcondition is a native execution error and rolls the whole command
back. This module makes that composition reusable for callbacks whose statements are *blind
writes* -- writes whose returned rows the caller never inspects.

Anything else fails closed before a single write is dispatched:

* a read (no write clause) is refused, because answering it would mean fabricating state;
* a statement with ``RETURN``/``CALL``/``UNION``/``;`` is refused, because its rows or its
  subquery structure cannot be folded into the composed pipeline;
* inspecting the rows a captured write returns raises, so a callback that branches on results
  cannot silently take a wrong path against placeholder data.

Each step contributes a row count. A step that matches nothing contributes zero rather than
killing the pipeline, so a skipped write is detected by the final postcondition instead of
silently committing its predecessors.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

# Preserve literals, quoted identifiers, and comments while rewriting parameter tokens.
_PARAMETER_TOKENS = re.compile(
    r"'(?:''|\\.|[^'\\])*'|\"(?:\"\"|\\.|[^\"\\])*\"|`(?:``|[^`])*`|//[^\n]*|/\*.*?\*/"
    r"|\$(?P<parameter>[A-Za-z_][A-Za-z0-9_]*)",
    re.DOTALL,
)
_WRITE_CLAUSE = re.compile(r"\b(?:CREATE|MERGE|SET|DELETE|DETACH|REMOVE|FOREACH)\b", re.IGNORECASE)
_UNCOMPOSABLE = re.compile(r"\b(?:RETURN|CALL|UNION)\b|;", re.IGNORECASE)


_READ_ONLY_FORBIDDEN = re.compile(
    r"\b(?:CREATE|MERGE|SET|DELETE|DETACH|REMOVE|FOREACH)\b", re.IGNORECASE
)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

#: Explicit bounds on composed Falkor write plans (upstream FalkorDB#1482: CALL {} buffers
#: pending writes without a server-side quota and can OOM on unbounded plans).
MAX_ATOMIC_WRITE_STEPS = 64
MAX_ATOMIC_SNAPSHOT_READS = 32
MAX_ATOMIC_SNAPSHOT_ROWS = 256


class FalkorAtomicWriteUnsupported(NotImplementedError):
    """The callback needs a real transaction, so no write may be dispatched."""


class FalkorAtomicWriteRolledBack(RuntimeError):
    """The command committed nothing: a snapshot or postcondition no longer held."""


class FalkorCommandOutcomeUnknown(RuntimeError):
    """The command returned no single outcome row, so whether it committed is unknown."""


def _strip_literals_and_comments(query: str) -> str:
    """Blank literals, quoted identifiers, comments, and parameter tokens.

    Clause detection must not see the word MERGE inside a string literal, or a read carrying
    such text would be mistaken for a write.
    """
    return _PARAMETER_TOKENS.sub(" ", query)


def _bind_parameters(query: str, parameters: dict[str, Any], name: str) -> str:
    """Namespace one step's parameters so identically named binds cannot collide."""

    def replace(match: re.Match[str]) -> str:
        parameter = match.group("parameter")
        if parameter is None:
            return match.group(0)
        if parameter not in parameters:
            raise ValueError(f"missing atomic write parameter {parameter}")
        return f"${name}.{parameter}"

    return _PARAMETER_TOKENS.sub(replace, query)


def _validated_snapshot_query(query: str, order_by: Sequence[str]) -> tuple[str, ...]:
    """Reject a snapshot read that writes or cannot be re-asked; return its checked order."""
    plain = _strip_literals_and_comments(query or "")
    if _READ_ONLY_FORBIDDEN.search(plain):
        raise FalkorAtomicWriteUnsupported("a snapshot read must not write")
    if not re.search(r"\bRETURN\b", plain, re.IGNORECASE):
        raise FalkorAtomicWriteUnsupported("a snapshot read must RETURN rows to compare")
    if re.search(r"\b(?:CALL|UNION)\b|;", plain, re.IGNORECASE):
        raise FalkorAtomicWriteUnsupported(
            "a snapshot read cannot contain CALL, UNION, or a second statement"
        )
    order = tuple(order_by)
    for column in order:
        if not isinstance(column, str) or not _IDENTIFIER.match(column):
            raise ValueError(f"order_by entries must be plain column names, got {column!r}")
    return order


class _DeferredRows:
    """Rows a captured write cannot know yet. Inspecting them is a hard error."""

    __slots__ = ()

    def _refuse(self, *_args: object, **_kwargs: object) -> NoReturn:
        raise FalkorAtomicWriteUnsupported(
            "a composed Falkor atomic write cannot return rows to its callback; only blind "
            "writes whose results are never inspected can run in one atomic command"
        )

    __len__ = _refuse
    __iter__ = _refuse
    __getitem__ = _refuse
    __bool__ = _refuse

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return "<deferred Falkor atomic write rows>"


#: Public name for hosts that hand captured rows back to a caller (``falkor_publish``).
DeferredRows = _DeferredRows


@dataclass(frozen=True)
class AtomicWriteStep:
    """One statement in the composed command.

    ``count_expression`` is summed server-side into the step's row count. A step that must
    affect an exact number of rows sets ``required``; the final postcondition then rolls the
    whole command back when the count differs. A step may encode its own refusal in the
    expression (yielding 0), which is how a guard rejects a stale input without a client read.
    """

    query: str
    params: dict[str, Any]
    count_expression: str = "1"
    required: int | None = None


@dataclass(frozen=True)
class SnapshotRead:
    """A read the callback branched on, re-asked inside the command before any write lands.

    ``columns`` and ``order_by`` come from what the read actually returned, so the re-read can
    be collected into the same ordered shape and compared. An empty read carries no columns:
    the commit only has to prove it is still empty.
    """

    query: str
    params: dict[str, Any]
    columns: tuple[str, ...]
    order_by: tuple[str, ...]
    rows: list[dict[str, Any]]


@dataclass
class FalkorWritePlan:
    """Falkor adapter for the write plan: reads live and re-checked, writes staged.

    Same surface as ``Neo4jWritePlan``, so one host callback runs on either backend. Nothing
    is dispatched until ``execute_atomic_writes`` commits the composed command.
    """

    _is_falkor_write_plan: bool = field(default=True, init=False, repr=False)
    steps: list[AtomicWriteStep] = field(default_factory=list)
    reads: list[SnapshotRead] = field(default_factory=list)
    lock_keys: list[str] = field(default_factory=list)
    reader: Any = None
    max_steps: int = MAX_ATOMIC_WRITE_STEPS
    max_reads: int = MAX_ATOMIC_SNAPSHOT_READS
    max_snapshot_rows: int = MAX_ATOMIC_SNAPSHOT_ROWS

    def snapshot(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        order_by: Sequence[str],
    ) -> list[dict[str, Any]]:
        if self.reader is None:
            raise ValueError("this plan has no reader to answer snapshot reads")
        if len(self.reads) >= self.max_reads:
            raise FalkorAtomicWriteUnsupported(
                f"atomic write plan exceeded maximum snapshot reads ({self.max_reads})"
            )
        order = _validated_snapshot_query(query, order_by)
        rows = [dict(row) for row in self.reader(query, dict(params or {}))]
        total_rows = sum(len(existing.rows) for existing in self.reads) + len(rows)
        if total_rows > self.max_snapshot_rows:
            raise FalkorAtomicWriteUnsupported(
                f"atomic write plan exceeded maximum snapshot rows ({self.max_snapshot_rows})"
            )
        columns: tuple[str, ...] = ()
        if rows:
            columns = tuple(sorted(rows[0]))
            if any(tuple(sorted(row)) != columns for row in rows):
                raise ValueError("a snapshot read returned inconsistent columns")
            if not order:
                raise ValueError("a non-empty snapshot read requires order_by to be comparable")
            missing = [column for column in order if column not in columns]
            if missing:
                raise ValueError(f"order_by names columns the read does not return: {missing}")
            rows.sort(key=lambda row: tuple(_sort_key(row[column]) for column in order))
        self.reads.append(
            SnapshotRead(
                query=query,
                params=dict(params or {}),
                columns=columns,
                order_by=order,
                rows=rows,
            )
        )
        # The callback gets its own copy: mutating it must not corrupt the expected snapshot.
        return [dict(row) for row in rows]

    def add_step(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        count_expression: str = "1",
        required: int | None = None,
    ) -> None:
        if len(self.steps) >= self.max_steps:
            raise FalkorAtomicWriteUnsupported(
                f"atomic write plan exceeded maximum write steps ({self.max_steps})"
            )
        self.steps.append(
            AtomicWriteStep(
                query=query,
                params=dict(params or {}),
                count_expression=count_expression,
                required=required,
            )
        )

    def hold(self, *keys: str) -> None:
        for key in keys:
            if key not in self.lock_keys:
                self.lock_keys.append(key)

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: object
    ) -> _DeferredRows:
        plain = _strip_literals_and_comments(query or "")
        if not _WRITE_CLAUSE.search(plain):
            raise FalkorAtomicWriteUnsupported(
                "a composed Falkor atomic write cannot answer reads through execute; "
                "declare the read with snapshot(query, order_by=...) so it is re-checked "
                "inside the command"
            )
        if _UNCOMPOSABLE.search(plain):
            raise FalkorAtomicWriteUnsupported(
                "a composed Falkor atomic write accepts only blind writes without "
                "RETURN, CALL, UNION, or a second statement"
            )
        self.add_step(query, params)
        return _DeferredRows()


def _sort_key(value: object) -> tuple[int, str]:
    """Order snapshot rows without assuming the columns' types are mutually comparable."""
    return (0, f"{value}") if isinstance(value, (int, float)) else (1, f"{value}")


def compose_atomic_write(
    steps: list[AtomicWriteStep],
    reads: Sequence[SnapshotRead] = (),
    *,
    max_steps: int = MAX_ATOMIC_WRITE_STEPS,
    max_reads: int = MAX_ATOMIC_SNAPSHOT_READS,
    max_snapshot_rows: int = MAX_ATOMIC_SNAPSHOT_ROWS,
) -> tuple[str, dict[str, Any]]:
    """Fold captured reads and writes into one command that commits everything or nothing.

    Reads are re-asked first. A snapshot that no longer matches leaves zero rows flowing, so
    the write steps never execute and the command returns no ``committed`` row -- the caller
    treats that as a rollback. A write postcondition that fails is a native execution error,
    which rolls back the writes already applied inside the command.
    """
    if not steps:
        raise ValueError("an atomic write requires at least one step")
    if len(steps) > max_steps:
        raise FalkorAtomicWriteUnsupported(
            f"atomic write plan exceeded maximum write steps ({max_steps})"
        )
    if len(reads) > max_reads:
        raise FalkorAtomicWriteUnsupported(
            f"atomic write plan exceeded maximum snapshot reads ({max_reads})"
        )
    if sum(len(read.rows) for read in reads) > max_snapshot_rows:
        raise FalkorAtomicWriteUnsupported(
            f"atomic write plan exceeded maximum snapshot rows ({max_snapshot_rows})"
        )
    parameters: dict[str, Any] = {}
    parts: list[str] = []
    if reads:
        parts.append("WITH true AS gate")
        for index, read in enumerate(reads):
            name, actual = f"read{index}", f"actual{index}"
            parameters[name] = dict(read.params)
            body = _bind_parameters(read.query, read.params, name)
            if read.columns:
                parameters[f"snapshot{index}"] = [
                    {column: row[column] for column in read.columns} for row in read.rows
                ]
                order = ", ".join(read.order_by)
                projection = ", ".join(f"{column}:{column}" for column in read.columns)
                parts.append(
                    f"""
CALL {{ WITH gate
    CALL {{ WITH gate WITH gate WHERE gate {body} }}
    WITH {", ".join(read.columns)} ORDER BY {order}
    RETURN collect({{{projection}}}) AS {actual}
}}
WITH gate, {actual}
WHERE coalesce({actual}=$snapshot{index},false)
WITH gate
"""
                )
            else:
                # Nothing was returned at plan time; prove the read is still empty.
                parts.append(
                    f"""
CALL {{ WITH gate
    CALL {{ WITH gate WITH gate WHERE gate {body} }}
    RETURN count(*) AS {actual}
}}
WITH gate, {actual}
WHERE {actual}=0
WITH gate
"""
                )
    # stage_initial carries every count so far as one list: the row around a CALL must stay as
    # narrow as the narrowest scope inside it (see "Subquery width" in cypher_dialect.py).
    parts.append("WITH [0] AS stage_initial")
    checks: list[str] = []
    for index, step in enumerate(steps):
        name, result, alias = f"step{index}", f"stage{index}", f"rows{index}"
        parameters[name] = dict(step.params)
        body = _bind_parameters(step.query, step.params, name)
        # The inner CALL isolates the step so a write that matches nothing still yields one
        # aggregate row (sum over zero rows is 0) instead of ending the whole pipeline.
        parts.append(
            f"""
CALL {{ WITH stage_initial
    CALL {{ WITH stage_initial WITH stage_initial WHERE stage_initial[0]>=0 {body}
        RETURN {step.count_expression} AS {alias} }}
    RETURN sum({alias}) AS {result}
}}
WITH stage_initial + [{result}] AS stage_initial
"""
        )
        if step.required is not None:
            checks.append(f"{result}={step.required}")
    parts.append(
        "WITH " + ", ".join(f"stage_initial[{index + 1}] AS stage{index}" for index in range(len(steps)))
    )
    guard = " AND ".join(checks) if checks else "true"
    # A zero step is a native execution error, which rolls back every preceding write.
    parts.append(
        f"RETURN size(range(0,0,CASE WHEN {guard} THEN 1 ELSE 0 END)) AS committed"
    )
    return "\n".join(parts), parameters


# --------------------------------------------------------------------------- typed command plan
#
# ``FalkorWritePlan`` above serves hosts whose callbacks are plain blind writes. The typed plan
# below is the same one-command idea for hosts that need more of a transaction: guards that veto
# the command before any write, writes whose counts are postconditions, and aggregate result
# columns the host reads after the commit. It is engine-specific on purpose: Neo4j callers keep
# their native transactions. A host composes its steps, dispatches ``compose()`` as one native
# query, and reads the reply with ``interpret()``; a failed postcondition is a native execution
# error that FalkorDB rolls back in full, so ``interpret`` never sees it. A postcondition is
# checked either as a count bound (a ``range()`` error) or, when ``retryable``, through a
# ``substring()`` error the host may retry instead of treating the command as rolled back for good.

#: Upper bound on the text of one composed command: the query plus the CYPHER parameter header
#: the client sends in front of it. FalkorDB has no per-query memory quota (``QUERY_MEM_CAPACITY``
#: defaults to unlimited), so the bound must be ours.
MAX_COMMAND_BYTES = 32 * 1024 * 1024

#: The error a zero ``range()`` step raises; ``is_postcondition_abort`` matches it. Checked by the
#: live tests against the pinned falkordblite, so a new wording fails loudly instead of silently.
POSTCONDITION_ABORT_TEXT = "step argument to range() can't be 0"

#: The error a ``retryable`` postcondition raises: ``substring()`` given a negative start. No
#: Menhir or Graphiti statement otherwise raises it, unlike a division error, which must stay
#: unmapped. Checked by the live tests too.
RETRYABLE_ABORT_TEXT = "start must be a non-negative integer"

#: The error for a statement past its time limit; ``is_statement_timeout`` matches it. Checked
#: by the live tests too.
STATEMENT_TIMEOUT_TEXT = "Query timed out"

_RETURN_CLAUSE = re.compile(r"\bRETURN\b", re.IGNORECASE)
_PROJECTION_MODIFIERS = re.compile(r"\b(?:ORDER|SKIP|LIMIT|DISTINCT)\b", re.IGNORECASE)
_COMMAND_UNCOMPOSABLE = re.compile(r"\b(?:CALL|UNION)\b|;", re.IGNORECASE)
_LABEL = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")


class FalkorCommandTooLarge(RuntimeError):
    """The composed command is over an explicit bound, so it was never dispatched."""


class FalkorCommandAborted(FalkorAtomicWriteRolledBack):
    """A postcondition failed inside the command and FalkorDB rolled every write back.

    ``failures`` holds the failure names of the checks of the kind that failed: the count bounds
    for a range error, the retryable checks for a substring error. The server's error cannot say
    which check failed, so a host that needs one reason gives its checks of a kind one name.
    """

    def __init__(self, failures: frozenset[str]) -> None:
        super().__init__("a required count failed; the command rolled back: " + ", ".join(sorted(failures)))
        self.failures = failures


@dataclass(frozen=True)
class CommandLimits:
    """Bounds a host sets for its commands; checked before anything is dispatched."""

    max_steps: int = MAX_ATOMIC_WRITE_STEPS
    max_bytes: int = MAX_COMMAND_BYTES


@dataclass(frozen=True)
class CommandGuard:
    """A read that yields one ``veto`` column: null lets the command write, a reason stops it.

    Guards run in order before every write and the first non-null veto wins. A vetoed command
    writes nothing and returns the reason, with no error.
    """

    query: str
    params: dict[str, object]


@dataclass(frozen=True)
class CommandStep:
    """One write. ``at_least``/``exactly`` make its summed row count a postcondition.

    A ``retryable`` postcondition is checked through a substring error instead of the range step,
    so the host can tell a retryable miss from a final one. ``outputs`` are per-row integer
    expressions over the step's own variables, summed into result columns the host reads after
    the commit.
    """

    label: str
    query: str
    params: dict[str, object]
    at_least: int | None = None
    exactly: int | None = None
    failure: str | None = None
    outputs: tuple[tuple[str, str], ...] = ()
    retryable: bool = False


@dataclass(frozen=True)
class CommandOutcome:
    """What one dispatched command did: its veto, or the counts and outputs of its writes."""

    veto: str | None
    counts: dict[str, int]
    outputs: dict[str, dict[str, int]]

    @property
    def committed(self) -> bool:
        return self.veto is None


def _blank_tokens(query: str) -> str:
    """``query`` with literals, quoted names, comments and parameters blanked, same length."""
    return _PARAMETER_TOKENS.sub(lambda match: " " * len(match.group(0)), query)


_SUBQUERY_OPEN = re.compile(r"\bCALL\s*\{", re.IGNORECASE)


def _blank_subqueries(plain: str) -> str:
    """``plain`` with each ``CALL { ... }`` block blanked, same length; refuses unbalanced braces.

    ``plain`` has its literals and comments blanked already, so every brace left is syntax.
    """
    out = list(plain)
    position = 0
    while (match := _SUBQUERY_OPEN.search(plain, position)) is not None:
        depth = 0
        end = None
        for index in range(match.end() - 1, len(plain)):
            if plain[index] == "{":
                depth += 1
            elif plain[index] == "}":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        if end is None:
            raise FalkorAtomicWriteUnsupported("a composed Falkor command step has an unclosed CALL")
        for index in range(match.start(), end + 1):
            out[index] = " "
        position = end + 1
    return "".join(out)


def command_body(query: str, *, subqueries: bool = False) -> str:
    """The write part of a statement, without its final ``RETURN`` projection.

    The composed command counts rows itself, so a statement's own projection is dropped. A
    projection that changes which rows exist (``DISTINCT``, ``ORDER``/``SKIP``/``LIMIT``) or a
    statement that cannot nest (``CALL``, ``UNION``, ``;``) is refused before any dispatch.
    With ``subqueries``, a whole ``CALL { ... }`` block (a ``UNION`` inside it included) is
    allowed, because it nests as one clause; the rest of the statement is checked as before.
    """
    tokens = _blank_tokens(query)
    plain = _blank_subqueries(tokens) if subqueries else tokens
    if _COMMAND_UNCOMPOSABLE.search(plain):
        raise FalkorAtomicWriteUnsupported(
            "a composed Falkor command accepts no CALL, UNION or second statement"
        )
    if not _WRITE_CLAUSE.search(tokens):
        raise FalkorAtomicWriteUnsupported("a composed Falkor command step must write")
    returns = list(_RETURN_CLAUSE.finditer(plain))
    if not returns:
        return query
    if len(returns) > 1:
        raise FalkorAtomicWriteUnsupported("a composed Falkor command step has one RETURN at most")
    start = returns[0].start()
    if _PROJECTION_MODIFIERS.search(plain[start:]) or _WRITE_CLAUSE.search(plain[start:]):
        raise FalkorAtomicWriteUnsupported(
            "a composed Falkor command step must end in a plain projection"
        )
    return query[:start]


# compose() asks every guard twice, once per branch, and exactly one branch must yield its row.
# A guard that reads the clock or a random value could answer differently the second time, so
# both branches, or neither, would run.
_GUARD_NONDETERMINISTIC = re.compile(
    r"`?\b(?:(?:timestamp|rand|randomUUID)`?\s*\("
    r"|(?:date|datetime|localdatetime|localtime|time)`?\s*\(\s*[){])",
    re.IGNORECASE,
)


def _validated_guard(query: str) -> str:
    plain = _blank_tokens(query)
    if _READ_ONLY_FORBIDDEN.search(plain) or _COMMAND_UNCOMPOSABLE.search(plain):
        raise FalkorAtomicWriteUnsupported("a command guard must be a single read")
    # Checked on the raw text: blanking would turn ``datetime($at)`` into an empty call.
    if _GUARD_NONDETERMINISTIC.search(query):
        raise FalkorAtomicWriteUnsupported(
            "a command guard must not read the clock or a random value; pass it as a parameter"
        )
    if not re.search(r"\bAS\s+veto\s*$", plain, re.IGNORECASE):
        raise FalkorAtomicWriteUnsupported("a command guard must end in RETURN ... AS veto")
    return query


def stringified_size(value: object) -> int:
    """Bytes of ``value`` in the client's CYPHER parameter header."""
    try:
        from falkordb.helpers import stringify_param_value
    except ImportError:  # pragma: no cover - the falkor extra is not installed
        import json

        return len(json.dumps(value, default=str).encode())
    return len(str(stringify_param_value(value)).encode())


@dataclass
class FalkorCommandPlan:
    """A typed plan for one atomic FalkorDBLite command: guards, writes, postconditions."""

    limits: CommandLimits = field(default_factory=CommandLimits)
    guards: list[CommandGuard] = field(default_factory=list)
    steps: list[CommandStep] = field(default_factory=list)

    def guard(self, query: str, params: dict[str, object] | None = None) -> None:
        self.guards.append(CommandGuard(_validated_guard(query), dict(params or {})))

    def write(
        self,
        query: str,
        params: dict[str, object] | None = None,
        *,
        label: str,
        at_least: int | None = None,
        exactly: int | None = None,
        failure: str | None = None,
        outputs: dict[str, str] | None = None,
        retryable: bool = False,
        subqueries: bool = False,
    ) -> None:
        if not _LABEL.match(label) or any(step.label == label for step in self.steps):
            raise ValueError(f"command step labels must be unique plain names, got {label!r}")
        for name in outputs or {}:
            if not _LABEL.match(name):
                raise ValueError(f"command output names must be plain names, got {name!r}")
        if (at_least is not None or exactly is not None) and not failure:
            raise ValueError("a command postcondition needs a failure name")
        if retryable and at_least is None and exactly is None:
            raise ValueError("a retryable command postcondition needs at_least or exactly")
        if len(self.steps) >= self.limits.max_steps:
            raise FalkorCommandTooLarge("falkor command over its step limit")
        self.steps.append(
            CommandStep(
                label=label,
                query=command_body(query, subqueries=subqueries),
                params=dict(params or {}),
                at_least=at_least,
                exactly=exactly,
                failure=failure,
                outputs=tuple((outputs or {}).items()),
                retryable=retryable,
            )
        )

    def compose(self) -> tuple[str, dict[str, object]]:
        """One command that writes everything or nothing; refused when over a limit.

        The command is two branches joined by ``UNION ALL``, each re-asking the guards, and
        exactly one of them yields its row. A vetoed command takes the first branch, which
        returns the veto and writes nothing. An unvetoed one takes the second, which runs the
        steps. Gating each step on the veto instead is not enough: a step that aggregates before
        it writes (``WITH count(x) AS c CREATE ...``) gets one row back from the aggregation and
        writes anyway. A branch filtered off at the top never reaches its steps, and FalkorDB
        does not run them; a subquery that receives no row is not a safe gate either, because
        FalkorDB 4.22 crashed on a ``CALL { ... UNION ... }`` that writes inside it (measured on
        4.22, not re-checked on 6.4), so the query keeps its shape.

        The guards' text is therefore sent and read twice; their parameters are bound once. The
        first branch only reads, and FalkorDB runs the branches in order, so the second branch's
        writes cannot change what the first branch's guards saw.
        """
        if not self.steps:
            raise ValueError("a command requires at least one write step")
        parameters: dict[str, object] = {}
        # mx_seed holds the guards' answers and, later, mx_acc the veto and every count, each as
        # one list: the row around a CALL must stay as narrow as the narrowest scope inside it
        # (see "Subquery width" in cypher_dialect.py).
        guard_parts = ["WITH [] AS mx_seed"]
        for index, guard in enumerate(self.guards):
            name = f"mx_g{index}"
            parameters[name] = dict(guard.params)
            body = _bind_parameters(guard.query, guard.params, name)
            guard_parts.append(
                f"CALL {{ WITH mx_seed {body} }}\n"
                f"WITH mx_seed, collect([veto]) AS mx_v{index}\n"
                # One guard row, or the guard itself is wrong: fail closed, write nothing.
                f"WITH mx_seed + [CASE WHEN size(mx_v{index}) = 1 THEN mx_v{index}[0][0] "
                f"ELSE 'guard_cardinality' END] AS mx_seed"
            )
        answers = ", ".join(f"mx_seed[{index}]" for index in range(len(self.guards)))
        veto = f"coalesce({answers})" if answers else "null"
        guard_parts.append(f"WITH {veto} AS mx_veto")
        checks: list[str] = []
        retryable_checks: list[str] = []
        columns: list[str] = ["mx_veto AS veto"]
        vetoed: list[str] = ["mx_veto AS veto"]
        step_parts: list[str] = []
        results: list[str] = []
        for index, step in enumerate(self.steps):
            stage = f"mx_s{index}"
            step_results = [stage] + [f"mx_o{index}_{name}" for name, _ in step.outputs]
            step_parts.append(
                self._step_part(index, step, parameters)
                + f"\nWITH mx_acc + [{', '.join(step_results)}] AS mx_acc"
            )
            results.append(stage)
            vetoed.append(f"0 AS {stage}")
            for name, _ in step.outputs:
                results.append(f"mx_o{index}_{name}")
                vetoed.append(f"0 AS mx_o{index}_{name}")
            step_checks = self._step_checks(stage, step)
            (retryable_checks if step.retryable else checks).extend(step_checks)
        columns.extend(f"{result} AS {result}" for result in results)
        # The unvetoed branch must reach the end with exactly one row: every step is one
        # aggregating subquery, so it always does, but if it ever did not the command would
        # commit and still be unreadable. Collecting the rows, grouped by the (null) veto, lets
        # the range check below roll it back instead; with no row there is no group and the
        # branch yields nothing, which interpret() reports as an unknown outcome.
        unpack = [
            "WITH mx_acc[0] AS mx_veto, collect(mx_acc) AS mx_all",
            "WITH mx_veto, size(mx_all) AS mx_ran, "
            + ", ".join(
                f"mx_all[0][{position}] AS {result}" for position, result in enumerate(results, start=1)
            ),
        ]
        checks.insert(0, "mx_ran = 1")
        guard = " AND ".join(checks)
        # A zero range step is a native execution error, which rolls back every write.
        columns.append(
            f"size(range(0,0,CASE WHEN mx_veto IS NOT NULL OR ({guard}) THEN 1 ELSE 0 END)) AS mx_ok"
        )
        vetoed.append("1 AS mx_ok")
        # A retryable check fails a substring() start instead, after the range column, so the range
        # error of an ordinary check is the one the server reports when both fail.
        if retryable_checks:
            retry_guard = " AND ".join(retryable_checks)
            columns.append(
                f"size(substring('a',CASE WHEN mx_veto IS NOT NULL OR ({retry_guard}) "
                "THEN 0 ELSE -1 END,0)) AS mx_ok2"
            )
            vetoed.append("0 AS mx_ok2")
        guards = "\n".join(guard_parts)
        query = "\n".join([
            guards,
            "WITH mx_veto WHERE mx_veto IS NOT NULL",
            "RETURN " + ", ".join(vetoed),
            "UNION ALL",
            guards,
            "WITH mx_veto WHERE mx_veto IS NULL",
            "WITH [mx_veto] AS mx_acc",
            *step_parts,
            *unpack,
            "RETURN " + ", ".join(columns),
        ])
        self._check_size(query, parameters)
        return query, parameters

    @staticmethod
    def _step_checks(stage: str, step: CommandStep) -> list[str]:
        """The count checks of ``step``, as expressions over its summed count column."""
        checks: list[str] = []
        if step.at_least is not None:
            checks.append(f"{stage} >= {int(step.at_least)}")
        if step.exactly is not None:
            checks.append(f"{stage} = {int(step.exactly)}")
        return checks

    @staticmethod
    def _step_part(index: int, step: CommandStep, parameters: dict[str, object]) -> str:
        name, rows, stage = f"mx_p{index}", f"mx_r{index}", f"mx_s{index}"
        parameters[name] = dict(step.params)
        body = _bind_parameters(step.query, step.params, name)
        inner = [f"1 AS {rows}"] + [f"({expr}) AS mx_i{index}_{out}" for out, expr in step.outputs]
        outer = [f"sum({rows}) AS {stage}"] + [
            f"sum(mx_i{index}_{out}) AS mx_o{index}_{out}" for out, _ in step.outputs
        ]
        # The inner CALL isolates the step: a write that matches nothing still yields one
        # aggregate row (a sum over no rows is 0) instead of ending the pipeline before the
        # postconditions are checked. The veto gate is compose()'s branch filter; the WHERE on
        # the veto here is always true where the step runs, a second guard, not the gate.
        return (
            f"CALL {{ WITH mx_acc\n"
            f"    CALL {{ WITH mx_acc WITH mx_acc WHERE mx_acc[0] IS NULL {body}\n"
            f"        RETURN {', '.join(inner)} }}\n"
            f"    RETURN {', '.join(outer)} }}"
        )

    def _check_size(self, query: str, parameters: dict[str, object]) -> None:
        size = len(query.encode()) + sum(
            len(key.encode()) + 4 + stringified_size(value) for key, value in parameters.items()
        )
        if size > self.limits.max_bytes:
            # No numbers in the text: the failure classifier greps persisted error text.
            raise FalkorCommandTooLarge("falkor command over its byte limit")

    def interpret(self, rows: Sequence[dict[str, object]]) -> CommandOutcome:
        """The outcome of a dispatched ``compose()`` command from its single reply row."""
        if len(rows) != 1:
            raise FalkorCommandOutcomeUnknown(
                f"the composed command returned {len(rows)} outcome rows, not one"
            )
        [row] = rows
        veto = row.get("veto")
        counts = {step.label: int(row.get(f"mx_s{i}") or 0) for i, step in enumerate(self.steps)}
        outputs = {
            step.label: {name: int(row.get(f"mx_o{i}_{name}") or 0) for name, _ in step.outputs}
            for i, step in enumerate(self.steps)
        }
        return CommandOutcome(veto=None if veto is None else str(veto), counts=counts, outputs=outputs)

    def aborted(self) -> FalkorCommandAborted:
        """The error for an ordinary (non-retryable) postcondition abort of this plan."""
        return FalkorCommandAborted(self._failures(retryable=False))

    def abort_for(self, error: BaseException) -> FalkorCommandAborted | None:
        """The abort ``error`` reports for this plan, or None when it reports another failure."""
        if is_postcondition_abort(error):
            return FalkorCommandAborted(self._failures(retryable=False))
        if (
            type(error).__name__ == "ResponseError"
            and str(error) == RETRYABLE_ABORT_TEXT
            and any(step.retryable for step in self.steps)
        ):
            return FalkorCommandAborted(self._failures(retryable=True))
        return None

    def _failures(self, *, retryable: bool) -> frozenset[str]:
        """The failure names of the plan's steps of one kind; one server error names one kind."""
        return frozenset(
            step.failure for step in self.steps if step.failure and step.retryable is retryable
        )


def is_postcondition_abort(error: BaseException) -> bool:
    """Whether ``error`` is the server's rollback for a failed ``compose()`` postcondition."""
    return type(error).__name__ == "ResponseError" and POSTCONDITION_ABORT_TEXT in str(error)


def is_statement_timeout(error: BaseException) -> bool:
    """Whether ``error`` is the server stopping a statement at its time limit.

    The server undoes the statement before it replies. A client-side socket timeout has another
    type and proves nothing, because the server may still be running the statement.
    """
    return type(error).__name__ == "ResponseError" and str(error) == STATEMENT_TIMEOUT_TEXT


#: Server rejections of a statement that were probed on engine 6.4 and observed to
#: leave no trace of the same command's writes; anything else stays ambiguous.
_STATEMENT_REJECTED_PATTERNS = (
    re.compile(
        r"(?:Invalid input .+?: expected .+|Unexpected clause following \w+), errCtx: .*, pos \d+",
        re.DOTALL,
    ),
    re.compile(r"Unknown function '[^'\s]+'"),
    re.compile(r"'[^'\s]+' not defined"),
    re.compile(r"Parameter \S+ not found"),
    re.compile(r"unique constraint violation on node of type [^'\s]+"),
    re.compile(
        r"mandatory constraint violation: node with label [^'\s]+ missing property [^'\s]+"
    ),
    re.compile(re.escape("ArgumentError: step argument to range() can't be 0")),
    re.compile(re.escape("Type mismatch: expected String or Null but was Integer")),
    re.compile(re.escape("Division by zero")),
    re.compile(
        re.escape(
            "Property values can only be of primitive types or arrays of primitive types"
        )
    ),
    re.compile(r"Cannot merge node using null property value for key '[^'\s]+'"),
)


def is_statement_rejected(error: BaseException) -> bool:
    """Whether ``error`` is a server rejection that proves the statement wrote nothing.

    Only an exact allowlisted server text counts: the server rolls the whole command back, writes
    made before the failure included, while anything unrecognised stays ambiguous.
    """
    if type(error).__name__ != "ResponseError":
        return False
    text = str(error)
    return any(pattern.fullmatch(text) for pattern in _STATEMENT_REJECTED_PATTERNS)
