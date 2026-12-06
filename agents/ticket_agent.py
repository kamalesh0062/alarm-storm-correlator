"""Ticket Agent (CLAUDE.md section 9.4). Pure Python; tickets via ticket-mcp."""

from __future__ import annotations

import hashlib
import logging
from typing import Callable, Optional

import config
from agents.impact_estimator import estimate_impact, priority_for
from agents.topology_reasoner import TYPE_LABELS
from common.models import DISPATCH_TEAMS, Incident, ResumeDecision, TicketRequest
from common.timeutil import epoch

log = logging.getLogger(__name__)

CallFn = Callable[[str, dict], dict]


def idempotency_key(root_node: str, incident_type: str, window_start: str) -> str:
    """``sha256(f"{root}|{type}|{bucket}")[:16]`` with a TICKET_BUCKET_SECONDS time bucket."""
    bucket = int(epoch(window_start) // config.TICKET_BUCKET_SECONDS)
    return hashlib.sha256(f"{root_node}|{incident_type}|{bucket}".encode()).hexdigest()[:16]


def incident_key(inc: Incident) -> str:
    return idempotency_key(inc.root_node, inc.incident_type, inc.window_start)


def dispatch_team_for(incident_type: str) -> str:
    return DISPATCH_TEAMS.get(incident_type, DISPATCH_TEAMS["unknown"])


def _summary(inc: Incident, decision: Optional[ResumeDecision]) -> str:
    parts = [inc.summary.strip()]
    if inc.gaps:
        parts.append(f"Topology gaps: {', '.join(inc.gaps)}.")
    if inc.impact_complete is False:
        parts.append("Subscriber figure is a lower bound.")
    if inc.concerns:
        parts.append("Concerns: " + " | ".join(inc.concerns))
    if decision is not None:
        parts.append(f"Decision: {decision.decision} by {decision.approver}"
                     + (f" - {decision.note}" if decision.note else "") + ".")
    return " ".join(p for p in parts if p)


def build_ticket_request(
    inc: Incident,
    key: str,
    decision: Optional[ResumeDecision] = None,
    bulk: bool = False,
) -> TicketRequest:
    """Turn an incident (+ approval decision) into create_ticket arguments.

    ``bulk=True`` is the single_site path: no approval yet, P3, awaiting_bulk_approval.
    """
    itype = (decision.incident_type if decision and decision.incident_type else None) or inc.incident_type
    team = (decision.dispatch_team if decision and decision.dispatch_team else None) or dispatch_team_for(itype)
    subs = int(inc.affected_subscribers or 0)
    if bulk:
        status, priority = "awaiting_bulk_approval", "P3"
    else:
        status = "rejected" if decision is not None and decision.decision == "reject" else "dispatched"
        priority = priority_for(subs, itype, inc.root_type)
    label = TYPE_LABELS.get(itype, itype)
    bound = "≥" if inc.impact_complete is False else ""
    return TicketRequest(
        idempotency_key=key,
        title=f"[{priority}] {label} at {inc.root_node} - {bound}{subs:,} subscribers",
        root_node=inc.root_node,
        incident_type=itype,
        priority=priority,  # type: ignore[arg-type]
        affected_subscribers=subs,
        confidence=float(inc.confidence),
        dispatch_team=team,
        dispatch_status=status,  # type: ignore[arg-type]
        alarm_ids=list(inc.alarm_ids),
        summary=_summary(inc, decision),
        approved_by=decision.approver if decision is not None else None,
    )


def open_ticket(
    inc: Incident,
    decision: Optional[ResumeDecision | dict] = None,
    key: Optional[str] = None,
    bulk: bool = False,
    call: Optional[CallFn] = None,
) -> dict:
    """Create (idempotently) the ticket for an incident via ticket-mcp ``create_ticket``.

    Returns ``{ticket_id, created, dispatch_status, priority, dispatch_team, incident_type}``.
    """
    if call is None:
        from common.mcp_client import call_tool_sync

        call = call_tool_sync
    if isinstance(decision, dict):
        decision = ResumeDecision.model_validate(decision)
    if inc.affected_subscribers is None:
        impact = estimate_impact(inc, call)
        inc = inc.model_copy(update={"affected_subscribers": impact.affected_subscribers,
                                     "affected_cells": impact.affected_cells,
                                     "impact_complete": impact.impact_complete})
    req = build_ticket_request(inc, key or incident_key(inc), decision, bulk)
    res = call("create_ticket", req.model_dump())
    log.info("ticket %s for %s (%s): created=%s status=%s", res["ticket_id"], inc.root_node, req.incident_type,
             res["created"], req.dispatch_status)
    return {**res, "dispatch_status": req.dispatch_status, "priority": req.priority,
            "dispatch_team": req.dispatch_team, "incident_type": req.incident_type,
            "affected_subscribers": req.affected_subscribers}
