"""Public typed-assertion repository composed from focused operation families."""

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.typed_assertion_change_reads import TypedAssertionChangeReadMixin
from menhir.infrastructure.typed_assertion_models import (
    ScalarStateActivationError,
    _RECORD_CYPHER,
)
from menhir.infrastructure.typed_assertion_reconciliation import (
    TypedAssertionReconciliationMixin,
)
from menhir.infrastructure.typed_assertion_repair_repository import TypedAssertionRepairMixin
from menhir.infrastructure.typed_assertion_write_repository import TypedAssertionWriteMixin


@graph_operations("typed_assertions")
class TypedAssertionRepository(
    TypedAssertionWriteMixin, TypedAssertionReconciliationMixin, TypedAssertionRepairMixin,
    TypedAssertionChangeReadMixin,
):
    """Neo4j typed-assertion repository composed from focused operation families."""
