"""topology-mcp: the network INVENTORY view (reads ``topology.json`` only). CLAUDE.md section 8.

Run: ``python -m mcp_servers.topology_server`` (stdio).

Gap handling. The inventory may be missing node records (``TOPOLOGY_GAP_RATE``). Responses
therefore distinguish what the inventory *knows* from what can be *inferred*:

* ``path`` lists inventory ancestors only and stops at the first gap (contract field).
* ``inferred_path`` continues past gaps using the device naming convention
  (``CELL-a-x-c`` -> ``ACC-a-x`` -> ``SPAN-a-x`` -> ``AGG-a`` -> ``CORE-0``); every id in it
  that has no inventory record is listed in ``missing``.
* ``gap_at`` is the first id where the inventory chain breaks: the node itself when it is
  unknown, otherwise the missing (or unlinked) parent record.
"""

from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from typing import Optional

import networkx as nx
from mcp.server.fastmcp import FastMCP

import config
from simulator.topology_gen import CORE_ID, load_topology

log = logging.getLogger("topology-mcp")
mcp = FastMCP("topology-mcp", log_level="WARNING")

_TYPE_BY_PREFIX = {"CORE": "core", "AGG": "agg", "SPAN": "fibre_span", "ACC": "access", "CELL": "cell"}
_PATTERNS = [
    (re.compile(r"^CELL-(\d+)-(\d+)-(\d+)$"), lambda m: f"ACC-{m[1]}-{m[2]}"),
    (re.compile(r"^ACC-(\d+)-(\d+)$"), lambda m: f"SPAN-{m[1]}-{m[2]}"),
    (re.compile(r"^SPAN-(\d+)-(\d+)$"), lambda m: f"AGG-{m[1]}"),
    (re.compile(r"^AGG-(\d+)$"), lambda m: CORE_ID),
]

_cache: dict = {"key": None, "graph": None}


def _graph() -> nx.DiGraph:
    """Inventory graph, reloaded whenever topology.json changes on disk."""
    path = Path(config.TOPOLOGY_FILE)
    if not path.exists():
        return nx.DiGraph()
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _cache["key"] != key:
        _cache["graph"] = load_topology(path)
        _cache["key"] = key
        log.info("loaded inventory %s (%d nodes)", path, _cache["graph"].number_of_nodes())
    return _cache["graph"]


def expected_parent(node_id: str) -> Optional[str]:
    """Parent implied by the naming convention (None for CORE-0 or foreign ids)."""
    for pattern, parent in _PATTERNS:
        m = pattern.match(node_id)
        if m:
            return parent(m)
    return None


def type_from_id(node_id: str) -> Optional[str]:
    return _TYPE_BY_PREFIX.get(node_id.split("-", 1)[0])


def _inventory_parent(g: nx.DiGraph, node_id: str) -> Optional[str]:
    if node_id not in g:
        return None
    preds = list(g.predecessors(node_id))
    return preds[0] if preds else None


def _node_type(g: nx.DiGraph, node_id: str) -> Optional[str]:
    return g.nodes[node_id].get("type") if node_id in g else type_from_id(node_id)


@mcp.tool()
def get_upstream_nodes(node_id: str) -> dict:
    """Ancestors of a node from its parent up to CORE-0, from the inventory.

    Returns {node_id, known, type, path, complete, gap_at, inferred_path, missing}.
    known=false if the node is not in the inventory; complete=false if the inventory
    path does not reach CORE-0.
    """
    g = _graph()
    known = node_id in g
    path: list[str] = []
    inferred: list[str] = []
    missing: list[str] = []
    gap_at: Optional[str] = None if known else node_id
    on_inventory = known
    cur = node_id
    for _ in range(16):  # tree depth is 4; guard against malformed data
        if cur == CORE_ID:
            break
        parent = _inventory_parent(g, cur)
        if parent is None:
            parent = expected_parent(cur)
            if parent is None:
                break
            if on_inventory:
                gap_at = parent if parent not in g else cur
            on_inventory = False
        if parent not in g:
            missing.append(parent)
        if on_inventory:
            path.append(parent)
        inferred.append(parent)
        cur = parent
    complete = known and on_inventory and (node_id == CORE_ID or (path and path[-1] == CORE_ID))
    return {
        "node_id": node_id,
        "known": known,
        "type": _node_type(g, node_id),
        "path": path,
        "complete": bool(complete),
        "gap_at": None if complete else gap_at,
        "inferred_path": inferred,
        "missing": missing,
    }


@mcp.tool()
def get_downstream_nodes(node_id: str) -> dict:
    """All inventory nodes below a node: {node_id, known, type, nodes: [{id, type, parent}]}."""
    g = _graph()
    if node_id not in g:
        return {"node_id": node_id, "known": False, "type": type_from_id(node_id), "nodes": []}
    nodes = []
    for parent, child in nx.bfs_edges(g, node_id):
        nodes.append({"id": child, "type": g.nodes[child].get("type"), "parent": parent})
    return {"node_id": node_id, "known": True, "type": _node_type(g, node_id), "nodes": nodes}


@mcp.tool()
def get_subscribers_on_node(node_id: str) -> dict:
    """Sum of subscribers of all cells at or below a node.

    complete=false if the node is unknown, or any node in its subtree has fewer child
    records than it has provisioned (``children_expected``).
    """
    g = _graph()
    if node_id not in g:
        return {"node_id": node_id, "known": False, "subscribers": 0, "cells": 0, "complete": False,
                "missing_children": []}
    subtree = [node_id, *nx.descendants(g, node_id)]
    cells = [n for n in subtree if g.nodes[n].get("type") == "cell"]
    short = [n for n in subtree if g.out_degree(n) < int(g.nodes[n].get("children_expected", 0))]
    return {
        "node_id": node_id,
        "known": True,
        "subscribers": int(sum(int(g.nodes[c].get("subscribers", 0)) for c in cells)),
        "cells": len(cells),
        "complete": not short,
        "missing_children": sorted(short),
    }


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    mcp.run()


if __name__ == "__main__":
    main()
