"""Topology Reasoner tests on a small in-memory topology (2 AGG x 2 SPAN/ACC x 3 cells)."""

from __future__ import annotations

import asyncio

import pytest

from agents import topology_reasoner as tr
from agents.deduplicator import deduplicate
from common.models import LLMReview
from simulator import storm_gen
from tests.helpers import START, DirectTopoLookup, dedup, fibre_cut_alarms, raw, small_topology


def _infer(alarms):
    return tr.infer_incidents(alarms, DirectTopoLookup(), batch_id="B-TEST")


def test_fibre_cut_root_is_span_with_full_confidence():
    g = small_topology()
    incs = _infer(fibre_cut_alarms(g, "SPAN-1-0"))
    assert len(incs) == 1
    inc = incs[0]
    assert inc.root_node == "SPAN-1-0" and inc.incident_type == "fibre_cut"
    assert inc.confidence == 1.0 and inc.purity == 1.0 and inc.gaps == []
    assert inc.absorbed_alarm_ids  # AGG LINK_DOWN joined as peer evidence
    assert "AGG-1" in inc.nodes and len(inc.alarm_ids) == 2 + 3 + 3 * 3


def test_power_outage_root_is_acc():
    g = small_topology()
    cells = sorted(g.successors("ACC-0-1"))
    alarms = [dedup("ACC-0-1", "MAINS_FAIL"), dedup("ACC-0-1", "BATTERY_LOW"), dedup("ACC-0-1", "LINK_DOWN", "AGG-0"),
              dedup("AGG-0", "LINK_DOWN", "ACC-0-1")] + [dedup(c, "CELL_DOWN") for c in cells]
    incs = _infer(alarms)
    assert len(incs) == 1
    assert incs[0].root_node == "ACC-0-1" and incs[0].incident_type == "power"
    assert incs[0].confidence == 1.0


def test_equipment_failure_root_is_agg():
    g = small_topology()
    accs = [n for n in g.successors("SPAN-1-0")] + [n for n in g.successors("SPAN-1-1")]
    cells = [c for a in accs for c in g.successors(a)]
    alarms = [dedup("AGG-1", "EQUIPMENT_FAIL")] + [dedup(a, "LOS") for a in accs] + [dedup(c, "CELL_DOWN") for c in cells]
    incs = _infer(alarms)
    assert len(incs) == 1
    assert incs[0].root_node == "AGG-1" and incs[0].incident_type == "equipment" and incs[0].confidence == 1.0


def test_single_cell_root_is_the_cell():
    small_topology()
    incs = _infer([dedup("CELL-0-0-2", "RADIO_FAIL"), dedup("CELL-0-0-2", "CELL_DOWN", count=3)])
    assert len(incs) == 1
    assert incs[0].root_node == "CELL-0-0-2" and incs[0].incident_type == "single_site"
    assert incs[0].confidence == 1.0


def test_fibre_cut_plus_three_noise_cells():
    g = small_topology()
    noise = ["CELL-0-0-1", "CELL-0-1-0", "CELL-1-1-2"]
    incs = _infer(fibre_cut_alarms(g, "SPAN-1-0") + [dedup(c, "CELL_DOWN") for c in noise])
    types = sorted(i.incident_type for i in incs)
    assert types == ["fibre_cut", "single_site", "single_site", "single_site"]
    assert incs[0].root_node == "SPAN-1-0"  # main incident first
    assert sorted(i.root_node for i in incs if i.incident_type == "single_site") == sorted(noise)
    assert all(i.confidence == 1.0 for i in incs)


def test_fibre_cut_with_acc_missing_from_inventory_has_lower_confidence():
    g = small_topology(remove=["ACC-1-0"])
    incs = _infer(fibre_cut_alarms(g, "SPAN-1-0"))
    main = incs[0]
    assert main.root_node == "SPAN-1-0" and main.incident_type == "fibre_cut"
    assert main.confidence < 1.0
    assert "ACC-1-0" in main.gaps
    assert len(incs) == 1  # orphaned cells still linked through the naming convention


def test_unknown_alarmed_node_is_its_own_candidate():
    small_topology(remove=["CELL-0-0-0"])
    incs = _infer([dedup("CELL-0-0-0", "RADIO_FAIL")])
    assert incs[0].root_node == "CELL-0-0-0" and incs[0].purity == 1.0
    assert incs[0].root_known is False and incs[0].confidence == 0.5


def test_lone_uplink_alarm_goes_to_low_confidence():
    small_topology()
    incs = _infer([dedup("ACC-0-0", "LOS")])
    assert incs[0].incident_type == "unknown" and incs[0].confidence < 0.6


def test_info_alarms_never_drive_inference():
    small_topology()
    dd, info = deduplicate([raw("AGG-0", "HIGH_TEMP"), raw("ACC-0-0", "HIGH_BER")])
    assert dd == [] and len(info) == 2
    assert _infer(dd) == []


def test_generated_storms_on_full_topology():
    from simulator import topology_gen
    g, _ = topology_gen.generate(seed=42, gap_rate=0.0)
    for scenario, expected in [("fibre_cut", "fibre_cut"), ("power_outage", "power"),
                               ("equipment_failure", "equipment"), ("single_cell", "single_site")]:
        for seed in range(5):
            alarms, truth = storm_gen.generate_storm(g, scenario, seed=seed, start_ts=START)
            dd, _ = deduplicate(alarms)
            incs = tr.infer_incidents(dd, DirectTopoLookup(), "B")
            main = max(incs, key=lambda i: len(i.alarm_ids))
            assert main.root_node == truth["root_node"], (scenario, seed)
            assert main.incident_type == expected


def test_apply_review_disagreement_forces_triage():
    small_topology()
    inc = _infer([dedup("CELL-0-0-2", "RADIO_FAIL")])[0]
    out = tr.apply_review(inc, LLMReview(agrees=False, incident_type="unknown", summary="Odd.", concerns=["c1"]))
    assert out.needs_triage and out.summary == "Odd." and "c1" in out.concerns
    assert out.confidence == inc.confidence  # numbers untouched


def test_review_skipped_without_llm():
    small_topology()
    inc = _infer([dedup("CELL-0-0-2", "RADIO_FAIL")])
    out = tr.review_incidents(inc)
    assert out[0].llm_agrees is True and out[0].summary == inc[0].summary


def test_async_wrapper_uses_mcp():
    g = small_topology()
    incs = asyncio.run(tr.reason_async(fibre_cut_alarms(g, "SPAN-0-1"), "B-MCP"))
    assert incs[0].root_node == "SPAN-0-1" and incs[0].incident_type == "fibre_cut"


def test_power_outage_at_an_acc_missing_from_inventory():
    g = small_topology(remove=["ACC-0-1"])
    cells = sorted(g.successors("ACC-0-1"))
    alarms = [dedup("ACC-0-1", "MAINS_FAIL"), dedup("ACC-0-1", "BATTERY_LOW"), dedup("ACC-0-1", "LINK_DOWN", "AGG-0"),
              dedup("AGG-0", "LINK_DOWN", "ACC-0-1")] + [dedup(c, "CELL_DOWN") for c in cells]
    incs = _infer(alarms)
    assert len(incs) == 1
    assert incs[0].root_node == "ACC-0-1" and incs[0].incident_type == "power"
    assert incs[0].root_known is False and incs[0].confidence < 1.0


def test_equipment_failure_at_an_agg_missing_from_inventory():
    g = small_topology(remove=["AGG-1"])
    accs = ["ACC-1-0", "ACC-1-1"]
    cells = [c for a in accs for c in g.successors(a)]
    incs = _infer([dedup("AGG-1", "EQUIPMENT_FAIL")] + [dedup(a, "LOS") for a in accs]
                  + [dedup(c, "CELL_DOWN") for c in cells])
    assert len(incs) == 1 and incs[0].root_node == "AGG-1" and incs[0].incident_type == "equipment"


@pytest.mark.parametrize("missing", ["AGG-1", "SPAN-1-0"])
def test_fibre_cut_with_upstream_gaps_still_finds_a_root(missing):
    g = small_topology(remove=[missing])
    incs = _infer(fibre_cut_alarms(g, "SPAN-1-0"))
    main = incs[0]
    assert main.confidence < 1.0
    assert main.gaps


def test_get_llm_is_the_single_provider_factory(monkeypatch):
    """Provider lives only in common/llm.py; no API call is made here."""
    import config
    from common import llm
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "test-key-not-real")
    model = llm.get_llm()
    assert type(model).__name__ == "ChatGoogleGenerativeAI"
    assert model.model.endswith(config.MODEL)
    assert llm.get_structured_llm(LLMReview) is not None
    monkeypatch.setattr(config, "USE_LLM", False)
    assert llm.llm_available() is False


def test_no_module_outside_common_llm_imports_a_provider():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    offenders = [str(p.relative_to(root)) for p in root.rglob("*.py")
                 if "tests" not in p.parts and p.name != "llm.py"
                 and not {".venv", "venv", "env", "site-packages", "node_modules"} & set(p.relative_to(root).parts)
                 and any(s in p.read_text() for s in ("langchain_google_genai", "langchain_anthropic", "langchain_openai"))]
    assert offenders == []


def test_lost_agg_alarm_is_flagged_as_possible_common_cause():
    """Equipment failure whose EQUIPMENT_FAIL (and some LOS) never arrived looks like several
    fibre cuts under one AGG; they must be flagged for triage with the AGG named."""
    g = small_topology()
    alarms = []
    for acc in ("ACC-1-0", "ACC-1-1"):
        alarms += [dedup(acc, "LOS")] + [dedup(c, "CELL_DOWN") for c in g.successors(acc)]
    alarms = [a for a in alarms if a.node_id != "CELL-1-1-2"]  # one more lost alarm -> AGG purity < 0.8
    incs = _infer(alarms)
    multi = [i for i in incs if i.incident_type != "single_site"]
    assert len(multi) == 2
    assert all(i.needs_triage for i in multi)
    assert all("possible common upstream cause at AGG-1" in i.triage_flags for i in multi)
    from graph.incident_graph import choose_route
    assert all(choose_route(i) == "triage" for i in multi)


def test_two_fibre_cuts_on_different_aggs_are_not_flagged():
    g = small_topology()
    incs = _infer(fibre_cut_alarms(g, "SPAN-0-0") + fibre_cut_alarms(g, "SPAN-1-1"))
    assert sorted(i.root_node for i in incs) == ["SPAN-0-0", "SPAN-1-1"]
    assert not any(i.needs_triage for i in incs)


def test_power_outage_with_lost_cell_alarms_stays_one_incident():
    """2 of 5 cell alarms lost: ACC purity 4/6 < 0.8, but it still clearly explains the storm."""
    g = small_topology()
    big = topology_gen_full()
    cells = sorted(big.successors("ACC-2-1"))[:3]  # 2 of 5 cells silent
    alarms = [dedup("ACC-2-1", "MAINS_FAIL"), dedup("ACC-2-1", "LINK_DOWN", "AGG-2"),
              dedup("AGG-2", "LINK_DOWN", "ACC-2-1")] + [dedup(c, "CELL_DOWN") for c in cells]
    incs = _infer(alarms)
    assert len(incs) == 1
    inc = incs[0]
    assert inc.root_node == "ACC-2-1" and inc.incident_type == "power"
    assert inc.purity == round(4 / 6, 4) and inc.confidence < 0.7
    assert any("stayed silent" in c for c in inc.concerns)


def test_equipment_failure_with_lost_alarms_is_not_fragmented():
    big = topology_gen_full()
    accs = sorted(n for n in big.successors("SPAN-4-0")) + sorted(big.successors("SPAN-4-1")) \
        + sorted(big.successors("SPAN-4-2")) + sorted(big.successors("SPAN-4-3"))
    cells = [c for a in accs for c in sorted(big.successors(a))]
    lost = {accs[1], accs[3], cells[0], cells[6], cells[12], cells[19], cells[13]}  # 7 of 25 keys lost
    alarms = [dedup("AGG-4", "EQUIPMENT_FAIL")] + [dedup(n, "LOS") for n in accs if n not in lost] \
        + [dedup(c, "CELL_DOWN") for c in cells if c not in lost]
    incs = _infer(alarms)
    assert len(incs) == 1 and incs[0].root_node == "AGG-4" and incs[0].incident_type == "equipment"
    assert 0.6 <= incs[0].purity < 0.8


def test_sibling_single_cells_are_flagged():
    small_topology()
    incs = _infer([dedup("CELL-0-0-0", "CELL_DOWN"), dedup("CELL-0-0-1", "CELL_DOWN")])
    assert len(incs) == 2 and all(i.incident_type == "single_site" for i in incs)
    assert all("possible common upstream cause at ACC-0-0" in i.triage_flags for i in incs)


def topology_gen_full():
    from simulator import topology_gen
    g, _ = topology_gen.generate(seed=42, gap_rate=0.0)
    return g
