"""LangGraph state schemas (CLAUDE.md section 10). Values are JSON-friendly dicts so they
checkpoint cleanly; the pydantic models in ``common.models`` validate them at node edges."""

from __future__ import annotations

from typing import Optional, TypedDict


class BatchState(TypedDict, total=False):
    batch_id: str
    window_start: str
    window_end: str
    alarms: list[dict]          # raw Alarm dicts loaded through alarm-mcp
    dedup: list[dict]           # DedupAlarm dicts (SERVICE + LOCAL)
    info_alarms: list[dict]     # INFO alarms, kept aside
    incidents: list[dict]       # Incident dicts from the Topology Reasoner
    spawned: list[dict]         # one entry per incident: thread_id, started, status, ticket...
    stats: dict                 # raw / deduped / incidents / tickets_created / approvals_pending


class IncidentState(TypedDict, total=False):
    incident: dict              # Incident dict (enriched by the impact node)
    idempotency_key: str        # also the thread_id
    route: str                  # "single_site" | "approval" | "triage"
    impact: Optional[dict]      # ImpactResult dict
    decision: Optional[dict]    # ResumeDecision dict
    ticket: Optional[dict]      # {ticket_id, created, dispatch_status, ...}
    outcome: str                # "ticketed" | "closed_no_ticket"
