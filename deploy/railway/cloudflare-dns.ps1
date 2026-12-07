# Point commandor.my.id at the Railway deployment.
#
#   $env:CF_API_TOKEN = "<token>"      # Zone.DNS Edit + Page Rules Edit on commandor.my.id
#   .\deploy\railway\cloudflare-dns.ps1
#   .\deploy\railway\cloudflare-dns.ps1 -Token "<token>"
#
# Idempotent: creates the CNAME/TXT records if missing, corrects them if they
# drifted, removes the dead A records that still point at the old PC, and adds
# the apex -> panel redirect. Safe to re-run.
#
# Records it manages (all DNS-only, so Railway can issue its own certificate):
#   CNAME panel                        -> wwuudma3.up.railway.app
#   TXT   _railway-verify.panel        -> railway-verify=a738...
#   CNAME solver                       -> shrvr721.up.railway.app
#   TXT   _railway-verify.solver       -> railway-verify=6969...
#   A     proxy / panel (old 74.248.38.38) -> deleted
#
# ASCII only: Windows PowerShell 5.1 misparses UTF-8 punctuation in .ps1 files
# that lack a BOM.
param(
    [string]$Token = $env:CF_API_TOKEN,
    [string]$ZoneName = "commandor.my.id",
    [switch]$SkipRedirect
)

$ErrorActionPreference = "Stop"

if (-not $Token -and (Test-Path "storage\cloudflare_api_token.txt")) {
    $Token = (Get-Content "storage\cloudflare_api_token.txt" -Raw).Trim()
}
if (-not $Token) {
    throw "No Cloudflare token. Set `$env:CF_API_TOKEN or pass -Token."
}

$Api = "https://api.cloudflare.com/client/v4"
$Headers = @{ Authorization = "Bearer $Token"; "Content-Type" = "application/json" }

function Cf {
    param([string]$Method, [string]$Path, $Body = $null)
    $params = @{
        Uri         = "$Api$Path"
        Method      = $Method
        Headers     = $Headers
        TimeoutSec  = 60
        UseBasicParsing = $true
    }
    if ($null -ne $Body) {
        $params["Body"] = ($Body | ConvertTo-Json -Depth 8 -Compress)
    }
    try {
        $r = Invoke-WebRequest @params
        return ($r.Content | ConvertFrom-Json)
    } catch {
        $detail = $_.ErrorDetails.Message
        if (-not $detail -and $_.Exception.Response) {
            try {
                $stream = $_.Exception.Response.GetResponseStream()
                $detail = (New-Object System.IO.StreamReader($stream)).ReadToEnd()
            } catch { }
        }
        if (-not $detail) { $detail = $_.Exception.Message }
        throw "Cloudflare $Method $Path failed: $detail"
    }
}

# ---- zone ------------------------------------------------------------------
$zones = Cf "GET" "/zones?name=$ZoneName"
if (-not $zones.result -or $zones.result.Count -eq 0) {
    throw "Token cannot see zone $ZoneName (missing Zone:Read?)"
}
$zoneId = $zones.result[0].id
Write-Host "zone $ZoneName = $zoneId"

$script:changed = 0

function Get-Records([string]$Name, [string]$Type) {
    $url = "/zones/$zoneId/dns_records?name=$Name&type=$Type"
    $r = Cf "GET" $url
    if ($env:CFD_DEBUG) { Write-Host "    GET $url -> success=$($r.success) count=$(@($r.result).Count)" }
    return @($r.result)
}

function Ensure-Record {
    param(
        [string]$Type,
        [string]$Name,
        [string]$Value,
        [switch]$Proxied
    )
    # PowerShell 5.1 unrolls a single-item return, so re-wrap to get .Count.
    $existing = @(Get-Records $Name $Type)
    $body = @{
        type    = $Type
        name    = $Name
        content = $Value
        ttl     = 1
        proxied = [bool]$Proxied
    }
    if ($existing.Count -gt 0) {
        $rec = $existing[0]
        $same = ($rec.content -eq $Value) -and ([bool]$rec.proxied -eq [bool]$Proxied)
        if ($same) {
            Write-Host ("  = {0,-6} {1} -> {2}" -f $Type, $Name, $Value)
            return
        }
        Cf "PATCH" "/zones/$zoneId/dns_records/$($rec.id)" $body | Out-Null
        Write-Host ("  ~ {0,-6} {1} -> {2} (was {3})" -f $Type, $Name, $Value, $rec.content)
        $script:changed++
        return
    }
    Cf "POST" "/zones/$zoneId/dns_records" $body | Out-Null
    Write-Host ("  + {0,-6} {1} -> {2}" -f $Type, $Name, $Value)
    $script:changed++
}

function Remove-Stale {
    param([string]$Name, [string]$Type, [string]$KeepValue = "")
    $recs = Get-Records $Name $Type
    foreach ($rec in $recs) {
        if ($KeepValue -and $rec.content -eq $KeepValue) { continue }
        Cf "DELETE" "/zones/$zoneId/dns_records/$($rec.id)" | Out-Null
        Write-Host ("  - {0,-6} {1} -> {2} (removed)" -f $Type, $Name, $rec.content)
        $script:changed++
    }
}

# ---- records ---------------------------------------------------------------
# A hostname cannot hold both an A/AAAA and a CNAME record, so clear the old
# addresses (the dead PC) before creating the Railway CNAMEs.
function Clear-Address([string]$Name) {
    Remove-Stale -Name $Name -Type "A"
    Remove-Stale -Name $Name -Type "AAAA"
}

Write-Host ""
Write-Host "records:"
Clear-Address "panel.$ZoneName"
Clear-Address "solver.$ZoneName"
Clear-Address "proxy.$ZoneName"

Ensure-Record -Type "CNAME" -Name "panel.$ZoneName" -Value "wwuudma3.up.railway.app"
Ensure-Record -Type "TXT" -Name "_railway-verify.panel.$ZoneName" -Value "railway-verify=a738ad2b5c330d41e714b2b4e0622e097aa651a103f6b3b830e79c3650bccaf4"
Ensure-Record -Type "CNAME" -Name "solver.$ZoneName" -Value "shrvr721.up.railway.app"
Ensure-Record -Type "TXT" -Name "_railway-verify.solver.$ZoneName" -Value "railway-verify=69695470d5b62031583cd01f278866353d2c4e5bace82530c87c7fb29be3d975"

# Customer data plane: Railway TCP proxies. HTTP and SOCKS5 live on different
# Railway edge hosts, so each gets its own branded name (DNS only - no proxy,
# TLS is not involved and Cloudflare cannot forward arbitrary TCP).
Ensure-Record -Type "CNAME" -Name "proxy.$ZoneName" -Value "metro.proxy.rlwy.net"
Ensure-Record -Type "CNAME" -Name "socks.$ZoneName" -Value "switchback.proxy.rlwy.net"

# www exists only so browsers do not fail to resolve; the page rule below
# redirects it to the panel. A dummy proxied A record is the Cloudflare pattern
# for redirect-only hostnames (a proxied CNAME to the zone apex loops).
Remove-Stale -Name "www.$ZoneName" -Type "CNAME"
Ensure-Record -Type "A" -Name "www.$ZoneName" -Value "192.0.2.1" -Proxied

# ---- apex redirect ---------------------------------------------------------
if (-not $SkipRedirect) {
    Write-Host ""
    Write-Host "redirect:"
    $rules = Cf "GET" "/zones/$zoneId/pagerules"
    $priority = 1
    foreach ($hostName in @($ZoneName, "www.$ZoneName")) {
        $want = @{
            targets = @(@{ target = "url"; constraint = @{ operator = "matches"; value = "$hostName/*" } })
            actions = @(@{ id = "forwarding_url"; value = @{ url = "https://panel.$ZoneName/`$1"; status_code = 301 } })
            priority = $priority
            status   = "active"
        }
        $priority++
        $hit = @($rules.result) | Where-Object { $_.targets[0].constraint.value -eq "$hostName/*" }
        if ($hit) {
            Cf "PUT" "/zones/$zoneId/pagerules/$($hit[0].id)" $want | Out-Null
            Write-Host ("  ~ {0}/* -> https://panel.{1}/`$1 (301)" -f $hostName, $ZoneName)
        } else {
            Cf "POST" "/zones/$zoneId/pagerules" $want | Out-Null
            Write-Host ("  + {0}/* -> https://panel.{1}/`$1 (301)" -f $hostName, $ZoneName)
            $script:changed++
        }
    }
}

Write-Host ""
Write-Host ("done: {0} change(s)" -f $script:changed)
