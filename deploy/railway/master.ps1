# Flip an existing Railway service into the farm MASTER (panel + bots + gateway).
#
#   .\deploy\railway\master.ps1 -Service farm-worker-3 -VolumeId <volume-id>
#   .\deploy\railway\master.ps1 -Service master -VolumeId <volume-id> -PublicDomain https://master-production-xxxx.up.railway.app
#
# Why a volume is required: .dockerignore keeps storage/accounts.json,
# customers.json, inventory.json and nodes.json out of the image, so the
# master's state only exists on the mounted volume. Without one, every redeploy
# comes back empty.
#
# Prereqs:
#   * the service exists and has the volume mounted at /data
#   * $env:RAILWAY_TOKEN holds a token that can read/write the service
#     (the project token in rw_project_token.txt is enough for vars + deploy)
param(
    [Parameter(Mandatory = $true)][string]$Service,
    [Parameter(Mandatory = $true)][string]$VolumeId,
    [string]$PublicDomain = "",
    [int]$Threads = 0,
    [string]$SolverUrl = "http://solver.railway.internal:6767",
    [switch]$SkipDeploy
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $root

if (-not $env:RAILWAY_TOKEN) {
    $env:RAILWAY_TOKEN = (Get-Content (Join-Path $root "rw_project_token.txt") -Raw).Trim()
}

# The panel's node-sync token is the admin password, so every worker must send
# the same MASTER_TOKEN. Read it from config.yaml (no YAML module required).
$adminPass = (Select-String -Path "config.yaml" -Pattern '^\s*admin_pass:\s*(.+)$').Matches[0].Groups[1].Value.Trim()

$domainLabel = "(unset)"
if ($PublicDomain) { $domainLabel = $PublicDomain }
Write-Host "[master] service           : $Service"
Write-Host "[master] volume            : $VolumeId"
Write-Host "[master] public domain     : $domainLabel"
Write-Host "[master] solver            : $SolverUrl"
Write-Host "[master] farm threads      : $Threads (0 = base only, no mining on the master)"

# 1. Seed the volume with the live state before the first boot. The entrypoint
#    only copies proxy/base seeds, and only when a file is missing, so accounts,
#    customers, inventory and nodes must be uploaded explicitly.
$stage = Join-Path $env:TEMP ("master-seed-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Force -Path $stage | Out-Null
$seed = @(
    "accounts.json", "customers.json", "inventory.json", "nodes.json", "retail_users.json",
    "extracted_proxies.txt", "proxies.txt", "proxies_floppydata_backup.txt",
    "base_accounts.txt", "dead_bases.txt", "dead_proxies.txt", "working_proxies.txt",
    "upstreams.db"
)
foreach ($f in $seed) {
    $p = Join-Path "storage" $f
    if (Test-Path $p) { Copy-Item $p (Join-Path $stage $f) -Force }
}
Write-Host "[master] staging $(Get-ChildItem $stage | Measure-Object).Count files -> volume:/storage"
railway volume files upload $stage "/storage" --volume $VolumeId --overwrite --json | Out-Null
if ($LASTEXITCODE -ne 0) { throw "volume upload failed (does the volume exist and is it attached to $Service?)" }

# 2. Variables. Telegram/email/solver knobs come from config.yaml inside the
#    image; these are the ones that only make sense in the cloud.
$vars = @(
    "RUN_MODE=all",
    "THREADS=$Threads",
    "AUTO_FARM_ON_BOOT=false",
    "SOLVER_URL=$SolverUrl",
    "MASTER_TOKEN=$adminPass"
)
if ($PublicDomain) { $vars += "PANEL_PUBLIC_URL=$($PublicDomain.TrimEnd('/'))" }
railway variable set --service $Service --skip-deploys @vars | Out-Null
if ($LASTEXITCODE -ne 0) { throw "setting variables failed" }

if ($SkipDeploy) {
    Write-Host "[master] variables set; skipping deploy (-SkipDeploy)"
    return
}

# 3. Deploy the repo image with RUN_MODE=all (panel + gateway + Telegram bots).
railway up . --path-as-root --service $Service -d -y | Out-Null
if ($LASTEXITCODE -ne 0) { throw "railway up failed" }

# 4. Wait for the deployment to go SUCCESS, then probe /healthz.
$deadline = (Get-Date).AddMinutes(12)
$status = ""
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 20
    $j = railway deployment list --service $Service --json 2>$null | Out-String | ConvertFrom-Json
    $status = $j[0].status
    Write-Host "[master] deploy status: $status"
    if ($status -in @("SUCCESS", "FAILED", "CRASHED")) { break }
}
if ($status -ne "SUCCESS") { throw "deployment finished as $status" }

if ($PublicDomain) {
    $url = "$($PublicDomain.TrimEnd('/'))/healthz"
    for ($i = 0; $i -lt 10; $i++) {
        try {
            $r = Invoke-WebRequest -Uri $url -TimeoutSec 20 -UseBasicParsing
            Write-Host "[master] $url -> $($r.StatusCode) $($r.Content)"
            break
        } catch {
            Write-Host "[master] healthz not ready yet ($i): $($_.Exception.Message)"
            Start-Sleep -Seconds 15
        }
    }
}
Write-Host "[master] done. Repoint workers with deploy\railway\repoint-workers.ps1"
