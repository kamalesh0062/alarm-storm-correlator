"""Shared test helpers."""

from __future__ import annotations

import itertools
from datetime import timedelta
from typing import Iterable, Optional

import networkx as nx

import config
from common.models import Alarm, DedupAlarm
from common.timeutil import parse_iso, to_iso
from mcp_servers import topology_server
from simulator import storm_gen, topology_gen

START = "2026-01-15T08:00:00.000Z"
_ids = itertools.count(1)


class DirectTopoLookup:
    """Calls the topology-mcp tool functions in-process (no transport)."""

    def __init__(self) -> None:
        self.calls = 0

    def upstream(self, node_id: str) -> dict:
        self.calls += 1
        return topology_server.get_upstream_nodes(node_id)

    def downstream(self, node_id: str) -> dict:
        self.calls += 1
        return topology_server.get_downstream_nodes(node_id)


def small_topology(remove: Iterable[str] = ()) -> nx.DiGraph:
    """2 AGG x 2 SPAN/ACC x 3 cells, saved as both topology files (inventory minus ``remove``)."""
    g = topology_gen.build_true_topology(seed=1, n_agg=2, spans_per_agg=2, cells_per_access=3)
    inv = g.copy()
    inv.remove_nodes_from(list(remove))
    topology_gen.save_topology(g, config.TOPOLOGY_TRUE_FILE)
    topology_gen.save_topology(inv, config.TOPOLOGY_FILE)
    return g


def dedup(node: str, atype: str, peer: Optional[str] = None, count: int = 1) -> DedupAlarm:
    ids = [f"ALM-{next(_ids):08x}" for _ in range(count)]
    return DedupAlarm(node_id=node, alarm_type=atype, peer_node=peer,
                      severity=storm_gen.SEVERITY[atype], first_ts=START, last_ts=START, count=count,
                      flapping=count >= 3, alarm_ids=ids)


def raw(node: str, atype: str, peer: Optional[str] = None, offset_s: float = 0.0) -> Alarm:
    return Alarm(alarm_id=f"ALM-{next(_ids):08x}", ts=to_iso(parse_iso(START) + timedelta(seconds=offset_s)),
                 node_id=node, alarm_type=atype, severity=storm_gen.SEVERITY[atype], peer_node=peer,
                 raw_text=f"{node} {atype}")


def fibre_cut_alarms(g: nx.DiGraph, span: str) -> list[DedupAlarm]:
    acc = next(iter(g.successors(span)))
    agg = next(iter(g.predecessors(span)))
    out = [dedup(agg, "LINK_DOWN", acc, 2), dedup(acc, "LOS", count=3)]
    for cell in sorted(g.successors(acc)):
        out += [dedup(cell, "CELL_DOWN", count=2), dedup(cell, "S1_LINK_FAIL")]
    return out
