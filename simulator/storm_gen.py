"""Alarm storm generator (CLAUDE.md section 7).

Each scenario derives its alarms from the TRUE topology. Every storm:
  * puts the first occurrence of each alarm key early (0-30 s, in causal order) and
    spreads the repeats over the whole 0-90 s window,
  * repeats each key 1-6 times, with ~10% of keys forced to flap (>= 3 repeats),
  * adds 0-4 unrelated noise alarms,
  * is fully determined by its ``seed``.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Callable, Optional

import networkx as nx

import config
from common.models import Alarm
from common.timeutil import parse_iso, to_iso

SCENARIOS: tuple[str, ...] = ("fibre_cut", "power_outage", "equipment_failure", "single_cell", "noise_only")
SCENARIO_INCIDENT_TYPE: dict[str, Optional[str]] = {
    "fibre_cut": "fibre_cut",
    "power_outage": "power",
    "equipment_failure": "equipment",
    "single_cell": "single_site",
    "noise_only": None,
}
SCENARIO_ROOT_TYPE: dict[str, Optional[str]] = {
    "fibre_cut": "fibre_span",
    "power_outage": "access",
    "equipment_failure": "agg",
    "single_cell": "cell",
    "noise_only": None,
}

SEVERITY: dict[str, str] = {
    "LOS": "critical", "LINK_DOWN": "critical", "CELL_DOWN": "critical", "S1_LINK_FAIL": "major",
    "MAINS_FAIL": "major", "BATTERY_LOW": "minor", "EQUIPMENT_FAIL": "critical", "RADIO_FAIL": "major",
    "HIGH_TEMP": "warning", "HIGH_BER": "minor",
}

STORM_SPAN_SECONDS = 90.0
FLAP_SHARE = 0.10


@dataclass(frozen=True)
class _Key:
    node: str
    alarm_type: str
    peer: Optional[str]
    stage: int  # causal order: 0 = at the fault, higher = further downstream


def _raw_text(rng: random.Random, node: str, atype: str, peer: Optional[str]) -> str:
    slot, port = rng.randint(1, 4), rng.randint(0, 7)
    templates: dict[str, Callable[[], str]] = {
        "LOS": lambda: f"{node} %OPT-2-LOS: Loss of signal on port {slot}/1/{port}, Rx power -40.0 dBm below -28.0 dBm threshold",
        "LINK_DOWN": lambda: f"{node} %LINK-3-UPDOWN: Interface Te0/{slot}/{port} (to {peer or 'uplink'}) changed state to down",
        "CELL_DOWN": lambda: f"{node} ENB-ALM 29240: Cell unavailable, operational state DISABLED (cause: transport)",
        "S1_LINK_FAIL": lambda: f"{node} ENB-ALM 25880: S1AP association to MME-{rng.randint(1, 3)} failed, SCTP heartbeat timeout",
        "MAINS_FAIL": lambda: f"{node} PWR-1-MAINS: AC mains failure on rectifier shelf {slot}, site running on battery",
        "BATTERY_LOW": lambda: f"{node} PWR-2-BATT: Battery string voltage {rng.uniform(43.0, 45.5):.1f} V below 46.0 V threshold",
        "EQUIPMENT_FAIL": lambda: f"{node} %HW-1-CARD: Line card in slot {slot} failed self-test, card state FAILED",
        "RADIO_FAIL": lambda: f"{node} ENB-ALM 26529: RF unit {slot} VSWR over threshold, radio unit failure",
        "HIGH_TEMP": lambda: f"{node} %ENV-4-TEMP: Board temperature {rng.randint(71, 84)} C exceeds 70 C",
        "HIGH_BER": lambda: f"{node} %OPT-4-BER: Pre-FEC BER {rng.uniform(1.1, 9.9):.1f}e-5 above threshold on port {slot}/1/{port}",
    }
    return templates[atype]()


def _cells_below(g: nx.DiGraph, node: str) -> list[str]:
    return sorted(n for n in nx.descendants(g, node) if g.nodes[n]["type"] == "cell")


def _parent(g: nx.DiGraph, node: str) -> str:
    return next(iter(g.predecessors(node)))


def _keys_for(g: nx.DiGraph, scenario: str, root: str) -> list[_Key]:
    keys: list[_Key] = []
    if scenario == "fibre_cut":
        acc = next(iter(g.successors(root)))
        agg = _parent(g, root)
        keys.append(_Key(agg, "LINK_DOWN", acc, 0))
        keys.append(_Key(acc, "LOS", None, 0))
        for cell in _cells_below(g, acc):
            keys.append(_Key(cell, "CELL_DOWN", None, 1))
            keys.append(_Key(cell, "S1_LINK_FAIL", None, 2))
    elif scenario == "power_outage":
        agg = _parent(g, _parent(g, root))
        keys.append(_Key(root, "MAINS_FAIL", None, 0))
        keys.append(_Key(root, "BATTERY_LOW", None, 1))
        keys.append(_Key(root, "LINK_DOWN", agg, 2))
        keys.append(_Key(agg, "LINK_DOWN", root, 2))
        for cell in _cells_below(g, root):
            keys.append(_Key(cell, "CELL_DOWN", None, 3))
    elif scenario == "equipment_failure":
        keys.append(_Key(root, "EQUIPMENT_FAIL", None, 0))
        for acc in sorted(n for n in nx.descendants(g, root) if g.nodes[n]["type"] == "access"):
            keys.append(_Key(acc, "LOS", None, 1))
        for cell in _cells_below(g, root):
            keys.append(_Key(cell, "CELL_DOWN", None, 2))
    elif scenario == "single_cell":
        keys.append(_Key(root, "RADIO_FAIL", None, 0))
        keys.append(_Key(root, "CELL_DOWN", None, 1))
    elif scenario != "noise_only":
        raise ValueError(f"unknown scenario {scenario!r}")
    return keys


# First-occurrence offset window (seconds) per causal stage.
_STAGE_WINDOWS: dict[int, tuple[float, float]] = {0: (0.0, 2.0), 1: (1.0, 8.0), 2: (4.0, 20.0), 3: (8.0, 30.0)}


def _expand(rng: random.Random, key: _Key, start, make_id) -> list[Alarm]:
    lo, hi = _STAGE_WINDOWS.get(key.stage, (8.0, 30.0))
    first = rng.uniform(lo, hi)
    count = rng.randint(1, 6)
    if rng.random() < FLAP_SHARE:
        count = max(count, rng.randint(3, 6))
    offsets = [first] + sorted(rng.uniform(first, STORM_SPAN_SECONDS) for _ in range(count - 1))
    return [
        Alarm(alarm_id=make_id(), ts=to_iso(start + timedelta(seconds=off)), node_id=key.node,
              alarm_type=key.alarm_type, severity=SEVERITY[key.alarm_type], peer_node=key.peer,
              raw_text=_raw_text(rng, key.node, key.alarm_type, key.peer))
        for off in offsets
    ]


def _noise(rng: random.Random, g: nx.DiGraph, start, make_id, n: int, exclude: set[str],
           min_cell_down: int = 0) -> list[Alarm]:
    capable = sorted(x for x, d in g.nodes(data=True)
                     if d["type"] in {"core", "agg", "access", "cell"} and x not in exclude)
    free_cells = sorted(x for x, d in g.nodes(data=True) if d["type"] == "cell" and x not in exclude)
    rng.shuffle(free_cells)
    out: list[Alarm] = []
    for i in range(n):
        if (i < min_cell_down or rng.random() < 0.5) and free_cells:
            node, atype = free_cells.pop(), "CELL_DOWN"
        else:
            node, atype = rng.choice(capable), rng.choice(["HIGH_TEMP", "HIGH_BER"])
        off = rng.uniform(0.0, STORM_SPAN_SECONDS)
        out.append(Alarm(alarm_id=make_id(), ts=to_iso(start + timedelta(seconds=off)), node_id=node,
                         alarm_type=atype, severity=SEVERITY[atype], peer_node=None,
                         raw_text=_raw_text(rng, node, atype, None)))
    return out


def pick_root(g: nx.DiGraph, scenario: str, rng: random.Random) -> Optional[str]:
    rtype = SCENARIO_ROOT_TYPE[scenario]
    if rtype is None:
        return None
    return rng.choice(sorted(n for n, d in g.nodes(data=True) if d["type"] == rtype))


def generate_storm(
    g_true: nx.DiGraph,
    scenario: str,
    seed: int,
    start_ts: str,
    root: Optional[str] = None,
    noise_count: Optional[int] = None,
    scenario_id: Optional[str] = None,
    alarm_loss: float = 0.0,
) -> tuple[list[Alarm], dict]:
    """Generate one storm. Returns ``(alarms sorted by ts, ground_truth dict)``.

    ``alarm_loss`` (0-1) is the chance that a device's alarm never reaches the NOC (dropped
    SNMP trap, suppressed or late report). Each lost alarm key disappears with all its
    repeats. Real storms are rarely complete, and this is what lowers purity and evidence.
    Uses its own seeded random stream, so ``alarm_loss=0`` reproduces the original storms exactly.
    """
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}; choose from {SCENARIOS}")
    rng = random.Random(seed)
    start = parse_iso(start_ts)

    def make_id() -> str:
        return f"ALM-{rng.getrandbits(32):08x}"

    if root is None:
        root = pick_root(g_true, scenario, rng)
    keys = _keys_for(g_true, scenario, root) if root else []
    alarms: list[Alarm] = []
    expanded = {key: _expand(rng, key, start, make_id) for key in keys}
    dropped: list[_Key] = []
    if alarm_loss > 0 and keys:
        loss_rng = random.Random(f"loss-{seed}")
        dropped = [k for k in keys if loss_rng.random() < alarm_loss]
        if len(dropped) == len(keys):  # a storm nobody reports is not a storm
            dropped = dropped[:-1]
    for key in keys:
        if key not in dropped:
            alarms.extend(expanded[key])

    if scenario == "noise_only":
        noise = _noise(rng, g_true, start, make_id, rng.randint(3, 6), exclude=set(), min_cell_down=1)
    else:
        affected = {k.node for k in keys} | ({root} | nx.descendants(g_true, root) if root else set())
        n_noise = rng.randint(0, 4) if noise_count is None else noise_count
        noise = _noise(rng, g_true, start, make_id, n_noise, exclude=affected)
    alarms.extend(noise)
    alarms.sort(key=lambda a: (a.ts, a.alarm_id))

    if scenario == "noise_only" or root is None:
        true_subs = 0
    elif g_true.nodes[root]["type"] == "cell":
        true_subs = int(g_true.nodes[root]["subscribers"])
    else:
        true_subs = sum(int(g_true.nodes[c]["subscribers"]) for c in _cells_below(g_true, root))

    sid = scenario_id or f"SCN-{seed}-{scenario}"
    truth = {
        "scenario_id": sid,
        "scenario": scenario,
        "root_node": root,
        "incident_type": SCENARIO_INCIDENT_TYPE[scenario],
        "true_affected_subscribers": true_subs,
        "alarm_count": len(alarms),
        "start_ts": to_iso(start),
        "end_ts": alarms[-1].ts if alarms else to_iso(start),
        "seed": seed,
        "noise_count": len(noise),
        "alarm_loss": alarm_loss,
        "lost_alarm_keys": [f"{k.node}:{k.alarm_type}" for k in dropped],
        "critical_count": sum(a.severity == "critical" for a in alarms),
        "alarm_ids": [a.alarm_id for a in alarms],
    }
    return alarms, truth


def write_ground_truth(truth: dict, scenario_dir: Optional[Path] = None) -> Path:
    d = Path(scenario_dir) if scenario_dir else config.SCENARIO_DIR
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{truth['scenario_id']}.json"
    path.write_text(json.dumps(truth, indent=1), encoding="utf-8")
    return path


def load_ground_truths(scenario_dir: Optional[Path] = None) -> list[dict]:
    d = Path(scenario_dir) if scenario_dir else config.SCENARIO_DIR
    out = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("*.json"))]
    return sorted(out, key=lambda t: t["start_ts"])
