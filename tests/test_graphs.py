"""LangGraph pipelines end to end (USE_LLM=False, MCP over the in-memory transport)."""

from __future__ import annotations

import pytest

from common import alarm_store, ticket_store
from common.models import Alarm
from graph import batch_graph as bg
from graph import incident_graph as ig
from scripts.draw_graphs import save_graph_images
from simulator import storm_gen, topology_gen
from tests.helpers import START, raw

APPROVE = {"decision": "approve", "approver": "NOC lead"}


def _queue(alarms: list[Alarm], batch_id: str = "B1") -> tuple[str, str, str]:
    alarm_store.insert_alarms(alarms)
    alarm_store.mark_queued([a.alarm_id for a in alarms], batch_id)
    ts = sorted(a.ts for a in alarms)
    return batch_id, ts[0], ts[-1]


@pytest.fixture
def g():
    true_g, _ = topology_gen.generate(seed=42, gap_rate=0.0)
    return true_g


def test_fibre_cut_pauses_at_approval_then_creates_one_dispatched_ticket(g):
    alarms, truth = storm_gen.generate_storm(g, "fibre_cut", seed=7, start_ts=START, noise_count=0)
    out = bg.run_batch(*_queue(alarms))
    assert out["stats"]["incidents"] == 1 and out["stats"]["approvals_pending"] == 1
    assert ticket_store.count() == 0

    pending = ig.list_pending_approvals()
    assert len(pending) == 1
    tid, card = pending[0]
    assert card["kind"] == "approval" and card["root_node"] == truth["root_node"]
    assert card["incident_type"] == "fibre_cut" and card["affected_subscribers"] == truth["true_affected_subscribers"]

    res = ig.resume_incident(tid, APPROVE)
    assert res["status"] == "ticketed"
    tickets = ticket_store.list_tickets()
    assert len(tickets) == 1
    assert tickets[0]["dispatch_status"] == "dispatched" and tickets[0]["dispatch_team"] == "fibre_field_crew"
    assert ig.list_pending_approvals() == []
    with pytest.raises(ValueError):
        ig.resume_incident(tid, APPROVE)  # nothing left to resume


def test_single_cell_goes_straight_to_bulk_ticket(g):
    alarms, truth = storm_gen.generate_storm(g, "single_cell", seed=3, start_ts=START, noise_count=0)
    out = bg.run_batch(*_queue(alarms))
    assert out["stats"]["approvals_pending"] == 0 and out["stats"]["tickets_created"] == 1
    t = ticket_store.list_tickets()[0]
    assert t["dispatch_status"] == "awaiting_bulk_approval" and t["priority"] == "P3"
    assert t["root_node"] == truth["root_node"] and t["affected_subscribers"] == truth["true_affected_subscribers"]


def test_low_confidence_incident_goes_to_triage(g):
    out = bg.run_batch(*_queue([raw("ACC-3-1", "LOS"), raw("ACC-3-1", "LOS", offset_s=4)]))
    assert out["stats"]["approvals_pending"] == 1
    tid, card = ig.list_pending_approvals()[0]
    assert card["kind"] == "triage" and card["confidence"] < 0.6 and card["triage_reasons"]
    # triage reject -> END with no ticket
    res = ig.resume_incident(tid, {"decision": "reject", "approver": "NOC lead", "note": "transient"})
    assert res["status"] == "closed_no_ticket" and ticket_store.count() == 0


def test_triage_approve_with_edit_creates_dispatched_ticket(g):
    bg.run_batch(*_queue([raw("ACC-2-0", "LOS")]))
    tid, _ = ig.list_pending_approvals()[0]
    ig.resume_incident(tid, {"decision": "edit", "approver": "NOC lead", "incident_type": "equipment",
                             "dispatch_team": "equipment_vendor_support"})
    t = ticket_store.list_tickets()[0]
    assert t["dispatch_status"] == "dispatched" and t["incident_type"] == "equipment"
    assert t["dispatch_team"] == "equipment_vendor_support"


def test_reject_keeps_ticket_for_audit(g):
    alarms, _ = storm_gen.generate_storm(g, "power_outage", seed=2, start_ts=START, noise_count=0)
    bg.run_batch(*_queue(alarms))
    tid, card = ig.list_pending_approvals()[0]
    assert card["incident_type"] == "power"
    ig.resume_incident(tid, {"decision": "reject", "approver": "NOC lead"})
    assert ticket_store.list_tickets()[0]["dispatch_status"] == "rejected"


def test_running_the_same_batch_twice_creates_no_extra_tickets(g):
    alarms, _ = storm_gen.generate_storm(g, "fibre_cut", seed=9, start_ts=START, noise_count=3)
    batch = _queue(alarms)
    first = bg.run_batch(*batch)
    for tid, _ in ig.list_pending_approvals():
        ig.resume_incident(tid, APPROVE)
    n = ticket_store.count()
    assert n == first["stats"]["incidents"]
    again = bg.run_batch(*batch)
    assert again["stats"]["tickets_created"] == 0
    assert again["stats"]["threads_skipped"] == again["stats"]["incidents"]
    assert ticket_store.count() == n


def test_paused_run_survives_a_restart(g):
    alarms, _ = storm_gen.generate_storm(g, "equipment_failure", seed=4, start_ts=START, noise_count=0)
    bg.run_batch(*_queue(alarms))
    ig.reset_graph_cache()  # drop in-memory graphs and connections, as after a process restart
    bg.reset_graph_cache()
    pending = ig.list_pending_approvals()
    assert len(pending) == 1 and pending[0][1]["priority"] == "P1"
    ig.resume_incident(pending[0][0], APPROVE)
    assert ticket_store.list_tickets()[0]["priority"] == "P1"


def test_graph_diagrams_are_saved(tmp_path):
    files = save_graph_images(tmp_path, try_png=False)
    text = (tmp_path / "incident_graph.mmd").read_text()
    for node in ("route", "impact", "approval", "triage_approval", "ticket"):
        assert node in text
    assert {"batch_graph", "incident_graph"} == set(files)


def test_checkpointer_reconnects_after_data_reset(g):
    from scripts.generate_data import reset_data
    alarms, _ = storm_gen.generate_storm(g, "fibre_cut", seed=1, start_ts=START, noise_count=0)
    bg.run_batch(*_queue(alarms))
    assert len(ig.list_pending_approvals()) == 1
    reset_data()  # deletes checkpoints.db underneath the open connection
    assert ig.list_pending_approvals() == []
    alarms, _ = storm_gen.generate_storm(g, "power_outage", seed=1, start_ts=START, noise_count=0)
    bg.run_batch(*_queue(alarms, "B2"))
    assert ig.list_pending_approvals()[0][1]["incident_type"] == "power"
