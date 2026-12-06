"""Impact Estimator agent (CLAUDE.md section 9.3). Pure Python; topology via topology-mcp."""

from __future__ import annotations

import logging
from typing import Callable, Optional

from common.models import ImpactResult, Incident

log = logging.getLogger(__name__)

CallFn = Callable[[str, dict], dict]
_RANK = {"CORE": 0, "AGG": 1, "SPAN": 2, "ACC": 3, "CELL": 4}


def _default_call() -> CallFn:
    from common.mcp_client import call_tool_sync

    return call_tool_sync


def priority_for(subscribers: int, incident_type: str, root_type: Optional[str]) -> str:
    """P1 if >= 10000 subscribers or an equipment failure at an agg; P2 if >= 2000; else P3."""
    if subscribers >= 10_000 or (incident_type == "equipment" and root_type == "agg"):
        return "P1"
    if subscribers >= 2_000:
        return "P2"
    return "P3"


def estimate_impact(inc: Incident, call: Optional[CallFn] = None) -> ImpactResult:
    """Subscribers below the root. When the inventory subtree is incomplete, alarmed devices
    that were linked to the incident by inference (orphans) are added, and the figure is
    flagged as a lower bound."""
    call = call or _default_call()
    r = call("get_subscribers_on_node", {"node_id": inc.root_node})
    subscribers, cells, complete = int(r["subscribers"]), int(r["cells"]), bool(r["complete"])

    if not complete:
        covered = {inc.root_node}
        if r.get("known"):
            covered |= {n["id"] for n in call("get_downstream_nodes", {"node_id": inc.root_node})["nodes"]}
        extra = sorted((n for n in inc.hit_nodes if n not in covered),
                       key=lambda n: (_RANK.get(n.split("-", 1)[0], 9), n))
        for n in extra:
            if n in covered:
                continue
            sub = call("get_subscribers_on_node", {"node_id": n})
            if sub.get("known"):
                subscribers += int(sub["subscribers"])
                cells += int(sub["cells"])
                covered |= {n} | {d["id"] for d in call("get_downstream_nodes", {"node_id": n})["nodes"]}

    return ImpactResult(
        affected_subscribers=subscribers,
        affected_cells=cells,
        impact_complete=complete,
        priority=priority_for(subscribers, inc.incident_type, inc.root_type),
        lower_bound=not complete,
    )


def apply_impact(inc: Incident, impact: ImpactResult) -> Incident:
    """Copy the impact onto the incident and mark lower-bound figures in the summary."""
    out = inc.model_copy(update={
        "affected_subscribers": impact.affected_subscribers,
        "affected_cells": impact.affected_cells,
        "impact_complete": impact.impact_complete,
        "priority": impact.priority,
    })
    if impact.lower_bound and "lower bound" not in out.summary:
        out.summary = (f"{out.summary} Affected subscribers: at least {impact.affected_subscribers:,} "
                       f"(lower bound - inventory incomplete below {inc.root_node}).").strip()
    return out
