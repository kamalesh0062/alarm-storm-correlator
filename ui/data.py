"""Data access and actions for the dashboard.

Tickets and topology are read through the MCP servers (same path the agents use); the
alarm queue and LangGraph checkpoints are read through their stores/helpers.
"""

from __future__ import annotations

import logging
import os
import random
import signal
import subprocess
import sys
import time
from typing import Optional

import pandas as pd

import config
from common import alarm_store
from common.mcp_client import call_tool_sync
from common.models import ResumeDecision
from common.timeutil import epoch, parse_iso
from graph import batch_graph, incident_graph
from scripts import run_worker
from scripts.generate_data import generate_dataset, reset_data
from ui import theme

log = logging.getLogger(__name__)

TYPE_RANK = {"core": 0, "agg": 1, "fibre_span": 2, "access": 3, "cell": 4}


# ---------------------------------------------------------------------------- reads
def has_data() -> bool:
    return config.TOPOLOGY_FILE.exists() and bool(alarm_store.latest_ts())


_gap_cache: dict = {}


def inventory_gap() -> float:
    """Measured share of non-core nodes missing from topology.json vs. topology_true.json."""
    import json

    files = (config.TOPOLOGY_TRUE_FILE, config.TOPOLOGY_FILE)
    if not all(f.exists() for f in files):
        return 0.0
    key = tuple((str(f), f.stat().st_mtime_ns) for f in files)
    if _gap_cache.get("key") != key:
        true_n, inv_n = (len(json.loads(f.read_text(encoding="utf-8"))["nodes"]) for f in files)
        _gap_cache.update(key=key, value=(true_n - inv_n) / max(true_n - 1, 1))
    return _gap_cache["value"]


def alarm_counts() -> dict[str, int]:
    return alarm_store.counts_by_state()


def batches() -> list[dict]:
    rows = alarm_store.list_batches()
    for r in rows:
        res = batch_graph.get_batch_result(r["batch_id"]) if r["state"] == "processed" else {}
        stats = res.get("stats", {})
        r["deduped"] = stats.get("deduped")
        r["incidents"] = stats.get("incidents")
        r["incident_list"] = res.get("incidents", [])
    return rows


def incidents() -> list[dict]:
    return incident_graph.list_incidents()


def pending() -> list[tuple[str, dict]]:
    return incident_graph.list_pending_approvals()


def tickets(status: Optional[str] = None) -> list[dict]:
    args = {"status": status} if status else {}
    return call_tool_sync("list_tickets", args)["tickets"]


def batch_alarms(batch_id: str) -> pd.DataFrame:
    alarms = alarm_store.get_batch_alarms(batch_id)
    if not alarms:
        return pd.DataFrame()
    t0 = epoch(alarms[0].ts)
    df = pd.DataFrame([a.model_dump() for a in alarms])
    df["group"] = [a.group for a in alarms]
    df["t_plus_s"] = [round(epoch(a.ts) - t0, 2) for a in alarms]
    df["time"] = [parse_iso(a.ts).strftime("%H:%M:%S.%f")[:-3] for a in alarms]
    return df


def eval_outputs() -> tuple[Optional[pd.DataFrame], Optional[pd.DataFrame], Optional[str]]:
    d = config.EVAL_DIR
    summary = pd.read_csv(d / "summary.csv") if (d / "summary.csv").exists() else None
    results = pd.read_csv(d / "results.csv") if (d / "results.csv").exists() else None
    report = (d / "report.md").read_text(encoding="utf-8") if (d / "report.md").exists() else None
    return summary, results, report


# ---------------------------------------------------------------------------- actions
def resume(thread_id: str, decision: str, approver: str, incident_type: Optional[str] = None,
           dispatch_team: Optional[str] = None, note: Optional[str] = None) -> dict:
    d = ResumeDecision(decision=decision, approver=approver or "NOC lead", incident_type=incident_type,  # type: ignore[arg-type]
                       dispatch_team=dispatch_team, note=note or None)
    return incident_graph.resume_incident(thread_id, d)


def bulk_approve(ticket_ids: list[str], approver: str) -> int:
    n = 0
    for tid in ticket_ids:
        res = call_tool_sync("update_ticket_status", {"ticket_id": tid, "status": "dispatched", "approved_by": approver})
        n += int(bool(res.get("updated")))
    return n


def set_ticket_status(ticket_id: str, status: str, approver: Optional[str] = None) -> dict:
    args = {"ticket_id": ticket_id, "status": status}
    if approver:
        args["approved_by"] = approver
    return call_tool_sync("update_ticket_status", args)


def _reset_runtime() -> None:
    incident_graph.reset_graph_cache()
    batch_graph.reset_graph_cache()


def generate_storm(scenario: str, noise: Optional[int], alarm_loss: float = 0.0) -> tuple[list[dict], list[dict]]:
    """Append one storm (fresh dataset if none exists) and run the worker once."""
    fresh = not config.TOPOLOGY_TRUE_FILE.exists()
    if fresh:
        _reset_runtime()
    seed = random.SystemRandom().randint(1, 999_999)
    truths = generate_dataset(seed=seed, n_scenarios=1, types=[scenario], noise=noise, append=not fresh,
                              alarm_loss=alarm_loss)
    results = run_worker.process_new(flush_last=True)
    return truths, results


def load_demo(gap_rate: float, n: int = 5, seed: int = config.DEFAULT_SEED, alarm_loss: float = 0.0) -> list[dict]:
    """Reset everything and load the standard mixed demo (one storm of each type)."""
    _reset_runtime()
    reset_data()
    config.configure(gap_rate=gap_rate)
    generate_dataset(seed=seed, n_scenarios=n, gap_rate=gap_rate, alarm_loss=alarm_loss)
    return run_worker.process_new(flush_last=True)


def process_new() -> list[dict]:
    return run_worker.process_new(flush_last=True)


def run_eval_subprocess(n: int) -> tuple[int, str, float]:
    t0 = time.time()
    proc = subprocess.run([sys.executable, "-m", "scripts.run_eval", "--n", str(n)], cwd=str(config.ROOT),
                          capture_output=True, text=True, timeout=1800, env={**__import__("os").environ,
                                                                             "USE_LLM": "false"})
    return proc.returncode, (proc.stdout + proc.stderr)[-4000:], time.time() - t0


# ---------------------------------------------------------------------------- topology
def _node_attrs(nid: str, ntype: Optional[str], *, alarmed: bool, root: bool, missing: bool,
                alarm_types: list[str]) -> str:
    shape = {"core": "doubleoctagon", "agg": "box", "fibre_span": "cds", "access": "box", "cell": "box"}.get(
        ntype or "", "box")
    label = nid
    if ntype == "fibre_span":
        label += "\\nfibre span"
    if alarm_types:
        label += "\\n" + ", ".join(a.replace("_", " ").lower() for a in alarm_types)
    if missing:
        label += "\\n(not in inventory)"
    if root:
        label = "ROOT CAUSE\\n" + label
    fill, font, line, style = theme.SURFACE_2, theme.TEXT_2, "#3d4654", ["filled", "rounded"]
    if alarmed:
        fill, font, line = "#7a2323", "#ffffff", theme.STATUS["critical"]
    if missing:
        style.append("dashed")
        line = theme.MUTED
        if not alarmed:
            fill, font = theme.PAGE, theme.MUTED
    pen = "1.3"
    if root:
        line, pen = theme.STATUS["warning"], "3"
    if shape in {"doubleoctagon", "cds"}:
        style = [x for x in style if x != "rounded"]
    size = "9" if ntype == "cell" else "10"
    return (f'"{nid}" [label="{label}", shape={shape}, style="{",".join(style)}", fillcolor="{fill}", '
            f'fontcolor="{font}", color="{line}", penwidth={pen}, fontsize={size}]')


def topology_dot(inc: dict) -> tuple[str, dict]:
    """DOT for an incident: the root's upstream path + downstream subtree, alarmed nodes red,
    root highlighted, nodes missing from the inventory dashed. Topology via topology-mcp."""
    root = inc["root_node"]
    alarm_types: dict[str, list[str]] = inc.get("alarm_types") or {}
    alarmed = set(alarm_types)
    types: dict[str, Optional[str]] = {}
    missing: set[str] = set()
    edges: set[tuple[str, str]] = set()

    def attach_upstream(node: str, stop_at: set[str]) -> None:
        up = call_tool_sync("get_upstream_nodes", {"node_id": node})
        types.setdefault(node, up.get("type"))
        if not up.get("known"):
            missing.add(node)
        missing.update(up.get("missing", []))
        chain = up["path"] if up.get("complete") else up.get("inferred_path", [])
        prev = node
        for p in chain:
            edges.add((p, prev))
            if p in stop_at:
                return
            prev = p

    attach_upstream(root, set())
    down = call_tool_sync("get_downstream_nodes", {"node_id": root})
    for rec in down.get("nodes", []):
        types[rec["id"]] = rec.get("type")
        edges.add((rec["parent"], rec["id"]))
    drawn = {root} | {r["id"] for r in down.get("nodes", [])}
    for n in sorted(alarmed - drawn):  # orphans / peer-side nodes linked into the incident
        attach_upstream(n, drawn | {p for p, _ in edges})
    nodes = {root} | {a for e in edges for a in e} | alarmed
    for n in nodes:
        if n not in types:
            types[n] = call_tool_sync("get_upstream_nodes", {"node_id": n}).get("type")

    lr = len(nodes) > 14
    lines = [
        "digraph G {",
        f'  graph [bgcolor="transparent", rankdir={"LR" if lr else "TB"}, nodesep={0.12 if lr else 0.3}, '
        f'ranksep={0.55 if lr else 0.45}, pad=0.15, fontname="Helvetica"];',
        '  node [fontname="Helvetica", fontsize=10, margin="0.10,0.04", height=0.3];',
        f'  edge [color="#4a5462", arrowsize=0.6, penwidth=1.1];',
    ]
    for n in sorted(nodes, key=lambda x: (TYPE_RANK.get(types.get(x) or "", 9), x)):
        lines.append("  " + _node_attrs(n, types.get(n), alarmed=n in alarmed, root=n == root,
                                         missing=n in missing, alarm_types=alarm_types.get(n, [])))
    for a, b in sorted(edges):
        style = ' [style=dashed, color="#898781"]' if a in missing or b in missing else ""
        lines.append(f'  "{a}" -> "{b}"{style};')
    lines.append("}")
    info = {"nodes": len(nodes), "alarmed": len(alarmed), "missing": sorted(missing)}
    return "\n".join(lines), info


# ---------------------------------------------------------------------------- architecture
def langgraph_dot(graph, title: str) -> str:
    g = graph.get_graph()
    lines = [
        "digraph G {",
        f'  graph [bgcolor="transparent", rankdir=TB, nodesep=0.35, ranksep=0.42, label="{title}", labelloc=t, '
        f'fontcolor="{theme.TEXT_2}", fontname="Helvetica", fontsize=12];',
        f'  node [fontname="Helvetica", fontsize=11, shape=box, style="filled,rounded", fillcolor="{theme.SURFACE_2}", '
        f'color="#3d4654", fontcolor="{theme.TEXT}", margin="0.18,0.08"];',
        '  edge [color="#6b7686", arrowsize=0.7, fontname="Helvetica", fontsize=9, fontcolor="#898781"];',
    ]
    interrupt_nodes = {"approval", "triage_approval"}
    for nid in g.nodes:
        if nid in {"__start__", "__end__"}:
            lines.append(f'  "{nid}" [label="{nid.strip("_").upper()}", shape=circle, width=0.55, fixedsize=true, '
                         f'fillcolor="{theme.PAGE}", fontcolor="{theme.MUTED}", fontsize=8];')
        elif nid in interrupt_nodes:
            lines.append(f'  "{nid}" [label="{nid}\\npauses: interrupt()", color="{theme.STATUS["warning"]}", penwidth=2];')
        elif nid == "ticket":
            lines.append(f'  "{nid}" [label="ticket\\n(ticket-mcp)", color="{theme.SERIES[0]}", penwidth=2];')
    for e in g.edges:
        style = 'style=dashed' if e.conditional else 'style=solid'
        lines.append(f'  "{e.source}" -> "{e.target}" [{style}];')
    lines.append("}")
    return "\n".join(lines)


def system_dot() -> str:
    s2, t, m = theme.SURFACE_2, theme.TEXT, theme.MUTED
    mcp = 'shape=component, fillcolor="#13263f", color="#2f5f99"'
    return f"""digraph G {{
  graph [bgcolor="transparent", rankdir=TB, nodesep=0.45, ranksep=0.32, fontname="Helvetica", newrank=true, compound=true];
  node [fontname="Helvetica", fontsize=10.5, shape=box, style="filled,rounded", fillcolor="{s2}", color="#3d4654", fontcolor="{t}", margin="0.16,0.07", width=1.9];
  edge [color="#6b7686", arrowsize=0.7, fontname="Helvetica", fontsize=9, fontcolor="{m}"];
  storm [label="Network alarm stream\\n(simulator)", shape=cylinder];
  worker [label="Batch worker\\nnew → queued → processed", color="{theme.SERIES[0]}", penwidth=1.6];
  subgraph cluster_b {{ label="Batch graph · thread = batch_id"; fontcolor="{m}"; fontsize=10; color="#2a313c"; style=rounded;
    load [label="load_batch"]; dedup [label="Deduplicator"]; reason [label="Topology Reasoner\\nset cover + LLM review"]; spawn [label="spawn_incidents"]; }}
  subgraph cluster_i {{ label="Incident graph · thread = idempotency key"; fontcolor="{m}"; fontsize=10; color="#2a313c"; style=rounded;
    route [label="route by type"]; impact [label="Impact Estimator"]; approve [label="NOC lead approval\\ninterrupt()", color="{theme.STATUS['warning']}", penwidth=2]; ticket [label="Ticket Agent"]; }}
  amcp [label="alarm-mcp", {mcp}]; tmcp [label="topology-mcp", {mcp}]; kmcp [label="ticket-mcp", {mcp}];
  claude [label="Gemini Flash\\n(langchain-google-genai)", shape=hexagon, fillcolor="#2b1d14", color="{theme.SERIES[1]}"];
  ui [label="Streamlit NOC dashboard", color="{theme.SERIES[2]}", penwidth=1.6];
  {{ rank=same; spawn; route; }}
  {{ rank=same; ui; approve; }}
  storm -> worker [label=" new alarms"]; worker -> load;
  load -> dedup -> reason -> spawn;
  spawn:e -> route:w [label=" one thread\\n per incident", minlen=3];
  route -> impact -> approve -> ticket; route -> ticket [style=dashed, label=" single_site"];
  load -> amcp [dir=both, style=dotted]; reason -> tmcp [dir=both, style=dotted]; impact -> tmcp [dir=both, style=dotted, constraint=false];
  reason -> claude [dir=both, style=dotted]; ticket -> kmcp [dir=both, style=dotted];
  ui:w -> approve:e [label=" Command(resume)", color="{theme.SERIES[2]}", dir=back];
}}"""


# ---------------------------------------------------------------------------- incident detail
def incident_alarms(alarm_ids: list[str]) -> pd.DataFrame:
    alarms = alarm_store.get_alarms_by_ids(alarm_ids)
    if not alarms:
        return pd.DataFrame()
    t0 = epoch(alarms[0].ts)
    df = pd.DataFrame([a.model_dump() for a in alarms])
    df["group"] = [a.group for a in alarms]
    df["t_plus_s"] = [round(epoch(a.ts) - t0, 2) for a in alarms]
    df["time"] = [parse_iso(a.ts).strftime("%H:%M:%S.%f")[:-3] for a in alarms]
    return df


def ticket(ticket_id: Optional[str]) -> Optional[dict]:
    if not ticket_id:
        return None
    return call_tool_sync("get_ticket", {"ticket_id": ticket_id}).get("ticket")


def incident_report(inc: dict, tk: Optional[dict], events: list[dict]) -> str:
    """Markdown incident report for download / hand-over."""
    label = theme.TYPE_META.get(inc.get("incident_type"), (inc.get("incident_type"), ""))[0]
    subs = inc.get("affected_subscribers")
    if subs is None and tk:
        subs = tk.get("affected_subscribers")
    lines = [
        f"# Incident report: {label} at {inc['root_node']}",
        "",
        f"*Generated by StormLens NOC on {time.strftime('%Y-%m-%d %H:%M:%S')} (local time)*",
        "",
        "| Field | Value |", "|---|---|",
        f"| Incident ID | {inc.get('incident_id')} |",
        f"| Thread / idempotency key | `{inc.get('thread_id')}` |",
        f"| Batch | {inc.get('batch_id')} |",
        f"| Window (UTC) | {inc.get('window_start')} to {inc.get('window_end')} |",
        f"| Root node | {inc['root_node']} ({inc.get('root_type') or 'unknown type'}) |",
        f"| Incident type | {label} |",
        f"| Confidence | {inc.get('confidence', 0):.0%} (purity {inc.get('purity', 0):.0%} × evidence "
        f"{inc.get('evidence', 0):.1f} × completeness {inc.get('completeness', 0):.0%}) |",
        f"| Affected subscribers | {subs if subs is not None else 'n/a'}"
        f"{' (lower bound)' if inc.get('impact_complete') is False else ''} |",
        f"| Priority | {inc.get('priority') or (tk or {}).get('priority') or 'n/a'} |",
        f"| Raw alarms | {len(inc.get('alarm_ids', []))} on {len(inc.get('alarm_types') or {})} devices |",
        f"| Workflow status | {inc.get('status')} |",
        "",
        "## Summary", "", inc.get("summary") or "", "",
    ]
    concerns = (inc.get("triage_flags") or []) + (inc.get("concerns") or [])
    if concerns:
        lines += ["## Concerns", ""] + [f"- {c}" for c in dict.fromkeys(concerns)] + [""]
    if inc.get("gaps"):
        lines += ["## Inventory gaps", "", ", ".join(inc["gaps"]), ""]
    lines += ["## Evidence by device", "", "| Device | Alarm types |", "|---|---|"]
    lines += [f"| {n} | {', '.join(t)} |" for n, t in (inc.get("alarm_types") or {}).items()]
    lines += [""]
    d = inc.get("decision")
    if d:
        lines += ["## Decision", "", f"- **{d.get('decision')}** by {d.get('approver')}"
                  + (f" - type → {d['incident_type']}" if d.get("incident_type") else "")
                  + (f" - team → {d['dispatch_team']}" if d.get("dispatch_team") else "")
                  + (f" - note: {d['note']}" if d.get("note") else ""), ""]
    if tk:
        lines += ["## Ticket", "", f"- {tk['ticket_id']} · {tk['priority']} · {tk['status']} · team "
                  f"{tk['dispatch_team']} · approved by {tk.get('approved_by') or 'n/a'}", f"- {tk['title']}", ""]
    if events:
        lines += ["## Audit trail", "", "| Time (UTC) | Who | Action | Outcome |", "|---|---|---|---|"]
        lines += [f"| {e['ts']} | {e['actor']} | {e['action']} | {e.get('outcome', '')} |" for e in reversed(events)]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------- live mode
def data_version() -> tuple:
    """Cheap fingerprint of the data files; changes whenever anything is written."""
    out = []
    for p in (config.ALARMS_DB, config.TICKETS_DB, config.CHECKPOINT_DB,
              config.CHECKPOINT_DB.with_name(config.CHECKPOINT_DB.name + "-wal")):
        try:
            st_ = p.stat()
            out.append((st_.st_size, st_.st_mtime_ns))
        except FileNotFoundError:
            out.append(None)
    return tuple(out)


def live_status() -> Optional[int]:
    from scripts.live_feed import is_running
    return is_running()


def start_live(interval: int, loss: float) -> int:
    log_path = config.DATA_DIR / "live_feed.log"
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    with open(log_path, "a", encoding="utf-8") as fh:
        proc = subprocess.Popen([sys.executable, "-m", "scripts.live_feed", "--interval", str(interval),
                                 "--loss", str(loss)], cwd=str(config.ROOT), stdout=fh, stderr=subprocess.STDOUT,
                                env=dict(os.environ), **kwargs)
    for _ in range(40):  # wait until it registered its pid file
        if live_status():
            break
        time.sleep(0.25)
    return proc.pid


def stop_live() -> bool:
    pid = live_status()
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    for _ in range(40):
        if not live_status():
            break
        time.sleep(0.25)
    return True


# ---------------------------------------------------------------------------- SLA & decision metrics
DECISION_ACTIONS = ("approve", "reject", "edit")


def minutes_since(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    from datetime import datetime, timezone

    return max(0.0, (datetime.now(timezone.utc) - parse_iso(ts)).total_seconds() / 60)


def decision_stats(incs: list[dict]) -> dict:
    """Mean time to decide (detection → first decision), overdue and oldest pending incidents."""
    from common import audit

    first_decision: dict[str, str] = {}
    for e in audit.read_events():  # newest first; keep the earliest decision per incident
        if e.get("action") in DECISION_ACTIONS and e.get("outcome") == "success" and e.get("target"):
            first_decision[e["target"]] = e["ts"]
    waits, pending_ages = [], []
    for i in incs:
        det = i.get("detected_at")
        if not det:
            continue
        if i["thread_id"] in first_decision:
            waits.append(max(0.0, (parse_iso(first_decision[i["thread_id"]]) - parse_iso(det)).total_seconds() / 60))
        elif i.get("status") in ("awaiting_approval", "awaiting_triage"):
            pending_ages.append(minutes_since(det) or 0.0)
    return {
        "mtta_min": sum(waits) / len(waits) if waits else None,
        "decided": len(waits),
        "overdue": sum(a > config.DECISION_SLA_MINUTES for a in pending_ages),
        "oldest_pending_min": max(pending_ages) if pending_ages else None,
    }


def fmt_minutes(m: Optional[float]) -> str:
    if m is None:
        return "–"
    if m < 1:
        return "<1 min"
    if m < 60:
        return f"{m:.0f} min"
    return f"{m / 60:.1f} h"


# ---------------------------------------------------------------------------- system status
def _probe(name: str, fn) -> dict:
    t0 = time.time()
    try:
        detail = fn()
        return {"component": name, "status": "ok", "detail": detail, "latency_ms": round((time.time() - t0) * 1000)}
    except Exception as exc:  # report, never raise
        return {"component": name, "status": "fail", "detail": f"{type(exc).__name__}: {str(exc)[:160]}",
                "latency_ms": round((time.time() - t0) * 1000)}


def _probe_topology() -> str:
    r = call_tool_sync("get_downstream_nodes", {"node_id": "CORE-0"})
    if not r["known"]:
        raise RuntimeError("no inventory loaded yet (generate data first)")
    return f"inventory loaded · {len(r['nodes']) + 1} devices"


def health_checks() -> list[dict]:
    from common import llm
    from common.timeutil import utcnow_iso

    now = utcnow_iso()
    checks = [
        _probe("alarm-mcp", lambda: f"get_alarms ok · {call_tool_sync('get_alarms', {'since': now, 'until': now, 'limit': 1})['count']} rows"),
        _probe("topology-mcp", _probe_topology),
        _probe("ticket-mcp", lambda: f"{call_tool_sync('list_tickets', {})['count']} tickets"),
    ]
    if not llm.llm_available():
        if not config.USE_LLM:  # a deliberate choice, not a fault
            checks.append({"component": "LLM (Gemini)", "status": "off", "latency_ms": None,
                           "detail": "switched off (USE_LLM=false) - template summaries"})
        else:
            checks.append({"component": "LLM (Gemini)", "status": "warn", "latency_ms": None,
                           "detail": "USE_LLM is on but no GOOGLE_API_KEY - template summaries"})
    else:
        checks.append({"component": "LLM (Gemini)", "status": "ok", "latency_ms": None,
                       "detail": f"{config.MODEL} (fallback {config.LLM_FALLBACK_MODEL or 'none'}) · key configured"})
    pid = live_status()
    checks.append({"component": "Live feed", "status": "ok" if pid else "off", "latency_ms": None,
                   "detail": f"running (pid {pid})" if pid else "stopped"})
    lock = config.DATA_DIR / "worker.lock"
    counts = alarm_store.counts_by_state()
    checks.append({"component": "Worker queue", "status": "ok" if not counts.get("queued") else "warn", "latency_ms": None,
                   "detail": f"{counts.get('new', 0)} new · {counts.get('queued', 0)} queued · "
                             f"{counts.get('processed', 0)} processed" + (" · worker busy" if lock.exists() else "")})
    return checks


def llm_test() -> dict:
    from common import llm

    if not llm.api_key():
        return {"ok": False, "model": config.MODEL, "detail": "No GOOGLE_API_KEY configured.", "seconds": 0.0}
    for model in [config.MODEL] + ([config.LLM_FALLBACK_MODEL] if config.LLM_FALLBACK_MODEL else []):
        t0 = time.time()
        try:
            reply = llm.get_llm(model).invoke("Reply with exactly: OK")
            text = reply.text if isinstance(getattr(reply, "text", None), str) else str(reply.content)
            return {"ok": True, "model": model, "detail": f"answered {text.strip()[:30]!r}", "seconds": time.time() - t0}
        except Exception as exc:  # try the fallback
            last = {"ok": False, "model": model, "detail": f"{type(exc).__name__}: {str(exc)[:200]}",
                    "seconds": time.time() - t0}
    return last


def storage_rows() -> list[dict]:
    from common import audit, auth

    def size(p) -> str:
        try:
            b = p.stat().st_size
        except FileNotFoundError:
            return "–"
        if b < 1024:
            return f"{b} B"
        return f"{b / 1024:.0f} KB" if b < 1024 ** 2 else f"{b / 1024 ** 2:.1f} MB"

    counts = alarm_store.counts_by_state()
    return [
        {"File": "alarms.db", "Holds": f"{sum(counts.values()):,} alarms", "Size": size(config.ALARMS_DB)},
        {"File": "tickets.db", "Holds": f"{len(tickets()):,} tickets", "Size": size(config.TICKETS_DB)},
        {"File": "checkpoints.db", "Holds": f"{len(incident_graph.list_incident_threads()):,} incident runs",
         "Size": size(config.CHECKPOINT_DB)},
        {"File": "users.json", "Holds": f"{len(auth.list_users())} account(s)", "Size": size(config.USERS_FILE)},
        {"File": "audit.jsonl", "Holds": f"{len(audit.read_events()):,} events", "Size": size(config.AUDIT_FILE)},
        {"File": "topology.json", "Holds": f"inventory · {inventory_gap():.0%} gaps", "Size": size(config.TOPOLOGY_FILE)},
    ]


def versions() -> list[dict]:
    from importlib.metadata import PackageNotFoundError, version

    rows = [{"Component": "Python", "Version": sys.version.split()[0]}]
    for pkg in ("streamlit", "langgraph", "langchain-core", "langchain-google-genai", "langchain-mcp-adapters", "mcp",
                "networkx", "pandas", "pydantic"):
        try:
            rows.append({"Component": pkg, "Version": version(pkg)})
        except PackageNotFoundError:
            rows.append({"Component": pkg, "Version": "not installed"})
    return rows


def incidents_csv(incs: list[dict]) -> str:
    cols = ["thread_id", "incident_id", "status", "incident_type", "root_node", "confidence", "purity", "evidence",
            "completeness", "affected_subscribers", "priority", "window_start", "detected_at"]
    df = pd.DataFrame([{c: i.get(c) for c in cols} | {"alarms": len(i.get("alarm_ids", [])),
                                                       "ticket": (i.get("ticket") or {}).get("ticket_id")} for i in incs])
    return df.to_csv(index=False)


def tickets_csv() -> str:
    rows = tickets()
    return pd.DataFrame([{k: v for k, v in t.items() if k != "alarm_ids"} for t in rows]).to_csv(index=False)
