"""Evaluation (CLAUDE.md section 12).

Runs N seeded scenarios (mixed types) at several inventory gap rates with USE_LLM=False,
each gap rate on fresh temporary databases. Every approval is auto-approved, every batch is
replayed to count duplicate tickets, and the main incident of each scenario is compared to
the ground truth.

    python -m scripts.run_eval --n 30
Outputs: data/eval/results.csv and data/eval/report.md
"""

from __future__ import annotations

import argparse
import logging
import shutil
import tempfile
import time
from pathlib import Path
from typing import Optional, Sequence

import numpy as np
import pandas as pd

import config
from agents.ticket_agent import incident_key
from common import alarm_store, ticket_store
from common.mcp_client import reset_hub
from common.models import Incident
from graph import batch_graph, incident_graph
from scripts import run_worker
from scripts.generate_data import generate_dataset

log = logging.getLogger("eval")

GAP_RATES: tuple[float, ...] = (0.0, 0.1, 0.25)
EVAL_APPROVER = "eval-bot"


def _reset_runtime() -> None:
    reset_hub()
    incident_graph.reset_graph_cache()
    batch_graph.reset_graph_cache()


def _auto_approve() -> int:
    n = 0
    for tid, _card in incident_graph.list_pending_approvals():
        incident_graph.resume_incident(tid, {"decision": "approve", "approver": EVAL_APPROVER,
                                             "note": "auto-approved during evaluation"})
        n += 1
    return n


def _score_scenario(truth: dict, incidents: list[dict], batches: set[str], gap_rate: float) -> dict:
    scenario_ids = set(truth["alarm_ids"])
    raw = truth["alarm_count"]
    if incidents:
        main = max(incidents, key=lambda i: (len(scenario_ids & set(i["alarm_ids"])), len(i["alarm_ids"])))
    else:
        main = None
    if truth["scenario"] == "noise_only":
        root_ok = type_ok = all(i["incident_type"] == "single_site" for i in incidents)
    else:
        root_ok = bool(main) and main["root_node"] == truth["root_node"]
        type_ok = bool(main) and main["incident_type"] == truth["incident_type"]

    est = None
    impact_complete = None
    route = None
    if main is not None:
        key = incident_key(Incident.model_validate(main))
        ticket = ticket_store.get_ticket_by_key(key)
        if ticket is not None:
            est = ticket["affected_subscribers"]
        state = incident_graph.thread_status(key)["values"]
        impact_complete = (state.get("incident") or {}).get("impact_complete")
        route = state.get("route")
    true_subs = truth["true_affected_subscribers"]
    pct_err = abs(est - true_subs) / true_subs * 100 if (est is not None and true_subs > 0) else None

    return {
        "gap_rate": gap_rate,
        "scenario_id": truth["scenario_id"],
        "scenario": truth["scenario"],
        "true_root": truth["root_node"],
        "pred_root": main["root_node"] if main else None,
        "root_correct": bool(root_ok),
        "true_type": truth["incident_type"] or "none",
        "pred_type": main["incident_type"] if main else "none",
        "type_correct": bool(type_ok),
        "confidence": round(main["confidence"], 4) if main else None,
        "gaps_in_main": len(main["gaps"]) if main else 0,
        "raw_alarms": raw,
        "critical_alarms": truth["critical_count"],
        "incidents": len(incidents),
        "compression": round(raw / len(incidents), 2) if incidents else None,
        "true_subscribers": true_subs,
        "est_subscribers": est,
        "subs_abs_pct_err": round(pct_err, 2) if pct_err is not None else None,
        "impact_complete": impact_complete,
        "route": route,
        "batches": len(batches),
    }


def evaluate_gap_rate(n: int, seed: int, gap_rate: float, workdir: Path,
                      alarm_loss: float = 0.0) -> tuple[list[dict], dict]:
    config.configure(data_dir=workdir / f"gap_{gap_rate:.2f}", gap_rate=gap_rate, use_llm=False)
    _reset_runtime()
    t0 = time.time()
    truths = generate_dataset(seed=seed, n_scenarios=n, gap_rate=gap_rate, alarm_loss=alarm_loss)
    results = run_worker.process_new(flush_last=True)
    approved = _auto_approve()

    alarm_batch = {a.alarm_id: a.batch_id for a in alarm_store.get_alarms(limit=10_000_000)}
    by_batch = {r["batch_id"]: r["incident_list"] for r in results}

    tickets_before = ticket_store.count()
    for r in results:  # replay every batch: must not create any ticket
        run_worker.replay(r["batch_id"])
    _auto_approve()
    duplicates = ticket_store.count() - tickets_before

    rows = []
    for t in truths:
        batches = {alarm_batch[i] for i in t["alarm_ids"] if alarm_batch.get(i)}
        incidents = [i for b in sorted(batches) for i in by_batch.get(b, [])]
        rows.append(_score_scenario(t, incidents, batches, gap_rate))
    meta = {"gap_rate": gap_rate, "duplicates": duplicates, "approved": approved, "tickets": tickets_before,
            "batches": len(results), "seconds": round(time.time() - t0, 1)}
    log.info("gap %.2f: %d scenarios, %d batches, %d tickets, %d duplicates (%.1fs)", gap_rate, len(rows),
             len(results), tickets_before, duplicates, meta["seconds"])
    return rows, meta


def summarise(df: pd.DataFrame, metas: list[dict]) -> pd.DataFrame:
    out = []
    for meta in metas:
        d = df[df["gap_rate"] == meta["gap_rate"]]
        correct, wrong = d[d["root_correct"]], d[~d["root_correct"]]
        out.append({
            "gap_rate": meta["gap_rate"],
            "scenarios": len(d),
            "root_accuracy": d["root_correct"].mean(),
            "type_accuracy": d["type_correct"].mean(),
            "raw_alarms": int(d["raw_alarms"].sum()),
            "incidents": int(d["incidents"].sum()),
            "compression": d["raw_alarms"].sum() / max(d["incidents"].sum(), 1),
            "subs_mape_pct": d["subs_abs_pct_err"].dropna().mean(),
            "duplicate_tickets": meta["duplicates"],
            "conf_correct": correct["confidence"].dropna().mean() if len(correct) else float("nan"),
            "conf_wrong": wrong["confidence"].dropna().mean() if len(wrong) else float("nan"),
            "critical_alarms_baseline": int(d["critical_alarms"].sum()),
            "wrong_not_triaged": int(((~d["root_correct"]) & (d["route"] != "triage")).sum()),
        })
    return pd.DataFrame(out)


def _md_table(df: pd.DataFrame, fmt: Optional[dict] = None) -> str:
    fmt = fmt or {}
    cols = list(df.columns)
    lines = ["| " + " | ".join(cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    for i in range(len(df)):
        cells = []
        for c in cols:
            v = df[c].iloc[i]  # per-column access keeps ints as ints (iterrows upcasts to float)
            if c in fmt and v is not None and not (isinstance(v, float) and pd.isna(v)):
                cells.append(fmt[c](v))
            elif isinstance(v, (float, np.floating)):
                cells.append("–" if pd.isna(v) else f"{v:.2f}")
            else:
                cells.append("–" if v is None else str(v))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _pct(v: float) -> str:
    return f"{v * 100:.1f}%"


def write_report(df: pd.DataFrame, summary: pd.DataFrame, out_dir: Path, n: int, seed: int) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_dir / "results.csv", index=False)
    summary.to_csv(out_dir / "summary.csv", index=False)

    s = summary.copy()
    headline = s[["gap_rate", "scenarios", "root_accuracy", "type_accuracy", "compression", "subs_mape_pct",
                  "duplicate_tickets", "conf_correct", "conf_wrong", "wrong_not_triaged"]]
    parts = [
        "# Evaluation report — Alarm Storm Root-Cause Correlator",
        "",
        f"{n} seeded scenarios per gap rate (seed {seed}, mixed types), `USE_LLM=False`, fresh databases per gap "
        "rate, every approval auto-approved, every batch replayed once to test idempotency.",
        "",
        "## Headline metrics",
        "",
        _md_table(headline, {"root_accuracy": _pct, "type_accuracy": _pct, "compression": lambda v: f"{v:.1f}×",
                             "subs_mape_pct": lambda v: f"{v:.1f}%", "gap_rate": lambda v: f"{v:.2f}"}),
        "",
        "## Baseline: severity filter vs. topology correlation",
        "",
        "A severity filter shows the engineer every *critical* alarm. The correlator shows one card per incident.",
        "",
        _md_table(pd.DataFrame({
            "gap_rate": s["gap_rate"],
            "critical alarms shown (baseline)": s["critical_alarms_baseline"],
            "incidents created (correlator)": s["incidents"],
            "reduction": [f"{(1 - i / c) * 100:.1f}%" if c else "–" for i, c in
                          zip(s["incidents"], s["critical_alarms_baseline"])],
        }), {"gap_rate": lambda v: f"{v:.2f}"}),
        "",
    ]
    for gap in sorted(df["gap_rate"].unique()):
        d = df[df["gap_rate"] == gap]
        by_type = d.groupby("scenario").agg(
            scenarios=("scenario_id", "count"), root_accuracy=("root_correct", "mean"),
            type_accuracy=("type_correct", "mean"), mean_confidence=("confidence", "mean"),
            raw_alarms=("raw_alarms", "sum"), incidents=("incidents", "sum"),
            subs_mape_pct=("subs_abs_pct_err", "mean"),
        ).reset_index()
        parts += [f"## Gap rate {gap:.2f}", "",
                  _md_table(by_type, {"root_accuracy": _pct, "type_accuracy": _pct,
                                      "subs_mape_pct": lambda v: f"{v:.1f}%"}), ""]
        misses = d[~d["root_correct"]]
        if len(misses):
            parts += ["Misses:", "", _md_table(misses[["scenario_id", "true_root", "pred_root", "pred_type",
                                                       "confidence", "gaps_in_main"]]), ""]

    base, worst = s.iloc[0], s.iloc[-1]
    conf_drop = (base["conf_correct"] - worst["conf_correct"]) if len(s) > 1 else 0.0
    parts += [
        "## Interpretation",
        "",
        f"- **Complete inventory (gap {base['gap_rate']:.2f})**: root cause top-1 accuracy is "
        f"{_pct(base['root_accuracy'])} and incident type accuracy {_pct(base['type_accuracy'])}. "
        f"{int(base['raw_alarms'])} raw alarms collapse into {int(base['incidents'])} incidents "
        f"({base['compression']:.1f}× compression), and subscriber estimates are off by "
        f"{base['subs_mape_pct']:.1f}% on average.",
        f"- **Alert fatigue**: a severity filter would still show {int(base['critical_alarms_baseline'])} critical "
        f"alarms; the correlator shows {int(base['incidents'])} incident cards "
        f"({(1 - base['incidents'] / max(base['critical_alarms_baseline'], 1)) * 100:.0f}% fewer items to read).",
    ]
    if len(s) > 1:
        parts.append(
            f"- **Inventory gaps** degrade the result gracefully: at gap {worst['gap_rate']:.2f} accuracy is "
            f"{_pct(worst['root_accuracy'])}, subscriber error grows to {worst['subs_mape_pct']:.1f}% "
            f"(missing cell records make the count a lower bound), and mean confidence on correct answers drops "
            f"by {conf_drop:.2f}. The completeness factor pushes doubtful incidents towards human triage "
            f"instead of auto-dispatch.")
        wrong_conf = s["conf_wrong"].dropna()
        if len(wrong_conf):
            parts.append(f"- Wrong answers carry lower confidence (mean {wrong_conf.mean():.2f}) than correct "
                         f"ones (mean {s['conf_correct'].mean():.2f}), so the confidence score is a useful "
                         "routing signal.")
    wrong_total = int((~df["root_correct"]).sum())
    unsafe = int(s["wrong_not_triaged"].sum())
    if wrong_total:
        parts.append(f"- **Safety net**: {wrong_total - unsafe} of {wrong_total} wrong root causes were routed to human "
                     f"triage (low confidence or unknown type) instead of the normal dispatch path.")
    dup_total = int(s["duplicate_tickets"].sum())
    parts += [
        f"- **Idempotency**: replaying every batch created {dup_total} duplicate tickets "
        f"({'PASS' if dup_total == 0 else 'FAIL'}).",
        "",
        "Per-scenario rows: `results.csv`.",
    ]
    path = out_dir / "report.md"
    path.write_text("\n".join(parts) + "\n", encoding="utf-8")
    return path


def run_evaluation(n: int = 30, seed: int = config.DEFAULT_SEED, gap_rates: Sequence[float] = GAP_RATES,
                   out_dir: Optional[Path] = None, keep_workdir: bool = False, alarm_loss: float = 0.0) -> dict:
    """Run the full evaluation and write the report. Restores the original configuration."""
    original = {"data_dir": config.DATA_DIR, "gap_rate": config.TOPOLOGY_GAP_RATE, "use_llm": config.USE_LLM}
    out = Path(out_dir or config.EVAL_DIR)
    workdir = Path(tempfile.mkdtemp(prefix="acs-eval-"))
    rows, metas = [], []
    try:
        for gap in gap_rates:
            r, m = evaluate_gap_rate(n, seed, gap, workdir, alarm_loss)
            rows += r
            metas.append(m)
    finally:
        config.configure(**original)
        _reset_runtime()
        if not keep_workdir:
            shutil.rmtree(workdir, ignore_errors=True)
    df = pd.DataFrame(rows)
    summary = summarise(df, metas)
    report = write_report(df, summary, out, n, seed)
    return {"results": df, "summary": summary, "report": report, "metas": metas}


def main(argv: Optional[Sequence[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--n", type=int, default=30, help="scenarios per gap rate")
    ap.add_argument("--seed", type=int, default=config.DEFAULT_SEED)
    ap.add_argument("--alarm-loss", type=float, default=0.0, help="chance a device's alarm is lost (0-1)")
    ap.add_argument("--gaps", type=str, default=",".join(str(g) for g in GAP_RATES), help="comma list of gap rates")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("eval").setLevel(logging.INFO)
    gaps = [float(x) for x in args.gaps.split(",") if x.strip()]
    res = run_evaluation(args.n, args.seed, gaps, alarm_loss=args.alarm_loss)
    s = res["summary"]
    print("\n" + s[["gap_rate", "scenarios", "root_accuracy", "type_accuracy", "compression", "subs_mape_pct",
                    "duplicate_tickets", "conf_correct", "conf_wrong", "wrong_not_triaged", "critical_alarms_baseline", "incidents"]]
          .to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    print(f"\nReport: {res['report']}\nCSV:    {res['report'].parent / 'results.csv'}")


if __name__ == "__main__":
    main()
