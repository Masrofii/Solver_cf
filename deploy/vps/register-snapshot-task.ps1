# Register a Windows Scheduled Task that snapshots a VPS worker volume every
# 30 minutes. Run from an elevated PowerShell:
#
#   powershell -ExecutionPolicy Bypass -File deploy\vps\register-snapshot-task.ps1 `
#       -VpsHost 206.189.153.216 -NodeId vps1
#
# Remove it with:
#   Unregister-ScheduledTask -TaskName "GoLogin VPS1 Snapshot" -Confirm:$false
param(
    [Parameter(Mandatory = $true)][string]$VpsHost,
    [string]$NodeId = "",
    [string]$SshUser = "admin",
    [string]$KeyPath = "$env:USERPROFILE\.ssh\gologin_farm_ed25519",
    [int]$EveryMinutes = 30,
    [string]$TaskName = ""
)

$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$python = Join-Path $repo ".venv\Scripts\python.exe"
$snapshot = Join-Path $repo "deploy\vps\snapshot.py"

if (-not (Test-Path $python)) { throw "missing python: $python" }
if (-not (Test-Path $snapshot)) { throw "missing snapshot script: $snapshot" }
if (-not (Test-Path $KeyPath)) { throw "missing SSH key: $KeyPath" }
if (-not $NodeId) { $NodeId = $VpsHost.Replace(".", "-") }
if (-not $TaskName) { $TaskName = "GoLogin $($NodeId.ToUpper()) Snapshot" }

# The task runs as SYSTEM so it survives logoff and needs no stored password.
icacls $KeyPath /grant "SYSTEM:R" | Out-Null

$arguments = @(
    "`"$snapshot`"",
    "--host", $VpsHost,
    "--user", $SshUser,
    "--key", "`"$KeyPath`"",
    "--node-id", $NodeId
) -join " "

$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -User "SYSTEM" -RunLevel Highest -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Write-Host "registered '$TaskName' every $EveryMinutes min; first run started"
Write-Host "snapshots: $(Join-Path $repo 'storage\worker_snapshots')"
