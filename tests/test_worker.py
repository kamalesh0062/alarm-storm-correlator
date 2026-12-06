from __future__ import annotations

from common import alarm_store, ticket_store
from scripts import run_worker
from scripts.generate_data import generate_dataset
from tests.helpers import raw


def test_sessionize_splits_on_silence_and_caps_span():
    alarms = [raw("CELL-0-0-0", "CELL_DOWN", offset_s=s) for s in (0, 30, 85, 200, 210)]
    assert [len(b) for b in run_worker.sessionize(alarms, gap_s=60)] == [3, 2]
    steady = [raw("CELL-0-0-1", "CELL_DOWN", offset_s=s) for s in range(0, 700, 20)]
    assert all(len(b) <= 15 for b in run_worker.sessionize(steady, gap_s=60))  # 300 s cap


def test_once_gives_one_main_incident_per_storm_and_replay_creates_nothing():
    truths = generate_dataset(seed=42, n_scenarios=5)
    results = run_worker.process_new()
    assert len(results) == len(truths)
    assert alarm_store.counts_by_state() == {"processed": sum(t["alarm_count"] for t in truths)}
    for t, r in zip(truths, results):
        if t["scenario"] != "noise_only":
            main = max(r["incident_list"], key=lambda i: len(i["alarm_ids"]))
            assert main["root_node"] == t["root_node"]
    before = ticket_store.count()
    again = run_worker.replay(results[0]["batch_id"])
    assert again["tickets_created"] == 0 and ticket_store.count() == before
    assert run_worker.process_new() == []  # nothing new left


def test_crashed_queued_batch_is_recovered():
    generate_dataset(seed=3, n_scenarios=1, types=["single_cell"], noise=0)
    alarms = alarm_store.get_alarms(state="new")
    alarm_store.mark_queued([a.alarm_id for a in alarms], alarms[0].ts)
    results = run_worker.process_new()
    assert results and results[0]["batch_id"] == alarms[0].ts
    assert alarm_store.counts_by_state() == {"processed": len(alarms)}
