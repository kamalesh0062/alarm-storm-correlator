from __future__ import annotations

import json

import networkx as nx
import pytest

import config
from common import alarm_store
from common.models import INFO_TYPES
from common.timeutil import epoch
from scripts.generate_data import generate_dataset
from simulator import storm_gen, topology_gen

START = "2026-01-15T08:00:00.000Z"


@pytest.fixture(scope="module")
def g():
    return topology_gen.build_true_topology(42)


def test_fibre_cut_only_alarms_nodes_under_the_cut_plus_parent_agg(g):
    alarms, truth = storm_gen.generate_storm(g, "fibre_cut", seed=3, start_ts=START, root="SPAN-2-1")
    allowed = {"AGG-2"} | nx.descendants(g, "SPAN-2-1")
    storm = [a for a in alarms if a.node_id in allowed and a.alarm_type not in INFO_TYPES]
    noise = [a for a in alarms if a not in storm]
    assert len(noise) == truth["noise_count"]
    # noise never lands on a cell under the cut
    assert not any(a.node_id in nx.descendants(g, "SPAN-2-1") for a in noise)
    agg = [a for a in storm if a.node_id == "AGG-2"]
    assert agg and all(a.alarm_type == "LINK_DOWN" and a.peer_node == "ACC-2-1" for a in agg)
    assert {a.alarm_type for a in storm if a.node_id == "ACC-2-1"} == {"LOS"}
    for c in range(5):
        assert {a.alarm_type for a in storm if a.node_id == f"CELL-2-1-{c}"} == {"CELL_DOWN", "S1_LINK_FAIL"}
    assert truth["true_affected_subscribers"] == sum(g.nodes[f"CELL-2-1-{c}"]["subscribers"] for c in range(5))


def test_storm_timing_repeats_and_seed(g):
    a1, _ = storm_gen.generate_storm(g, "equipment_failure", seed=11, start_ts=START)
    a2, _ = storm_gen.generate_storm(g, "equipment_failure", seed=11, start_ts=START)
    assert [a.model_dump() for a in a1] == [a.model_dump() for a in a2]
    t0 = epoch(START)
    assert all(0 <= epoch(a.ts) - t0 <= 90.001 for a in a1)
    counts: dict = {}
    for a in a1:
        if a.alarm_type not in INFO_TYPES:
            k = (a.node_id, a.alarm_type, a.peer_node)
            counts[k] = counts.get(k, 0) + 1
    assert max(counts.values()) <= 6 and min(counts.values()) >= 1


def test_power_outage_and_single_cell_shapes(g):
    alarms, truth = storm_gen.generate_storm(g, "power_outage", seed=5, start_ts=START, root="ACC-1-2", noise_count=0)
    acc_types = {a.alarm_type for a in alarms if a.node_id == "ACC-1-2"}
    assert acc_types == {"MAINS_FAIL", "BATTERY_LOW", "LINK_DOWN"}
    assert any(a.node_id == "AGG-1" and a.peer_node == "ACC-1-2" for a in alarms)
    alarms, truth = storm_gen.generate_storm(g, "single_cell", seed=5, start_ts=START, root="CELL-0-0-1", noise_count=0)
    assert {a.alarm_type for a in alarms} == {"RADIO_FAIL", "CELL_DOWN"}
    assert truth["incident_type"] == "single_site"


def test_every_scenario_writes_ground_truth():
    truths = generate_dataset(seed=42, n_scenarios=5)
    assert {t["scenario"] for t in truths} == set(storm_gen.SCENARIOS)
    files = sorted(config.SCENARIO_DIR.glob("*.json"))
    assert len(files) == 5
    required = {"scenario_id", "scenario", "root_node", "incident_type", "true_affected_subscribers",
                "alarm_count", "start_ts"}
    for f in files:
        assert required <= set(json.loads(f.read_text()))
    assert len(alarm_store.get_alarms(state="new")) == sum(t["alarm_count"] for t in truths)


def test_storms_are_spaced_five_minutes_apart():
    truths = generate_dataset(seed=1, n_scenarios=3)
    starts = [epoch(t["start_ts"]) for t in truths]
    assert [b - a for a, b in zip(starts, starts[1:])] == [300.0, 300.0]


def test_alarm_loss_zero_reproduces_original_storm(g):
    a, _ = storm_gen.generate_storm(g, "fibre_cut", seed=21, start_ts=START)
    b, t = storm_gen.generate_storm(g, "fibre_cut", seed=21, start_ts=START, alarm_loss=0.0)
    assert [x.model_dump() for x in a] == [x.model_dump() for x in b] and t["lost_alarm_keys"] == []


def test_alarm_loss_drops_whole_keys_deterministically(g):
    full, _ = storm_gen.generate_storm(g, "equipment_failure", seed=5, start_ts=START, noise_count=0)
    lossy, truth = storm_gen.generate_storm(g, "equipment_failure", seed=5, start_ts=START, noise_count=0,
                                            alarm_loss=0.3)
    again, _ = storm_gen.generate_storm(g, "equipment_failure", seed=5, start_ts=START, noise_count=0,
                                        alarm_loss=0.3)
    assert [x.alarm_id for x in lossy] == [x.alarm_id for x in again]
    assert truth["lost_alarm_keys"] and len(lossy) < len(full)
    lost = set(truth["lost_alarm_keys"])
    assert not any(f"{x.node_id}:{x.alarm_type}" in lost for x in lossy)
    assert {x.alarm_id for x in lossy} <= {x.alarm_id for x in full}  # survivors are unchanged
