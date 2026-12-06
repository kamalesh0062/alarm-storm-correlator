"""Batch worker (CLAUDE.md section 11): groups ``new`` alarms into batches, marks them
``queued``, runs the batch graph, then marks them ``processed``.

Windowing (simulated time): a batch opens at the first new alarm and closes once
``BATCH_WINDOW_SECONDS`` pass without a new alarm, or when it spans 5x that window.
A storm whose alarms trickle in over 90 s therefore lands in ONE batch instead of being cut
in half by a fixed clock boundary. ``batch_id`` = ISO timestamp of the window start.

    python -m scripts.run_worker --once              # process everything that is new
    python -m scripts.run_worker --replay <batch_id> # re-run one batch (idempotency check)
    python -m scripts.run_worker --loop              # poll every 10 s
"""

from __future__ import annotations

import argparse
import logging
import time
from typing import Optional, Sequence

import config
from common import alarm_store
from common.mcp_client import reset_hub
from common.models import Alarm
from common.proc import FileLock
from common.timeutil import epoch
from graph.batch_graph import run_batch

log = logging.getLogger("worker")

MAX_SPAN_FACTOR = 5


def sessionize(alarms: Sequence[Alarm], gap_s: Optional[float] = None,
               max_span_s: Optional[float] = None) -> list[list[Alarm]]:
    """Split time-ordered alarms into batches separated by >= ``gap_s`` of silence."""
    gap = float(config.BATCH_WINDOW_SECONDS if gap_s is None else gap_s)
    span = float(gap * MAX_SPAN_FACTOR if max_span_s is None else max_span_s)
    batches: list[list[Alarm]] = []
    cur: list[Alarm] = []
    for a in sorted(alarms, key=lambda x: (x.ts, x.alarm_id)):
        t = epoch(a.ts)
        if cur and (t - epoch(cur[-1].ts) >= gap or t - epoch(cur[0].ts) >= span):
            batches.append(cur)
            cur = []
        cur.append(a)
    if cur:
        batches.append(cur)
    return batches


def _unique_batch_id(first_ts: str, taken: set[str]) -> str:
    bid, n = first_ts, 1
    while bid in taken:
        n += 1
        bid = f"{first_ts}#{n}"
    return bid


def _log_batch(batch_id: str, stats: dict) -> None:
    log.info("batch %s | raw alarms: %d | deduped: %d | incidents: %d | tickets created: %d | approvals pending: %d",
             batch_id, stats.get("raw_alarms", 0), stats.get("deduped", 0), stats.get("incidents", 0),
             stats.get("tickets_created", 0), stats.get("approvals_pending", 0))


def run_one(batch_id: str) -> dict:
    """Run the batch graph for alarms already tagged with ``batch_id`` and mark them processed."""
    alarms = alarm_store.get_batch_alarms(batch_id)
    if not alarms:
        raise ValueError(f"no alarms stored for batch {batch_id!r}")
    out = run_batch(batch_id, alarms[0].ts, alarms[-1].ts)
    alarm_store.mark_processed(batch_id)
    stats = out.get("stats", {})
    _log_batch(batch_id, stats)
    return {"batch_id": batch_id, **stats, "incident_list": out.get("incidents", []), "spawned": out.get("spawned", [])}


def recover_queued() -> list[dict]:
    """Finish batches left ``queued`` by a crashed worker (safe: incident threads are idempotent)."""
    results = []
    for b in sorted(alarm_store.list_batches(), key=lambda b: b["first_ts"]):
        if b["state"] == "queued":
            log.warning("recovering unfinished batch %s", b["batch_id"])
            results.append(run_one(b["batch_id"]))
    return results


def worker_lock(timeout_s: float = 300.0) -> FileLock:
    """Only one process may batch and correlate alarms at a time (dashboard, live feed and CLI
    workers share the queue). Without it two workers grab the same alarms, and one would also
    'recover' the other's in-flight batch as if it had crashed."""
    return FileLock(config.DATA_DIR / "worker.lock", timeout_s=timeout_s)


def process_new(flush_last: bool = True) -> list[dict]:
    """Queue and process every closed batch of ``new`` alarms (holds the worker lock).

    ``flush_last=False`` (loop mode) leaves the newest batch open if it may still grow.
    """
    with worker_lock():
        return _process_new_locked(flush_last)


def _process_new_locked(flush_last: bool) -> list[dict]:
    results = recover_queued()
    alarms = alarm_store.get_alarms(state="new", limit=10_000_000)
    if not alarms:
        return results
    batches = sessionize(alarms)
    if not flush_last and batches:
        batches = batches[:-1]
    taken = {b["batch_id"] for b in alarm_store.list_batches()}
    for batch in batches:
        batch_id = _unique_batch_id(batch[0].ts, taken)
        taken.add(batch_id)
        alarm_store.mark_queued([a.alarm_id for a in batch], batch_id)
        results.append(run_one(batch_id))
    return results


def replay(batch_id: str) -> dict:
    log.info("replaying batch %s", batch_id)
    with worker_lock():
        return run_one(batch_id)


def loop(interval: float = 10.0) -> None:
    log.info("worker loop: polling every %.0fs (Ctrl+C to stop)", interval)
    last_new = -1
    while True:
        new_count = alarm_store.counts_by_state().get("new", 0)
        # Flush the newest batch once the stream has been quiet for a whole poll interval.
        process_new(flush_last=(new_count == last_new))
        last_new = alarm_store.counts_by_state().get("new", 0)
        time.sleep(interval)


def _print_table(results: list[dict]) -> None:
    if not results:
        print("No new alarms to process.")
        return
    hdr = f"{'batch_id':<28} {'raw':>5} {'dedup':>6} {'incid':>6} {'tickets':>8} {'pending':>8}"
    print("\n" + hdr + "\n" + "-" * len(hdr))
    for r in results:
        print(f"{r['batch_id']:<28} {r.get('raw_alarms', 0):>5} {r.get('deduped', 0):>6} {r.get('incidents', 0):>6} "
              f"{r.get('tickets_created', 0):>8} {r.get('approvals_pending', 0):>8}")
    tot = {k: sum(r.get(k, 0) for r in results) for k in ("raw_alarms", "deduped", "incidents", "tickets_created",
                                                           "approvals_pending")}
    print("-" * len(hdr))
    print(f"{'TOTAL':<28} {tot['raw_alarms']:>5} {tot['deduped']:>6} {tot['incidents']:>6} "
          f"{tot['tickets_created']:>8} {tot['approvals_pending']:>8}")
    if tot["incidents"]:
        print(f"\nCompression: {tot['raw_alarms']} raw alarms -> {tot['incidents']} incidents "
              f"({tot['raw_alarms'] / tot['incidents']:.1f}x)")


def main(argv: Optional[Sequence[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="process all new alarms and exit")
    mode.add_argument("--replay", metavar="BATCH_ID", help="re-run one batch from its stored alarms")
    mode.add_argument("--loop", action="store_true", help="poll for new alarms")
    ap.add_argument("--interval", type=float, default=10.0, help="poll interval for --loop (seconds)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    for noisy in ("httpx", "mcp", "langchain_mcp_adapters"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        if args.once:
            _print_table(process_new(flush_last=True))
        elif args.replay:
            _print_table([replay(args.replay)])
        else:
            loop(args.interval)
    except KeyboardInterrupt:
        print("stopped")
    finally:
        reset_hub()


if __name__ == "__main__":
    main()
