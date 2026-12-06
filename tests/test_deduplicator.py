from __future__ import annotations

from agents.deduplicator import deduplicate
from simulator import storm_gen, topology_gen
from tests.helpers import START, raw


def test_five_repeats_become_one_flapping_dedup_alarm():
    alarms = [raw("CELL-0-0-0", "CELL_DOWN", offset_s=i * 10) for i in range(5)]
    dedup, info = deduplicate(alarms)
    assert len(dedup) == 1 and info == []
    d = dedup[0]
    assert d.count == 5 and d.flapping is True
    assert d.alarm_ids == [a.alarm_id for a in alarms]
    assert d.first_ts == alarms[0].ts and d.last_ts == alarms[-1].ts


def test_two_repeats_do_not_flap():
    dedup, _ = deduplicate([raw("ACC-0-0", "LOS"), raw("ACC-0-0", "LOS", offset_s=3)])
    assert dedup[0].count == 2 and dedup[0].flapping is False


def test_same_node_different_type_stay_separate():
    dedup, _ = deduplicate([raw("CELL-0-0-0", "CELL_DOWN"), raw("CELL-0-0-0", "S1_LINK_FAIL")])
    assert {d.alarm_type for d in dedup} == {"CELL_DOWN", "S1_LINK_FAIL"}


def test_same_node_and_type_different_peer_stay_separate():
    dedup, _ = deduplicate([raw("AGG-0", "LINK_DOWN", peer="ACC-0-0"), raw("AGG-0", "LINK_DOWN", peer="ACC-0-1"),
                            raw("AGG-0", "LINK_DOWN", peer="ACC-0-1", offset_s=5)])
    assert sorted((d.peer_node, d.count) for d in dedup) == [("ACC-0-0", 1), ("ACC-0-1", 2)]


def test_info_alarms_are_separated_out():
    alarms = [raw("AGG-1", "HIGH_TEMP"), raw("ACC-1-0", "HIGH_BER"), raw("CELL-1-0-0", "CELL_DOWN")]
    dedup, info = deduplicate(alarms)
    assert [d.alarm_type for d in dedup] == ["CELL_DOWN"]
    assert {a.alarm_type for a in info} == {"HIGH_TEMP", "HIGH_BER"}


def test_fibre_cut_storm_compression(capsys):
    g = topology_gen.build_true_topology(42)
    alarms, truth = storm_gen.generate_storm(g, "fibre_cut", seed=4, start_ts=START)
    dedup, info = deduplicate(alarms)
    print(f"fibre_cut compression: {len(alarms)} raw -> {len(dedup) + len(info)} deduped")
    # 12 storm keys (AGG LINK_DOWN, ACC LOS, 5 x CELL_DOWN/S1_LINK_FAIL) + 0-4 noise
    assert 12 <= len(dedup) + len(info) <= 16
    assert len(alarms) > len(dedup) + len(info)
