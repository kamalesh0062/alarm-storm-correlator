#!/usr/bin/env bash
# One-command demo: fresh data, one fibre-cut storm with 2 noise alarms, correlate it, open the dashboard.
set -euo pipefail
cd "$(dirname "$0")/.."

# 10% missed alarms: like a real storm, not every device reports, so confidence is not always 100%
python -m scripts.generate_data --seed 42 --scenarios 1 --types fibre_cut --noise 2 --alarm-loss 0.1   # resets data/
python -m scripts.run_worker --once
echo
echo "Dashboard: http://localhost:8501  (first start: create the administrator, then Pending approvals -> Approve)"
exec streamlit run ui/app.py
