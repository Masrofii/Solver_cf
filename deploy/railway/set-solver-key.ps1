# Give every Railway farmer the shared secret the solver now requires.
#
#   .\deploy\railway\set-solver-key.ps1
#   .\deploy\railway\set-solver-key.ps1 -Services farm-worker
#
# The key lives in storage\solver_api_key.txt and must match SOLVER_API_KEY on
# the solver service. Variables are set with --skip-deploys and each service is
# redeployed with `railway up` so it keeps building from the Dockerfile instead
# of switching to Railpack.
#
# Keep this file ASCII-only: Windows PowerShell 5.1 misparses UTF-8 punctuation
# (em dashes, ellipses) in .ps1 files that lack a BOM.
param(
    [string[]]$Services = @("farm-worker", "farm-worker-2", "farm-worker-3"),
    [string]$KeyFile = "storage\solver_api_key.txt",
    [string]$SolverUrl = "http://solver.railway.internal:6767",
    [switch]$SkipDeploy
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $root

if (-not $env:RAILWAY_TOKEN) {
    $env:RAILWAY_TOKEN = (Get-Content (Join-Path $root "rw_project_token.txt") -Raw).Trim()
}
# The desktop app exports a local http(s)_proxy that the Railway CLI honours and
# which breaks its QUIC/TCP fallback; force direct connections for the CLI.
$env:NO_PROXY = "*"
$env:no_proxy = "*"

if (-not (Test-Path $KeyFile)) { throw "missing $KeyFile - copy the solver's SOLVER_API_KEY here first" }
$key = (Get-Content $KeyFile -Raw).Trim()
if (-not $key) { throw "$KeyFile is empty" }

foreach ($svc in $Services) {
    Write-Host "[solver] $svc <- $SolverUrl (key $($key.Substring(0, 6))...)"
    railway variable set --service $svc --skip-deploys "SOLVER_API_KEY=$key" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "failed to set SOLVER_API_KEY on $svc" }
    railway variable set --service $svc --skip-deploys "SOLVER_URL=$SolverUrl" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "failed to set SOLVER_URL on $svc" }
    if ($SkipDeploy) { continue }
    railway up . --path-as-root --service $svc -d -y | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "railway up failed for $svc" }
}

if (-not $SkipDeploy) {
    Write-Host "[solver] waiting for deployments..."
    Start-Sleep -Seconds 180
    foreach ($svc in $Services) {
        $j = railway deployment list --service $svc --json 2>$null | Out-String | ConvertFrom-Json
        Write-Host ("[solver] {0}: {1}" -f $svc, $j[0].status)
    }
}
