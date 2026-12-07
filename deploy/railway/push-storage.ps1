# Seed / overwrite the master's storage from this machine, over HTTPS.
#
#   .\deploy\railway\push-storage.ps1 -MasterUrl https://master-production-abfd48e9.up.railway.app
#   .\deploy\railway\push-storage.ps1 -MasterUrl ... -Only customers.json,inventory.json
#
# Uses POST /api/admin/storage/import (Basic auth with the panel admin account),
# so it needs no SSH key and no volume-file access. Files are written atomically
# on the master; the panel reads them from disk on every request.
param(
    [Parameter(Mandatory = $true)][string]$MasterUrl,
    [string]$StorageDir = "storage",
    [string[]]$Only = @()
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $root

$files = @(
    "accounts.json", "customers.json", "inventory.json", "nodes.json", "retail_users.json",
    "extracted_proxies.txt", "proxies.txt", "proxies_floppydata_backup.txt",
    "base_accounts.txt", "dead_bases.txt", "dead_proxies.txt", "working_proxies.txt",
    "upstreams.db"
)
if ($Only.Count -gt 0) { $files = $files | Where-Object { $Only -contains $_ } }

$cfgText = Get-Content "config.yaml" -Raw
$user = ([regex]::Match($cfgText, '(?m)^\s*admin_user:\s*(\S+)\s*$')).Groups[1].Value
$pass = ([regex]::Match($cfgText, '(?m)^\s*admin_pass:\s*(.+?)\s*$')).Groups[1].Value
if (-not $user) { $user = "omar" }

$payload = @{}
foreach ($f in $files) {
    $p = Join-Path $StorageDir $f
    if (-not (Test-Path $p)) { continue }
    $payload[$f] = [Convert]::ToBase64String([IO.File]::ReadAllBytes($p))
}
if ($payload.Count -eq 0) { throw "nothing to upload from $StorageDir" }

$body = @{ files = $payload } | ConvertTo-Json -Compress -Depth 3
$auth = "Basic " + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("${user}:${pass}"))
$url = "$($MasterUrl.TrimEnd('/'))/api/admin/storage/import"

Write-Host "[push] $($payload.Count) files ($([math]::Round($body.Length / 1MB, 2)) MB json) -> $url"
$r = Invoke-RestMethod -Uri $url -Method Post -Headers @{ Authorization = $auth } `
    -ContentType "application/json" -Body $body -TimeoutSec 900
$r.saved.PSObject.Properties | ForEach-Object { "[push] {0}: {1} bytes" -f $_.Name, $_.Value }
if ($r.skipped) { "[push] skipped: $($r.skipped -join ', ')" }
