"""Unit tests for code_ref -> TodoLocation normalization."""

from __future__ import annotations

import pytest

from menhir.domain.todo_location import (
    LOCATION_SCHEMA_VERSION,
    parse_code_ref,
)

KNOWN = frozenset({"menhir", "yawn.market", "example.ops", "archolith-context", "yawn.frontend"})


# ---------------------------------------------------------------------------
# Cardinality -- the reason TodoLocation exists
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_multi_path_ref_yields_one_location_per_path() -> None:
    locs = parse_code_ref("src/pages/sealed.astro, src/pages/graded.astro")

    assert [l.path for l in locs] == ["src/pages/sealed.astro", "src/pages/graded.astro"]
    assert [l.ordinal for l in locs] == [0, 1]


@pytest.mark.unit
def test_semicolon_and_plus_also_separate_segments() -> None:
    assert len(parse_code_ref("a/one.py; b/two.py")) == 2
    assert len(parse_code_ref("a/one.py + b/two.py")) == 2


@pytest.mark.unit
def test_ordinal_preserves_author_ordering() -> None:
    locs = parse_code_ref("z/last.py, a/first.py")
    assert [l.path for l in locs] == ["z/last.py", "a/first.py"]


@pytest.mark.unit
def test_exact_duplicate_locations_collapse() -> None:
    locs = parse_code_ref("src/a.py, src/a.py")
    assert len(locs) == 1


@pytest.mark.unit
def test_partially_resolvable_ref_keeps_both_outcomes() -> None:
    """One good segment and one prose segment: both are retained."""
    locs = parse_code_ref("src/real.py, needs a PUT endpoint (not a path)")

    assert len(locs) == 2
    assert locs[0].resolution_status == "resolved"
    assert locs[1].resolution_status == "unresolved"
    assert locs[1].unresolved_reason == "not_a_path"


@pytest.mark.unit
def test_empty_and_none_yield_no_locations() -> None:
    assert parse_code_ref(None) == []
    assert parse_code_ref("   ") == []


# ---------------------------------------------------------------------------
# Project extraction
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_workspace_relative_path_splits_project_and_path() -> None:
    loc = parse_code_ref("projects/archolith/menhir/src/menhir/api/oauth.py")[0]
    assert loc.project == "menhir"
    assert loc.path == "src/menhir/api/oauth.py"


@pytest.mark.unit
def test_bare_project_prefix_resolves_only_when_known() -> None:
    known = parse_code_ref("archolith-context/archolith_proxy/proxy/locks.py", known_projects=KNOWN)[0]
    assert known.project == "archolith-context"
    assert known.path == "archolith_proxy/proxy/locks.py"

    unknown = parse_code_ref("archolith-context/archolith_proxy/proxy/locks.py")[0]
    assert unknown.project is None
    assert unknown.path == "archolith-context/archolith_proxy/proxy/locks.py"


@pytest.mark.unit
def test_project_relative_path_has_no_project() -> None:
    loc = parse_code_ref("src/menhir/infrastructure/neo4j.py")[0]
    assert loc.project is None
    assert loc.path == "src/menhir/infrastructure/neo4j.py"


@pytest.mark.unit
def test_explicit_structure_project_wins() -> None:
    loc = parse_code_ref("src/menhir/api/routes.py", structure_project="menhir")[0]
    assert loc.project == "menhir"


@pytest.mark.unit
def test_conflicting_explicit_and_parsed_project_is_unresolved() -> None:
    """Never silently normalize to one side."""
    loc = parse_code_ref(
        "projects/archolith/menhir/src/menhir/api/oauth.py",
        structure_project="yawn.market",
    )[0]
    assert loc.resolution_status == "unresolved"
    assert loc.unresolved_reason == "project_conflict"


# ---------------------------------------------------------------------------
# Two-segment workspace refs: is the trailing <name> a project root?
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_two_segment_ref_unknown_name_without_marker_is_not_a_project() -> None:
    """projects/<org>/README.md is a plain file path, not a bare project root."""
    loc = parse_code_ref("projects/archolith/README.md")[0]
    assert loc.project is None
    assert loc.path == "projects/archolith/README.md"
    assert loc.kind == "file"


@pytest.mark.unit
def test_two_segment_ref_with_line_suffix_is_never_a_project_root() -> None:
    loc = parse_code_ref("projects/archolith/docker-compose.yml:12")[0]
    assert loc.project is None
    assert loc.path == "projects/archolith/docker-compose.yml"
    assert loc.kind == "file"
    assert loc.line_start == 12


@pytest.mark.unit
def test_two_segment_ref_absolute_under_marker_is_not_a_project() -> None:
    loc = parse_code_ref(
        "/home/dev/IdeaProjects/projects/archolith/README.md",
        workspace_marker="/IdeaProjects/",
    )[0]
    assert loc.project is None
    assert loc.path == "projects/archolith/README.md"
    assert loc.kind == "file"


@pytest.mark.unit
def test_two_segment_ref_name_matching_explicit_project_is_a_project_root() -> None:
    loc = parse_code_ref("projects/archolith/menhir", structure_project="menhir")[0]
    assert loc.resolution_status == "resolved"
    assert loc.project == "menhir"
    assert loc.unresolved_reason is None


@pytest.mark.unit
def test_two_segment_file_with_explicit_project_keeps_whole_path() -> None:
    loc = parse_code_ref("projects/archolith/README.md", structure_project="menhir")[0]
    assert loc.resolution_status == "resolved"
    assert loc.project == "menhir"
    assert loc.path == "projects/archolith/README.md"
    assert loc.unresolved_reason is None


@pytest.mark.unit
def test_two_segment_ref_trailing_slash_is_a_project_root() -> None:
    loc = parse_code_ref("projects/yawn/yawn.dashboard/")[0]
    assert loc.project == "yawn.dashboard"
    assert loc.path == "."
    assert loc.kind == "directory"


@pytest.mark.unit
def test_two_segment_ref_known_project_is_a_project_root() -> None:
    loc = parse_code_ref(
        "projects/archolith/archolith.dev",
        known_projects=frozenset({"archolith.dev"}),
    )[0]
    assert loc.project == "archolith.dev"
    assert loc.path == "."


@pytest.mark.unit
def test_two_segment_ref_unknown_project_is_a_plain_path() -> None:
    loc = parse_code_ref("projects/archolith/archolith.dev")[0]
    assert loc.project is None
    assert loc.path == "projects/archolith/archolith.dev"


@pytest.mark.unit
def test_two_segment_ref_with_zero_line_is_not_a_project_root() -> None:
    """projects/archolith/menhir:0 with menhir known is not a project root."""
    loc = parse_code_ref("projects/archolith/menhir:0", known_projects=KNOWN)[0]
    assert loc.project is None
    assert loc.path == "projects/archolith/menhir"
    assert loc.resolution_status == "resolved"
    assert loc.unresolved_reason == "invalid_line_range"


# ---------------------------------------------------------------------------
# Line / symbol suffixes
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_trailing_line_number() -> None:
    loc = parse_code_ref("vps/core.py:137")[0]
    assert (loc.path, loc.line_start, loc.line_end) == ("vps/core.py", 137, None)


@pytest.mark.unit
def test_trailing_line_range() -> None:
    loc = parse_code_ref("archolith_proxy/openai/chat.py:2303-2330")[0]
    assert (loc.line_start, loc.line_end) == (2303, 2330)


@pytest.mark.unit
def test_double_colon_symbol() -> None:
    loc = parse_code_ref("tests/test_x.py::test_name")[0]
    assert loc.symbol == "test_name"
    assert loc.kind == "symbol"


@pytest.mark.unit
def test_single_colon_non_numeric_is_a_symbol_not_a_line() -> None:
    loc = parse_code_ref("archolith_proxy/openai/chat.py:skipped_inflation guard")[0]
    assert loc.path == "archolith_proxy/openai/chat.py"
    assert loc.symbol == "skipped_inflation guard"


# ---------------------------------------------------------------------------
# Normalization safety
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_backslashes_normalize_to_forward_slashes() -> None:
    loc = parse_code_ref(r"src\menhir\api\routes.py")[0]
    assert loc.path == "src/menhir/api/routes.py"


@pytest.mark.unit
def test_path_escaping_repository_root_is_rejected() -> None:
    loc = parse_code_ref("../../etc/passwd")[0]
    assert loc.resolution_status == "unresolved"
    assert loc.unresolved_reason == "path_escapes_root"


@pytest.mark.unit
def test_interior_dotdot_collapses_without_escaping() -> None:
    loc = parse_code_ref("src/menhir/../menhir/api/routes.py")[0]
    assert loc.path == "src/menhir/api/routes.py"
    assert loc.resolution_status == "resolved"


@pytest.mark.unit
def test_absolute_windows_path_is_trimmed_to_workspace_relative() -> None:
    loc = parse_code_ref(
        r"C:\Users\dev\IdeaProjects\projects\archolith\menhir\src\menhir\api\routes.py",
        workspace_marker="/IdeaProjects/",
    )[0]
    assert loc.project == "menhir"
    assert loc.path == "src/menhir/api/routes.py"


@pytest.mark.unit
def test_absolute_path_outside_workspace_is_unresolved() -> None:
    loc = parse_code_ref(r"D:\somewhere\else\file.py")[0]
    assert loc.resolution_status == "unresolved"
    assert loc.unresolved_reason == "absolute_path_outside_workspace"


@pytest.mark.unit
def test_prose_is_not_forced_into_a_path() -> None:
    loc = parse_code_ref("AdminController.java @PostMapping(/products/contents) - needs PUT")[0]
    assert loc.resolution_status == "unresolved"
    assert loc.unresolved_reason == "not_a_path"
    assert loc.path is None


@pytest.mark.unit
def test_directory_kind_for_trailing_slash() -> None:
    loc = parse_code_ref("projects/yawn/yawn.dashboard/")[0]
    assert loc.kind == "directory"
    assert loc.project == "yawn.dashboard"
    assert loc.path == "."


@pytest.mark.unit
@pytest.mark.parametrize("abs_path", ["/etc/passwd", r"\\server\share\file.py"])
def test_posix_and_unc_absolute_paths_are_gated(abs_path: str) -> None:
    """S4.3.6 F02: POSIX-absolute and UNC paths without matching workspace_marker stay unresolved."""
    loc = parse_code_ref(abs_path)[0]
    assert loc.resolution_status == "unresolved"
    assert loc.unresolved_reason == "absolute_path_outside_workspace"


@pytest.mark.unit
def test_posix_absolute_path_under_workspace_marker_resolves() -> None:
    loc = parse_code_ref(
        "/home/dev/IdeaProjects/projects/archolith/menhir/src/a.py",
        workspace_marker="/IdeaProjects/",
    )[0]
    assert loc.resolution_status == "resolved"
    assert loc.project == "menhir"
    assert loc.path == "src/a.py"


@pytest.mark.unit
def test_workspace_marker_does_not_match_mid_segment() -> None:
    """S4.3.6 F05: workspace_marker must match on path-segment boundaries only."""
    loc = parse_code_ref("C:/Users/dev/network/src/a.py", workspace_marker="work")[0]
    assert loc.resolution_status == "unresolved"
    assert loc.unresolved_reason == "absolute_path_outside_workspace"


@pytest.mark.unit
@pytest.mark.parametrize("bad_ref", ["src/a.py:0", "src/a.py:0-5", "src/a.py:10-5"])
def test_zero_or_reversed_line_ranges_keep_file_reference(bad_ref: str) -> None:
    """S4.3.6 F03: zero or reversed line numbers keep the file, flag invalid_line_range."""
    loc = parse_code_ref(bad_ref)[0]
    assert loc.resolution_status == "resolved"
    assert loc.unresolved_reason == "invalid_line_range"
    assert loc.line_start is None
    assert loc.line_end is None
    assert loc.path == "src/a.py"
    assert loc.kind == "file"


@pytest.mark.unit
def test_invalid_line_range_does_not_override_escape_rejection() -> None:
    """An invalid line suffix must not resurrect a path that escapes the root."""
    loc = parse_code_ref("../a.py:0")[0]
    assert loc.resolution_status == "unresolved"
    assert loc.unresolved_reason == "path_escapes_root"


@pytest.mark.unit
def test_invalid_line_range_does_not_override_project_conflict() -> None:
    """A project conflict still wins over an invalid line suffix."""
    loc = parse_code_ref(
        "projects/archolith/menhir/src/a.py:0",
        structure_project="yawn.market",
    )[0]
    assert loc.resolution_status == "unresolved"
    assert loc.unresolved_reason == "project_conflict"


@pytest.mark.unit
def test_raw_segment_and_schema_version_are_retained() -> None:
    loc = parse_code_ref("src/a.py:12")[0]
    assert loc.raw_segment == "src/a.py:12"
    assert loc.schema_version == LOCATION_SCHEMA_VERSION


@pytest.mark.unit
def test_as_properties_exposes_the_full_node_shape() -> None:
    props = parse_code_ref("src/a.py:12")[0].as_properties()
    assert set(props) == {
        "ordinal", "raw_segment", "project", "path", "kind",
        "line_start", "line_end", "symbol",
        "resolution_status", "unresolved_reason", "schema_version",
    }
