"""`menhir saga` -- operator commands for stranded saga journal rows (#427 fix B). Thin Typer layer."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import typer

saga_app = typer.Typer(
    name="saga",
    help="Inspect and resolve stranded saga journal rows.",
    no_args_is_help=True,
)

_BY = Annotated[str, typer.Option("--by", help="Operator name, recorded on the row.")]


@contextmanager
def _wiring() -> Iterator[tuple[Any, dict[str, Any], Any]]:
    """Yield the operator's collaborators and release the graph store on the way out."""
    from menhir.infrastructure.logging_config import configure_logging
    from menhir.config import MemorySettings
    from menhir.core import build_memory_services
    from menhir.infrastructure.graph_backend import release_runtime_graph_store
    from menhir.services.saga_preflight import build_default_dispatcher

    from menhir.env_file import load_menhir_env

    load_menhir_env()  # like the other operator commands: settings kept only in .env still apply
    configure_logging()
    built = build_memory_services(MemorySettings.from_env())
    try:
        dispatcher = build_default_dispatcher(built.graph_adapter)
        from menhir.services.saga_reconcile_gate import ReconciliationGate

        yield dispatcher.journal, dict(dispatcher.handlers), ReconciliationGate()
    finally:
        release_runtime_graph_store(built)


def _journal() -> Any:
    from menhir.infrastructure.graph_operations import GraphOperationsJournal

    return GraphOperationsJournal()


def _emit(result: dict[str, Any]) -> None:
    typer.echo(json.dumps(result, indent=2, sort_keys=True, default=str))
    raise typer.Exit(0 if result.get("ok") else 1)


@saga_app.command("list")
def list_cmd(
    state: Annotated[str | None, typer.Option("--state", help="PREPARED or NEEDS_REVIEW.")] = None,
) -> None:
    """List PREPARED and NEEDS_REVIEW rows with ownership classification. Read-only."""
    from menhir.services import saga_operator

    _emit(saga_operator.list_operations(_journal(), state=state))


@saga_app.command("show")
def show_cmd(op_id: str) -> None:
    """Show a row, its claim history, ownership and the handler's verdict. Read-only."""
    from menhir.services import saga_operator

    with _wiring() as (journal, handlers, _gate):
        _emit(saga_operator.show_operation(journal, handlers, op_id))


@saga_app.command("attest")
def attest_cmd(
    op_id: str,
    owner_token: Annotated[str, typer.Option("--owner-token", help="The owner token you inspected.")],
    by: _BY,
) -> None:
    """Record that the row's writer process has stopped.

    Attestation states the writer process has stopped, so it is true only when that process is
    gone (container restarted since the row's created_at, or host rebooted). For a row written by
    the RUNNING server, restart the server first, then attest the old token, then resolve.
    """
    from menhir.services import saga_operator

    _emit(saga_operator.attest(_journal(), op_id, owner_token=owner_token, by=by))


@saga_app.command("resolve")
def resolve_cmd(
    op_id: str,
    by: _BY,
    apply: Annotated[bool, typer.Option("--apply", help="Write. Default is a dry run.")] = False,
) -> None:
    """Close an abandoned PREPARED row from the graph's observed state (dry run by default)."""
    from menhir.services import saga_operator

    with _wiring() as (journal, handlers, gate):
        _emit(saga_operator.resolve(journal, handlers, gate, op_id, by=by, apply=apply))


@saga_app.command("clear-review")
def clear_review_cmd(
    op_id: str,
    to: Annotated[str, typer.Option("--to", help="FAILED, COMMITTED or REVERSED.")],
    by: _BY,
) -> None:
    """Move a NEEDS_REVIEW row to a terminal state, stamped with the operator's name."""
    from menhir.services import saga_operator

    _emit(saga_operator.clear_review(_journal(), op_id, to_state=to, by=by))


@saga_app.command("complete-erasure")
def complete_erasure_cmd(
    op_id: str,
    by: _BY,
    apply: Annotated[bool, typer.Option("--apply", help="Write. Default is a dry run.")] = False,
    include_newer: Annotated[
        bool,
        typer.Option(
            "--include-newer",
            help="Also delete namespace memories stored after the erase ran (a row whose graph step "
            "is not recorded).",
        ),
    ] = False,
    memory: Annotated[
        str | None,
        typer.Option(
            "--memory",
            help="The memory (UUID) the erase was for. Needed when the row's stored request is "
            "damaged, or when the memory has moved out of the namespace the erase was limited to: "
            "it is then erased where it is now. A name that does not match changes nothing.",
        ),
    ] = None,
    namespace: Annotated[
        str | None,
        typer.Option(
            "--namespace",
            help="The namespace the erase was for. Needed only when the row's stored request "
            "is damaged; a name that does not match the row changes nothing.",
        ),
    ] = None,
) -> None:
    """Finish a quarantined EXPLICIT_ERASURE by re-running its live-replay recovery (dry run by default)."""
    from menhir.services import saga_operator

    with _wiring() as (journal, handlers, _gate):
        _emit(
            saga_operator.complete_erasure(
                journal,
                handlers,
                op_id,
                by=by,
                apply=apply,
                include_newer=include_newer,
                memory=memory,
                namespace=namespace,
            )
        )
