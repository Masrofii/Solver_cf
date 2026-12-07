# Point the Railway farmers at the Railway master and redeploy each one.
#
#   .\deploy\railway\repoint-workers.ps1 -MasterUrl http://master.railway.internal:8080
#   .\deploy\railway\repoint-workers.ps1 -MasterUrl https://master-production-xxxx.up.railway.app -Services farm-worker,farm-worker-2
#
# Private networking (http://<service>.railway.internal:<PORT>) is preferred: no
# public hop, no auth on the wire, and it keeps working if the public domain is
# regenerated. Use the public https URL only for workers outside Railway (the PC).
param(
    [Parameter(Mandatory = $true)][string]$MasterUrl,
    [string[]]$Services = @("farm-worker", "farm-worker-2", "farm-worker-3"),
    [switch]$SkipDeploy
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $root

if (-not $env:RAILWAY_TOKEN) {
    $env:RAILWAY_TOKEN = (Get-Content (Join-Path $root "rw_project_token.txt") -Raw).Trim()
}

$master = $MasterUrl.TrimEnd('/')
foreach ($svc in $Services) {
    Write-Host "[workers] $svc -> $master"
    # --skip-deploys: a variable-only change would rebuild through Railpack in
    # some services; the explicit `railway up` below keeps the Dockerfile path.
    railway variable set --service $svc --skip-deploys "MASTER_URL=$master" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "failed to set MASTER_URL on $svc" }
    if ($SkipDeploy) { continue }
    railway up . --path-as-root --service $svc -d -y | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "railway up failed for $svc" }
}

if (-not $SkipDeploy) {
    Write-Host "[workers] waiting for deployments..."
    Start-Sleep -Seconds 180
    foreach ($svc in $Services) {
        $j = railway deployment list --service $svc --json 2>$null | Out-String | ConvertFrom-Json
        Write-Host ("[workers] {0}: {1}" -f $svc, $j[0].status)
        railway logs --service $svc --lines 40 2>$null |
            Select-String -Pattern "\[WORKER\] Master:|Telemetry sync failed|Solver health" |
            Select-Object -Last 3
    }
}
