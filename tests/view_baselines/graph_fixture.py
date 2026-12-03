"""Exact export / load of a Neo4j graph, so recall can be frozen against a FIXED graph (#727 A0).

`export_graph(repo)` returns a stable, content-addressed description of every node (labels + all
properties, including uuids and embedding vectors) and every relationship (type, endpoints, all
properties). Nodes are ordered by their canonical content and given the id `n<index>` from that
order, so the export depends on neither Neo4j element ids nor creation order. `load_graph(repo,
data)` wipes the database and recreates exactly that graph; `export_graph(load_graph(x)) == x`.

Neo4j temporal types are tagged (`{"$neo4j": "DateTime", "v": iso}`); any other driver type raises,
so an unsupported property can never be silently flattened. Schema (indexes, constraints) is NOT part
of the data: bootstrap it BEFORE `load_graph` (it only wipes nodes).
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

_TAG = "$neo4j"
_BATCH = 200

try:  # the driver is a hard dependency of the live tests; the codec tests only need its time types
    from neo4j.time import Date, DateTime, Duration, Time
    _TIME_TYPES: dict[str, Any] = {"DateTime": DateTime, "Date": Date, "Time": Time, "Duration": Duration}
except ModuleNotFoundError:  # pragma: no cover
    _TIME_TYPES = {}


def encode_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"non-finite float property {value!r} is not representable in JSON")
        return value
    for name, cls in _TIME_TYPES.items():  # before the list check: Duration is a tuple subclass
        if isinstance(value, cls):
            return {_TAG: name, "v": value.iso_format()}
    if isinstance(value, (list, tuple)):
        return [encode_value(v) for v in value]
    raise TypeError(f"unsupported Neo4j property type {type(value).__name__}: {value!r:.80}")


def decode_value(value: Any) -> Any:
    if isinstance(value, list):
        return [decode_value(v) for v in value]
    if isinstance(value, dict):
        if set(value) != {_TAG, "v"}:
            raise ValueError(f"unexpected map in fixture: {value!r:.80}")
        return _TIME_TYPES[value[_TAG]].from_iso_format(value["v"])
    return value


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def export_graph(repo: Any) -> dict[str, Any]:
    node_rows = repo.execute(
        "MATCH (n) RETURN elementId(n) AS eid, labels(n) AS labels, properties(n) AS props")
    nodes: list[dict[str, Any]] = []
    eids: list[str] = []
    for row in node_rows:
        nodes.append({"labels": sorted(row["labels"]),
                      "props": {k: encode_value(v) for k, v in row["props"].items()}})
        eids.append(row["eid"])
    order = sorted(range(len(nodes)), key=lambda i: _canon(nodes[i]))
    canon = [_canon(nodes[i]) for i in order]
    ties = [c for a, c in zip(canon, canon[1:]) if a == c]
    if ties:
        raise ValueError(f"{len(ties)} nodes have identical labels and properties; the export would "
                         f"not be order-independent: {ties[0]:.200}")
    key_of = {eids[i]: f"n{rank:05d}" for rank, i in enumerate(order)}
    out_nodes = [{"id": key_of[eids[i]], **nodes[i]} for i in order]

    rel_rows = repo.execute(
        "MATCH (a)-[r]->(b) RETURN elementId(a) AS s, elementId(b) AS e, type(r) AS t, "
        "properties(r) AS props")
    rels = [{"type": r["t"], "start": key_of[r["s"]], "end": key_of[r["e"]],
             "props": {k: encode_value(v) for k, v in r["props"].items()}} for r in rel_rows]
    rels.sort(key=lambda r: (r["type"], r["start"], r["end"], _canon(r["props"])))
    return {"nodes": out_nodes, "relationships": rels}


def _grouped(items: list[dict[str, Any]], key: Any) -> dict[Any, list[dict[str, Any]]]:
    groups: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        groups[key(item)].append(item)
    return groups


def _assert_safe_token(token: str) -> str:
    if not token or "`" in token:
        raise ValueError(f"unsafe label or relationship type {token!r}")
    return token


def load_graph(repo: Any, data: dict[str, Any]) -> None:
    """Wipe every node and relationship, then recreate `data` exactly (uuids and vectors included)."""
    repo.execute("MATCH (n) DETACH DELETE n")
    eid_of: dict[str, str] = {}
    for labels, group in _grouped(data["nodes"], lambda n: tuple(n["labels"])).items():
        label_clause = "".join(f":`{_assert_safe_token(label)}`" for label in labels)
        for i in range(0, len(group), _BATCH):
            batch = group[i:i + _BATCH]
            rows = repo.execute(
                f"UNWIND $rows AS r CREATE (n{label_clause}) SET n = r.props "
                "RETURN r.id AS id, elementId(n) AS eid",
                {"rows": [{"id": n["id"], "props": {k: decode_value(v) for k, v in n["props"].items()}}
                          for n in batch]})
            eid_of.update({r["id"]: r["eid"] for r in rows})
    for rel_type, group in _grouped(data["relationships"], lambda r: r["type"]).items():
        token = _assert_safe_token(rel_type)
        for i in range(0, len(group), _BATCH):
            batch = group[i:i + _BATCH]
            repo.execute(
                "UNWIND $rows AS r MATCH (a) WHERE elementId(a) = r.s MATCH (b) WHERE elementId(b) = r.e "
                f"CREATE (a)-[x:`{token}`]->(b) SET x = r.props",
                {"rows": [{"s": eid_of[r["start"]], "e": eid_of[r["end"]],
                           "props": {k: decode_value(v) for k, v in r["props"].items()}} for r in batch]})
    repo.execute("CALL db.awaitIndexes(300)")


def dump_graph(data: dict[str, Any]) -> str:
    """One node / relationship per line: diffable, and embedding vectors do not explode to one
    number per line. Keys are sorted; the text is LF with a trailing newline."""
    def line(obj: Any) -> str:
        return "  " + json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    return ('{\n "nodes": [\n' + ",\n".join(line(n) for n in data["nodes"])
            + '\n ],\n "relationships": [\n' + ",\n".join(line(r) for r in data["relationships"])
            + "\n ]\n}\n")


def write_graph(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(dump_graph(data))


def read_graph(path: Path) -> dict[str, Any]:
    return json.loads(path.read_bytes().decode("utf-8"))
