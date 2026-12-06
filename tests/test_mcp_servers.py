"""Call the MCP tool functions directly (not over stdio)."""

from __future__ import annotations

import networkx as nx
import pytest

import config
from common import alarm_store
from mcp_servers import alarm_server, ticket_server, topology_server as ts
from scripts.generate_data import generate_dataset
from simulator import topology_gen


@pytest.fixture
def full_inventory():
    true_g, _ = topology_gen.generate(seed=42, gap_rate=0.0)
    return true_g


def _inventory_without(nodes: list[str]) -> nx.DiGraph:
    true_g = topology_gen.build_true_topology(42)
    inv = true_g.copy()
    inv.remove_nodes_from(nodes)
    topology_gen.save_topology(true_g, config.TOPOLOGY_TRUE_FILE)
    topology_gen.save_topology(inv, config.TOPOLOGY_FILE)
    return true_g


def test_upstream_full_path_to_core(full_inventory):
    r = ts.get_upstream_nodes("CELL-1-2-3")
    assert r["known"] and r["complete"] and r["gap_at"] is None
    assert r["path"] == ["ACC-1-2", "SPAN-1-2", "AGG-1", "CORE-0"]
    assert r["type"] == "cell" and r["missing"] == []


def test_unknown_node_returns_known_false(full_inventory):
    r = ts.get_upstream_nodes("CELL-99-0-0")
    assert r["known"] is False and r["complete"] is False and r["path"] == []
    r2 = ts.get_subscribers_on_node("NOPE-1")
    assert r2["known"] is False and r2["complete"] is False and r2["subscribers"] == 0
    assert ts.get_downstream_nodes("NOPE-1")["known"] is False


def test_node_whose_parent_was_removed_is_incomplete():
    _inventory_without(["ACC-0-1"])
    r = ts.get_upstream_nodes("CELL-0-1-2")
    assert r["known"] is True and r["complete"] is False
    assert r["path"] == [] and r["gap_at"] == "ACC-0-1"
    # the naming convention still bridges the gap
    assert r["inferred_path"] == ["ACC-0-1", "SPAN-0-1", "AGG-0", "CORE-0"]
    assert r["missing"] == ["ACC-0-1"]
    # the removed node itself is unknown, but its inferred parent chain is reported
    u = ts.get_upstream_nodes("ACC-0-1")
    assert u["known"] is False and u["gap_at"] == "ACC-0-1" and u["inferred_path"][0] == "SPAN-0-1"
    # the span above lost its child: subscribers incomplete
    s = ts.get_subscribers_on_node("SPAN-0-1")
    assert s["complete"] is False and s["cells"] == 0


def test_mid_path_gap_keeps_inventory_prefix():
    _inventory_without(["AGG-3"])
    r = ts.get_upstream_nodes("CELL-3-0-0")
    assert r["path"] == ["ACC-3-0", "SPAN-3-0"]
    assert r["gap_at"] == "AGG-3" and not r["complete"]


def test_subscribers_for_acc_equals_sum_of_its_five_cells(full_inventory):
    g = full_inventory
    r = ts.get_subscribers_on_node("ACC-4-1")
    expected = sum(g.nodes[f"CELL-4-1-{c}"]["subscribers"] for c in range(5))
    assert r == {"node_id": "ACC-4-1", "known": True, "subscribers": expected, "cells": 5, "complete": True,
                 "missing_children": []}


def test_subscribers_incomplete_when_a_cell_is_missing():
    true_g = _inventory_without(["CELL-4-1-0"])
    r = ts.get_subscribers_on_node("ACC-4-1")
    assert r["cells"] == 4 and r["complete"] is False
    assert r["subscribers"] == sum(true_g.nodes[f"CELL-4-1-{c}"]["subscribers"] for c in range(1, 5))


def test_downstream_nodes(full_inventory):
    r = ts.get_downstream_nodes("SPAN-2-2")
    assert r["known"] and r["type"] == "fibre_span"
    assert {n["id"] for n in r["nodes"]} == {"ACC-2-2"} | {f"CELL-2-2-{c}" for c in range(5)}


def test_inventory_reloads_when_file_changes(full_inventory):
    assert ts.get_upstream_nodes("ACC-0-0")["known"]
    _inventory_without(["ACC-0-0"])
    assert ts.get_upstream_nodes("ACC-0-0")["known"] is False


def test_alarm_server_get_alarms():
    truths = generate_dataset(seed=42, n_scenarios=2)
    r = alarm_server.get_alarms(truths[0]["start_ts"], truths[0]["end_ts"])
    assert r["count"] == truths[0]["alarm_count"] == len(r["alarms"])
    assert alarm_server.get_alarms(truths[0]["start_ts"], truths[-1]["end_ts"], state="processed")["count"] == 0
    assert alarm_store.counts_by_state()["new"] == sum(t["alarm_count"] for t in truths)


def test_ticket_server_idempotent_create_and_status():
    args = dict(idempotency_key="k-1", title="t", root_node="SPAN-0-0", incident_type="fibre_cut", priority="P2",
                affected_subscribers=5000, confidence=0.9, dispatch_team="fibre_field_crew",
                dispatch_status="dispatched", alarm_ids=["ALM-1"], summary="s")
    first = ticket_server.create_ticket(**args)
    second = ticket_server.create_ticket(**{**args, "title": "other"})
    assert first["created"] is True and second == {"ticket_id": first["ticket_id"], "created": False}
    assert ticket_server.list_tickets()["count"] == 1
    assert ticket_server.get_ticket(first["ticket_id"])["ticket"]["title"] == "t"
    up = ticket_server.update_ticket_status(first["ticket_id"], "resolved")
    assert up["updated"] and up["status"] == "resolved"
    with pytest.raises(ValueError):
        ticket_server.update_ticket_status(first["ticket_id"], "bogus")
