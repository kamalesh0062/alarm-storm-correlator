from __future__ import annotations

from common import alarm_store, ticket_store
from common.models import Alarm, TicketRequest


def _alarm(i: int, ts: str, node: str = "CELL-0-0-0", atype: str = "CELL_DOWN") -> Alarm:
    return Alarm(alarm_id=f"ALM-{i:08x}", ts=ts, node_id=node, alarm_type=atype,
                 severity="critical", raw_text="x")


def _req(key: str = "abc123") -> TicketRequest:
    return TicketRequest(idempotency_key=key, title="Fibre cut at SPAN-0-0", root_node="SPAN-0-0",
                         incident_type="fibre_cut", priority="P2", affected_subscribers=8000,
                         confidence=1.0, dispatch_team="fibre_field_crew", dispatch_status="dispatched",
                         alarm_ids=["ALM-1", "ALM-2"], summary="s")


def test_insert_and_query_by_time_and_state():
    alarm_store.insert_alarms([_alarm(1, "2026-01-15T08:00:00Z"), _alarm(2, "2026-01-15T08:00:30Z"),
                               _alarm(3, "2026-01-15T08:05:00Z")])
    got = alarm_store.get_alarms("2026-01-15T08:00:00Z", "2026-01-15T08:01:00Z")
    assert [a.alarm_id for a in got] == ["ALM-00000001", "ALM-00000002"]
    assert all(a.state == "new" for a in got)
    assert len(alarm_store.get_alarms(state="new")) == 3


def test_insert_is_idempotent_on_alarm_id():
    a = _alarm(1, "2026-01-15T08:00:00Z")
    alarm_store.insert_alarms([a])
    alarm_store.insert_alarms([a])
    assert len(alarm_store.get_alarms()) == 1


def test_queue_and_process_lifecycle():
    alarm_store.insert_alarms([_alarm(1, "2026-01-15T08:00:00Z"), _alarm(2, "2026-01-15T08:00:10Z")])
    alarm_store.mark_queued(["ALM-00000001", "ALM-00000002"], "B1")
    assert {a.state for a in alarm_store.get_alarms()} == {"queued"}
    batches = alarm_store.list_batches()
    assert batches[0]["batch_id"] == "B1" and batches[0]["alarm_count"] == 2
    assert batches[0]["state"] == "queued"
    alarm_store.mark_processed("B1")
    assert {a.state for a in alarm_store.get_batch_alarms("B1")} == {"processed"}
    assert alarm_store.list_batches()[0]["state"] == "processed"


def test_create_ticket_twice_same_key_returns_same_id():
    tid1, created1 = ticket_store.create_ticket(_req())
    tid2, created2 = ticket_store.create_ticket(_req().model_copy(update={"title": "changed"}))
    assert created1 is True and created2 is False
    assert tid1 == tid2
    assert ticket_store.count() == 1
    assert ticket_store.get_ticket(tid1)["title"] == "Fibre cut at SPAN-0-0"  # unchanged


def test_list_and_update_tickets():
    tid, _ = ticket_store.create_ticket(_req("k1").model_copy(update={"dispatch_status": "awaiting_bulk_approval"}))
    ticket_store.create_ticket(_req("k2"))
    assert len(ticket_store.list_tickets()) == 2
    assert [t["ticket_id"] for t in ticket_store.list_tickets("awaiting_bulk_approval")] == [tid]
    t = ticket_store.update_status(tid, "dispatched", approved_by="NOC lead")
    assert t["status"] == "dispatched" and t["dispatch_status"] == "dispatched" and t["approved_by"] == "NOC lead"
    assert ticket_store.get_ticket(tid)["alarm_ids"] == ["ALM-1", "ALM-2"]
