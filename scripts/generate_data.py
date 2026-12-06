"""Generate topology + a mix of alarm storms into alarms.db (state "new").

    python -m scripts.generate_data --seed 42 --scenarios 5
    python -m scripts.generate_data --types fibre_cut --scenarios 1 --noise 2
    python -m scripts.generate_data --append --types power_outage --scenarios 1
"""

from __future__ import annotations

import argparse
import logging
import random
from datetime import timedelta
from typing import Optional, Sequence

import config
from common import alarm_store, ticket_store
from common.timeutil import parse_iso, to_iso
from simulator import storm_gen, topology_gen

log = logging.getLogger(__name__)

BASE_START = "2026-01-15T08:00:00.000Z"
STORM_SPACING_SECONDS = 300


def reset_data() -> None:
    """Delete generated databases, checkpoints and ground truth (keeps eval outputs)."""
    for p in (config.ALARMS_DB, config.TICKETS_DB, config.CHECKPOINT_DB):
        for suffix in ("", "-wal", "-shm", "-journal"):
            f = p.with_name(p.name + suffix)
            if f.exists():
                f.unlink()
    for f in config.SCENARIO_DIR.glob("*.json"):
        f.unlink()


def scenario_mix(n: int, seed: int, types: Optional[Sequence[str]] = None) -> list[str]:
    """Round-robin over the scenario types (seeded order) so every type appears."""
    pool = list(types) if types else list(storm_gen.SCENARIOS)
    order = pool[:]
    if not types:
        random.Random(seed).shuffle(order)
    return [order[i % len(order)] for i in range(n)]


def generate_dataset(
    seed: int = config.DEFAULT_SEED,
    n_scenarios: int = 5,
    gap_rate: Optional[float] = None,
    types: Optional[Sequence[str]] = None,
    noise: Optional[int] = None,
    append: bool = False,
    alarm_loss: float = 0.0,
) -> list[dict]:
    """Create topology (unless appending to an existing one) and storms. Returns ground truths."""
    rate = config.TOPOLOGY_GAP_RATE if gap_rate is None else gap_rate
    if not append:
        reset_data()
    if append and config.TOPOLOGY_TRUE_FILE.exists():
        g_true = topology_gen.load_topology(config.TOPOLOGY_TRUE_FILE)
    else:
        g_true, _ = topology_gen.generate(seed, rate)
    alarm_store.init_db()
    ticket_store.init_db()

    last = alarm_store.latest_ts() if append else None
    if last:
        start = parse_iso(last) + timedelta(seconds=STORM_SPACING_SECONDS)
        start = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
    else:
        start = parse_iso(BASE_START)

    truths = []
    tag = f"{seed}" if not append else f"{seed}-{start.strftime('%H%M%S')}"
    for i, scenario in enumerate(scenario_mix(n_scenarios, seed, types)):
        storm_seed = seed * 1000 + i if not append else random.Random(f"{seed}-{start.isoformat()}-{i}").randint(1, 10**9)
        ts = to_iso(start + timedelta(seconds=i * STORM_SPACING_SECONDS))
        alarms, truth = storm_gen.generate_storm(
            g_true, scenario, seed=storm_seed, start_ts=ts, noise_count=noise,
            scenario_id=f"SCN-{tag}-{i:03d}-{scenario}", alarm_loss=alarm_loss,
        )
        alarm_store.insert_alarms(alarms)
        storm_gen.write_ground_truth(truth)
        truths.append(truth)
    return truths


def _print_summary(truths: list[dict]) -> None:
    header = f"{'scenario_id':<34} {'scenario':<18} {'root':<14} {'alarms':>6} {'critical':>8} {'subs':>7}  start"
    print(header)
    print("-" * len(header))
    for t in truths:
        print(f"{t['scenario_id']:<34} {t['scenario']:<18} {str(t['root_node']):<14} {t['alarm_count']:>6} "
              f"{t['critical_count']:>8} {t['true_affected_subscribers']:>7}  {t['start_ts']}")
    print("-" * len(header))
    print(f"{'TOTAL':<68} {sum(t['alarm_count'] for t in truths):>6} "
          f"{sum(t['critical_count'] for t in truths):>8}")
    print(f"\nalarms.db: {config.ALARMS_DB}  (state=new: {alarm_store.counts_by_state().get('new', 0)})")


def main(argv: Optional[Sequence[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed", type=int, default=config.DEFAULT_SEED)
    ap.add_argument("--scenarios", type=int, default=5, help="number of storms")
    ap.add_argument("--gap-rate", type=float, default=None, help="inventory gap rate (default: config)")
    ap.add_argument("--types", type=str, default=None, help=f"comma list from {','.join(storm_gen.SCENARIOS)}")
    ap.add_argument("--noise", type=int, default=None, help="fixed noise alarms per storm (default random 0-4)")
    ap.add_argument("--append", action="store_true", help="append after the latest alarm instead of resetting")
    ap.add_argument("--alarm-loss", type=float, default=0.0,
                    help="chance (0-1) that a device's alarm never arrives; makes storms realistic (default 0)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    types = [t.strip() for t in args.types.split(",")] if args.types else None
    if types:
        bad = [t for t in types if t not in storm_gen.SCENARIOS]
        if bad:
            ap.error(f"unknown scenario type(s): {bad}")
    if args.gap_rate is not None:
        config.configure(gap_rate=args.gap_rate)
    truths = generate_dataset(args.seed, args.scenarios, args.gap_rate, types, args.noise, args.append,
                              alarm_loss=args.alarm_loss)
    _print_summary(truths)


if __name__ == "__main__":
    main()
