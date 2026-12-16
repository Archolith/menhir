from unittest.mock import Mock

import pytest

from menhir.infrastructure import namespace_rebuild_erase as rebuild
from menhir.infrastructure.episode_lifecycle_twins import EpisodeTwinMixin

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize("raw, expected", [("", "default"), ("  ", "default"), (" team ", "team")])
def test_rebuild_locks_canonical_namespace_before_read(raw, expected):
    db = Mock()
    tx = Mock()
    db.execute_write.side_effect = lambda work: work(tx)
    tx.execute.side_effect = RuntimeError("stop at fence")
    with pytest.raises(RuntimeError, match="stop at fence"):
        rebuild.erase_namespace_for_rebuild(db, raw, [], run_id="r")
    assert tx.execute.call_args.args[1]["namespace_key"] == expected


@pytest.mark.parametrize("scope, expected", [("", []), ("  ", []), (None, ["turn"]), ("team", ["turn"])])
def test_direct_turn_lookups_preserve_default_scope(scope, expected):
    repo = Mock()
    repo._execute.return_value = [
        {"n_namespace": "team", "turn_id": "turn", "t_namespace": "team"}
    ]
    assert EpisodeTwinMixin.erasure_evidence_uuids(repo, "memory", caller_namespace=scope) == expected
