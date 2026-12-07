# Pull the master's live storage off the Railway volume and keep a copy off-PC.
#
#   .\deploy\railway\backup-storage.ps1 -VolumeId <volume-id>
#   .\deploy\railway\backup-storage.ps1 -VolumeId <volume-id> -Keep 14
#
# Writes D:\Unigram\backups\master-<ts>\ (raw files + zip) and copies the zip to
# C:\Users\<user>\OneDrive\farm-backups\ when OneDrive exists.
param(
    [Parameter(Mandatory = $true)][string]$VolumeId,
    [string]$RemotePath = "/storage",
    [string]$LocalRoot = "D:\Unigram\backups",
    [int]$Keep = 10
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $root

if (-not $env:RAILWAY_TOKEN) {
    $env:RAILWAY_TOKEN = (Get-Content (Join-Path $root "rw_project_token.txt") -Raw).Trim()
}

$ts = Get-Date -Format "yyyyMMdd-HHmmss"
$dir = Join-Path $LocalRoot "master-$ts"
New-Item -ItemType Directory -Force -Path $dir | Out-Null

New-Item -ItemType Directory -Force -Path (Join-Path $dir "storage") | Out-Null
railway volume files download $RemotePath (Join-Path $dir "storage") --volume $VolumeId --json | Out-Null
if ($LASTEXITCODE -ne 0) { throw "volume download failed" }

$zip = Join-Path $LocalRoot "master-$ts.zip"
Compress-Archive -Path (Join-Path $dir "storage\*") -DestinationPath $zip -Force
Write-Host "[backup] $zip ($([math]::Round((Get-Item $zip).Length / 1MB, 2)) MB)"

$oneDrive = Join-Path $env:USERPROFILE "OneDrive\farm-backups"
if (Test-Path (Split-Path $oneDrive -Parent)) {
    New-Item -ItemType Directory -Force -Path $oneDrive | Out-Null
    Copy-Item $zip $oneDrive -Force
    Write-Host "[backup] copied to $oneDrive"
}

# Rotate: keep the newest $Keep zips (raw dirs older than that are kept too,
# they are small next to the zips).
Get-ChildItem $LocalRoot -Filter "master-*.zip" |
    Sort-Object LastWriteTime -Descending |
    Select-Object -Skip $Keep |
    Remove-Item -Force -ErrorAction SilentlyContinue
