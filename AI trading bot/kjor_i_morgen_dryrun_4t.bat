@echo off
setlocal

cd /d "%~dp0"

set "PYTHON_EXE=%~dp0..\..\.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

echo Stopper eventuelle gamle supervisor-prosesser ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*supervisor.py*' -and $_.CommandLine -like '*AI trading bot*' } | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {} }"

if exist "%~dp0supervisor.lock" del /f /q "%~dp0supervisor.lock" >nul 2>&1

echo Setter 4t-profilerte intervaller for denne kjoringen ...
set "MARKET_INTERVAL_MIN=240"
set "BTC_TREND_INTERVAL_MIN=240"
set "INDICATOR_INTERVAL_MIN=240"
set "CROSS_INTERVAL_MIN=240"

echo Starter GridGrim dashboard pa http://localhost:8080 ...
start "GridGrim Dashboard" /D "%~dp0" cmd /k ""%PYTHON_EXE%" dashboard_server.py"

echo Starter dry-run bot for BTCUSDT i 4t-modus ...
start "GridGrim Dry Run Bot BTC 4t" /D "%~dp0" cmd /k ""%PYTHON_EXE%" supervisor.py --symbol BTCUSDT --risk-pct 0.06"

echo Apner dashboard i nettleseren ...
start "" "http://localhost:8080"

echo Ferdig. Kjoring bruker 4t-intervaller for market/indicator/cross.
endlocal
