param(
    [string]$Symbol = "HYPEUSDT",
    [double]$RiskPct = 0.06,
    [double]$PaperStart = 200,
    [bool]$CarryPaperState = $true,
    [switch]$Live,
    [switch]$EnsureDashboard
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $projectRoot "..\..\.venv\Scripts\python.exe"
$pythonExe = [System.IO.Path]::GetFullPath($pythonExe)

if (-not (Test-Path $pythonExe)) {
    throw "Fant ikke python-miljo: $pythonExe"
}

Set-Location $projectRoot

$supervisorProcs = Get-WmiObject Win32_Process -ErrorAction SilentlyContinue |
    Where-Object {
        $_.Name -eq "python.exe" -and
        $_.CommandLine -match "supervisor\.py" -and
        $_.CommandLine -match [Regex]::Escape($Symbol)
    }

foreach ($proc in $supervisorProcs) {
    try {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop
    } catch {
        Write-Warning "Klarte ikke stoppe PID $($proc.ProcessId): $($_.Exception.Message)"
    }
}

$lockPath = Join-Path $projectRoot ("supervisor_{0}.lock" -f $Symbol.ToUpper())
$remainingAfterStop = Get-WmiObject Win32_Process -ErrorAction SilentlyContinue |
    Where-Object {
        $_.Name -eq "python.exe" -and
        $_.CommandLine -match "supervisor\.py" -and
        $_.CommandLine -match [Regex]::Escape($Symbol)
    } |
    Select-Object -First 1

if (-not $remainingAfterStop -and (Test-Path $lockPath)) {
    Remove-Item $lockPath -Force -ErrorAction SilentlyContinue
}

if ($EnsureDashboard) {
    $dashboardRunning = Get-WmiObject Win32_Process -ErrorAction SilentlyContinue |
        Where-Object {
            $_.Name -eq "python.exe" -and $_.CommandLine -match "dashboard_server\.py"
        } |
        Select-Object -First 1

    if (-not $dashboardRunning) {
        Start-Process -FilePath $pythonExe -ArgumentList @("dashboard_server.py") -WorkingDirectory $projectRoot
        Write-Host "Dashboard startet." -ForegroundColor Cyan
    }
}

$runtimeLogDir = Join-Path $projectRoot "logs\runtime"
if (-not (Test-Path $runtimeLogDir)) {
    New-Item -Path $runtimeLogDir -ItemType Directory -Force | Out-Null
}

$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$outLog = Join-Path $runtimeLogDir "supervisor_${Symbol}_${stamp}.out.log"
$errLog = Join-Path $runtimeLogDir "supervisor_${Symbol}_${stamp}.err.log"

function Get-ActiveSupervisorProcesses {
    Get-WmiObject Win32_Process -ErrorAction SilentlyContinue |
        Where-Object {
            $_.Name -eq "python.exe" -and
            $_.CommandLine -match "supervisor\.py" -and
            $_.CommandLine -match [Regex]::Escape($Symbol) -and
            ($_.ExecutablePath -eq $pythonExe)
        }
}

function Update-SingleSupervisorProcessList {
    param([int]$KeepPid)

    $all = @(Get-ActiveSupervisorProcesses)
    if ($all.Count -le 1) {
        return $all
    }

    if ($KeepPid -gt 0) {
        $preferred = @($all | Where-Object { $_.ProcessId -eq $KeepPid })
        if ($preferred.Count -gt 0) {
            $keep = $preferred[0]
            $drop = @($all | Where-Object { $_.ProcessId -ne $KeepPid })
            Write-Warning "Fant $($all.Count) supervisor-instanser. Beholder PID $KeepPid og stopper resten."
            foreach ($proc in $drop) {
                try {
                    Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop
                } catch {
                    Write-Warning "Kunne ikke stoppe ekstra PID $($proc.ProcessId): $($_.Exception.Message)"
                }
            }
            return @($keep)
        }
    }

    Write-Warning "Fant $($all.Count) supervisor-instanser etter oppstart. Rydder til en instans."
    $sorted = $all | Sort-Object ProcessId
    $keep = $sorted | Select-Object -First 1
    $drop = $sorted | Select-Object -Skip 1
    foreach ($proc in $drop) {
        try {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop
        } catch {
            Write-Warning "Kunne ikke stoppe ekstra PID $($proc.ProcessId): $($_.Exception.Message)"
        }
    }
    return @($keep)
}

function Wait-SupervisorStableState {
    param(
        [int]$TargetProcessId,
        [int]$WindowSeconds = 12,
        [int]$StepMs = 1000
    )

    $ticks = [Math]::Max(1, [int]([Math]::Ceiling(($WindowSeconds * 1000.0) / $StepMs)))
    for ($i = 0; $i -lt $ticks; $i++) {
        Start-Sleep -Milliseconds $StepMs
        if (-not (Get-Process -Id $TargetProcessId -ErrorAction SilentlyContinue)) {
            return $null
        }
        $alive = @(Update-SingleSupervisorProcessList -KeepPid $TargetProcessId)
        if (-not $alive -or $alive.Count -eq 0) {
            return $null
        }
    }
    return @(Update-SingleSupervisorProcessList -KeepPid $TargetProcessId)
}

function Start-SupervisorRuntime {
    param([string]$OutLogPath, [string]$ErrLogPath)

    $env:PYTHONUTF8 = "1"
    $env:PYTHONIOENCODING = "utf-8"
    $launchList = @(
        "-X",
        "utf8",
        "-u",
        ".\supervisor.py",
        "--symbol",
        $Symbol,
        "--risk-pct",
        "$RiskPct"
    )
    if ($Live) {
        $launchList += "--live"
    } else {
        $launchList += @("--paper-start", "$PaperStart")
        if ($CarryPaperState) {
            $launchList += "--carry-paper-state"
        }
    }
    Start-Process -FilePath $pythonExe -ArgumentList $launchList -WorkingDirectory $projectRoot -RedirectStandardOutput $OutLogPath -RedirectStandardError $ErrLogPath -PassThru
}

function Get-SupervisorRuntimePid {
    param(
        [int]$LauncherPid,
        [int]$TimeoutMs = 4000
    )

    $deadline = (Get-Date).AddMilliseconds($TimeoutMs)
    while ((Get-Date) -lt $deadline) {
        $child = Get-WmiObject Win32_Process -ErrorAction SilentlyContinue |
            Where-Object {
                $_.ParentProcessId -eq $LauncherPid -and
                $_.Name -eq "python.exe" -and
                $_.CommandLine -match "supervisor\.py" -and
                $_.CommandLine -match [Regex]::Escape($Symbol) -and
                ($_.ExecutablePath -eq $pythonExe)
            } |
            Select-Object -First 1

        if ($child) {
            return [int]$child.ProcessId
        }

        Start-Sleep -Milliseconds 200
    }

    return $LauncherPid
}

$started = Start-SupervisorRuntime -OutLogPath $outLog -ErrLogPath $errLog
Start-Sleep -Milliseconds 1200
$targetPid = Get-SupervisorRuntimePid -LauncherPid $started.Id

if (-not (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) {
    Write-Warning "Supervisor dode kort etter oppstart. Prover en restart..."
    $retryStamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $outLog = Join-Path $runtimeLogDir "supervisor_${Symbol}_${retryStamp}.out.log"
    $errLog = Join-Path $runtimeLogDir "supervisor_${Symbol}_${retryStamp}.err.log"
    $started = Start-SupervisorRuntime -OutLogPath $outLog -ErrLogPath $errLog
    Start-Sleep -Milliseconds 1200
    $targetPid = Get-SupervisorRuntimePid -LauncherPid $started.Id
    if (-not (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) {
        throw "Supervisor krasjer/stopper rett etter oppstart for $Symbol"
    }
}

$stillAlive = @(Wait-SupervisorStableState -TargetProcessId $targetPid -WindowSeconds 12 -StepMs 1000)
if (-not $stillAlive -or $stillAlive.Count -eq 0) {
    throw "Supervisor stoppet innen stabilitetsvinduet for $Symbol. Se logger: $outLog | $errLog"
}

$active = @($stillAlive | Sort-Object ProcessId)
Write-Host "Runtime OK: supervisor $Symbol PID=$($active[0].ProcessId)" -ForegroundColor Green
Write-Host "Runtime logger: $outLog | $errLog" -ForegroundColor DarkGray
