"""Ingest tool group — memory creation, flagging, deletion, project scanning."""

from .add_candidate import AddCandidateTool
from .add_memory import AddMemoryTool
from .add_memory_and_track import AddMemoryAndTrackTool
from .add_preference import AddPreferenceTool
from .close_memory import CloseMemoryTool
from .delete_memories import DeleteMemoriesTool
from .delete_memory import DeleteMemoryTool
from .flag_memory import FlagMemoryTool
from .ingest_document import IngestDocumentTool
from .ingest_project import (
    HostRepositoryTool,
    IngestProjectTool,
    ListHostedRepositoriesTool,
    UnhostRepositoryTool,
)
from .list_candidates import ListCandidatesTool
from .promote_memory import PromoteMemoryTool
from .restore_memory import RestoreMemoryTool
from .retire_memory import RetireMemoryTool
from .review_candidate import ReviewCandidateTool
from .review_merge import ReviewMergeTool
from .review_split import ReviewSplitTool
from .unflag_memory import UnflagMemoryTool

INGEST_TOOLS = [AddMemoryTool, AddPreferenceTool, AddMemoryAndTrackTool, FlagMemoryTool, UnflagMemoryTool, PromoteMemoryTool, RetireMemoryTool, RestoreMemoryTool, DeleteMemoryTool, DeleteMemoriesTool, IngestProjectTool, IngestDocumentTool, CloseMemoryTool, AddCandidateTool, ListCandidatesTool, ReviewCandidateTool, ReviewMergeTool, ReviewSplitTool, HostRepositoryTool, UnhostRepositoryTool, ListHostedRepositoriesTool]
