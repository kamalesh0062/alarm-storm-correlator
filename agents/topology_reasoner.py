"""Topology Reasoner agent (CLAUDE.md section 9.2): greedy set-cover root-cause inference
over the inventory topology, followed by an optional LLM review (Gemini, via common/llm.py).

* :func:`infer_incidents` - the pure, deterministic algorithm. Topology is injected through a
  :class:`TopoLookup` (production: :class:`McpTopoLookup` -> topology-mcp).
* :func:`llm_review` / :func:`apply_review` - the LLM step (skipped when ``USE_LLM`` is False).
* :func:`reason` (sync) and :func:`reason_async` - thin wrappers that use MCP.

Gap handling (section 9.2 + topology-mcp ``inferred_path``):
* Candidates are remaining nodes plus their KNOWN ancestors. Ancestors are read from the
  upstream path; past an inventory gap the naming-convention ``inferred_path`` is used, but
  nodes missing from the inventory never become ancestor candidates.
* An unknown (not-in-inventory) alarmed node is its own candidate with purity 1 and hit = {itself}.
* ``subtree(c)`` = inventory descendants of ``c`` plus alarmed orphans linked below ``c`` by
  inferred paths, so a known span still explains cells whose access node record is missing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

import config
from common import llm as _llm
from common.timeutil import utcnow_iso
from common.models import LOCAL_TYPES, SERVICE_TYPES, DedupAlarm, Incident, LLMReview

log = logging.getLogger(__name__)

TYPE_LABELS = {
    "fibre_cut": "Fibre cut",
    "power": "Power failure",
    "equipment": "Equipment failure",
    "single_site": "Single-site fault",
    "unknown": "Unclassified fault",
}


# --------------------------------------------------------------------------------------
# Topology access
# --------------------------------------------------------------------------------------
class TopoLookup(Protocol):
    def upstream(self, node_id: str) -> dict: ...

    def downstream(self, node_id: str) -> dict: ...


class McpTopoLookup:
    """Topology through topology-mcp, memoised for the lifetime of one reasoning pass."""

    def __init__(self, call: Optional[Callable[[str, dict], dict]] = None) -> None:
        if call is None:
            from common.mcp_client import call_tool_sync

            call = call_tool_sync
        self._call = call
        self._up: dict[str, dict] = {}
        self._down: dict[str, dict] = {}
        self.calls = 0

    def upstream(self, node_id: str) -> dict:
        if node_id not in self._up:
            self.calls += 1
            self._up[node_id] = self._call("get_upstream_nodes", {"node_id": node_id})
        return self._up[node_id]

    def downstream(self, node_id: str) -> dict:
        if node_id not in self._down:
            self.calls += 1
            self._down[node_id] = self._call("get_downstream_nodes", {"node_id": node_id})
        return self._down[node_id]


# --------------------------------------------------------------------------------------
# The algorithm
# --------------------------------------------------------------------------------------
@dataclass
class _Candidate:
    node: str
    hit: set[str]
    purity: float
    is_local: bool
    depth: int
    subtree: set[str] = field(default_factory=set)
    relaxed: bool = False  # accepted below PURITY_MIN (some devices silent: lost alarms)

    @property
    def key(self) -> tuple:
        # most alarms explained, then own LOCAL alarm, then closest to core
        return (len(self.hit), self.is_local, -self.depth)


class _Topology:
    """Working view of the topology for one batch."""

    def __init__(self, topo: TopoLookup, affected: set[str]) -> None:
        self.topo = topo
        self.children: dict[str, set[str]] = {}
        self._subtree: dict[str, dict[str, Optional[str]]] = {}
        for n in sorted(affected):
            prev = n
            for p in self.chain(n):
                self.children.setdefault(p, set()).add(prev)
                prev = p

    def up(self, n: str) -> dict:
        return self.topo.upstream(n)

    def known(self, n: str) -> bool:
        return bool(self.up(n).get("known"))

    def complete(self, n: str) -> bool:
        return bool(self.up(n).get("complete"))

    def type_of(self, n: str) -> Optional[str]:
        return self.up(n).get("type")

    def chain(self, n: str) -> list[str]:
        """Ancestors from parent to core: inventory path, bridged past gaps when inferable."""
        r = self.up(n)
        inferred = r.get("inferred_path")
        return list(inferred if inferred is not None and not r.get("complete") else r.get("path", []))

    def known_ancestors(self, n: str) -> list[str]:
        r = self.up(n)
        missing = set(r.get("missing", []))
        return [a for a in self.chain(n) if a not in missing]

    def depth(self, n: str) -> int:
        return len(self.chain(n))

    def subtree(self, c: str) -> dict[str, Optional[str]]:
        """{node: type} for ``c`` and everything below it (inventory + inferred links)."""
        if c in self._subtree:
            return self._subtree[c]
        nodes: dict[str, Optional[str]] = {c: self.type_of(c)}
        stack, visited = [c], set()
        while stack:
            x = stack.pop()
            if x in visited:
                continue
            visited.add(x)
            if self.known(x):
                for rec in self.topo.downstream(x).get("nodes", []):
                    nodes.setdefault(rec["id"], rec.get("type"))
            for child in self.children.get(x, ()):
                if child not in nodes:
                    nodes[child] = self.type_of(child)
                # walk inferred links too: orphans may hang below an inventory child
                stack.append(child)
        self._subtree[c] = nodes
        return nodes


def _incident_id(batch_id: str, root: str) -> str:
    return "INC-" + hashlib.sha1(f"{batch_id}|{root}".encode()).hexdigest()[:8].upper()


def classify(root_type: Optional[str], root_alarm_types: set[str]) -> str:
    if root_type == "fibre_span":
        return "fibre_cut"
    if root_alarm_types & {"MAINS_FAIL", "BATTERY_LOW"}:
        return "power"
    if "EQUIPMENT_FAIL" in root_alarm_types and root_type in {"agg", "access", "core"}:
        return "equipment"
    if root_type == "cell":
        return "single_site"
    return "unknown"


def evidence_factor(incident_type: str, root_alarm_types: set[str], absorbed: list[DedupAlarm],
                    affected_nodes: set[str]) -> float:
    signal = {
        "fibre_cut": bool(absorbed),
        "power": "MAINS_FAIL" in root_alarm_types,
        "equipment": "EQUIPMENT_FAIL" in root_alarm_types,
        "single_site": "RADIO_FAIL" in root_alarm_types or len(affected_nodes) == 1,
    }.get(incident_type, False)
    return 1.0 if signal else 0.8


def template_summary(inc: Incident) -> str:
    label = TYPE_LABELS.get(inc.incident_type, inc.incident_type)
    n_alarms, n_nodes = len(inc.alarm_ids), len(inc.alarm_types)
    cells = sum(1 for n in inc.nodes if n.startswith("CELL-"))
    s1 = (f"{label} at {inc.root_node} ({inc.root_type or 'unknown type'}): {n_alarms} raw alarms from "
          f"{max(n_nodes, 1)} device(s) collapse into this one incident"
          + (f", including {cells} cell(s)." if cells else "."))
    ev = {
        "fibre_cut": "upstream peer reported LINK_DOWN towards the cut" if inc.absorbed_alarm_ids else "downstream loss of signal with no local alarm at the root",
        "power": "the root reported MAINS_FAIL" if "MAINS_FAIL" in inc.alarm_types.get(inc.root_node, []) else "battery alarms at the root",
        "equipment": "the root reported EQUIPMENT_FAIL",
        "single_site": "local RADIO_FAIL at the cell" if "RADIO_FAIL" in inc.alarm_types.get(inc.root_node, []) else "an isolated cell outage",
        "unknown": "no confirming signal for any known fault type",
    }[inc.incident_type]
    s2 = f"Key evidence: {ev}; purity {inc.purity:.0%}, confidence {inc.confidence:.0%}."
    s3 = (f" Inventory gaps at {', '.join(inc.gaps[:4])}{'...' if len(inc.gaps) > 4 else ''} lower confidence."
          if inc.gaps else "")
    return s1 + " " + s2 + s3


def infer_incidents(
    dedup_alarms: list[DedupAlarm],
    topo: TopoLookup,
    batch_id: str = "batch",
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
) -> list[Incident]:
    """Greedy set-cover root-cause inference (section 9.2 steps 1-5). Deterministic."""
    alarms = [d for d in dedup_alarms if d.alarm_type in SERVICE_TYPES | LOCAL_TYPES]
    if not alarms:
        return []
    ws = window_start or min(d.first_ts for d in alarms)
    we = window_end or max(d.last_ts for d in alarms)

    by_node: dict[str, list[DedupAlarm]] = {}
    for d in alarms:
        by_node.setdefault(d.node_id, []).append(d)
    affected = set(by_node)
    local = {n for n, al in by_node.items() if any(a.alarm_type in LOCAL_TYPES for a in al)}
    t = _Topology(topo, affected)  # step 2: get_upstream_nodes for every affected node
    unknown_affected = {n for n in affected if not t.known(n)}

    remaining: dict[str, list[DedupAlarm]] = {n: list(al) for n, al in by_node.items()}
    incidents: list[Incident] = []

    while remaining:
        rem = set(remaining)
        cand_nodes = set(rem)
        for n in rem:
            cand_nodes.update(t.known_ancestors(n))

        best: Optional[_Candidate] = None          # best candidate with purity >= PURITY_MIN
        best_relaxed: Optional[_Candidate] = None  # best candidate in [PURITY_FLOOR, PURITY_MIN)
        for c in sorted(cand_nodes):
            if c in unknown_affected:
                # Unknown node: own candidate with purity 1. If it carries its own LOCAL alarm
                # (it is plausibly the cause) it also covers alarmed orphans linked below it.
                st_unknown = set(t.subtree(c)) if c in local else {c}
                cand = _Candidate(c, rem & st_unknown, 1.0, c in local, t.depth(c), st_unknown)
            else:
                st = t.subtree(c)
                hit = rem & set(st)
                if not hit:
                    continue
                capable = [n for n, typ in st.items() if typ != "fibre_span"]
                purity = len(hit) / len(capable) if capable else 0.0
                cand = _Candidate(c, hit, purity, c in local, t.depth(c), set(st))
            if cand.purity < config.PURITY_MIN:
                # Real storms lose alarms. A candidate that explains several devices is still the
                # better explanation down to PURITY_FLOOR; its lower purity lowers the confidence.
                if cand.purity < config.PURITY_FLOOR or len(cand.hit) < config.RELAXED_MIN_HITS:
                    continue
                cand.relaxed = True
                if best_relaxed is None or cand.key > best_relaxed.key:
                    best_relaxed = cand
                continue
            if best is None or cand.key > best.key:
                best = cand
        # A relaxed candidate wins only when it is clearly the bigger explanation.
        if best_relaxed is not None and (
                best is None or len(best_relaxed.hit) >= config.RELAXED_DOMINANCE * len(best.hit)):
            best = best_relaxed

        if best is None:
            # Nothing reaches PURITY_MIN (e.g. a lone uplink alarm): report the most upstream
            # remaining node on its own, with its honest (low) purity -> human triage.
            n = sorted(rem, key=lambda x: (x not in local, t.depth(x), x))[0]
            if n in unknown_affected:
                best = _Candidate(n, {n}, 1.0, n in local, t.depth(n), {n})
            else:
                st = t.subtree(n)
                capable = [x for x, typ in st.items() if typ != "fibre_span"]
                best = _Candidate(n, {n}, 1.0 / max(len(capable), 1), n in local, t.depth(n), set(st))

        root = best.node
        inc_alarms: list[DedupAlarm] = []
        for n in sorted(best.hit):
            inc_alarms.extend(remaining.pop(n))

        # Peer absorption: upstream-side alarms pointing into the root's subtree.
        absorbed: list[DedupAlarm] = []
        for n in sorted(list(remaining)):
            keep = []
            for a in remaining[n]:
                (absorbed if a.peer_node and a.peer_node in best.subtree else keep).append(a)
            if keep:
                remaining[n] = keep
            else:
                del remaining[n]

        all_alarms = inc_alarms + absorbed
        alarm_types: dict[str, list[str]] = {}
        for a in all_alarms:
            alarm_types.setdefault(a.node_id, [])
            if a.alarm_type not in alarm_types[a.node_id]:
                alarm_types[a.node_id].append(a.alarm_type)
        affected_nodes = set(alarm_types)
        nodes = sorted(affected_nodes | {root})
        gaps = sorted(n for n in nodes if not t.known(n) or not t.complete(n))
        completeness = 1.0 - 0.5 * (len(gaps) / len(nodes))
        root_types = set(alarm_types.get(root, []))
        root_type = t.type_of(root)
        itype = classify(root_type, root_types)
        evidence = evidence_factor(itype, root_types, absorbed, affected_nodes)
        confidence = max(0.0, min(1.0, best.purity * evidence * completeness))

        inc = Incident(
            incident_id=_incident_id(batch_id, root),
            batch_id=batch_id,
            root_node=root,
            incident_type=itype,  # type: ignore[arg-type]
            alarm_ids=[i for a in all_alarms for i in a.alarm_ids],
            nodes=nodes,
            purity=round(best.purity, 4),
            confidence=round(confidence, 4),
            gaps=gaps,
            window_start=ws,
            window_end=we,
            root_type=root_type,
            root_known=t.known(root),
            hit_nodes=sorted(best.hit),
            absorbed_alarm_ids=[i for a in absorbed for i in a.alarm_ids],
            alarm_types={k: sorted(v) for k, v in sorted(alarm_types.items())},
            evidence=evidence,
            completeness=round(completeness, 4),
        )
        inc.summary = template_summary(inc)
        if best.relaxed:
            silent = round(len(best.hit) / best.purity) - len(best.hit) if best.purity else 0
            inc.concerns.append(f"{silent} alarm-capable device(s) under {root} stayed silent (purity "
                                f"{best.purity:.0%} < {config.PURITY_MIN:.0%}): alarms may have been lost, or the "
                                f"fault may be narrower than {root}.")
        if inc.incident_type == "unknown":
            inc.concerns.append("No rule matched the evidence at the root; human classification needed.")
        up_root = t.up(root)
        if t.known(root) and not up_root.get("complete") and up_root.get("gap_at"):
            inc.concerns.append(f"Inventory chain above {root} breaks at {up_root['gap_at']}; the real root may be "
                                f"that unrecorded node.")
        if inc.gaps:
            inc.concerns.append(f"{len(inc.gaps)} of {len(inc.nodes)} incident nodes are missing from, "
                                f"or not fully linked in, the inventory.")
        incidents.append(inc)

    _flag_common_upstream(incidents, t)
    incidents.sort(key=lambda i: (-len(i.alarm_ids), i.root_node))
    return incidents


def _flag_common_upstream(incidents: list[Incident], t: "_Topology") -> None:
    """Simultaneous incidents that share an upstream node rarely have independent causes; more
    likely one upstream fault whose own alarm was lost split into look-alike incidents.

    * >=2 multi-device incidents under the same branch (node directly below core), e.g. an AGG
      EQUIPMENT_FAIL that never arrived and now looks like several fibre cuts;
    * >=2 single-site cells under the same parent, e.g. an access-node outage whose LOS was lost.

    Flag them for triage and name the suspected common node."""
    groups: dict[tuple[str, str], list[Incident]] = {}
    for inc in incidents:
        chain = t.known_ancestors(inc.root_node)  # parent ... core
        if not chain:
            continue  # the root is the core itself (or unknown and unlinked)
        if inc.incident_type == "single_site":
            groups.setdefault(("sibling cells", chain[0]), []).append(inc)
        else:
            branch = chain[-2] if len(chain) >= 2 else inc.root_node  # the node directly below core
            groups.setdefault(("incidents", branch), []).append(inc)
    for (kind, node), members in groups.items():
        if len(members) < 2:
            continue
        roots = ", ".join(sorted(m.root_node for m in members))
        msg = (f"{len(members)} simultaneous {kind} under {node} ({roots}): a single upstream fault at {node} "
               f"whose own alarm was lost could explain them all. Verify before dispatching.")
        for m in members:
            m.needs_triage = True
            m.triage_flags.append(f"possible common upstream cause at {node}")
            m.concerns.append(msg)


# --------------------------------------------------------------------------------------
# LLM step (section 9.2 step 6) - the model comes from common.llm.get_llm()
# --------------------------------------------------------------------------------------
_SYSTEM_PROMPT = """You review root-cause findings for a telecom network operations centre (NOC).
A deterministic topology algorithm has already grouped an alarm storm into one incident and
computed its root node, incident type, purity and confidence. Your job:
1. Check whether the incident type is consistent with the alarm evidence and the network
   hierarchy CORE -> AGG (aggregation router) -> SPAN (passive fibre, cannot alarm) -> ACC
   (access node) -> CELL (radio cell).
2. Write a plain-English summary for the on-call engineer: at most 3 sentences, name the root
   node and what the field team should check first.
3. List concrete concerns (contradicting alarms, topology gaps, weak evidence). Empty if none.
Type rules used by the algorithm: root is a fibre span -> fibre_cut; root has MAINS_FAIL or
BATTERY_LOW -> power; root has EQUIPMENT_FAIL and is agg/access/core -> equipment; root is a cell
-> single_site; otherwise unknown. Set agrees=false only if you believe the root or type is wrong.
Never restate different numbers than the ones given."""


def _review_facts(inc: Incident) -> dict:
    return {
        "root_node": inc.root_node,
        "root_type": inc.root_type,
        "root_in_inventory": inc.root_known,
        "incident_type": inc.incident_type,
        "hit_nodes": inc.hit_nodes,
        "alarm_types_by_node": inc.alarm_types,
        "absorbed_peer_alarm_count": len(inc.absorbed_alarm_ids),
        "raw_alarm_count": len(inc.alarm_ids),
        "purity": inc.purity,
        "evidence_factor": inc.evidence,
        "completeness": inc.completeness,
        "confidence": inc.confidence,
        "topology_gaps": inc.gaps,
    }


def llm_available() -> bool:
    return _llm.llm_available()


def llm_review(inc: Incident) -> LLMReview:
    """Ask the LLM to confirm the incident type and explain it. Raises on API failure."""
    structured = _llm.get_structured_llm(LLMReview)
    facts = json.dumps(_review_facts(inc), indent=1)
    result = structured.invoke([("system", _SYSTEM_PROMPT), ("human", f"Incident facts (JSON):\n{facts}")])
    return result if isinstance(result, LLMReview) else LLMReview.model_validate(result)


def apply_review(inc: Incident, review: LLMReview) -> Incident:
    """Merge the LLM review. The LLM never changes numbers or the computed type."""
    inc = inc.model_copy(deep=True)
    inc.llm_agrees = review.agrees
    inc.llm_incident_type = review.incident_type
    if review.summary.strip():
        inc.summary = review.summary.strip()
    inc.concerns.extend(c for c in review.concerns if c and c not in inc.concerns)
    if not review.agrees:
        inc.needs_triage = True
        inc.triage_flags.append("LLM review disagrees with the computed type")
        inc.concerns.append(f"LLM reviewer disagrees with '{inc.incident_type}' (suggests '{review.incident_type}').")
    return inc


def review_incidents(incidents: list[Incident]) -> list[Incident]:
    if not config.USE_LLM:
        return [i.model_copy(update={"llm_agrees": True}) for i in incidents]
    if not _llm.api_key():
        log.warning("USE_LLM is on but %s is not set; using template summaries. "
                    "Run `python -m scripts.check_llm` to see why.", _llm.API_KEY_ENV)
        return [i.model_copy(update={"llm_agrees": None}) for i in incidents]

    def one(inc: Incident) -> Incident:
        try:
            return apply_review(inc, llm_review(inc))
        except Exception as exc:  # network/API errors must not stop the pipeline
            log.warning("LLM review failed for %s: %s", inc.incident_id, str(exc)[:300])
            out = inc.model_copy(deep=True)
            out.concerns.append(f"LLM review unavailable ({type(exc).__name__}); template summary shown.")
            return out

    with ThreadPoolExecutor(max_workers=min(config.LLM_MAX_CONCURRENCY, max(1, len(incidents)))) as pool:
        return list(pool.map(one, incidents))


# --------------------------------------------------------------------------------------
# Wrappers that use MCP
# --------------------------------------------------------------------------------------
def reason(dedup_alarms: list[DedupAlarm], batch_id: str, window_start: Optional[str] = None,
           window_end: Optional[str] = None, topo: Optional[TopoLookup] = None) -> list[Incident]:
    lookup = topo or McpTopoLookup()
    incidents = infer_incidents(dedup_alarms, lookup, batch_id, window_start, window_end)
    log.info("reasoner %s: %d dedup alarms -> %d incidents (%s topology calls)", batch_id, len(dedup_alarms),
             len(incidents), getattr(lookup, "calls", "?"))
    detected = utcnow_iso()  # wall clock (alarm times are simulated); starts the decision SLA timer
    for inc in incidents:
        inc.detected_at = detected
    return review_incidents(incidents)


async def reason_async(dedup_alarms: list[DedupAlarm], batch_id: str, window_start: Optional[str] = None,
                       window_end: Optional[str] = None) -> list[Incident]:
    """Async entry point: same as :func:`reason`, run off the event loop."""
    return await asyncio.to_thread(reason, dedup_alarms, batch_id, window_start, window_end)
