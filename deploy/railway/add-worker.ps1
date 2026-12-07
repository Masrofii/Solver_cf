# Adds another Railway farmer (worker service) to the gologin-farm project.
#
#   .\deploy\railway\add-worker.ps1 -Name farm-worker-4 -Threads 3
#   .\deploy\railway\add-worker.ps1 -Name farm-worker-4 -Threads 3 -New
#
# Requires:
#   * RAILWAY_WKSP_TOKEN   workspace token (creates services, applies policy)
#   * rw_project_token.txt project token (deploys the image)
#
# Existing services are reused (`-New` forces creation). The image is built
# from the repo root, so run this from the repo root.

param(
    [Parameter(Mandatory = $true)][string]$Name,
    [int]$Threads = 1,
    [switch]$New,
    [string]$ProjectId = "dbab2c4b-45fb-46d3-a695-313061482298",
    [string]$EnvironmentId = "a095abb2-dd84-4efa-b9b9-781f09184037",
    [string]$SolverUrl = "http://solver.railway.internal:6767"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

$GraphQL = "https://backboard.railway.com/graphql/v2"

function Invoke-Gql([string]$Query, [hashtable]$Variables = @{}) {
    $token = $env:RAILWAY_WKSP_TOKEN
    if (-not $token) { throw "RAILWAY_WKSP_TOKEN is not set (workspace token)." }
    $body = @{ query = $Query; variables = $Variables } | ConvertTo-Json -Depth 8
    $resp = Invoke-RestMethod -Uri $GraphQL -Method POST -TimeoutSec 60 `
        -Headers @{ Authorization = "Bearer $token" } `
        -ContentType "application/json" -Body $body
    if ($resp.errors) { throw ($resp.errors | ForEach-Object { $_.message }) -join "; " }
    return $resp.data
}

# ── service id (create when missing) ────────────────────────────────────────
$existing = Invoke-Gql 'query($id: String!) { project(id: $id) { services { edges { node { id name } } } } }' @{ id = $ProjectId }
$services = @{}
foreach ($edge in $existing.project.services.edges) { $services[$edge.node.name] = $edge.node.id }

if ($services.ContainsKey($Name) -and -not $New) {
    $serviceId = $services[$Name]
    Write-Host "[reuse] $Name -> $serviceId"
} else {
    $finalName = $Name
    if ($services.ContainsKey($Name)) {
        $finalName = "$Name-" + (Get-Random -Maximum 9999)
        Write-Host "[note] $Name exists; creating $finalName instead"
    }
    $created = Invoke-Gql 'mutation($input: ServiceCreateInput!) { serviceCreate(input: $input) { id name } }' `
        @{ input = @{ projectId = $ProjectId; name = $finalName } }
    $serviceId = $created.serviceCreate.id
    $Name = $created.serviceCreate.name
    Write-Host "[create] $Name -> $serviceId"
}

# ── restart policy: survive OOM ─────────────────────────────────────────────
$null = Invoke-Gql 'mutation($serviceId: String!, $environmentId: String!, $input: ServiceInstanceUpdateInput!) { serviceInstanceUpdate(serviceId: $serviceId, environmentId: $environmentId, input: $input) }' `
    @{ serviceId = $serviceId; environmentId = $EnvironmentId; input = @{ restartPolicyType = "ALWAYS"; numReplicas = 1 } }
Write-Host "[policy] restart=ALWAYS replicas=1"

# ── variables ───────────────────────────────────────────────────────────────
$projectTokenFile = Join-Path $Root "rw_project_token.txt"
if (-not (Test-Path $projectTokenFile)) { throw "rw_project_token.txt is missing (project token for deploys)." }
$env:RAILWAY_TOKEN = (Get-Content $projectTokenFile -Raw).Trim()

$masterUrl = if (Test-Path (Join-Path $Root "storage\tunnel_url.txt")) {
    (Get-Content (Join-Path $Root "storage\tunnel_url.txt") -Raw).Trim()
} else {
    throw "storage\tunnel_url.txt is missing - start the tunnel first."
}
$adminPass = ((Get-Content (Join-Path $Root "config.yaml") -Raw) -split "`n" |
    Select-String -Pattern "^\s*admin_pass:" | Select-Object -First 1) -replace "^\s*admin_pass:\s*", ""
$adminPass = $adminPass.Trim()

$vars = @(
    "RUN_MODE=worker $Threads",
    "MASTER_URL=$masterUrl",
    "MASTER_TOKEN=$adminPass",
    "MASTER_NODE_ID=$Name",
    "SOLVER_URL=$SolverUrl"
)
& railway variable set --service $Name --skip-deploys @vars | Out-Null
if ($LASTEXITCODE -ne 0) { throw "railway variable set failed for $Name" }
Write-Host "[vars] RUN_MODE=worker $Threads MASTER_URL=$masterUrl SOLVER_URL=$SolverUrl"

# ── deploy the shared image ─────────────────────────────────────────────────
# Always deploy with `railway up`: a variable-only change makes Railway rebuild
# the service with RAILPACK (no Dockerfile) and that deployment fails.
& railway up . --path-as-root --service $Name -d -y | Out-Null
if ($LASTEXITCODE -ne 0) { throw "railway up failed for $Name" }
Write-Host "[deploy] $Name uploaded (build ~3-4 min)"
Write-Host ""
Write-Host "Watch it:"
Write-Host "  `$env:RAILWAY_TOKEN='<project token>'; railway logs --service $Name --lines 60"
Write-Host "  Get-Content storage\nodes.json"
