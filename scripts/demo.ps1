# One-command demo (Windows PowerShell): fresh data, one fibre-cut storm with 2 noise alarms,
# correlate it, open the dashboard.
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

# 10% missed alarms: like a real storm, not every device reports, so confidence is not always 100%
python -m scripts.generate_data --seed 42 --scenarios 1 --types fibre_cut --noise 2 --alarm-loss 0.1   # resets data/
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
python -m scripts.run_worker --once
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host ""
Write-Host "Dashboard: http://localhost:8501  (first start: create the administrator, then Pending approvals -> Approve)"
streamlit run ui/app.py
