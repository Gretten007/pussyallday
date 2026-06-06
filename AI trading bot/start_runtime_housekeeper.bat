@echo off
setlocal
set "ROOT=%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%start_runtime_housekeeper.ps1" -Symbol HYPEUSDT -RiskPct 0.06 -EnsureDashboard
endlocal
