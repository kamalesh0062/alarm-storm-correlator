"""Pydantic models for everything that crosses a boundary (CLAUDE.md sections 6, 8, 9, 10)."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

# --- Alarm vocabulary (section 6) ---------------------------------------------------
SERVICE_TYPES: frozenset[str] = frozenset({"LOS", "LINK_DOWN", "CELL_DOWN", "S1_LINK_FAIL"})
LOCAL_TYPES: frozenset[str] = frozenset({"MAINS_FAIL", "BATTERY_LOW", "EQUIPMENT_FAIL", "RADIO_FAIL"})
INFO_TYPES: frozenset[str] = frozenset({"HIGH_TEMP", "HIGH_BER"})
ALL_ALARM_TYPES: frozenset[str] = SERVICE_TYPES | LOCAL_TYPES | INFO_TYPES

Severity = Literal["critical", "major", "minor", "warning"]
AlarmState = Literal["new", "queued", "processed"]
IncidentType = Literal["fibre_cut", "power", "equipment", "single_site", "unknown"]
INCIDENT_TYPES: tuple[str, ...] = ("fibre_cut", "power", "equipment", "single_site", "unknown")

DISPATCH_TEAMS: dict[str, str] = {
    "fibre_cut": "fibre_field_crew",
    "power": "power_field_tech",
    "equipment": "equipment_vendor_support",
    "single_site": "remote_noc_l1",
    "unknown": "noc_triage",
}

DispatchStatus = Literal["dispatched", "rejected", "awaiting_bulk_approval"]
TICKET_STATUSES: tuple[str, ...] = ("awaiting_bulk_approval", "dispatched", "rejected", "resolved")


def alarm_group(alarm_type: str) -> str:
    if alarm_type in SERVICE_TYPES:
        return "SERVICE"
    if alarm_type in LOCAL_TYPES:
        return "LOCAL"
    if alarm_type in INFO_TYPES:
        return "INFO"
    raise ValueError(f"unknown alarm type {alarm_type!r}")


class Alarm(BaseModel):
    alarm_id: str
    ts: str
    node_id: str
    alarm_type: str
    severity: Severity
    peer_node: Optional[str] = None
    raw_text: str = ""
    state: AlarmState = "new"
    batch_id: Optional[str] = None

    @field_validator("alarm_type")
    @classmethod
    def _known_type(cls, v: str) -> str:
        if v not in ALL_ALARM_TYPES:
            raise ValueError(f"unknown alarm type {v!r}")
        return v

    @property
    def group(self) -> str:
        return alarm_group(self.alarm_type)


class DedupAlarm(BaseModel):
    node_id: str
    alarm_type: str
    peer_node: Optional[str] = None
    severity: Severity
    first_ts: str
    last_ts: str
    count: int
    flapping: bool
    alarm_ids: list[str]

    @property
    def key(self) -> tuple[str, str, Optional[str]]:
        return (self.node_id, self.alarm_type, self.peer_node)

    @property
    def group(self) -> str:
        return alarm_group(self.alarm_type)


class Incident(BaseModel):
    """Output of the Topology Reasoner (section 9.2), enriched later by the Impact Estimator."""

    incident_id: str
    batch_id: str
    root_node: str
    incident_type: IncidentType
    alarm_ids: list[str]
    nodes: list[str]
    purity: float
    confidence: float
    gaps: list[str] = Field(default_factory=list)
    summary: str = ""
    concerns: list[str] = Field(default_factory=list)
    needs_triage: bool = False
    window_start: str
    window_end: str
    # --- explanatory extras (do not change the section 9.2 contract) ---
    root_type: Optional[str] = None
    root_known: bool = True
    hit_nodes: list[str] = Field(default_factory=list)
    absorbed_alarm_ids: list[str] = Field(default_factory=list)
    alarm_types: dict[str, list[str]] = Field(default_factory=dict)
    evidence: float = 1.0
    completeness: float = 1.0
    llm_agrees: Optional[bool] = None
    llm_incident_type: Optional[str] = None
    triage_flags: list[str] = Field(default_factory=list)  # why needs_triage was set (rule or LLM)
    detected_at: Optional[str] = None  # wall-clock UTC time the reasoner produced it (decision SLA timer)
    # --- set by the Impact Estimator (section 9.3) ---
    affected_subscribers: Optional[int] = None
    affected_cells: Optional[int] = None
    impact_complete: Optional[bool] = None
    priority: Optional[str] = None


class LLMReview(BaseModel):
    """Structured output requested from the LLM reviewer (section 9.2 step 6)."""

    agrees: bool = Field(description="True if the computed root cause and incident type are consistent with the evidence.")
    incident_type: IncidentType = Field(description="The incident type you believe is correct.")
    summary: str = Field(description="Plain-English explanation for a NOC engineer, at most 3 sentences.")
    concerns: list[str] = Field(default_factory=list, description="Specific doubts, e.g. topology gaps or contradicting alarms. Empty if none.")


class ImpactResult(BaseModel):
    affected_subscribers: int
    affected_cells: int
    impact_complete: bool
    priority: str
    lower_bound: bool


class TicketRequest(BaseModel):
    """Arguments of ticket-mcp ``create_ticket`` (section 8)."""

    idempotency_key: str
    title: str
    root_node: str
    incident_type: str
    priority: Literal["P1", "P2", "P3"]
    affected_subscribers: int
    confidence: float
    dispatch_team: str
    dispatch_status: DispatchStatus
    alarm_ids: list[str]
    summary: str
    approved_by: Optional[str] = None


class ResumeDecision(BaseModel):
    """Resume value for ``approval`` / ``triage_approval`` interrupts (section 10.2)."""

    decision: Literal["approve", "reject", "edit"]
    approver: str
    incident_type: Optional[IncidentType] = None
    dispatch_team: Optional[str] = None
    note: Optional[str] = None
