from __future__ import annotations

from datetime import timedelta

from agents import impact_estimator as ie
from agents import ticket_agent as ta
from agents.topology_reasoner import infer_incidents
from common import ticket_store
from common.models import ResumeDecision
from common.timeutil import parse_iso, to_iso
from tests.helpers import DirectTopoLookup, fibre_cut_alarms, small_topology
from mcp_servers import topology_server, ticket_server


def direct_call(name: str, args: dict) -> dict:
    for mod in (topology_server, ticket_server):
        fn = getattr(mod, name, None)
        if fn is not None:
            return fn(**args)
    raise KeyError(name)


def test_same_incident_and_window_gives_same_key():
    k1 = ta.idempotency_key("SPAN-1-0", "fibre_cut", "2026-01-15T08:01:00.000Z")
    k2 = ta.idempotency_key("SPAN-1-0", "fibre_cut", "2026-01-15T08:01:00.000Z")
    assert k1 == k2 and len(k1) == 16
    assert k1 != ta.idempotency_key("SPAN-1-0", "power", "2026-01-15T08:01:00.000Z")
    assert k1 != ta.idempotency_key("SPAN-1-1", "fibre_cut", "2026-01-15T08:01:00.000Z")


def test_five_minutes_later_in_same_bucket_gives_same_key():
    start = parse_iso("2026-01-15T08:00:30.000Z")  # bucket covers 08:00:00-08:15:00
    later = to_iso(start + timedelta(minutes=5))
    assert ta.idempotency_key("ACC-0-1", "power", to_iso(start)) == ta.idempotency_key("ACC-0-1", "power", later)
    next_bucket = to_iso(start + timedelta(minutes=15))
    assert ta.idempotency_key("ACC-0-1", "power", to_iso(start)) != ta.idempotency_key("ACC-0-1", "power", next_bucket)


def test_priority_rules():
    assert ie.priority_for(10_000, "fibre_cut", "fibre_span") == "P1"
    assert ie.priority_for(500, "equipment", "agg") == "P1"
    assert ie.priority_for(500, "equipment", "access") == "P3"
    assert ie.priority_for(2_000, "power", "access") == "P2"
    assert ie.priority_for(1_999, "power", "access") == "P3"


def test_p1_when_subscribers_at_least_10000():
    g = small_topology()
    inc = infer_incidents(fibre_cut_alarms(g, "SPAN-0-0"), DirectTopoLookup(), "B")[0]
    impact = ie.estimate_impact(inc, direct_call)
    assert impact.affected_subscribers == sum(g.nodes[c]["subscribers"] for c in g.successors("ACC-0-0"))
    assert impact.impact_complete and not impact.lower_bound
    big = inc.model_copy(update={"incident_type": "fibre_cut"})
    assert ie.priority_for(impact.affected_subscribers + 10_000, big.incident_type, big.root_type) == "P1"


def test_incomplete_impact_is_marked_lower_bound():
    g = small_topology(remove=["CELL-1-0-2"])
    inc = infer_incidents(fibre_cut_alarms(g, "SPAN-1-0"), DirectTopoLookup(), "B")[0]
    impact = ie.estimate_impact(inc, direct_call)
    assert impact.impact_complete is False and impact.lower_bound is True
    true_total = sum(g.nodes[c]["subscribers"] for c in g.successors("ACC-1-0"))
    assert impact.affected_subscribers < true_total
    out = ie.apply_impact(inc, impact)
    assert "lower bound" in out.summary


def test_orphaned_cells_are_added_to_the_lower_bound():
    g = small_topology(remove=["ACC-1-0"])
    inc = infer_incidents(fibre_cut_alarms(g, "SPAN-1-0"), DirectTopoLookup(), "B")[0]
    impact = ie.estimate_impact(inc, direct_call)
    assert impact.lower_bound
    assert impact.affected_subscribers == sum(g.nodes[c]["subscribers"] for c in g.successors("ACC-1-0"))


def test_open_ticket_is_idempotent_and_maps_decisions():
    g = small_topology()
    inc = infer_incidents(fibre_cut_alarms(g, "SPAN-0-1"), DirectTopoLookup(), "B")[0]
    key = ta.incident_key(inc)
    r1 = ta.open_ticket(inc, {"decision": "approve", "approver": "NOC lead"}, key, call=direct_call)
    r2 = ta.open_ticket(inc, {"decision": "approve", "approver": "NOC lead"}, key, call=direct_call)
    assert r1["created"] and not r2["created"] and r1["ticket_id"] == r2["ticket_id"]
    t = ticket_store.get_ticket(r1["ticket_id"])
    assert t["dispatch_status"] == "dispatched" and t["dispatch_team"] == "fibre_field_crew"
    assert t["approved_by"] == "NOC lead" and t["alarm_ids"] == inc.alarm_ids

    req = ta.build_ticket_request(inc, "k-edit", ResumeDecision(decision="edit", approver="x", incident_type="power"))
    assert req.incident_type == "power" and req.dispatch_team == "power_field_tech"
    req = ta.build_ticket_request(inc, "k-rej", ResumeDecision(decision="reject", approver="x"))
    assert req.dispatch_status == "rejected"
    req = ta.build_ticket_request(inc, "k-bulk", None, bulk=True)
    assert req.dispatch_status == "awaiting_bulk_approval" and req.priority == "P3"
