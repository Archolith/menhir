"""Dependency-free rendering of the stored memory retirement marker."""


def stored_memory_retired_cypher(variable: str) -> str:
    """Render the stored bit, for known non-Entity rows or the full recall policy.

    An ordinary Entity may also be derived-retired; its readers must use
    ``memory_retired_cypher`` from ``recall_visibility`` instead.
    """
    return f"coalesce({variable}.memory_retired, false)"
