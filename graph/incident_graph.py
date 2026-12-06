"""Incident graph (CLAUDE.md section 10.2): conditional routing by incident type, human
approval via ``interrupt()``, idempotent ticket creation. One thread per incident with
``thread_id = idempotency_key``; checkpoints in SQLite so paused runs survive restarts.

    route ─┬─ single_site ─────────────────────────────► ticket (awaiting_bulk_approval, P3)
           ├─ fibre_cut|power|equipment ─► impact ─► approval ─────────► ticket
           └─ unknown|needs_triage|low confidence ─► impact ─► triage_approval ─► ticket | END
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from typing import Any, Optional

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

import config
from agents.impact_estimator import apply_impact, estimate_impact
from agents.ticket_agent import dispatch_team_for, incident_key, open_ticket
from agents.topology_reasoner import TYPE_LABELS
from common.models import Incident, ResumeDecision
from graph.state import IncidentState

log = logging.getLogger(__name__)

INCIDENT_THREAD_RE = re.compile(r"^[0-9a-f]{16}$")

# --------------------------------------------------------------------------------------
# Checkpointer (shared by both graphs, one connection per database file)
# --------------------------------------------------------------------------------------
_lock = threading.RLock()
_savers: dict[str, SqliteSaver] = {}
_graphs: dict[str, Any] = {}
_file_ids: dict[str, Optional[tuple[int, int]]] = {}


def _file_id(path: str) -> Optional[tuple[int, int]]:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except FileNotFoundError:
        return None


def get_checkpointer() -> SqliteSaver:
    """Shared SqliteSaver for CHECKPOINT_DB. Reconnects if the file was deleted or replaced
    (e.g. ``generate_data`` reset the data while the dashboard was running)."""
    path = str(config.CHECKPOINT_DB)
    with _lock:
        saver = _savers.get(path)
        if saver is not None and _file_ids.get(path) != _file_id(path):
            log.info("checkpoint database %s was replaced - reconnecting", path)
            try:
                saver.conn.close()
            except Exception:  # pragma: no cover
                pass
            _savers.pop(path, None)
            _graphs.pop(path, None)
            saver = None
        if saver is None:
            conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            saver = SqliteSaver(conn)
            saver.setup()
            _savers[path] = saver
            _file_ids[path] = _file_id(path)
        return saver


def reset_graph_cache() -> None:
    with _lock:
        for saver in _savers.values():
            try:
                saver.conn.close()
            except Exception:  # pragma: no cover
                pass
        _savers.clear()
        _graphs.clear()
        _file_ids.clear()


def thread_config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


# --------------------------------------------------------------------------------------
# Routing helpers
# --------------------------------------------------------------------------------------
def triage_reasons(inc: Incident) -> list[str]:
    reasons = []
    if inc.incident_type == "unknown":
        reasons.append("incident type is unknown")
    if inc.needs_triage:
        reasons.extend(inc.triage_flags or ["flagged for human review"])
    if inc.confidence < config.CONFIDENCE_THRESHOLD:
        reasons.append(f"confidence {inc.confidence:.2f} < threshold {config.CONFIDENCE_THRESHOLD:.2f}")
    return reasons


def choose_route(inc: Incident) -> str:
    if triage_reasons(inc):
        return "triage"
    if inc.incident_type == "single_site":
        return "single_site"
    return "approval"


def incident_card(state: IncidentState, kind: str) -> dict:
    """Payload shown to the NOC lead at an interrupt."""
    inc = Incident.model_validate(state["incident"])
    return {
        "kind": kind,  # "approval" | "triage"
        "thread_id": state["idempotency_key"],
        "incident_id": inc.incident_id,
        "batch_id": inc.batch_id,
        "root_node": inc.root_node,
        "root_type": inc.root_type,
        "root_known": inc.root_known,
        "incident_type": inc.incident_type,
        "type_label": TYPE_LABELS.get(inc.incident_type, inc.incident_type),
        "confidence": inc.confidence,
        "purity": inc.purity,
        "evidence": inc.evidence,
        "completeness": inc.completeness,
        "affected_subscribers": inc.affected_subscribers,
        "affected_cells": inc.affected_cells,
        "impact_complete": inc.impact_complete,
        "priority": inc.priority,
        "proposed_dispatch_team": dispatch_team_for(inc.incident_type),
        "alarm_count": len(inc.alarm_ids),
        "nodes": inc.nodes,
        "hit_nodes": inc.hit_nodes,
        "alarm_types": inc.alarm_types,
        "gaps": inc.gaps,
        "summary": inc.summary,
        "concerns": inc.concerns,
        "llm_agrees": inc.llm_agrees,
        "llm_incident_type": inc.llm_incident_type,
        "needs_triage": inc.needs_triage,
        "triage_reasons": triage_reasons(inc),
        "window_start": inc.window_start,
        "window_end": inc.window_end,
        "detected_at": inc.detected_at,
    }


# --------------------------------------------------------------------------------------
# Nodes
# --------------------------------------------------------------------------------------
def route_node(state: IncidentState) -> dict:
    inc = Incident.model_validate(state["incident"])
    route = choose_route(inc)
    log.info("incident %s %s@%s conf=%.2f -> %s", inc.incident_id, inc.incident_type, inc.root_node,
             inc.confidence, route)
    return {"route": route}


def impact_node(state: IncidentState) -> dict:
    inc = Incident.model_validate(state["incident"])
    impact = estimate_impact(inc)
    return {"incident": apply_impact(inc, impact).model_dump(), "impact": impact.model_dump()}


def approval_node(state: IncidentState) -> dict:
    decision = interrupt(incident_card(state, "approval"))
    return {"decision": ResumeDecision.model_validate(decision).model_dump()}


def triage_approval_node(state: IncidentState) -> dict:
    decision = interrupt(incident_card(state, "triage"))
    return {"decision": ResumeDecision.model_validate(decision).model_dump()}


def ticket_node(state: IncidentState) -> dict:
    inc = Incident.model_validate(state["incident"])
    bulk = state.get("route") == "single_site"
    ticket = open_ticket(inc, state.get("decision"), key=state["idempotency_key"], bulk=bulk)
    return {"ticket": ticket, "outcome": "ticketed"}


def triage_closed_node(state: IncidentState) -> dict:
    return {"outcome": "closed_no_ticket"}


def _after_route(state: IncidentState) -> str:
    return "ticket" if state["route"] == "single_site" else "impact"


def _after_impact(state: IncidentState) -> str:
    return "triage_approval" if state["route"] == "triage" else "approval"


def _after_triage(state: IncidentState) -> str:
    return "triage_closed" if state["decision"]["decision"] == "reject" else "ticket"


def build_incident_graph(checkpointer: Optional[SqliteSaver] = None):
    sg = StateGraph(IncidentState)
    sg.add_node("route", route_node)
    sg.add_node("impact", impact_node)
    sg.add_node("approval", approval_node)
    sg.add_node("triage_approval", triage_approval_node)
    sg.add_node("ticket", ticket_node)
    sg.add_node("triage_closed", triage_closed_node)
    sg.add_edge(START, "route")
    sg.add_conditional_edges("route", _after_route, {"ticket": "ticket", "impact": "impact"})
    sg.add_conditional_edges("impact", _after_impact, {"approval": "approval", "triage_approval": "triage_approval"})
    sg.add_edge("approval", "ticket")
    sg.add_conditional_edges("triage_approval", _after_triage, {"ticket": "ticket", "triage_closed": "triage_closed"})
    sg.add_edge("ticket", END)
    sg.add_edge("triage_closed", END)
    return sg.compile(checkpointer=checkpointer)


def get_incident_graph():
    path = str(config.CHECKPOINT_DB)
    with _lock:
        saver = get_checkpointer()
        graph = _graphs.get(path)
        if graph is None or graph.checkpointer is not saver:
            graph = _graphs[path] = build_incident_graph(saver)
        return graph


# --------------------------------------------------------------------------------------
# Thread helpers (used by the batch graph, the worker and the UI)
# --------------------------------------------------------------------------------------
def thread_exists(thread_id: str) -> bool:
    return get_checkpointer().get_tuple(thread_config(thread_id)) is not None


def thread_status(thread_id: str) -> dict:
    snap = get_incident_graph().get_state(thread_config(thread_id))
    values = dict(snap.values or {})
    interrupts = [i.value for t in snap.tasks for i in (t.interrupts or ())]
    if interrupts:
        status = "awaiting_triage" if interrupts[0].get("kind") == "triage" else "awaiting_approval"
    elif values.get("outcome") == "ticketed":
        status = "ticketed"
    elif values.get("outcome") == "closed_no_ticket":
        status = "closed_no_ticket"
    elif not values:
        status = "missing"
    else:
        status = "running"
    return {"thread_id": thread_id, "status": status, "values": values, "interrupt": interrupts[0] if interrupts else None}


def start_incident(inc: Incident) -> dict:
    """Start the incident thread unless it already exists (makes batch replay safe)."""
    key = incident_key(inc)
    if thread_exists(key):
        st = thread_status(key)
        log.info("incident thread %s already exists (%s) - not started again", key, st["status"])
        return {"thread_id": key, "started": False, "status": st["status"], "ticket": None}
    get_incident_graph().invoke({"incident": inc.model_dump(), "idempotency_key": key}, thread_config(key))
    st = thread_status(key)
    return {"thread_id": key, "started": True, "status": st["status"], "ticket": st["values"].get("ticket")}


def list_incident_threads() -> list[str]:
    saver = get_checkpointer()
    with _lock:
        rows = saver.conn.execute("SELECT DISTINCT thread_id FROM checkpoints").fetchall()
    return sorted(r[0] for r in rows if INCIDENT_THREAD_RE.match(r[0] or ""))


def list_pending_approvals() -> list[tuple[str, dict]]:
    """(thread_id, incident card) for every incident paused at approval / triage_approval."""
    out = []
    for tid in list_incident_threads():
        st = thread_status(tid)
        if st["interrupt"] is not None:
            out.append((tid, st["interrupt"]))
    out.sort(key=lambda x: (x[1].get("kind") != "approval", -(x[1].get("affected_subscribers") or 0)))
    return out


def list_incidents() -> list[dict]:
    """Every incident thread with its status (for dashboards and evaluation)."""
    rows = []
    for tid in list_incident_threads():
        st = thread_status(tid)
        inc = st["values"].get("incident") or {}
        rows.append({"thread_id": tid, "status": st["status"], "route": st["values"].get("route"),
                     "ticket": st["values"].get("ticket"), "decision": st["values"].get("decision"), **inc})
    return rows


def resume_incident(thread_id: str, decision: dict | ResumeDecision) -> dict:
    """Resume a paused incident with an approve / reject / edit decision."""
    d = decision if isinstance(decision, ResumeDecision) else ResumeDecision.model_validate(decision)
    st = thread_status(thread_id)
    if st["interrupt"] is None:
        raise ValueError(f"incident thread {thread_id} is not waiting for a decision (status={st['status']})")
    if d.decision == "edit" and d.incident_type is None and d.dispatch_team is None:
        raise ValueError("an edit decision needs incident_type and/or dispatch_team")
    get_incident_graph().invoke(Command(resume=d.model_dump()), thread_config(thread_id))
    out = thread_status(thread_id)
    log.info("resumed %s with %s by %s -> %s", thread_id, d.decision, d.approver, out["status"])
    return out
