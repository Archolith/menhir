"""Compose a host's blind writes into one atomic FalkorDBLite command.

FalkorDBLite has no multi-statement rollback transaction, so a Neo4j-shaped callback that
issues several statements cannot be replayed statement-by-statement: a failure halfway would
leave the earlier writes committed. The backend's established answer (see
``_project_publication_statement``) is to capture the statements and issue them as ONE native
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
"""
                )
    parts.append("WITH 0 AS stage_initial")
    checks: list[str] = []
    previous = "stage_initial"
    for index, step in enumerate(steps):
        name, result, alias = f"step{index}", f"stage{index}", f"rows{index}"
        parameters[name] = dict(step.params)
        body = _bind_parameters(step.query, step.params, name)
        # The inner CALL isolates the step so a write that matches nothing still yields one
        # aggregate row (sum over zero rows is 0) instead of ending the whole pipeline.
        parts.append(
            f"""
CALL {{ WITH {previous}
    CALL {{ WITH {previous} WITH {previous} WHERE {previous}>=0 {body}
        RETURN {step.count_expression} AS {alias} }}
    RETURN sum({alias}) AS {result}
}}
"""
        )
        if step.required is not None:
            checks.append(f"{result}={step.required}")
        previous = result
    guard = " AND ".join(checks) if checks else "true"
    # A zero step is a native execution error, which rolls back every preceding write.
    parts.append(
        f"RETURN size(range(0,0,CASE WHEN {guard} THEN 1 ELSE 0 END)) AS committed"
    )
    return "\n".join(parts), parameters
