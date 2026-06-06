param(
    [string]$Symbol = "HYPEUSDT",
    [double]$RiskPct = 0.06,
    [double]$PaperStart = 200,
    [bool]$CarryPaperState = $true,
    [switch]$Live,
    [switch]$EnsureDashboard
)

$implementationPath = Join-Path $PSScriptRoot "start_runtime_single_impl.ps1"
if (-not (Test-Path $implementationPath)) {
    throw "Fant ikke implementasjonsscript: $implementationPath"
}

& $implementationPath @PSBoundParameters
