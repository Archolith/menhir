"""Preview a structural observation locally or explicitly stage it on Menhir."""

import argparse
import os
import sys
import time
from pathlib import Path

from . import preview


def _send(
    project_key: str,
    payload: bytes,
    *,
    root: Path,
    scan_started_at: int,
    name: str | None,
    host_label: str | None,
) -> None:
    from .snapshot.observation_envelope import default_host_label
    from .snapshot.upload_client import ObservationUploader, SnapshotUploadError

    url = os.environ.get("MENHIR_BACKEND_URL", "").strip()
    key = (
        os.environ.get("MENHIR_AGENT_KEY", "").strip()
        or os.environ.get("MENHIR_OPERATOR_KEY", "").strip()
    )
    if not url or not key:
        sys.exit(
            "Set MENHIR_BACKEND_URL and MENHIR_AGENT_KEY (or MENHIR_OPERATOR_KEY) "
            "to stage an observation."
        )
    try:
        outcome = ObservationUploader(url, auth_key=key).upload_bytes(
            payload,
            project_key=project_key,
            host_label=host_label or default_host_label(),
            root_path=str(root),
            scan_started_at=scan_started_at,
            name=name,
            apply=True,
        )
    except SnapshotUploadError as exc:
        sys.exit(
            f"Observation upload failed ({ascii(exc.code)}): {ascii(str(exc))}. "
            "No source archive sent."
        )
    if outcome.state != "VALIDATED":
        sys.exit("Server did not confirm observation validation.")
    applied = outcome.applied or {}
    print(f"Validated {len(payload)} bytes. Staging receipt {ascii(outcome.upload_id)}.")
    if applied.get("applied") is not True:
        sys.exit(
            f"Observation not applied ({ascii(str(applied.get('code', 'unknown')))}): "
            f"{ascii(str(applied.get('message', '')))}"
        )
    # Same line as `menhir sync --send-observation`; values are escaped like the other output.
    def field(name: str) -> str:
        return ascii(str(applied.get(name, "unknown")))[1:-1]

    print(
        f"Applied observation: {field('outcome')} "
        f"(project {field('project_id')}, scan generation {field('scan_generation')})"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("path", type=Path, help="Local project directory")
    parser.add_argument(
        "--send-observation",
        metavar="PROJECT_KEY",
        help="Send metadata to MENHIR_BACKEND_URL using MENHIR_AGENT_KEY (or MENHIR_OPERATOR_KEY) and apply it.",
    )
    parser.add_argument("--name", help="Project display name (default: directory name).")
    parser.add_argument(
        "--host-label", help="Remote host label (default: sanitized local hostname)."
    )
    args = parser.parse_args()
    # Taken before the scan: the server refuses an observation not after the last applied one.
    scan_started_at = time.time_ns()
    try:
        root = args.path.resolve(strict=True)
        payload = preview(root)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.send_observation is not None:
        _send(
            args.send_observation,
            payload,
            root=root,
            scan_started_at=scan_started_at,
            name=args.name,
            host_label=args.host_label,
        )
        return
    sys.stdout.buffer.write(payload)
    print(
        f"Local preview only. Review {len(payload)} bytes for sensitive names before sharing.",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
