"""Network topology generator (CLAUDE.md section 5).

Builds the true network as a directed tree (edges point downstream), writes it to
``topology_true.json`` and writes the inventory view ``topology.json`` with
``TOPOLOGY_GAP_RATE`` of the non-core nodes removed (seeded, deterministic).

Every node also carries ``children_expected``: the number of children provisioned in the
true network (ports / sectors). The inventory keeps that record even when a child record
is missing, which is how topology-mcp detects an incomplete subtree.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
from pathlib import Path
from typing import Optional

import networkx as nx

import config

log = logging.getLogger(__name__)

CORE_ID = "CORE-0"
NODE_TYPES = ("core", "agg", "fibre_span", "access", "cell")
ALARM_CAPABLE_TYPES = frozenset({"core", "agg", "access", "cell"})


def build_true_topology(
    seed: int = config.DEFAULT_SEED,
    n_agg: int = 6,
    spans_per_agg: int = 4,
    cells_per_access: int = 5,
) -> nx.DiGraph:
    rng = random.Random(seed)
    g = nx.DiGraph()
    g.add_node(CORE_ID, type="core", site="S-CORE")
    for a in range(n_agg):
        agg = f"AGG-{a}"
        g.add_node(agg, type="agg", site=f"S-{a}")
        g.add_edge(CORE_ID, agg)
        for x in range(spans_per_agg):
            span, acc = f"SPAN-{a}-{x}", f"ACC-{a}-{x}"
            g.add_node(span, type="fibre_span", site=f"S-{a}-{x}")
            g.add_node(acc, type="access", site=f"S-{a}-{x}")
            g.add_edge(agg, span)
            g.add_edge(span, acc)
            for c in range(cells_per_access):
                cell = f"CELL-{a}-{x}-{c}"
                g.add_node(cell, type="cell", site=f"S-{a}-{x}", subscribers=rng.randint(500, 3000))
                g.add_edge(acc, cell)
    for n in g.nodes:
        g.nodes[n]["children_expected"] = g.out_degree(n)
    return g


def apply_gaps(g: nx.DiGraph, gap_rate: float, seed: int = config.DEFAULT_SEED) -> nx.DiGraph:
    """Return a copy with ``round(gap_rate * non_core)`` non-core nodes (and their edges) removed."""
    inv = g.copy()
    if gap_rate <= 0:
        return inv
    candidates = sorted(n for n, d in g.nodes(data=True) if d["type"] != "core")
    k = min(len(candidates), int(round(gap_rate * len(candidates))))
    removed = random.Random(seed * 7919 + 1).sample(candidates, k)
    inv.remove_nodes_from(removed)
    return inv


def to_json(g: nx.DiGraph) -> dict:
    nodes = []
    for n, d in g.nodes(data=True):
        rec = {"id": n, "type": d["type"], "site": d.get("site", "")}
        if d["type"] == "cell":
            rec["subscribers"] = int(d.get("subscribers", 0))
        rec["children_expected"] = int(d.get("children_expected", 0))
        nodes.append(rec)
    edges = [{"from": u, "to": v} for u, v in g.edges]
    return {"nodes": nodes, "edges": edges}


def from_json(data: dict) -> nx.DiGraph:
    g = nx.DiGraph()
    for rec in data["nodes"]:
        attrs = {k: v for k, v in rec.items() if k != "id"}
        g.add_node(rec["id"], **attrs)
    for e in data["edges"]:
        g.add_edge(e["from"], e["to"])
    return g


def save_topology(g: nx.DiGraph, path: Path | str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(to_json(g), indent=1), encoding="utf-8")


def load_topology(path: Path | str) -> nx.DiGraph:
    return from_json(json.loads(Path(path).read_text(encoding="utf-8")))


def generate(seed: int = config.DEFAULT_SEED, gap_rate: Optional[float] = None) -> tuple[nx.DiGraph, nx.DiGraph]:
    """Build and save both topology files. Returns ``(true_graph, inventory_graph)``."""
    rate = config.TOPOLOGY_GAP_RATE if gap_rate is None else gap_rate
    true_g = build_true_topology(seed)
    inv_g = apply_gaps(true_g, rate, seed)
    save_topology(true_g, config.TOPOLOGY_TRUE_FILE)
    save_topology(inv_g, config.TOPOLOGY_FILE)
    log.info("topology: %d true nodes, %d in inventory (gap rate %.2f)", true_g.number_of_nodes(),
             inv_g.number_of_nodes(), rate)
    return true_g, inv_g


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate topology_true.json and topology.json")
    ap.add_argument("--seed", type=int, default=config.DEFAULT_SEED)
    ap.add_argument("--gap-rate", type=float, default=None)
    args = ap.parse_args()
    t, i = generate(args.seed, args.gap_rate)
    print(f"true nodes={t.number_of_nodes()} inventory nodes={i.number_of_nodes()}")


if __name__ == "__main__":
    main()
