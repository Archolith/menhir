"""Local project preview and explicit metadata staging alongside legacy archive sync.

Observation commands never enter the archive path. Local diagnostics and JSON may
contain sensitive project names. Keep both out of server telemetry.
"""

from __future__ import annotations

import os
import shlex
import tempfile
import time
from pathlib import Path
from typing import Annotated

import typer

from menhir.config import MemorySettings
from menhir.snapshot.bundler import (
    BundlePlan,
    BundlerError,
    approve_secret_paths,
    build_plan,
    estimate_archive_upper_bound,
    write_bundle,
)
from menhir.snapshot.policy import SelectionPolicy
from menhir.snapshot.sync_scope import approval_line, literal_pattern
from menhir.snapshot.observation_envelope import (
    EnvelopeError,
    default_host_label,
    validate_envelope,
)
from menhir.snapshot.protocol import PROVISIONAL_LIMITS, chunk_count
from menhir.snapshot.upload_client import SnapshotUploader, SnapshotUploadError

#: Grouped omission headings, in the order a reader most likely cares about.
_OMISSION_LABELS = {
    "submodule": "submodules (not recursed; declared so the server does not read them as deleted)",
    "symlink": "symlinks (regular files only)",
    "oversize": "over the per-file size limit",
    "excluded_dir": "inside directories the structure scanner skips",
    "local_receipt": "Menhir's own local receipts",
    "unreadable": "unreadable or unrepresentable",
    "not_selected": "kept on this machine: not read by the scanner (list them in .menhir-sync to send)",
}


def _report(plan: BundlePlan, *, limits=PROVISIONAL_LIMITS) -> None:
    manifest = plan.manifest
    echo = typer.echo

    echo(f"repository      {plan.root}")
    echo(f"project name    {manifest.display_name}")
    prov = manifest.provenance
    echo(f"base commit     {prov.base_commit or '(no commits)'}")
    echo(f"branch          {prov.branch or '(detached)'}")
    # Said plainly, because it is the question the stamp exists to answer: a commit id on its own
    # reads as "these were the bytes at that commit" and frequently is not.
    if prov.dirty:
        echo("working tree    DIRTY -- bundled bytes are not the bytes at that commit")
    else:
        echo("working tree    clean (tracked files match the base commit)")
    echo(f"policy version  {manifest.policy_version} (protocol v{manifest.protocol_version})")
    echo("")
    echo(f"files to upload {manifest.file_count}")
    echo(f"content bytes   {manifest.total_bytes}")
    upper_bound = estimate_archive_upper_bound(manifest)
    echo(
        f"archive size    <= {upper_bound} bytes "
        f"({chunk_count(upper_bound, limits.chunk_bytes)} chunks at "
        f"{limits.chunk_bytes}-byte chunks)"
    )
    echo(f"tree digest     {manifest.tree_digest}")

    if plan.deleted:
        echo("")
        echo(f"deletions       {len(plan.deleted)} tracked path(s) absent from the working tree")
        for path in plan.deleted[:10]:
            echo(f"  - {path}")
        if len(plan.deleted) > 10:
            echo(f"  ... and {len(plan.deleted) - 10} more")

    if manifest.omissions:
        grouped: dict[str, list[str]] = {}
        for omission in manifest.omissions:
            grouped.setdefault(omission.reason, []).append(omission.path)
        echo("")
        echo(f"omitted         {len(manifest.omissions)} path(s), declared in the manifest")
        for reason, paths in sorted(grouped.items()):
            echo(f"  {_OMISSION_LABELS.get(reason, reason)}: {len(paths)}")
            for path in sorted(paths)[:5]:
                echo(f"    - {path}")
            if len(paths) > 5:
                echo(f"    ... and {len(paths) - 5} more")

    if manifest.allowed_secret_paths:
        echo("")
        echo(
            f"sent anyway     {len(manifest.allowed_secret_paths)} path(s) a secret rule matched, "
            "approved in .menhir-sync or on --allow-path:"
        )
        for path in manifest.allowed_secret_paths:
            echo(f"  - {path}")

    if plan.refusals:
        echo("")
        echo(f"REFUSED         {len(plan.refusals)} path(s) look like secret material:")
        for refusal in plan.refusals:
            echo(f"  - {refusal.path}  ({refusal.label})")
        echo("")
        echo("Nothing is uploaded while a refusal stands. Either remove the file from the")
        echo("repository, or, if it is genuinely safe to send (a test fixture, say), approve")
        echo("its current contents in .menhir-sync with:")
        for refusal in plan.refusals[:3]:
            # Relative to where the command is typed, which is how --approve reads it.
            echo(f"  menhir sync --approve {_shell_path(plan.root / refusal.path)}")
        echo("An approval covers those exact bytes; any edit voids it. To send a file on one")
        echo("run without recording anything, add --allow-path with its path from the")
        echo(f"repository root instead, such as --allow-path {_shell_quote(plan.refusals[0].path)}")


def _remote_target(settings: MemorySettings, *, observation: bool = False) -> tuple[str, str]:
    """Resolve the remote URL and the key that can actually drive the receive tools.

    The source-archive snapshot tools are operator-tier, so that path takes the operator key only:
    an agent key there produces a permission refusal that says nothing about tiers, and the caller
    would go looking for a broken server instead of a wrong key. The observation tools are
    agent-tier, so that path takes the agent key, then the legacy API key, then the operator key.
    """
    url = (settings.backend_url or "").strip()
    if not url:
        typer.echo(
            "menhir sync needs a remote Menhir to send to, and MENHIR_BACKEND_URL is not set.\n"
            "Run `menhir sync --check` to see what a sync would send, without a network call."
        )
        raise typer.Exit(code=2)

    if observation:
        key = (
            (settings.agent_key or "").strip()
            or (settings.api_key or "").strip()
            or (settings.operator_key or "").strip()
        )
        if not key:
            typer.echo(
                "menhir sync --send-observation needs MENHIR_AGENT_KEY.\n"
                "The observation tools are agent-tier; MENHIR_API_KEY or MENHIR_OPERATOR_KEY\n"
                "also work, in that order after the agent key."
            )
            raise typer.Exit(code=2)
        return url, key

    key = (settings.operator_key or "").strip()
    if not key:
        typer.echo(
            "menhir sync needs MENHIR_OPERATOR_KEY.\n"
            "The snapshot receive tools are operator-tier, so an agent or readonly key is refused\n"
            "by the server with a message about permissions rather than about the key you set."
        )
        raise typer.Exit(code=2)
    return url, key


def _upload(plan: BundlePlan, *, settings: MemorySettings) -> None:
    """Write the bundle to a temporary file and send it.

    A file, not memory: the pilot quota admits 64 MiB compressed and the uploader streams from
    disk a chunk at a time, so holding the whole archive in the client would be the only place
    the bundle size mattered.
    """
    url, key = _remote_target(settings)
    echo = typer.echo
    try:
        uploader = SnapshotUploader(url, auth_key=key)
    except SnapshotUploadError as exc:
        echo(f"sync target refused   {exc}")
        echo(f"                      ({exc.code})")
        raise typer.Exit(code=1) from exc

    with tempfile.TemporaryDirectory(prefix="menhir-sync-") as workspace:
        archive = Path(workspace) / "bundle.zip"
        try:
            with archive.open("wb") as handle:
                write_bundle(plan, handle)
        except (BundlerError, OSError) as exc:
            echo(f"bundle failed   {exc}")
            raise typer.Exit(code=1) from exc

        size = archive.stat().st_size
        echo("")
        echo(f"archive         {size} bytes")
        echo(f"sending to      {url}")

        def progress(sent: int, total: int) -> None:
            # Rewritten in place rather than one line per chunk: a 64 MiB bundle is ~64 chunks and
            # a scrolling log buries the result.
            typer.echo(f"\r  chunk {sent}/{total}", nl=False)

        try:
            outcome = uploader.upload(
                archive,
                project_key=plan.manifest.display_name,
                progress=progress,
            )
        except SnapshotUploadError as exc:
            echo("")
            echo(f"upload failed   {exc}")
            echo(f"                ({exc.code})")
            raise typer.Exit(code=1) from exc

    echo("")
    echo(f"upload          {outcome.state}")
    echo(
        f"                {outcome.sent_chunks} chunk(s) of {outcome.chunk_bytes} bytes, "
        f"{outcome.bytes_sent} bytes sent"
    )
    if outcome.state != "SEALED":
        # Every chunk was accepted and the upload still is not whole. Not a transport failure, so
        # it must not read like success -- a partial upload nobody notices is the worst outcome
        # here, because the server holds it until the inactivity TTL.
        echo("                the server does not consider this upload complete")
        raise typer.Exit(code=1)
    echo("")
    echo("The snapshot is staged on the server. Nothing has been extracted or written to the")
    echo("graph: that arrives with later phases of the snapshot plan.")


def _observation(
    path: Path, project_key: str | None, name: str | None = None, host_label: str | None = None
) -> None:
    from menhir.snapshot.observation import encode_observation
    from menhir.snapshot.observation_scan import scan_observation

    host_label = host_label or default_host_label()
    root = path.resolve(strict=True)
    scan_started_at = time.time_ns()
    try:
        envelope = validate_envelope(host_label, str(root), scan_started_at, name)
    except EnvelopeError as exc:
        typer.echo(
            f"Observation upload refused ({ascii(exc.code)}): {ascii(str(exc))}", err=True
        )
        raise typer.Exit(code=1) from exc
    try:
        payload = encode_observation(scan_observation(root))
    except (ValueError, OSError) as exc:
        typer.echo(f"Local observation failed: {ascii(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc
    if project_key is None:
        typer.echo(payload, nl=False)
        typer.echo(f"Local preview only. Review {len(payload)} bytes for sensitive names.", err=True)
        return

    from menhir.snapshot.upload_client import ObservationUploader

    url, key = _remote_target(MemorySettings.from_env(), observation=True)
    try:
        result = ObservationUploader(url, auth_key=key).upload_bytes(
            payload,
            project_key=project_key,
            host_label=host_label,
            root_path=str(root),
            scan_started_at=scan_started_at,
            name=envelope.name,
            apply=True,
        )
    except SnapshotUploadError as exc:
        typer.echo(
            f"Observation upload refused ({ascii(exc.code)}): {ascii(str(exc))}. No source archive sent.",
            err=True,
        )
        raise typer.Exit(code=1) from exc
    if result.state != "VALIDATED":
        typer.echo("Server did not confirm observation validation.", err=True)
        raise typer.Exit(code=1)
    applied = result.applied or {}
    typer.echo(f"Validated {len(payload)} bytes. Staging receipt {ascii(result.upload_id)}.")
    typer.echo(
        f"Applied observation: {applied.get('outcome', 'unknown')} "
        f"(project {applied.get('project_id', 'unknown')}, "
        f"scan generation {applied.get('scan_generation', 'unknown')})"
    )


def _shell_path(absolute: Path) -> str:
    """*absolute* as the user would type it from here, quoted if the shell would split it.

    Written with `/`, which every shell Menhir runs in accepts. Windows shells do not read POSIX
    single quotes, so a path that needs quoting there gets double quotes.
    """
    try:
        shown = Path(os.path.relpath(absolute)).as_posix()
    except ValueError:  # another drive on Windows
        shown = absolute.as_posix()
    return _shell_quote(shown)


def _shell_quote(text: str) -> str:
    """*text* as one argument for the shell the user is likely in.

    POSIX shells get `shlex.quote`. Windows shells do not read single quotes, so there a word that
    needs quoting gets double quotes. `%` (cmd) and `$` or a backtick (PowerShell) still expand
    inside those, so such a path is shown with a note rather than as a command that would break.
    """
    if os.name != "nt":
        return shlex.quote(text)
    if any(ch in text for ch in '%$`"'):
        return f"{text}  (type this path by hand: it holds a character your shell expands)"
    return f'"{text}"' if any(ch in text for ch in " &|<>^()'") else text


def _approve(paths: list[str], cwd: Path) -> None:
    try:
        results = approve_secret_paths(paths, cwd=cwd)
    except BundlerError as exc:
        typer.echo(f"{exc}", err=True)
        raise typer.Exit(code=1) from exc
    lines: list[str] = []
    for result in results:
        if result.sha256 is not None:
            lines.append(approval_line(result.path, result.sha256))
        else:
            typer.echo(f"{result.path}: no secret rule matches it, so it needs no approval.")
        if not result.in_scope:
            typer.echo(
                f"{result.path}: a sync keeps it on this machine. To send it, also add this "
                f"pattern line to .menhir-sync: {literal_pattern(result.path)}"
            )
    if lines:
        typer.echo("")
        typer.echo("Add these line(s) to .menhir-sync at the repository root and commit it:")
        for line in lines:
            typer.echo(f"  {line}")
        typer.echo("Each covers the file's current contents; editing the file voids it.")


def sync(
    path: Annotated[
        Path | None, typer.Argument(help="Project directory (default: current directory).")
    ] = None,
    check: Annotated[
        bool,
        typer.Option(
            "--check", help="Report what would be uploaded. Local only: no network, no archive."
        ),
    ] = False,
    observation: Annotated[
        bool,
        typer.Option("--observation", help="With --check, print structural JSON locally. Never upload."),
    ] = False,
    send_observation: Annotated[
        str | None,
        typer.Option("--send-observation", metavar="PROJECT_KEY", help="Stage structural JSON only."),
    ] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="Project display name (default: directory name).")
    ] = None,
    host_label: Annotated[
        str | None,
        typer.Option(
            "--host-label",
            help="Host label for the observation envelope (default: sanitized hostname).",
        ),
    ] = None,
    allow_path: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-path",
            help="Upload this secret-risk path anyway. Repeatable; applies to this run only.",
        ),
    ] = None,
    approve: Annotated[
        list[str] | None,
        typer.Option(
            "--approve",
            metavar="FILE",
            help=(
                "Print the .menhir-sync line that lets this file's current contents past the "
                "secret checks. Repeatable. Any later edit voids it. Writes and sends nothing."
            ),
        ),
    ] = None,
) -> None:
    """Preview structural metadata or send a source archive to a remote Menhir.

    Use --check --observation for an offline metadata preview. Use --check alone
    to inspect the source archive plan. Plain sync uploads selected source files.
    """
    if approve:
        if (
            path
            or check
            or observation
            or send_observation is not None
            or allow_path
            or name
            or host_label is not None
        ):
            typer.echo("Use --approve on its own. Nothing approved, no files sent.", err=True)
            raise typer.Exit(code=2)
        return _approve(approve, Path.cwd())
    if observation or send_observation is not None:
        preview = observation and check and send_observation is None
        send = bool(send_observation) and not observation and not check
        if not (preview or send) or allow_path or (preview and name is not None):
            typer.echo(
                "Choose --check --observation or --send-observation PROJECT_KEY. "
                "Omit --allow-path (and --name with --check --observation). No files sent.",
                err=True,
            )
            raise typer.Exit(code=2)
        return _observation(path or Path.cwd(), send_observation, name=name, host_label=host_label)

    policy = SelectionPolicy(
        max_file_bytes=PROVISIONAL_LIMITS.max_file_bytes,
        allowed_secret_paths=frozenset(allow_path or ()),
    )
    try:
        plan = build_plan(
            path or Path.cwd(),
            display_name=name,
            policy=policy,
            limits=PROVISIONAL_LIMITS,
        )
    except (BundlerError, OSError) as exc:
        typer.echo(f"{exc}")
        raise typer.Exit(code=1) from exc

    _report(plan)
    # Checked before the upload branch and not inside it: a refusal must stop a send, and the
    # cheapest way to guarantee that is for the send to be unreachable while one stands.
    if plan.blocked:
        raise typer.Exit(code=1)
    if check:
        return

    _upload(plan, settings=MemorySettings.from_env())
