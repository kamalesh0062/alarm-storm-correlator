"""Live mode: inject a random alarm storm every N seconds and correlate it straight away.

    python -m scripts.live_feed                    # until Ctrl+C
    python -m scripts.live_feed --interval 30 --loss 0.1
    python -m scripts.live_feed --once             # one storm, then exit

The dashboard can start/stop this process (Live mode, admins and NOC leads); it writes its PID
to data/live_feed.pid so the dashboard can show its status.
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import signal
import sys
import time
from typing import Optional, Sequence

import config
from common.mcp_client import reset_hub
from common.proc import pid_alive
from scripts import run_worker
from scripts.generate_data import generate_dataset

log = logging.getLogger("live_feed")

# Rough real-world mix: many isolated cell faults, fewer big outages.
WEIGHTS = {"single_cell": 4, "fibre_cut": 3, "power_outage": 2, "noise_only": 2, "equipment_failure": 1}
_stop = False


def _handle_stop(signum, frame) -> None:  # noqa: ANN001
    global _stop
    _stop = True


def is_running() -> Optional[int]:
    """PID of a running live feed, or None (stale pid files are cleaned up)."""
    p = config.LIVE_PID_FILE
    if not p.exists():
        return None
    try:
        pid = int(p.read_text().strip())
    except (ValueError, OSError):
        pid = -1
    if pid_alive(pid):  # never os.kill(pid, 0): on Windows that terminates the process
        return pid
    try:
        p.unlink()
    except OSError:
        pass
    return None


def one_storm(rng: random.Random, alarm_loss: float) -> dict:
    scenario = rng.choices(list(WEIGHTS), weights=list(WEIGHTS.values()))[0]
    fresh = not config.TOPOLOGY_TRUE_FILE.exists()
    truths = generate_dataset(seed=rng.randint(1, 10**9), n_scenarios=1, types=[scenario], append=not fresh,
                              alarm_loss=alarm_loss)
    results = run_worker.process_new(flush_last=True)
    t = truths[0]
    inc = sum(r.get("incidents", 0) for r in results)
    log.info("live storm: %s at %s - %d alarms -> %d incident(s)", scenario, t["root_node"], t["alarm_count"], inc)
    return {"scenario": scenario, "root": t["root_node"], "alarms": t["alarm_count"], "incidents": inc}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--interval", type=float, default=config.LIVE_FEED_INTERVAL_SECONDS)
    ap.add_argument("--loss", type=float, default=0.1, help="missed-alarm rate for generated storms")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    for noisy in ("httpx", "mcp", "langchain_mcp_adapters", "graph", "agents", "worker", "simulator"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if not args.once:
        other = is_running()
        if other and other != os.getpid():
            print(f"Live feed already running (pid {other}).", file=sys.stderr)
            return 1
        config.LIVE_PID_FILE.write_text(str(os.getpid()))
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    rng = random.Random(args.seed)
    try:
        while not _stop:
            one_storm(rng, args.loss)
            if args.once:
                break
            deadline = time.time() + args.interval
            while not _stop and time.time() < deadline:
                time.sleep(0.5)
    finally:
        if not args.once and config.LIVE_PID_FILE.exists():
            try:
                if config.LIVE_PID_FILE.read_text().strip() == str(os.getpid()):
                    config.LIVE_PID_FILE.unlink()
            except OSError:
                pass
        reset_hub()
    return 0


if __name__ == "__main__":
    sys.exit(main())
