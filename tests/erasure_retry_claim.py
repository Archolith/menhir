"""A retry claims a marked erase row with a new owner token before it runs (ADR 0028 decision 6)."""

import sqlite3
from contextlib import closing
from typing import Any

from menhir.infrastructure import operation_owner as oo


def claim_for_retry(journal: Any) -> None:
    """Stand in for the retry claim: a token that marked its attempt ended cannot renew."""
    with closing(sqlite3.connect(journal.db_path)) as conn, conn:
        conn.execute(
            "UPDATE graph_operations SET owner_token = ? "
            "WHERE erasure_attempt_ended_token = owner_token",
            (oo.new_claim_token(),),
        )
