from __future__ import annotations

import json
from collections import Counter

import config
from simulator import topology_gen as tg


def test_node_counts_per_type():
    g = tg.build_true_topology(42)
    counts = Counter(d["type"] for _, d in g.nodes(data=True))
    assert counts == {"core": 1, "agg": 6, "fibre_span": 24, "access": 24, "cell": 120}
    assert g.number_of_nodes() == 175
    assert all(g.in_degree(n) == 1 for n in g.nodes if n != tg.CORE_ID)  # tree


def test_every_cell_has_subscribers_in_range():
    g = tg.build_true_topology(42)
    cells = [d for _, d in g.nodes(data=True) if d["type"] == "cell"]
    assert all(500 <= d["subscribers"] <= 3000 for d in cells)


def test_generation_is_seeded():
    a = tg.to_json(tg.build_true_topology(7))
    b = tg.to_json(tg.build_true_topology(7))
    c = tg.to_json(tg.build_true_topology(8))
    assert a == b and a != c


def test_gap_rate_zero_gives_identical_files():
    tg.generate(seed=42, gap_rate=0.0)
    true_data = json.loads(config.TOPOLOGY_TRUE_FILE.read_text())
    inv_data = json.loads(config.TOPOLOGY_FILE.read_text())
    assert true_data == inv_data
    assert len(true_data["nodes"]) == 175


def test_gap_rate_quarter_removes_about_25_percent_of_non_core():
    true_g, inv_g = tg.generate(seed=42, gap_rate=0.25)
    non_core = true_g.number_of_nodes() - 1
    removed = true_g.number_of_nodes() - inv_g.number_of_nodes()
    assert abs(removed / non_core - 0.25) < 0.01
    assert tg.CORE_ID in inv_g
    # removed nodes take their edges with them
    assert all(u in inv_g and v in inv_g for u, v in inv_g.edges)
    # deterministic
    _, inv_again = tg.generate(seed=42, gap_rate=0.25)
    assert set(inv_again.nodes) == set(inv_g.nodes)


def test_roundtrip_load():
    tg.generate(seed=42, gap_rate=0.1)
    loaded = tg.load_topology(config.TOPOLOGY_FILE)
    assert loaded.nodes["CORE-0"]["children_expected"] == 6
