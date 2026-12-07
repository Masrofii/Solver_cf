# Keeps a Cloudflare tunnel to the local panel alive and publishes its URL.
#
# Run once per interval (e.g. Task Scheduler every 60s) or by start_tunnel.bat.
# The current public URL is written to storage\tunnel_url.txt so the Railway
# worker can be pointed at it with MASTER_URL.
#
# Quick tunnels get a NEW hostname every time cloudflared restarts. When that
# happens, storage\tunnel_url.txt changes -> update MASTER_URL on Railway.
# For a permanent hostname use a named tunnel instead (see RAILWAY.md §8).

$ErrorActionPreference = "SilentlyContinue"

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PanelPort = 8081
$Target = "http://localhost:$PanelPort"
$TunnelLog = Join-Path $ProjectDir "storage\tunnel.log"
$UrlFile = Join-Path $ProjectDir "storage\tunnel_url.txt"
$WatchLog = Join-Path $ProjectDir "storage\tunnel_watchdog.log"

function Write-Log([string]$Message) {
    $line = "{0} | {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    Add-Content -Path $WatchLog -Value $line
    if ((Get-Item $WatchLog).Length -gt 1048576) {
        $tail = Get-Content $WatchLog -Tail 500
        Set-Content -Path $WatchLog -Value $tail
    }
}

# Pushes MASTER_URL to the Railway farm-worker whenever the quick-tunnel
# hostname changes (the worker restarts and syncs to the new URL).
function Update-WorkerMasterUrl([string]$Url) {
    $tokenFile = @(
        (Join-Path $ProjectDir "rw_project_token.txt"),
        (Join-Path $env:TEMP "rw_project_token.txt")
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $tokenFile) {
        Write-Log "Railway token not found; farm-worker MASTER_URL not updated"
        return
    }
    $token = (Get-Content $tokenFile -Raw).Trim()
    if (-not $token) {
        Write-Log "Railway token file empty; farm-worker MASTER_URL not updated"
        return
    }
    $railway = Get-Command railway -ErrorAction SilentlyContinue
    if (-not $railway) {
        Write-Log "railway CLI not found; farm-worker MASTER_URL not updated"
        return
    }

    $env:RAILWAY_TOKEN = $token
    try {
        $out = & $railway.Source variable set --service farm-worker "MASTER_URL=$Url" 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-Log "farm-worker MASTER_URL -> $Url (redeploying)"
        } else {
            Write-Log "MASTER_URL update failed: $($out -join ' ' | Select-Object -First 1)"
        }
    } catch {
        Write-Log "MASTER_URL update error: $($_.Exception.Message)"
    } finally {
        Remove-Item Env:\RAILWAY_TOKEN -ErrorAction SilentlyContinue
    }
}

function Find-Cloudflared {
    foreach ($p in @(
        "C:\Program Files (x86)\cloudflared\cloudflared.exe",
        "C:\Program Files\cloudflared\cloudflared.exe"
    )) {
        if (Test-Path $p) { return $p }
    }
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

$exe = Find-Cloudflared
if (-not $exe) {
    Write-Log "cloudflared not installed (winget install Cloudflare.cloudflared)."
    return
}

$running = Get-CimInstance Win32_Process -Filter "Name='cloudflared.exe'" |
    Where-Object { $_.CommandLine -match "--url" } |
    Select-Object -First 1

if (-not $running) {
    Write-Log "Tunnel down; starting $exe -> $Target"
    Remove-Item $TunnelLog -ErrorAction SilentlyContinue
    Start-Process -FilePath $exe `
        -ArgumentList "tunnel", "--url", $Target, "--no-autoupdate" `
        -RedirectStandardError $TunnelLog `
        -WindowStyle Hidden | Out-Null
}

# Publish the newest quick-tunnel hostname.
$match = Select-String -Path $TunnelLog -Pattern "https://[a-z0-9-]+\.trycloudflare\.com" -AllMatches |
    Select-Object -Last 1
if ($match) {
    $url = $match.Matches[0].Value
    $previous = if (Test-Path $UrlFile) { (Get-Content $UrlFile -Raw).Trim() } else { "" }
    if ($url -ne $previous) {
        Set-Content -Path $UrlFile -Value $url
        Write-Log "Tunnel URL: $url"
        Update-WorkerMasterUrl -Url $url
    }
}
