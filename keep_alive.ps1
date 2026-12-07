$ErrorActionPreference = "SilentlyContinue"
$ProjectDir = "D:\Unigram\gologin_farm_windows"
$LogFile = Join-Path $ProjectDir "storage\watchdog.log"

function Write-Log([string]$Message) {
    $line = "{0} | {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    Add-Content -Path $LogFile -Value $line
    if ((Get-Item $LogFile).Length -gt 1048576) {
        $tail = Get-Content $LogFile -Tail 500
        Set-Content -Path $LogFile -Value $tail
    }
}

# --- Turnstile solver on 127.0.0.1:6767 ---
$solverHealthy = $false
try {
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:6767/health" -TimeoutSec 5
    if ($health.ok) { $solverHealthy = $true }
} catch {}

if (-not $solverHealthy) {
    $node = Get-CimInstance Win32_Process -Filter "Name='node.exe'" |
        Where-Object { $_.CommandLine -match "server\.js" } |
        Select-Object -First 1

    $portOpen = $false
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $client.Connect("127.0.0.1", 6767)
        $portOpen = $client.Connected
        $client.Close()
    } catch {}

    if (-not $node -and -not $portOpen) {
        Write-Log "Solver not running; launching."
        Start-Process -FilePath "cmd.exe" -ArgumentList "/c", "`"$ProjectDir\run_solver.bat`"" -WindowStyle Hidden
    } elseif ($node -and -not $portOpen) {
        $age = (Get-Date) - $node.CreationDate
        if ($age.TotalSeconds -gt 180) {
            Write-Log ("Solver node hung for {0}s; restarting." -f [int]$age.TotalSeconds)
            Stop-Process -Id $node.ProcessId -Force
            Start-Sleep -Seconds 2
            Start-Process -FilePath "cmd.exe" -ArgumentList "/c", "`"$ProjectDir\run_solver.bat`"" -WindowStyle Hidden
        }
    }
}

# --- Worker stack ---
# The master (panel + Telegram bots + gateway) runs on Railway. Starting
# `run.py all` here would fight it for getUpdates, so this PC only supervises a
# farm worker: it mines locally and pushes deltas to the Railway master.
$stack = Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -match "run\.py worker" -or $_.CommandLine -match "run_worker\.bat"
}
if (-not $stack) {
    Write-Log "Worker not running; launching run_worker.bat."
    Start-Process -FilePath "cmd.exe" -ArgumentList "/c", "`"$ProjectDir\run_worker.bat`"" -WindowStyle Hidden
}
