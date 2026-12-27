"""Accept today's unaddressable sidecar residue so erasure stops reporting it (CF-165).

The legacy `mcp_events` rows written before the CF-165 Phase C lineage migration carry memory
text with no subject key. Nothing identifies whose content they are, so no erasure can ever
reach them. Opening the sidecar now clears those rows once, so this is only needed for residue in
other tables, or while that clear keeps failing: then every erasure reports ``erased_incomplete``.

Name each column you accept with ``--column table.column``; no other column is waived. Run
``--dry-run`` first to see which columns hold such rows and how many.

This does NOT erase anything. It records a decision: that this specific, already-existing batch
is accepted residue rather than an open question. The rows keep their content.

**It is bounded on purpose.** The waiver stores the highest accepted row id per column, and only
rows at or below it are excluded. `mcp_events.id` is INTEGER PRIMARY KEY AUTOINCREMENT, so
SQLite never reuses an id -- any row written after this point gets a strictly higher one and is
still reported. A blanket "ignore rows with a NULL key" rule would have been simpler and would
have silently re-opened CF-165 for every future stranding.

Re-running widens the ceiling to cover anything stranded since, which is why it is an explicit
operator action and never automatic.

    python scripts/accept_erasure_residue.py --dry-run
    python scripts/accept_erasure_residue.py --column mcp_events.payload_preview \\
        --note "legacy pre-Phase-C mcp_events, ticket X"
"""

from __future__ import annotations

import argparse
import sqlite3
import sys

from menhir.infrastructure.telemetry import default_telemetry_db_path
from menhir.infrastructure.telemetry.erasure_purge import (
    count_unaddressable_content,
    record_residue_waiver,
    waivable_columns,
    waived_ceilings,
)


def _can_waive(conn: sqlite3.Connection, key: str) -> bool:
    try:
        waivable_columns(conn, [key])
    except ValueError:
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=None, help="sidecar path (default: the telemetry db)")
    parser.add_argument(
        "--note", default="", help="why this residue is accepted; recorded with the waiver"
    )
    parser.add_argument(
        "--column",
        action="append",
        default=[],
        metavar="TABLE.COLUMN",
        help="a column whose unaddressable rows are accepted; repeat for more than one",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show what would be accepted, write nothing"
    )
    args = parser.parse_args()

    db = args.db or default_telemetry_db_path()
    with sqlite3.connect(db) as conn:
        try:
            waivable_columns(conn, args.column)
        except ValueError as exc:
            print(f"nothing accepted: {exc}", file=sys.stderr)
            return 2
        existing = waived_ceilings(conn)
        outstanding = count_unaddressable_content(conn, apply_waivers=False)
        still_reported = count_unaddressable_content(conn)

        print(f"sidecar: {db}")
        print(f"unaddressable rows, ignoring waivers: {outstanding or '{}'}")
        print(f"currently still reported:            {still_reported or '{}'}")
        print(f"existing waiver ceilings:            {existing or '{}'}")

        if not outstanding:
            print("\nnothing unaddressable; no waiver needed.")
            return 0
        choices = {k: n for k, n in sorted(outstanding.items()) if _can_waive(conn, k)}
        fixed = sorted(outstanding.keys() - choices.keys())
        if fixed:
            print(f"cannot be waived, always reported:   {', '.join(fixed)}")
        if args.dry_run:
            for key in args.column:
                print(f"  would accept {key}: {outstanding.get(key, 0)} rows")
            print("\n--dry-run: nothing written.")
            return 0
        if not args.column:
            if not choices:
                print("\nnone of these columns can be waived.", file=sys.stderr)
                return 2
            print("\nname each column to accept with --column:", file=sys.stderr)
            for key, count in choices.items():
                print(f"  --column {key}  ({count} rows)", file=sys.stderr)
            return 2
        if not args.note:
            print("\nrefusing to record an unexplained waiver; pass --note.", file=sys.stderr)
            return 2

        recorded = record_residue_waiver(conn, note=args.note, columns=args.column)
        conn.commit()

    for key in sorted(set(args.column) - set(recorded)):
        print(f"\n{key}: no unaddressable rows; no waiver recorded.")
    if not recorded:
        return 0
    print("\naccepted:")
    for key, info in sorted(recorded.items()):
        print(f"  {key}: {info['row_count']} rows at or below id {info['max_id']}")
    print("\nThese rows still hold their content. Erasure will stop counting them as an open")
    print("question; anything stranded after this point is still reported.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
