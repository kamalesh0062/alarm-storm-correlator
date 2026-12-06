from __future__ import annotations

import config
from scripts.run_eval import run_evaluation


def test_eval_n6_gap0_accuracy_and_no_duplicates(tmp_path):
    before = config.DATA_DIR
    res = run_evaluation(n=6, seed=42, gap_rates=[0.0], out_dir=tmp_path / "eval")
    s = res["summary"].iloc[0]
    assert s["root_accuracy"] >= 0.9
    assert s["duplicate_tickets"] == 0
    assert s["wrong_not_triaged"] == 0
    assert (tmp_path / "eval" / "report.md").exists() and (tmp_path / "eval" / "results.csv").exists()
    assert len(res["results"]) == 6
    assert config.DATA_DIR == before  # configuration restored
