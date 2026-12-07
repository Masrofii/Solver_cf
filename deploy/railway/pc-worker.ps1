# Turn this PC into a farm WORKER pointed at the Railway master.
#
#   .\deploy\railway\pc-worker.ps1 -MasterUrl https://master-production-xxxx.up.railway.app
#   .\deploy\railway\pc-worker.ps1 -MasterUrl ... -Threads 2 -Stop
#
# What it does:
#   * stops a locally running master (run.py all / run.bat etc.)
#   * exports MASTER_URL / MASTER_TOKEN / MASTER_NODE_ID for this process tree
#   * starts `python run.py worker <Threads>`; no panel, no gateway, no bots, so
#     only the Railway master polls Telegram
#   * the local Turnstile solver (127.0.0.1:6767) is used when it is up
#
# The PC keeps its own storage/ as a second copy of everything it mines; it only
# pushes new accounts/proxies to the master, so restarting it does not duplicate
# rows. Use -Stop to go back to a plain local master afterwards (run.bat).
param(
    [string]$MasterUrl = "",
    [int]$Threads = 1,
    [string]$NodeId = "pc-worker",
    [string]$SolverUrl = "http://127.0.0.1:6767",
    [switch]$Stop
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $root

function Stop-FarmProcesses {
    Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -match "run\.py (all|worker|panel|bot)" } |
        ForEach-Object {
            Write-Host "[pc-worker] stopping pid $($_.ProcessId)"
            Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        }
    Start-Sleep -Seconds 4
}

Stop-FarmProcesses
if ($Stop) { Write-Host "[pc-worker] stopped; start a local master with run.bat"; return }

if (-not $MasterUrl) { throw "-MasterUrl is required (the Railway master's public https domain)" }
$token = (Select-String -Path "config.yaml" -Pattern '^\s*admin_pass:\s*(.+)$').Matches[0].Groups[1].Value.Trim()

$env:MASTER_URL = $MasterUrl.TrimEnd('/')
$env:MASTER_TOKEN = $token
$env:MASTER_NODE_ID = $NodeId
$env:SOLVER_URL = $SolverUrl
$env:RUN_MODE = "worker $Threads"

Write-Host "[pc-worker] master=$env:MASTER_URL node=$env:MASTER_NODE_ID threads=$Threads solver=$SolverUrl"

# Persist for future shells so `run.py worker` keeps behaving like a worker.
[Environment]::SetEnvironmentVariable("MASTER_URL", $env:MASTER_URL, "User")
[Environment]::SetEnvironmentVariable("MASTER_TOKEN", $env:MASTER_TOKEN, "User")
[Environment]::SetEnvironmentVariable("MASTER_NODE_ID", $env:MASTER_NODE_ID, "User")

$log = Join-Path "storage" "worker.log"
Start-Process -FilePath (Join-Path $root ".venv\Scripts\python.exe") `
    -ArgumentList "run.py", "worker", "$Threads" `
    -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err"
Start-Sleep -Seconds 12
Get-Content $log -Tail 20 -ErrorAction SilentlyContinue
