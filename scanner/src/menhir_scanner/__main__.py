"""Preview a structural observation locally or explicitly stage it on Menhir."""

import argparse
import os
import sys
from pathlib import Path

from . import preview


def _send(project_key: str, payload: bytes) -> None:
    from .snapshot.upload_client import ObservationUploader, SnapshotUploadError

    url = os.environ.get("MENHIR_BACKEND_URL", "").strip()
    key = os.environ.get("MENHIR_OPERATOR_KEY", "").strip()
    if not url or not key:
        sys.exit(
            "Set MENHIR_BACKEND_URL and MENHIR_OPERATOR_KEY to stage an observation."
        )
    try:
        outcome = ObservationUploader(url, auth_key=key).upload_bytes(
            payload, project_key=project_key
        )
    except SnapshotUploadError as exc:
        sys.exit(
            f"Observation upload failed ({ascii(exc.code)}): {ascii(str(exc))}. "
            "No source archive sent."
        )
    if outcome.state != "VALIDATED":
        sys.exit("Server did not confirm observation validation.")
    print(
        f"Validated {len(payload)} bytes. Staging receipt {ascii(outcome.upload_id)}. No graph changes."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("path", type=Path, help="Local project directory")
    parser.add_argument(
        "--send-observation",
        metavar="PROJECT_KEY",
        help="Send metadata to MENHIR_BACKEND_URL using MENHIR_OPERATOR_KEY.",
    )
    args = parser.parse_args()
    try:
        payload = preview(args.path)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.send_observation is not None:
        _send(args.send_observation, payload)
        return
    sys.stdout.buffer.write(payload)
    print(
        f"Local preview only. Review {len(payload)} bytes for sensitive names before sharing.",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
