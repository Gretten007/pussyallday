@echo off
setlocal
set SCRIPT_DIR=%~dp0
powershell -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%start_runtime_single.ps1" -Symbol HYPEUSDT -RiskPct 0.06 -EnsureDashboard
endlocal
