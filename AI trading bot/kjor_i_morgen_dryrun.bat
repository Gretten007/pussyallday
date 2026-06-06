@echo off
setlocal

cd /d "%~dp0"

set "PYTHON_EXE=%~dp0..\..\.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

echo Stopper eventuelle gamle supervisor-prosesser ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*supervisor.py*' -and $_.CommandLine -like '*AI trading bot*' } | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {} }"

if exist "%~dp0supervisor.lock" del /f /q "%~dp0supervisor.lock" >nul 2>&1

echo Starter GridGrim dashboard pa http://localhost:8080 ...
start "GridGrim Dashboard" /D "%~dp0" cmd /k ""%PYTHON_EXE%" dashboard_server.py"

echo Starter dry-run bot for BTCUSDT med 6%% risk og 3-10x leverage (optimalisert for $100) ...
start "GridGrim Dry Run Bot BTC" /D "%~dp0" cmd /k ""%PYTHON_EXE%" supervisor.py --symbol BTCUSDT --risk-pct 0.06"

echo Apner dashboard i nettleseren ...
start "" "http://localhost:8080"

echo Ferdig. Lukk dette vinduet nar de to andre terminalene er oppe.
endlocal