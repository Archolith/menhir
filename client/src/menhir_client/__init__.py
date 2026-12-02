"""Small async client for a running Menhir server (#725 Phase 5).

``MenhirClient`` covers the ``core`` tool profile: recall, context, memory writes, code
structure, provenance reads and todos. It talks HTTP to the server and imports nothing from
Menhir itself. See README.md for the compatibility policy.
"""

from menhir_client._client import CLIENT_OPERATIONS, MenhirClient, MenhirError

__all__ = ["CLIENT_OPERATIONS", "MenhirClient", "MenhirError", "__version__"]

__version__ = "0.1.0"
