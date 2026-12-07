from __future__ import annotations

from contextlib import closing
from pathlib import Path

import pytest

from menhir.cli.replay_endpoint import initialize_replay_target, parse_replay_endpoint
from menhir.config import MemorySettings
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend


def _falkor_endpoint(path: Path) -> str:
    return f"falkor:{path.as_posix()}"


@pytest.mark.unit
def test_embedded_replay_endpoint_resolves_path_and_rejects_same_file(tmp_path: Path) -> None:
    source = tmp_path / "source graph.rdb"
    source.touch()
    subdirectory = tmp_path / "directory"
    subdirectory.mkdir()
    direct = parse_replay_endpoint(_falkor_endpoint(source))
    through_parent = parse_replay_endpoint(_falkor_endpoint(subdirectory / ".." / source.name))

    assert direct.embedded_path == through_parent.embedded_path == source.resolve()
    assert parse_replay_endpoint("bolt://127.0.0.1:7688").embedded_path is None
    with pytest.raises(ValueError):
        direct.reject_same_file(through_parent)
    with pytest.raises(ValueError):
        through_parent.reject_same_file(direct)
    direct.reject_same_file(parse_replay_endpoint(_falkor_endpoint(tmp_path / "other.rdb")))


@pytest.mark.unit
def test_embedded_replay_endpoint_rejects_symlink_alias(tmp_path: Path) -> None:
    source = tmp_path / "source.rdb"
    source.touch()
    alias = tmp_path / "alias.rdb"
    try:
        alias.symlink_to(source)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlinks are unavailable on this filesystem: {error}")

    direct = parse_replay_endpoint(_falkor_endpoint(source))
    linked = parse_replay_endpoint(_falkor_endpoint(alias))
    assert linked.embedded_path == direct.embedded_path
    with pytest.raises(ValueError):
        direct.reject_same_file(linked)
    with pytest.raises(ValueError):
        linked.reject_same_file(direct)


@pytest.mark.online
def test_embedded_read_only_replay_uses_a_copy_and_preserves_original(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    path = tmp_path / "source.rdb"
    with closing(FalkorLiteRepository(path)) as original:
        original.execute("CREATE (:Entity {uuid: 'replay-source'})")
        identity = original.snapshot_store_identity()
    original_bytes = path.read_bytes()
    original_mtime = path.stat().st_mtime_ns

    endpoint = parse_replay_endpoint(_falkor_endpoint(path))
    with endpoint.open_store(MemorySettings(), read_only=True) as store:
        assert store.path != path.resolve()
        assert store.snapshot_store_identity() == identity
        assert store.execute("MATCH (n:Entity) RETURN n.uuid AS uuid") == [{"uuid": "replay-source"}]
        with pytest.raises(ValueError, match="graph is in use"):
            with endpoint.open_store(MemorySettings(), read_only=False):
                pytest.fail("a second owner opened the source during replay")

    assert path.read_bytes() == original_bytes
    assert path.stat().st_mtime_ns == original_mtime


@pytest.mark.online
def test_embedded_read_only_replay_rejects_unstamped_input(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    path = tmp_path / "unstamped-source.rdb"
    with closing(FalkorLiteRepository(path)) as original:
        original.execute("CREATE (:Entity {uuid: 'existing-data'})")
    original_bytes = path.read_bytes()
    original_mtime = path.stat().st_mtime_ns

    endpoint = parse_replay_endpoint(_falkor_endpoint(path))
    with pytest.raises(ValueError), endpoint.open_store(MemorySettings(), read_only=True):
        pytest.fail("Unstamped source was opened for replay")

    assert path.read_bytes() == original_bytes
    assert path.stat().st_mtime_ns == original_mtime


@pytest.mark.online
def test_explicit_embedded_target_enrollment_persists_identity(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    path = tmp_path / "target.rdb"
    identity = initialize_replay_target(path)
    assert path.is_file()
    assert identity[0].startswith("falkor:")
    assert identity[1]

    endpoint = parse_replay_endpoint(_falkor_endpoint(path))
    with endpoint.open_store(MemorySettings(), read_only=False) as store:
        backend = build_graph_backend(store)
        assert backend.snapshot_store_identity() == identity
        assert backend.replay_target_is_empty()

    with endpoint.open_store(MemorySettings(), read_only=True) as store:
        assert store.snapshot_store_identity() == identity


@pytest.mark.online
def test_stamp_source_copy_preserves_unenrolled_file(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    source = tmp_path / "unstamped.rdb"
    copy = tmp_path / "stamped.rdb"
    with closing(FalkorLiteRepository(source)) as store:
        store.execute("CREATE (:Entity {uuid: 'source-data'})")
    before = source.read_bytes()

    identity = initialize_replay_target(copy, source=source)
    assert source.read_bytes() == before
    with parse_replay_endpoint(_falkor_endpoint(copy)).open_store(MemorySettings(), read_only=True) as store:
        assert store.snapshot_store_identity(create=False) == identity
        assert store.execute("MATCH (n) RETURN n.uuid AS uuid") == [{"uuid": "source-data"}]

    published = copy.read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        initialize_replay_target(copy)
    assert copy.read_bytes() == published


@pytest.mark.online
def test_embedded_preview_refuses_an_active_local_owner(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    path = tmp_path / "busy.rdb"
    initialize_replay_target(path)
    endpoint = parse_replay_endpoint(_falkor_endpoint(path))
    with endpoint.open_store(MemorySettings(), read_only=False):
        with pytest.raises(ValueError, match="graph is in use"):
            with endpoint.open_store(MemorySettings(), read_only=True):
                pytest.fail("preview opened an active store")
