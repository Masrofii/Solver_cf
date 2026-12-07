# Download the master's live storage (tar.gz) and keep an off-PC copy.
#
#   .\deploy\railway\pull-storage.ps1 -MasterUrl https://master-production-abfd48e9.up.railway.app
#   .\deploy\railway\pull-storage.ps1 -MasterUrl ... -Restore
#
# -Restore also extracts the archive over the local storage/ directory (useful
# after the master mined/allocated things the PC has not seen yet).
param(
    [Parameter(Mandatory = $true)][string]$MasterUrl,
    [string]$LocalRoot = "D:\Unigram\backups",
    [switch]$Restore,
    [int]$Keep = 20
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $root

$cfgText = Get-Content "config.yaml" -Raw
$user = ([regex]::Match($cfgText, '(?m)^\s*admin_user:\s*(\S+)\s*$')).Groups[1].Value
$pass = ([regex]::Match($cfgText, '(?m)^\s*admin_pass:\s*(.+?)\s*$')).Groups[1].Value
if (-not $user) { $user = "omar" }

$auth = "Basic " + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("${user}:${pass}"))
$url = "$($MasterUrl.TrimEnd('/'))/api/admin/storage/export"

$ts = Get-Date -Format "yyyyMMdd-HHmmss"
New-Item -ItemType Directory -Force -Path $LocalRoot | Out-Null
$tar = Join-Path $LocalRoot "master-state-$ts.tar.gz"

Write-Host "[pull] $url"
Invoke-WebRequest -Uri $url -Headers @{ Authorization = $auth } -OutFile $tar -TimeoutSec 900
Write-Host "[pull] $tar ($([math]::Round((Get-Item $tar).Length / 1MB, 2)) MB)"

$oneDrive = Join-Path $env:USERPROFILE "OneDrive\farm-backups"
if (Test-Path (Split-Path $oneDrive -Parent)) {
    New-Item -ItemType Directory -Force -Path $oneDrive | Out-Null
    Copy-Item $tar $oneDrive -Force
    Write-Host "[pull] copied to $oneDrive"
}

if ($Restore) {
    $stage = Join-Path $env:TEMP ("state-restore-" + $ts)
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    tar -xzf $tar -C $stage
    Get-ChildItem $stage -File | ForEach-Object {
        Copy-Item $_.FullName (Join-Path "storage" $_.Name) -Force
        Write-Host "[pull] restored $($_.Name)"
    }
}

Get-ChildItem $LocalRoot -Filter "master-state-*.tar.gz" |
    Sort-Object LastWriteTime -Descending |
    Select-Object -Skip $Keep |
    Remove-Item -Force -ErrorAction SilentlyContinue
