param(
    [string]$Symbol = "HYPEUSDT",
    [double]$RiskPct = 0.06,
    [switch]$EnsureDashboard,
    [int]$StabilitySeconds = 12
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $projectRoot "..\..\.venv\Scripts\python.exe"
$pythonExe = [System.IO.Path]::GetFullPath($pythonExe)

if (-not (Test-Path $pythonExe)) {
    throw "Fant ikke python-miljo: $pythonExe"
}

Set-Location $projectRoot
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

function Get-Supervisors {
    Get-WmiObject Win32_Process -ErrorAction SilentlyContinue |
        Where-Object {
            $_.Name -eq "python.exe" -and
            $_.CommandLine -match "supervisor\.py" -and
            $_.CommandLine -match [Regex]::Escape($Symbol) -and
            ($_.ExecutablePath -ne $pythonExe)
        }
}

function Get-LockPath {
    Join-Path $projectRoot ("supervisor_{0}.lock" -f $Symbol.ToUpper())
}

function Get-LockPid {
    $lockPath = Get-LockPath
    if (-not (Test-Path $lockPath)) {
        return 0
    }
    try {
        $raw = Get-Content $lockPath -ErrorAction Stop | Select-Object -First 1
        $pidVal = [int]$raw
        if (Get-Process -Id $pidVal -ErrorAction SilentlyContinue) {
            return $pidVal
        }
    } catch {
    }
    try {
        Remove-Item $lockPath -Force -ErrorAction SilentlyContinue
    } catch {
    }
    return 0
}

function Ensure-OneSupervisor {
    $procs = @(Get-Supervisors)
    if ($procs.Count -le 1) {
        return $procs
    }

    $lockPid = Get-LockPid
    $keep = $null

    if ($lockPid -gt 0) {
        $keep = $procs | Where-Object { $_.ProcessId -eq $lockPid } | Select-Object -First 1
    }

    if (-not $keep) {
        # Fallback: behold eldste prosess.
        $keep = $procs | Sort-Object ProcessId | Select-Object -First 1
    }

    $drop = @($procs | Where-Object { $_.ProcessId -ne $keep.ProcessId })
    Write-Warning ("Fant {0} supervisor-instanser. Beholder PID {1} og stopper resten." -f $procs.Count, $keep.ProcessId)
    foreach ($p in $drop) {
        try {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
        } catch {
            Write-Warning ("Kunne ikke stoppe PID {0}: {1}" -f $p.ProcessId, $_.Exception.Message)
        }
    }

    return @($keep)
}

function Wait-Stable {
    param(
        [int]$Seconds = 12
    )

    for ($i = 0; $i -lt $Seconds; $i++) {
        Start-Sleep -Seconds 1
        $alive = @(Ensure-OneSupervisor)
        if ($alive.Count -eq 0) {
            return $null
        }
    }

    return @(Ensure-OneSupervisor)
}

if ($EnsureDashboard) {
    $dashboardRunning = Get-WmiObject Win32_Process -ErrorAction SilentlyContinue |
        Where-Object {
            $_.Name -eq "python.exe" -and $_.CommandLine -match "dashboard_server\.py"
        } |
        Select-Object -First 1

    if (-not $dashboardRunning) {
        Start-Process -FilePath $pythonExe -ArgumentList @("dashboard_server.py") -WorkingDirectory $projectRoot | Out-Null
        Write-Host "Dashboard startet." -ForegroundColor Cyan
    }
}

$runtimeLogDir = Join-Path $projectRoot "logs\runtime"
if (-not (Test-Path $runtimeLogDir)) {
    New-Item -Path $runtimeLogDir -ItemType Directory -Force | Out-Null
}

# 1) Først: rydd eksisterende dubletter.
$existing = @(Ensure-OneSupervisor)

# 2) Hvis ingen kjører: start ny supervisor.
if ($existing.Count -eq 0) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $outLog = Join-Path $runtimeLogDir "supervisor_${Symbol}_${stamp}.out.log"
    $errLog = Join-Path $runtimeLogDir "supervisor_${Symbol}_${stamp}.err.log"

    $started = Start-Process -FilePath $pythonExe -ArgumentList @("-X", "utf8", "-u", ".\supervisor.py", "--symbol", $Symbol, "--risk-pct", "$RiskPct") -WorkingDirectory $projectRoot -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
    Start-Sleep -Milliseconds 1500

    if (-not (Get-Process -Id $started.Id -ErrorAction SilentlyContinue)) {
        throw "Supervisor døde rett etter oppstart. Se: $outLog | $errLog"
    }

    $stable = @(Wait-Stable -Seconds $StabilitySeconds)
    if ($stable.Count -eq 0) {
        throw "Supervisor holdt ikke stabilitetsvinduet. Se: $outLog | $errLog"
    }

    Write-Host ("Runtime OK: supervisor {0} PID={1}" -f $Symbol, $stable[0].ProcessId) -ForegroundColor Green
    Write-Host ("Runtime logger: {0} | {1}" -f $outLog, $errLog) -ForegroundColor DarkGray
    exit 0
}

# 3) Hvis allerede en kjører: verifiser stabilitet, så ferdig.
$existingWindow = [Math]::Max(4, [Math]::Min(8, $StabilitySeconds))
$stableExisting = @(Wait-Stable -Seconds $existingWindow)
if ($stableExisting.Count -eq 0) {
    throw "Eksisterende supervisor ble ikke stabil etter opprydding."
}

Write-Host ("Runtime OK (eksisterende): supervisor {0} PID={1}" -f $Symbol, $stableExisting[0].ProcessId) -ForegroundColor Green
exit 0
