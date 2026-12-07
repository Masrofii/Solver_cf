# End-to-end smoke test of the Railway deployment (read-only).
#
#   .\deploy\railway\smoke-test.ps1
#   .\deploy\railway\smoke-test.ps1 -SkipRailway     # skip CLI/deployment checks
#
# Exercises the master panel, the customer API/portal, the solver (with and
# without the key), the Telegram bot tokens, the proxy data plane (Railway TCP
# proxies for HTTP and SOCKS5), and the Railway service/deployment state.
# Nothing is mutated: no imports, no minting, no proxy tests, no syncs.
# Exit code is 1 when any check fails.
#
# ASCII only: Windows PowerShell 5.1 misparses UTF-8 punctuation in .ps1 files
# that lack a BOM.
param(
    [string]$MasterUrl = "https://panel.commandor.my.id",
    [string]$SolverUrl = "https://solver.commandor.my.id",
    [string]$ProxyHost = "proxy.commandor.my.id",
    [int]$ProxyPort = 52342,
    [string]$SocksHost = "socks.commandor.my.id",
    [int]$SocksPort = 33278,
    [string]$NodeID = "pc-worker",
    [int]$NodeSyncMaxAgeMinutes = 20,
    [switch]$SkipRailway,
    [switch]$SkipDataPlane
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $root

$MasterUrl = $MasterUrl.TrimEnd('/')
$SolverUrl = $SolverUrl.TrimEnd('/')

# ---- credentials from config.yaml / storage --------------------------------
$cfgText = Get-Content "config.yaml" -Raw
function CfgValue([string]$key, [string]$default = "") {
    $m = [regex]::Match($cfgText, "(?m)^\s*$key\s*:\s*(.+?)\s*$")
    if ($m.Success) { return $m.Groups[1].Value.Trim().Trim('"').Trim("'") }
    return $default
}
$adminUser = CfgValue "admin_user" "omar"
$adminPass = CfgValue "admin_pass"
$botTokens = @{
    "farm-bot"  = CfgValue "bot_token"
    "buyer-bot" = CfgValue "buyer_bot_token"
    "proxy-bot" = CfgValue "proxy_bot_token"
}
$solverKey = ""
if (Test-Path "storage\solver_api_key.txt") {
    $solverKey = (Get-Content "storage\solver_api_key.txt" -Raw).Trim()
}

$auth = @{}
if ($adminPass) {
    $auth["Authorization"] = "Basic " + [Convert]::ToBase64String(
        [Text.Encoding]::UTF8.GetBytes("${adminUser}:${adminPass}")
    )
}

# ---- tiny assertion helpers ------------------------------------------------
$script:passed = 0
$script:failed = 0

function Invoke-Check {
    param([string]$Name, [scriptblock]$Body)
    try {
        $detail = & $Body
        if (-not $detail) { $detail = "ok" }
        $script:passed++
        Write-Host ("PASS  {0,-46} {1}" -f $Name, $detail)
    } catch {
        $script:failed++
        Write-Host ("FAIL  {0,-46} {1}" -f $Name, $_.Exception.Message) -ForegroundColor Red
    }
}

function Http {
    param($Url, $Headers = @{}, [string]$Method = "Get", [int]$TimeoutSec = 90, $Body = $null)
    $params = @{
        Uri         = $Url
        Headers     = $Headers
        Method      = $Method
        TimeoutSec  = $TimeoutSec
        UseBasicParsing = $true
    }
    if ($null -ne $Body) {
        $params["Body"] = $Body
        $params["ContentType"] = "application/json"
    }
    try {
        $r = Invoke-WebRequest @params
        return [pscustomobject]@{ Code = [int]$r.StatusCode; Content = $r.Content; Length = $r.RawContentLength }
    } catch {
        $resp = $_.Exception.Response
        if ($resp) {
            return [pscustomobject]@{ Code = [int]$resp.StatusCode; Content = ""; Length = 0 }
        }
        throw
    }
}

function Json($Url, $Headers = @{}, [int]$TimeoutSec = 90) {
    $r = Http $Url $Headers "Get" $TimeoutSec
    if ($r.Code -ne 200) { throw "HTTP $($r.Code) from $Url" }
    return $r.Content | ConvertFrom-Json
}

function AssertEq($actual, $expected, [string]$what) {
    if ($actual -ne $expected) { throw "$what = '$actual', expected '$expected'" }
}

function AssertTrue($cond, [string]$what) {
    if (-not $cond) { throw $what }
}

Write-Host ""
Write-Host "== master: $MasterUrl"
Write-Host ""

# ---- 1. public surface (no credentials) ------------------------------------
Invoke-Check "GET /healthz" {
    $r = Http "$MasterUrl/healthz" @{} "Get" 40
    AssertEq $r.Code 200 "/healthz status"
    AssertTrue ($r.Content -match '"ok"\s*:\s*true') "/healthz body: $($r.Content)"
    "200 ok:true"
}

Invoke-Check "GET /docs" {
    $r = Http "$MasterUrl/docs" @{} "Get" 40
    AssertEq $r.Code 200 "/docs status"
    "200"
}

Invoke-Check "GET /login" {
    $r = Http "$MasterUrl/login" @{} "Get" 40
    AssertEq $r.Code 200 "/login status"
    "200"
}

Invoke-Check "GET /portal" {
    $r = Http "$MasterUrl/portal" @{} "Get" 40
    AssertEq $r.Code 200 "/portal status"
    "200"
}

Invoke-Check "GET /omar requires auth" {
    $r = Http "$MasterUrl/omar" @{} "Get" 40
    AssertEq $r.Code 401 "unauthenticated /omar"
    "401 as expected"
}

Invoke-Check "GET /api/admin/stats requires auth" {
    $r = Http "$MasterUrl/api/admin/stats" @{} "Get" 40
    AssertEq $r.Code 401 "unauthenticated stats"
    "401 as expected"
}

Invoke-Check "GET /api/admin/inventory requires auth" {
    $r = Http "$MasterUrl/api/admin/inventory" @{} "Get" 40
    AssertEq $r.Code 401 "unauthenticated inventory"
    "401 as expected"
}

Invoke-Check "POST /api/admin/split requires auth" {
    $r = Http "$MasterUrl/api/admin/split" @{} "Post" 40 '{"count":1}'
    AssertEq $r.Code 401 "unauthenticated split"
    "401 as expected"
}

Invoke-Check "POST /api/admin/auto-refresh requires auth" {
    $r = Http "$MasterUrl/api/admin/auto-refresh" @{} "Post" 40 '{}'
    AssertEq $r.Code 401 "unauthenticated auto-refresh"
    "401 as expected"
}

Invoke-Check "DELETE /api/admin/customer requires auth" {
    $r = Http "$MasterUrl/api/admin/customer/cust_nonexistent_probe" @{} "Delete" 40
    AssertEq $r.Code 401 "unauthenticated customer delete"
    "401 as expected"
}

Invoke-Check "GET /api/admin/storage/export requires auth" {
    $r = Http "$MasterUrl/api/admin/storage/export" @{} "Get" 40
    AssertEq $r.Code 401 "unauthenticated export"
    "401 as expected"
}

# ---- 1b. proxy data plane (Railway TCP proxies) -----------------------------
if (-not $SkipDataPlane) {
    Write-Host ""
    Write-Host "== data plane: ${ProxyHost}:${ProxyPort} (HTTP), ${SocksHost}:${SocksPort} (SOCKS5)"
    Write-Host ""

    # The dev box resolver may cache an old NXDOMAIN, so resolve through 1.1.1.1.
    function Resolve-ViaPublicDns([string]$Name) {
        $answers = @(Resolve-DnsName -Name $Name -Server 1.1.1.1 -Type A -ErrorAction Stop |
            Where-Object { $_.Type -eq "A" } | ForEach-Object { $_.IPAddress })
        if ($answers.Count -eq 0) { throw "no A record for $Name via 1.1.1.1" }
        return $answers[0]
    }

    function Test-TcpPort([string]$Name, [int]$Port) {
        $ip = Resolve-ViaPublicDns $Name
        $client = New-Object System.Net.Sockets.TcpClient
        try {
            $task = $client.ConnectAsync($ip, $Port)
            if (-not $task.Wait(10000)) { throw "TCP connect to ${ip}:${Port} timed out" }
            if (-not $client.Connected) { throw "TCP connect to ${ip}:${Port} failed" }
        } finally {
            $client.Close()
        }
        return ("{0}:{1}" -f $ip, $Port)
    }

    Invoke-Check "HTTP data plane TCP reachable" {
        "tcp " + (Test-TcpPort $ProxyHost $ProxyPort)
    }

    Invoke-Check "SOCKS5 data plane TCP reachable" {
        "tcp " + (Test-TcpPort $SocksHost $SocksPort)
    }

    Invoke-Check "panel advertises public proxy endpoints" {
        $r = Http "$MasterUrl/omar" $auth "Get" 90
        AssertEq $r.Code 200 "admin dashboard status"
        AssertTrue ($r.Content -match [regex]::Escape("${ProxyHost}:${ProxyPort}")) "dashboard does not mention ${ProxyHost}:${ProxyPort}"
        "branded host + public port rendered"
    }
}

# ---- 2. solver -------------------------------------------------------------
Write-Host ""
Write-Host "== solver: $SolverUrl"
Write-Host ""

$solverHdr = @{}
if ($solverKey) { $solverHdr["x-api-key"] = $solverKey }

Invoke-Check "solver /health" {
    $j = Json "$SolverUrl/health" @{} 30
    AssertTrue ([bool]$j.ok) "solver not ok: $($j | ConvertTo-Json -Compress)"
    "pool=$($j.pool) active=$($j.active) queued=$($j.queued) auth=$($j.auth)"
}

Invoke-Check "solver /solve responds (anonymous engine)" {
    $r = Http "$SolverUrl/solve?url=https%3A%2F%2Fcaptcha.gologin.com%2F&sitekey=x&timeout=1" @{} "Get" 30
    AssertTrue ($r.Code -in @(200, 400, 500)) "unexpected /solve status $($r.Code)"
    "HTTP $($r.Code) (this engine has no API-key gate; expose it only on a private host)"
}

Invoke-Check "solver /solve accepts key" {
    $r = Http "$SolverUrl/solve?url=https%3A%2F%2Fcaptcha.gologin.com%2F&sitekey=0x4AAAAAAAQn-wN8S1gi-nJa&timeout=1" $solverHdr "Get" 60
    AssertEq $r.Code 200 "keyed /solve"
    AssertTrue ($r.Content -match '"success"') "unexpected body: $($r.Content)"
    "200 (job queued/solved)"
}

Invoke-Check "solver POST /api/solve is not exposed" {
    $body = '{"url":"https://captcha.gologin.com/","sitekey":"0x4AAAAAAAQn-wN8S1gi-nJa","timeout":1}'
    $hdrs = @{}
    if ($solverKey) { $hdrs["Authorization"] = "Bearer $solverKey" }
    $r = Http "$SolverUrl/api/solve" $hdrs "Post" 30 $body
    AssertEq $r.Code 404 "POST /api/solve"
    "404 as expected (use GET /solve)"
}

# ---- 3. admin panel + APIs -------------------------------------------------
Write-Host ""
Write-Host "== admin ($adminUser)"
Write-Host ""

Invoke-Check "GET /omar renders dashboard" {
    $r = Http "$MasterUrl/omar" $auth "Get" 90
    AssertEq $r.Code 200 "/omar status"
    AssertTrue ($r.Content -match "railway-worker-1") "dashboard missing worker rows"
    AssertTrue ($r.Content -match "pc-worker") "dashboard missing pc-worker row"
    "$([math]::Round($r.Length / 1KB)) KB"
}

Invoke-Check "GET /admin renders" {
    $r = Http "$MasterUrl/admin" $auth "Get" 90
    AssertEq $r.Code 200 "/admin status"
    "$([math]::Round($r.Length / 1KB)) KB"
}

$stats = $null
Invoke-Check "GET /api/admin/stats" {
    $script:stats = Json "$MasterUrl/api/admin/stats" $auth 90
    AssertTrue ([int]$script:stats.total_mined -gt 0) "total_mined = $($script:stats.total_mined)"
    AssertTrue ([int]$script:stats.customer_count -ge 1) "customer_count = $($script:stats.customer_count)"
    "$($script:stats.total_mined) mined / $($script:stats.available_stock) in stock / $($script:stats.speed_per_min)/min"
}

Invoke-Check "GET /api/admin/inventory" {
    $inv = Json "$MasterUrl/api/admin/inventory" $auth 120
    AssertTrue ($inv -ne $null) "empty inventory payload"
    "$(@($inv).Count) available proxies"
}

Invoke-Check "GET /api/admin/retail/users" {
    $u = Json "$MasterUrl/api/admin/retail/users" $auth 90
    "$(@($u.PSObject.Properties).Count) retail users"
}

Invoke-Check "GET /api/admin/nexa/stats" {
    $n = Json "$MasterUrl/api/admin/nexa/stats" $auth 90
    AssertTrue ($null -ne $n) "empty nexa payload"
    "ok"
}

$nodes = $null
Invoke-Check "GET /api/admin/nodes ($NodeID online, fresh)" {
    $script:nodes = Json "$MasterUrl/api/admin/nodes" $auth 90
    $local = @($script:nodes | Where-Object { $_.id -eq $NodeID })
    $have = (@($script:nodes) | ForEach-Object { "$($_.id)=$($_.status)" }) -join ", "
    AssertTrue ($local.Count -eq 1) "node '$NodeID' not registered (have: $have)"
    $bad = @()
    foreach ($n in $local) {
        if ($n.status -ne "online") { $bad += "$($n.id)=$($n.status)" }
        $err = "$($n.telemetry.last_error)"
        if ($err.Trim()) { $bad += "$($n.id) error: $($err.Substring(0, [Math]::Min(40, $err.Length)))" }
        if ($null -ne $n.age_minutes) {
            $age = [double]$n.age_minutes
        } else {
            $sync = [datetime]::Parse($n.last_sync)
            $age = ((Get-Date).ToUniversalTime() - $sync.ToUniversalTime()).TotalMinutes
        }
        if ($age -gt $NodeSyncMaxAgeMinutes) { $bad += ("{0} stale {1:N0}m" -f $n.id, $age) }
    }
    AssertTrue ($bad.Count -eq 0) ("node problems: " + ($bad -join "; "))
    "fleet: $have | $NodeID=$($local[0].telemetry.total_proxies)px"
}

Invoke-Check "GET /api/admin/storage/export" {
    $tmp = Join-Path $env:TEMP ("smoke-export-" + [guid]::NewGuid().ToString("N") + ".tar.gz")
    try {
        Invoke-WebRequest -Uri "$MasterUrl/api/admin/storage/export" -Headers $auth -OutFile $tmp -TimeoutSec 600
        $mb = (Get-Item $tmp).Length / 1MB
        AssertTrue ($mb -gt 1) ("export only {0:N2} MB" -f $mb)
        "{0:N2} MB" -f $mb
    } finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
}

# ---- 4. customer API / portal ---------------------------------------------
Write-Host ""
Write-Host "== customer API"
Write-Host ""

$custKey = $null
Invoke-Check "pick a customer from master state" {
    $tmp = Join-Path $env:TEMP ("smoke-cust-" + [guid]::NewGuid().ToString("N") + ".tar.gz")
    $stage = Join-Path $env:TEMP ("smoke-cust-" + [guid]::NewGuid().ToString("N"))
    try {
        Invoke-WebRequest -Uri "$MasterUrl/api/admin/storage/export" -Headers $auth -OutFile $tmp -TimeoutSec 600
        New-Item -ItemType Directory -Force -Path $stage | Out-Null
        tar -xzf $tmp -C $stage customers.json
        $c = Get-Content (Join-Path $stage "customers.json") -Raw | ConvertFrom-Json
        if ($c.Count -eq 0) { throw "customers.json is empty" }
        $script:custKey = @($c)[0].key
        "$($c.Count) customers, using $($script:custKey)"
    } finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
        Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Invoke-Check "GET /portal/<key>" {
    if (-not $script:custKey) { throw "no customer key" }
    $r = Http "$MasterUrl/portal/$($script:custKey)" @{} "Get" 60
    AssertEq $r.Code 200 "portal status"
    AssertTrue ($r.Content -notmatch "not found|Not Found|Invalid key") "portal reported a problem"
    "$([math]::Round($r.Length / 1KB)) KB"
}

Invoke-Check "GET /api/customer/<key>" {
    if (-not $script:custKey) { throw "no customer key" }
    $c = Json "$MasterUrl/api/customer/$($script:custKey)" @{} 60
    AssertTrue ($null -ne $c) "empty payload"
    "key=$($c.key) name=$($c.name)"
}

Invoke-Check "GET /api/customer/<key>/endpoint" {
    if (-not $script:custKey) { throw "no customer key" }
    $e = Json "$MasterUrl/api/customer/$($script:custKey)/endpoint" @{} 60
    AssertTrue ([bool]$e.host) "no gateway host in payload"
    AssertTrue ([int]$e.http_port -gt 0) "no http port"
    AssertTrue ([int]$e.socks_port -gt 0) "no socks port"
    AssertTrue ("$($e.http)" -match "@") "http endpoint has no credentials"
    if (-not $SkipDataPlane) {
        AssertEq $e.host $ProxyHost "gateway host"
        AssertEq ([int]$e.http_port) $ProxyPort "public http port"
        AssertEq ([int]$e.socks_port) $SocksPort "public socks port"
        AssertTrue ("$($e.socks5)" -match [regex]::Escape("${SocksHost}:${SocksPort}")) "socks5 url lacks the public socks host: $($e.socks5)"
    }
    "$($e.host):$($e.http_port) / socks $($e.socks_host):$($e.socks_port)"
}

Invoke-Check "GET /api/customer/<key>/proxies.txt" {
    if (-not $script:custKey) { throw "no customer key" }
    $r = Http "$MasterUrl/api/customer/$($script:custKey)/proxies.txt" @{} "Get" 60
    AssertEq $r.Code 200 "proxies.txt status"
    "$($r.Content.Length) bytes"
}

# ---- 5. Telegram bot tokens ------------------------------------------------
Write-Host ""
Write-Host "== telegram"
Write-Host ""

foreach ($name in $botTokens.Keys | Sort-Object) {
    $tok = $botTokens[$name]
    if (-not $tok) { continue }
    Invoke-Check "getMe $name" {
        $j = Json "https://api.telegram.org/bot$tok/getMe" @{} 40
        AssertTrue ([bool]$j.ok) "telegram said not ok"
        "@$($j.result.username)"
    }
}

# ---- 6. Railway services ---------------------------------------------------
if (-not $SkipRailway) {
    Write-Host ""
    Write-Host "== railway"
    Write-Host ""

    $exe = "C:\Users\Administrator\AppData\Roaming\npm\node_modules\@railway\cli\bin\railway.exe"
    if (-not (Test-Path $exe)) { $exe = "railway" }
    # The desktop app exports a local http(s)_proxy that the Railway CLI honours
    # and which breaks its connection; force direct for the CLI calls below.
    $env:NO_PROXY = "*"
    $env:no_proxy = "*"
    if (-not $env:RAILWAY_TOKEN) {
        $tokFile = Join-Path $root "rw_project_token.txt"
        if (Test-Path $tokFile) { $env:RAILWAY_TOKEN = (Get-Content $tokFile -Raw).Trim() }
    }

    Invoke-Check "railway deployments SUCCESS" {
        $bad = @()
        foreach ($svc in @("master", "solver", "farm-worker", "farm-worker-2", "farm-worker-3")) {
            $j = & $exe deployment list --service $svc --json 2>$null | Out-String | ConvertFrom-Json
            $st = $j[0].status
            if ($st -ne "SUCCESS") { $bad += "$svc=$st" }
        }
        AssertTrue ($bad.Count -eq 0) ("not healthy: " + ($bad -join ", "))
        "5 services SUCCESS"
    }

    Invoke-Check "solver key present on every service" {
        $bad = @()
        foreach ($svc in @("master", "farm-worker", "farm-worker-2", "farm-worker-3")) {
            $v = & $exe variables --service $svc --json 2>$null | Out-String | ConvertFrom-Json
            if (-not $v.SOLVER_API_KEY) { $bad += $svc }
        }
        AssertTrue ($bad.Count -eq 0) ("missing SOLVER_API_KEY: " + ($bad -join ", "))
        "all four services keyed"
    }

    Invoke-Check "railway IaC in sync" {
        $env:_ = $exe
        $out = & $exe config plan 2>&1 | Out-String
        AssertTrue ($out -match "already up to date") "config plan reports drift:`n$out"
        "no drift"
    }
}

# ---- summary ---------------------------------------------------------------
Write-Host ""
Write-Host ("RESULT: {0} passed, {1} failed" -f $script:passed, $script:failed)
if ($script:failed -gt 0) { exit 1 }
exit 0
