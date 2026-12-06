"""Product features: decision SLA metrics, system health, LLM test, exports, detection time."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import config
from common import audit
from common.timeutil import to_iso
from graph import incident_graph as ig
from scripts import run_worker
from scripts.generate_data import generate_dataset
from ui import data


def _load(n: int = 3) -> list[dict]:
    generate_dataset(seed=42, n_scenarios=n)
    run_worker.process_new()
    return data.incidents()


def test_incidents_carry_detection_time():
    incs = _load()
    assert incs and all(i.get("detected_at") for i in incs)
    card = ig.list_pending_approvals()[0][1]
    assert card["detected_at"]


def test_decision_stats_mean_time_to_decide_and_overdue():
    incs = _load()
    pending = [i for i in incs if i["status"] in ("awaiting_approval", "awaiting_triage")]
    assert pending
    stats = data.decision_stats(incs)
    assert stats["decided"] == 0 and stats["mtta_min"] is None and stats["overdue"] == 0
    # pretend one incident was detected 30 min ago and decided 12 min later
    target = pending[0]
    detected = datetime.now(timezone.utc) - timedelta(minutes=30)
    for i in incs:
        if i["thread_id"] == target["thread_id"]:
            i["detected_at"] = to_iso(detected)
    with open(config.AUDIT_FILE, "a", encoding="utf-8") as fh:
        import json
        fh.write(json.dumps({"ts": to_iso(detected + timedelta(minutes=12)), "actor": "leo", "action": "approve",
                             "target": target["thread_id"], "outcome": "success", "details": {}}) + "\n")
    stats = data.decision_stats(incs)
    assert stats["decided"] == 1 and abs(stats["mtta_min"] - 12) < 0.1
    # another pending incident 20 min old is overdue (SLA 15)
    other = next((i for i in pending[1:]), None)
    if other:
        other["detected_at"] = to_iso(datetime.now(timezone.utc) - timedelta(minutes=20))
        assert data.decision_stats(incs)["overdue"] == 1
    assert data.fmt_minutes(None) == "–" and data.fmt_minutes(0.2) == "<1 min" and data.fmt_minutes(90) == "1.5 h"


def test_health_checks_report_every_component():
    _load(1)
    checks = {c["component"]: c for c in data.health_checks()}
    for name in ("alarm-mcp", "topology-mcp", "ticket-mcp"):
        assert checks[name]["status"] == "ok", checks[name]
    assert checks["LLM (Gemini)"]["status"] == "off"  # tests run with USE_LLM=false: deliberate, not a fault
    assert checks["Live feed"]["status"] == "off"
    assert checks["Worker queue"]["status"] == "ok"


def test_topology_check_fails_clearly_without_data():
    checks = {c["component"]: c for c in data.health_checks()}
    assert checks["topology-mcp"]["status"] == "fail"
    assert "no inventory" in checks["topology-mcp"]["detail"]


def test_llm_test_without_key_is_a_clean_failure():
    res = data.llm_test()
    assert res["ok"] is False and "GOOGLE_API_KEY" in res["detail"]


def test_exports_and_storage_rows():
    incs = _load()
    csv = data.incidents_csv(incs)
    assert csv.splitlines()[0].startswith("thread_id,incident_id,status")
    assert len(csv.splitlines()) == len(incs) + 1
    assert "idempotency_key" in data.tickets_csv().splitlines()[0]
    files = {r["File"] for r in data.storage_rows()}
    assert {"alarms.db", "tickets.db", "audit.jsonl", "users.json"} <= files
    assert any(v["Component"] == "streamlit" for v in data.versions())
    audit.log_event("alice", "export", "incidents.csv", {"rows": len(incs)})
    assert audit.read_events()[0]["action"] == "export"
