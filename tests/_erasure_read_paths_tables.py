"""The reader tables of the erasure read-path test, in the order they are swept.

The resources come last: ``memory://search`` recalls, which can rehydrate a compressed node.
"""

from __future__ import annotations

from tests import _erasure_read_paths_readers as mcp
from tests import _erasure_read_paths_resources as resources
from tests import _erasure_read_paths_rest as rest

READER_TABLES = (
    ("mcp:", mcp.MCP_READERS),
    ("rest:", rest.REST_READERS),
    ("resource:", resources.RESOURCE_READERS),
)

NOT_APPLICABLE: dict[str, str] = {
    f"{prefix}{name}": why
    for prefix, table in (
        ("mcp:", mcp.NOT_APPLICABLE),
        ("rest:", rest.NOT_APPLICABLE),
        ("resource:", resources.NOT_APPLICABLE),
    )
    for name, why in table.items()
}

#: Applicable readers that do not return the surviving memory B once the repair passes have run.
#: Every other applicable reader must return it: an emptied reply is not a clean one.
WITHOUT_B: dict[str, str] = {
    "mcp:list_entities": "Returns entity names; B's entity names hold no canary.",
    "rest:list_entities": "Returns entity names; B's entity names hold no canary.",
    "rest:views": "Lists counter Views; this setup writes none for B.",
    "mcp:view_entropy": "Probes the same Views as rest:views.",
    "mcp:review_inbox": "Labels a conflict with an entity name; B's hold no canary.",
}
#: The same for one kind of holder, keyed by whether it is in an unresolved conflict.
WITHOUT_B_BY_CONFLICT: dict[bool, dict[str, str]] = {
    False: {
        "mcp:list_conflicts": "The only conflict is between two entities of A, which are erased.",
    },
    True: {
        "resource:memory://search/{term}": "Returns entities only, and recall hides a conflicted one.",
    },
}

#: Replies for a record the erase removed; not a failed read.
NOT_FOUND = ("status: not_found", "No node found with uuid=", "No memory found with uuid=")


def error_lines(reply: str) -> list[str]:
    """Lines of a reply that report a failed read.

    Checked line by line: a reader joins several replies, and the expected "not found" of one
    must not excuse an error in another.
    """
    return [
        line for line in reply.splitlines()
        if any(marker in line for marker in mcp.ERROR_MARKERS)
        and not any(text in line for text in NOT_FOUND)
    ]
