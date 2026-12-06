"""Batch graph (CLAUDE.md section 10.1): one run per alarm batch, ``thread_id = batch_id``.

    load_batch -> deduplicate -> reason -> spawn_incidents -> END
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from langgraph.graph import END, START, StateGraph

import config
from agents.deduplicator import deduplicate
from agents.topology_reasoner import reason
from common.mcp_client import call_tool_sync
from common.models import Alarm, DedupAlarm, Incident
from graph.incident_graph import get_checkpointer, start_incident, thread_config
from graph.state import BatchState

log = logging.getLogger(__name__)

_lock = threading.RLock()
_graphs: dict[str, Any] = {}


def load_batch_node(state: BatchState) -> dict:
    res = call_tool_sync("get_alarms", {"since": state["window_start"], "until": state["window_end"], "limit": 50000})
    alarms = [a for a in res["alarms"] if a.get("batch_id") == state["batch_id"]]
    log.info("batch %s: loaded %d alarms via alarm-mcp", state["batch_id"], len(alarms))
    return {"alarms": alarms}


def deduplicate_node(state: BatchState) -> dict:
    dedup, info = deduplicate(Alarm.model_validate(a) for a in state["alarms"])
    return {"dedup": [d.model_dump() for d in dedup], "info_alarms": [a.model_dump() for a in info]}


def reason_node(state: BatchState) -> dict:
    dedup = [DedupAlarm.model_validate(d) for d in state["dedup"]]
    incidents = reason(dedup, state["batch_id"], state["window_start"], state["window_end"])
    return {"incidents": [i.model_dump() for i in incidents]}


def _spawn_all(incidents: list[dict]) -> list[dict]:
    return [start_incident(Incident.model_validate(i)) for i in incidents]


def spawn_incidents_node(state: BatchState) -> dict:
    # Child runs execute on a separate thread so LangGraph does not treat them as
    # subgraphs of this batch run (each incident has its own thread_id / checkpoint).
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="spawn") as pool:
        spawned = pool.submit(_spawn_all, state["incidents"]).result()
    stats = {
        "raw_alarms": len(state["alarms"]),
        "deduped": len(state["dedup"]) + len(state["info_alarms"]),
        "incidents": len(state["incidents"]),
        "tickets_created": sum(1 for s in spawned if s.get("ticket") and s["ticket"].get("created")),
        "approvals_pending": sum(1 for s in spawned if s["status"] in {"awaiting_approval", "awaiting_triage"}),
        "threads_skipped": sum(1 for s in spawned if not s["started"]),
    }
    return {"spawned": spawned, "stats": stats}


def build_batch_graph(checkpointer=None):
    sg = StateGraph(BatchState)
    sg.add_node("load_batch", load_batch_node)
    sg.add_node("deduplicate", deduplicate_node)
    sg.add_node("reason", reason_node)
    sg.add_node("spawn_incidents", spawn_incidents_node)
    sg.add_edge(START, "load_batch")
    sg.add_edge("load_batch", "deduplicate")
    sg.add_edge("deduplicate", "reason")
    sg.add_edge("reason", "spawn_incidents")
    sg.add_edge("spawn_incidents", END)
    return sg.compile(checkpointer=checkpointer)


def get_batch_graph():
    path = str(config.CHECKPOINT_DB)
    with _lock:
        saver = get_checkpointer()
        graph = _graphs.get(path)
        if graph is None or graph.checkpointer is not saver:
            graph = _graphs[path] = build_batch_graph(saver)
        return graph


def reset_graph_cache() -> None:
    with _lock:
        _graphs.clear()


def run_batch(batch_id: str, window_start: str, window_end: str) -> dict:
    """Run (or replay) the batch graph for one batch and return its final state."""
    return get_batch_graph().invoke(
        {"batch_id": batch_id, "window_start": window_start, "window_end": window_end},
        thread_config(batch_id),
    )


def get_batch_result(batch_id: str) -> dict:
    """Last checkpointed state of a batch run (empty dict if it never ran)."""
    snap = get_batch_graph().get_state(thread_config(batch_id))
    return dict(snap.values or {})
