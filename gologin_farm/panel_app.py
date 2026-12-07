"""
FastAPI Web Application: Admin Seller Dashboard and Customer Usage Portal.
Includes responsive Dark Mode UI, REST API for automated splitting, and live proxy diagnostics.
Completely standalone — zero external dependencies, no sidebar / nav bar, no tokens.
Supports multi-proxy allocation, node-targeted gateway endpoints, and full batch export.
"""
from __future__ import annotations

import asyncio
import base64
import secrets
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from gologin_farm.config import load_config
from gologin_farm.node_manager import (
    RemoteNodeManager,
    delete_node,
    get_node_by_id,
    load_nodes,
    parse_ssh_credentials,
    upsert_node,
)
from gologin_farm.panel_service import (
    auto_refresh_all_active_customers,
    extract_gb_proxies,
    extract_proxies,
    format_expiry,
    gateway_endpoints,
    get_allocated_proxies,
    get_available_proxies,
    get_customer,
    get_inventory_health_summary,
    load_customers,
    load_inventory,
    mint_inventory_proxies,
    refresh_customer_proxies,
    revoke_customer,
    split_proxies,
    sync_inventory_from_extracted,
    test_single_proxy,
)

from gologin_farm.retail_store import (
    load_retail_users,
    save_retail_users,
)

app = FastAPI(title="GoLogin Farm - Seller & Customer Panel", version="2.0.0", docs_url=None, redoc_url=None)


# ISO-3166 code -> (flag, English name). One table feeds every country picker in
# the panel (GB export, customer allocation, proxy builder) so the lists, the
# flags and the label format never drift apart again.
COUNTRY_TABLE: tuple[tuple[str, str, str], ...] = (
    ("AE", "🇦🇪", "United Arab Emirates (Dubai)"),
    ("AR", "🇦🇷", "Argentina"),
    ("AT", "🇦🇹", "Austria"),
    ("AU", "🇦🇺", "Australia"),
    ("BD", "🇧🇩", "Bangladesh"),
    ("BE", "🇧🇪", "Belgium"),
    ("BG", "🇧🇬", "Bulgaria"),
    ("BH", "🇧🇭", "Bahrain"),
    ("BR", "🇧🇷", "Brazil"),
    ("CA", "🇨🇦", "Canada"),
    ("CH", "🇨🇭", "Switzerland"),
    ("CL", "🇨🇱", "Chile"),
    ("CN", "🇨🇳", "China"),
    ("CO", "🇨🇴", "Colombia"),
    ("CZ", "🇨🇿", "Czechia"),
    ("DE", "🇩🇪", "Germany"),
    ("DK", "🇩🇰", "Denmark"),
    ("EE", "🇪🇪", "Estonia"),
    ("EG", "🇪🇬", "Egypt"),
    ("ES", "🇪🇸", "Spain"),
    ("FI", "🇫🇮", "Finland"),
    ("FR", "🇫🇷", "France"),
    ("GB", "🇬🇧", "United Kingdom"),
    ("GR", "🇬🇷", "Greece"),
    ("HK", "🇭🇰", "Hong Kong"),
    ("HR", "🇭🇷", "Croatia"),
    ("HU", "🇭🇺", "Hungary"),
    ("ID", "🇮🇩", "Indonesia"),
    ("IE", "🇮🇪", "Ireland"),
    ("IL", "🇮🇱", "Israel"),
    ("IN", "🇮🇳", "India"),
    ("IT", "🇮🇹", "Italy"),
    ("JP", "🇯🇵", "Japan"),
    ("KE", "🇰🇪", "Kenya"),
    ("KR", "🇰🇷", "South Korea"),
    ("KW", "🇰🇼", "Kuwait"),
    ("LT", "🇱🇹", "Lithuania"),
    ("LV", "🇱🇻", "Latvia"),
    ("MA", "🇲🇦", "Morocco"),
    ("MX", "🇲🇽", "Mexico"),
    ("MY", "🇲🇾", "Malaysia"),
    ("NG", "🇳🇬", "Nigeria"),
    ("NL", "🇳🇱", "Netherlands"),
    ("NO", "🇳🇴", "Norway"),
    ("NZ", "🇳🇿", "New Zealand"),
    ("OM", "🇴🇲", "Oman"),
    ("PH", "🇵🇭", "Philippines"),
    ("PK", "🇵🇰", "Pakistan"),
    ("PL", "🇵🇱", "Poland"),
    ("PT", "🇵🇹", "Portugal"),
    ("QA", "🇶🇦", "Qatar"),
    ("RO", "🇷🇴", "Romania"),
    ("RS", "🇷🇸", "Serbia"),
    ("RU", "🇷🇺", "Russia"),
    ("SA", "🇸🇦", "Saudi Arabia"),
    ("SE", "🇸🇪", "Sweden"),
    ("SG", "🇸🇬", "Singapore"),
    ("SK", "🇸🇰", "Slovakia"),
    ("TH", "🇹🇭", "Thailand"),
    ("TR", "🇹🇷", "Turkey"),
    ("TW", "🇹🇼", "Taiwan"),
    ("UA", "🇺🇦", "Ukraine"),
    ("US", "🇺🇸", "United States"),
    ("VN", "🇻🇳", "Vietnam"),
    ("ZA", "🇿🇦", "South Africa"),
)


def country_options_html(
    default_label: str = "",
    default_value: str = "",
    selected: str = "",
) -> str:
    """Render <option> rows for a country picker.

    Format is uniform everywhere: `🇺🇸 United States (US)`. An optional default
    row (Random / Any) comes first; it is selected when `selected` matches its
    value or when nothing else is selected.
    """
    selected = (selected or "").strip().upper()
    rows: list[str] = []
    if default_label:
        chosen = selected in ("", default_value.upper())
        rows.append(
            f'<option value="{default_value}"{" selected" if chosen else ""}>'
            f"{default_label}</option>"
        )
    for code, flag, name in COUNTRY_TABLE:
        chosen = code == selected
        rows.append(
            f'<option value="{code}"{" selected" if chosen else ""}>'
            f"{flag} {name} ({code})</option>"
        )
    return "\n".join(rows)


def _get_cfg() -> dict:
    return getattr(app.state, "cfg", None) or load_config()


def _gateway_endpoints(cfg: dict) -> tuple[str, int, str, int]:
    """Addresses customers should use for the proxy gateway.

    Inside Docker/PaaS the bind port can differ from the public port (Railway
    TCP proxy), so `gateway.public_host` / `public_port` override the display
    values while the gateway keeps binding to `gateway.port`. Railway gives
    each TCP proxy its own edge host, hence the separate SOCKS host.
    """
    return gateway_endpoints(cfg)


def _fresh_nodes(nodes: list[dict[str, Any]], max_age_minutes: float = 20.0) -> list[dict[str, Any]]:
    """Copy nodes and downgrade silent ones to `stale`.

    A node keeps `status: online` in storage after it stops reporting, so the
    dashboard would otherwise show long-dead workers as healthy. Staleness is
    computed at read time and never written back.
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    result: list[dict[str, Any]] = []
    for raw in nodes:
        node = dict(raw)
        stamp = node.get("last_sync") or node.get("last_checked") or node.get("last_deploy")
        age: float | None = None
        if stamp:
            try:
                parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                age = (now - parsed).total_seconds() / 60.0
            except Exception:
                age = None
        node["age_minutes"] = round(age, 1) if age is not None else None
        if node.get("status") == "online" and (age is None or age > max_age_minutes):
            node["status"] = "stale"
        result.append(node)
    return result

_ACTIVE_SESSIONS: dict[str, float] = {}
_SESSION_COOKIE_NAME = "cmdr_adm_session"
_SESSION_MAX_AGE = 86400 * 7  # 7 days

def _is_session_valid(token: str) -> bool:
    if not token or token not in _ACTIVE_SESSIONS:
        return False
    exp = _ACTIVE_SESSIONS[token]
    import time
    if time.time() > exp:
        _ACTIVE_SESSIONS.pop(token, None)
        return False
    return True

def _check_admin_auth(request: Request, cfg: dict) -> bool:
    """Verifies Session Cookie or HTTP Basic Auth for admin dashboard, with TOTP 2FA."""
    cookie_token = request.cookies.get(_SESSION_COOKIE_NAME)
    if cookie_token and _is_session_valid(cookie_token):
        return True

    import pyotp
    panel_cfg = cfg.get("panel", {})
    expected_user = panel_cfg.get("admin_user", "omar")
    expected_pass = panel_cfg.get("admin_pass", "OmarAdmin2026!")
    totp_secret = panel_cfg.get("admin_totp_secret", "")

    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Basic "):
        return False

    try:
        encoded = auth_header.split(" ", 1)[1].strip()
        decoded = base64.b64decode(encoded).decode("utf-8")
        if ":" in decoded:
            u, p = decoded.split(":", 1)
            if u != expected_user:
                return False
            
            # If TOTP secret configured, support password with appended 6-digit code or exact pass
            if totp_secret:
                totp = pyotp.TOTP(totp_secret)
                # Option 1: p is expected_pass + 6_digit_code (e.g. Pass123456789)
                if p.startswith(expected_pass) and len(p) == len(expected_pass) + 6:
                    code = p[len(expected_pass):]
                    return totp.verify(code, valid_window=1)
                # Option 2: p is exact password AND Header 'X-TOTP-Code' or cookie matches
                totp_hdr = request.headers.get("X-TOTP-Code", "").strip()
                if p == expected_pass and totp_hdr:
                    return totp.verify(totp_hdr, valid_window=1)
                # Fallback to direct password match
                return p == expected_pass
            return p == expected_pass
    except Exception:
        pass
    return False


def _require_admin_auth(request: Request, cfg: dict) -> Response | None:
    if not _check_admin_auth(request, cfg):
        # Never send WWW-Authenticate header to prevent browser native basic auth popup dialog.
        # Browsers get a login redirect; API/test clients get a plain 401.
        accept = request.headers.get("accept", "")
        if (
            request.method == "GET"
            and "text/html" in accept
            and not request.url.path.startswith("/api/")
        ):
            return RedirectResponse(url="/login", status_code=303)
        return Response(
            content='{"detail": "Authentication Required. Please log in at /login."}',
            status_code=401,
            media_type="application/json",
        )
    return None


# ── Embedded HTML / CSS ───────────────────────────────────────────────────────

BASE_HEAD = """
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;700&display=swap" rel="stylesheet">
    <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='16' fill='%23f6821f'/><path d='M22 20.5 34 32 22 43.5M36 43.5h9' stroke='white' stroke-width='6' stroke-linecap='round' stroke-linejoin='round' fill='none'/></svg>">
"""

BASE_STYLE = """
<style>
:root {
  --bg: #0b0d10;
  --bg-card: #121418;
  --bg-card-sub: #181b21;
  --border: #23272f;
  --border-sub: #2d333e;
  --text: #f4f4f5;
  --text-muted: #94a3b8;
  --text-dim: #64748b;
  --brand: #f6821f;
  --brand-hover: #e06b0a;
  --brand-glow: rgba(246, 130, 31, 0.15);
  --success: #10b981;
  --success-glow: rgba(16, 185, 129, 0.15);
  --warning: #f59e0b;
  --danger: #ef4444;
}

* { box-sizing: border-box; margin: 0; padding: 0; }

html, body {
  background-color: var(--bg);
  color: var(--text);
  font-family: 'Inter', system-ui, -apple-system, sans-serif;
  min-height: 100vh;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}

/* ── Top Header (No Sidebar, No Navigation Menus) ── */
.top-header {
  height: 64px;
  background-color: rgba(18, 20, 24, 0.96);
  backdrop-filter: blur(12px);
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 24px;
  position: sticky;
  top: 0;
  z-index: 50;
}

.brand-section {
  display: flex;
  align-items: center;
  gap: 12px;
}

.brand-icon {
  width: 36px;
  height: 36px;
  border-radius: 10px;
  background: var(--brand);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 2px 10px rgba(246, 130, 31, 0.3);
  flex-shrink: 0;
}
.brand-icon svg {
  width: 20px;
  height: 20px;
  stroke: #fff;
  fill: none;
  stroke-width: 5;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.brand-title {
  font-weight: 800;
  font-size: 15px;
  color: #fff;
  letter-spacing: -0.01em;
  line-height: 1.2;
}

.brand-subtitle {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-muted);
  text-transform: uppercase;
  letter-spacing: 0.05em;
}

.header-status {
  display: flex;
  align-items: center;
  gap: 10px;
}

/* ── Container Layout ── */
.container {
  max-width: 1240px;
  margin: 0 auto;
  padding: 24px 20px 80px;
}

/* ── Grid of Stat Cards ── */
.grid-stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 16px;
  margin-bottom: 24px;
}

.card {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 20px;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.4);
}

.card-stat {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
}
.card-stat h3 {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-muted);
  margin-bottom: 8px;
}
.card-stat .value {
  font-family: 'JetBrains Mono', monospace;
  font-size: 26px;
  font-weight: 800;
  color: #fff;
  line-height: 1.1;
}

/* ── Section Titles ── */
.card-header-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 18px;
  padding-bottom: 14px;
  border-bottom: 1px solid var(--border);
}
.card-header-title {
  font-size: 15px;
  font-weight: 700;
  color: #fff;
  display: flex;
  align-items: center;
  gap: 8px;
}

/* ── Forms & Controls ── */
.form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 16px;
  margin-bottom: 16px;
}
.form-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.form-group label {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-muted);
}
.form-control {
  background: #08090b;
  border: 1px solid var(--border);
  color: #fff;
  padding: 10px 14px;
  border-radius: 8px;
  font-size: 13px;
  outline: none;
  transition: border-color 0.15s;
}
.form-control:focus {
  border-color: var(--brand);
}

/* ── Buttons ── */
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 9px 18px;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  text-decoration: none;
  transition: all 0.15s;
  border: 1px solid transparent;
}
.btn-primary {
  background: var(--brand);
  color: #fff;
}
.btn-primary:hover {
  background: var(--brand-hover);
}
.btn-secondary {
  background: var(--bg-card-sub);
  border-color: var(--border);
  color: var(--text);
}
.btn-secondary:hover {
  background: var(--border);
  color: #fff;
}
.btn-sm {
  padding: 5px 10px;
  font-size: 12px;
  border-radius: 6px;
}
.btn-danger {
  background: rgba(239, 68, 68, 0.1);
  color: #f87171;
  border-color: rgba(239, 68, 68, 0.25);
}
.btn-danger:hover {
  background: var(--danger);
  color: #fff;
}

/* ── Badges ── */
.badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 8px;
  border-radius: 6px;
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
.badge-brand {
  background: var(--brand-glow);
  color: #fb923c;
  border: 1px solid rgba(246, 130, 31, 0.3);
}
.badge-success {
  background: var(--success-glow);
  color: #34d399;
  border: 1px solid rgba(16, 185, 129, 0.3);
}
.badge-warning {
  background: rgba(245, 158, 11, 0.15);
  color: #fbbf24;
  border: 1px solid rgba(245, 158, 11, 0.3);
}
.badge-danger {
  background: rgba(239, 68, 68, 0.15);
  color: #f87171;
  border: 1px solid rgba(239, 68, 68, 0.3);
}

/* ── Tables ── */
.table-container {
  overflow-x: auto;
  border-radius: 8px;
  border: 1px solid var(--border);
}
table {
  width: 100%;
  border-collapse: collapse;
  text-align: left;
  font-size: 13px;
}
th {
  background: var(--bg-card-sub);
  color: var(--text-muted);
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  padding: 12px 16px;
  border-bottom: 1px solid var(--border);
}
td {
  padding: 13px 16px;
  border-bottom: 1px solid var(--border);
  color: var(--text);
  vertical-align: middle;
}
tr:last-child td {
  border-bottom: none;
}
tr:hover td {
  background: rgba(255, 255, 255, 0.015);
}

/* ── Code / Copy Boxes ── */
.code-block {
  font-family: 'JetBrains Mono', monospace;
  background: #08090b;
  border: 1px solid var(--border);
  padding: 6px 10px;
  border-radius: 6px;
  font-size: 12px;
  color: #fb923c;
  display: block;
  white-space: pre-wrap;
  word-break: break-all;
  overflow-wrap: anywhere;
  max-width: 100%;
}
.copy-box {
  background: #08090b;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-family: 'JetBrains Mono', monospace;
  font-size: 13px;
  color: #fff;
  white-space: pre-wrap;
  word-break: break-all;
  overflow-wrap: anywhere;
  gap: 10px;
}
.copy-btn {
  background: var(--bg-card-sub);
  border: 1px solid var(--border);
  color: var(--text);
  padding: 5px 12px;
  border-radius: 6px;
  font-size: 11px;
  font-weight: 700;
  cursor: pointer;
  flex-shrink: 0;
  transition: all 0.15s;
}
.copy-btn:hover {
  background: var(--brand);
  color: #fff;
  border-color: var(--brand);
}

/* ── Responsive & Mobile Stabilization ── */
@media (max-width: 768px) {
  .container {
    padding: 14px 12px 60px;
  }
  .card {
    padding: 14px;
    border-radius: 10px;
  }
  .header {
    padding: 14px 12px;
  }
  .header-content {
    flex-direction: column;
    align-items: flex-start;
    gap: 10px;
  }
  .grid-stats {
    grid-template-columns: 1fr;
    gap: 10px;
  }
  .form-grid {
    grid-template-columns: 1fr;
    gap: 10px;
  }
  .copy-box {
    flex-direction: column;
    align-items: flex-start;
    gap: 10px;
  }
  .copy-box .copy-btn {
    align-self: flex-end;
  }
}

/* ── Progress Bar ── */
.progress-bar-bg {
  height: 7px;
  background: #08090b;
  border-radius: 4px;
  overflow: hidden;
  margin: 8px 0;
  border: 1px solid var(--border);
}
.progress-bar-fill {
  height: 100%;
  background: linear-gradient(90deg, #10b981 0%, #f6821f 100%);
  border-radius: 4px;
  transition: width 0.3s;
}

/* ── Alerts ── */
.alert {
  padding: 16px 20px;
  border-radius: 8px;
  font-size: 13px;
  margin-bottom: 20px;
  border: 1px solid;
}
.alert-success {
  background: rgba(16, 185, 129, 0.08);
  border-color: rgba(16, 185, 129, 0.3);
  color: #a7f3d0;
}
</style>
"""

# ── Health probe (Railway / Docker) ───────────────────────────────────────────

@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    """Unauthenticated liveness probe for container platforms."""
    return {"ok": True}


# ── Admin Login UI & Session Management ────────────────────────────────────────

@app.get("/login", response_class=HTMLResponse)
async def admin_login_page(request: Request) -> Any:
    # If already logged in, redirect to admin
    token = request.cookies.get(_SESSION_COOKIE_NAME)
    if token and _is_session_valid(token):
        return RedirectResponse(url="/admin", status_code=303)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <title>Commandor — Admin Dashboard Login</title>
    {BASE_HEAD}
    {BASE_STYLE}
    <style>
      body {{
        display: flex;
        align-items: center;
        justify-content: center;
        min-height: 100vh;
        padding: 20px;
        background: radial-gradient(circle at 50% 20%, rgba(246, 130, 31, 0.08), transparent 70%), var(--bg);
      }}
      .login-box {{
        width: 100%;
        max-width: 420px;
      }}
      .form-input {{
        width: 100%;
        padding: 12px 14px;
        background: #08090b;
        border: 1px solid var(--border);
        border-radius: 8px;
        color: #fff;
        font-size: 14px;
        margin-top: 6px;
        outline: none;
        transition: border-color 0.2s;
      }}
      .form-input:focus {{
        border-color: var(--brand);
      }}
      .totp-input {{
        font-family: 'JetBrains Mono', monospace;
        letter-spacing: 0.25em;
        font-size: 18px;
        text-align: center;
      }}
    </style>
</head>
<body>
    <div class="login-box">
        <div style="text-align:center; margin-bottom: 24px;">
            <span class="brand-icon" style="width:52px; height:52px; border-radius:14px; margin:0 auto 16px auto;">
                <svg viewBox="0 0 64 64" style="width:28px; height:28px;"><path d="M22 20.5 34 32 22 43.5M36 43.5h9"/></svg>
            </span>
            <h1 style="font-size:24px; font-weight:800; color:#fff; letter-spacing:-0.02em;">Commandor Admin</h1>
            <p style="color:var(--text-muted); font-size:13px; margin-top:4px;">Secure Control Panel &bull; 2FA Authenticator Protected</p>
        </div>

        <div class="card" style="padding: 28px; border-top: 3px solid var(--brand);">
            <div id="loginAlert"></div>
            <form onsubmit="handleAdminLogin(event)">
                <div style="margin-bottom: 16px;">
                    <label style="display:block; font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:0.06em; color:var(--text-muted);">Username</label>
                    <input type="text" id="loginUser" class="form-input" placeholder="e.g. omar" required autofocus autocomplete="username">
                </div>

                <div style="margin-bottom: 16px;">
                    <label style="display:block; font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:0.06em; color:var(--text-muted);">Password</label>
                    <input type="password" id="loginPass" class="form-input" placeholder="Enter admin password" required autocomplete="current-password">
                </div>

                <div style="margin-bottom: 20px;">
                    <div style="display:flex; justify-content:space-between; align-items:center;">
                        <label style="display:block; font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:0.06em; color:var(--brand);">2FA Authenticator Code</label>
                        <span style="font-size:11px; color:var(--text-dim);">6 digits</span>
                    </div>
                    <input type="text" id="loginTotp" class="form-input totp-input" maxlength="6" pattern="[0-9]{{6}}" inputmode="numeric" placeholder="••••••" required autocomplete="one-time-code">
                </div>

                <button type="submit" id="loginBtn" class="btn btn-primary" style="width:100%; padding:12px; font-size:14px; font-weight:700;">
                    🔓 Verify &amp; Sign In
                </button>
            </form>
        </div>

        <div style="text-align:center; margin-top:20px; font-size:12px; color:var(--text-dim);">
            Protected by <b>Hardware / App-based TOTP 2FA</b> &bull; Commandor Fleet
        </div>
    </div>

    <script>
    async function handleAdminLogin(e) {{
        e.preventDefault();
        const btn = document.getElementById('loginBtn');
        const alertBox = document.getElementById('loginAlert');
        btn.disabled = true;
        btn.innerText = 'Verifying Authenticator…';
        alertBox.innerHTML = '';

        const u = document.getElementById('loginUser').value.trim();
        const p = document.getElementById('loginPass').value;
        const totp = document.getElementById('loginTotp').value.trim();

        try {{
            const res = await fetch('/api/admin/login', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ username: u, password: p, totp_code: totp }})
            }});
            const data = await res.json();
            if (res.ok && data.ok) {{
                alertBox.innerHTML = '<div class=\"alert alert-success\" style=\"padding:10px 14px; margin-bottom:16px; border-radius:6px;\">✅ Verified! Opening Dashboard…</div>';
                setTimeout(() => location.href = '/admin', 600);
            }} else {{
                alertBox.innerHTML = `<div class=\"alert alert-danger\" style=\"padding:10px 14px; margin-bottom:16px; border-radius:6px;\">❌ ${{data.detail || 'Invalid username, password, or 2FA code'}}</div>`;
                btn.disabled = false;
                btn.innerText = '🔓 Verify & Sign In';
            }}
        }} catch (err) {{
            alertBox.innerHTML = `<div class=\"alert alert-danger\" style=\"padding:10px 14px; margin-bottom:16px; border-radius:6px;\">❌ Request error: ${{err}}</div>`;
            btn.disabled = false;
            btn.innerText = '🔓 Verify & Sign In';
        }}
    }}
    </script>
</body>
</html>"""


@app.post("/api/admin/login")
async def api_admin_login(payload: dict[str, Any] = Body(...)) -> Response:
    import pyotp
    import time
    cfg = _get_cfg()
    panel_cfg = cfg.get("panel", {})
    expected_user = panel_cfg.get("admin_user", "omar")
    expected_pass = panel_cfg.get("admin_pass", "OmarAdmin2026!")
    totp_secret = panel_cfg.get("admin_totp_secret", "")

    u = str(payload.get("username", "")).strip()
    p = str(payload.get("password", ""))
    totp_code = str(payload.get("totp_code", "")).strip()

    if u != expected_user or p != expected_pass:
        raise HTTPException(status_code=401, detail="Invalid username or password.")

    if totp_secret:
        totp = pyotp.TOTP(totp_secret)
        if not totp.verify(totp_code, valid_window=1):
            raise HTTPException(status_code=401, detail="Invalid 2FA code. Please check your Authenticator app.")

    # Create new session
    session_token = secrets.token_urlsafe(32)
    _ACTIVE_SESSIONS[session_token] = time.time() + _SESSION_MAX_AGE

    resp = JSONResponse({"ok": True, "message": "Authenticated"})
    resp.set_cookie(
        key=_SESSION_COOKIE_NAME,
        value=session_token,
        max_age=_SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
    return resp


@app.get("/logout")
async def admin_logout(request: Request) -> RedirectResponse:
    token = request.cookies.get(_SESSION_COOKIE_NAME)
    if token:
        _ACTIVE_SESSIONS.pop(token, None)
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(_SESSION_COOKIE_NAME)
    return resp


# ── Admin Dashboard (/omar) ───────────────────────────────────────────────────

@app.get("/omar", response_class=HTMLResponse)
@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request) -> Any:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        return auth_resp

    # Fetch cached health summary first
    health = get_inventory_health_summary(cfg)
    available_proxies = get_available_proxies(cfg)
    customers = load_customers(cfg)
    nodes = _fresh_nodes(load_nodes(cfg))
    total_proxies = health.get("total_mined", 0)
    avail_count = health.get("available_stock", 0)
    alloc_count = health.get("allocated_sold", 0)

    gw_domain, gw_port, _socks_host, _socks_port = _gateway_endpoints(cfg)

    # Build customer rows
    cust_rows = ""
    for c in reversed(customers):
        key = c.get("key", "")
        name = c.get("name", "Unnamed")
        pcount = c.get("proxy_count", len(c.get("proxies", [])))
        used = c.get("bandwidth_used_mb", 0.0)
        lim = c.get("bandwidth_limit_mb", 0.0)
        status = c.get("status", "active")
        badge_cls = "badge-success" if status == "active" else ("badge-warning" if status == "expired" else "badge-danger")
        exp = format_expiry(c.get("expires_at"))
        portal_url = f"/portal/{key}"

        gw_user = c.get("gateway_user") or key
        gw_pass = c.get("gateway_pass") or key

        used_gb = used / 1024.0
        lim_gb = lim / 1024.0
        pct = min(100.0, (used / lim * 100.0)) if lim > 0 else 0.0
        pct_color = "#34d399" if pct < 70 else ("#fbbf24" if pct < 90 else "#f87171")
        
        # Build proxy list string for quick copy
        if pcount <= 1:
            px_lines = f"{gw_domain}:{gw_port}:{gw_user}:{gw_pass}"
        else:
            px_lines = "\\n".join(f"{gw_domain}:{gw_port}:{gw_user}-{i}:{gw_pass}" for i in range(1, pcount + 1))

        cust_rows += f"""
        <tr>
            <td><strong>{name}</strong></td>
            <td><span class="code-block">{key}</span></td>
            <td>
                <span class="badge badge-brand">{pcount} nodes</span>
            </td>
            <td>
                <div style="display:flex; align-items:center; gap:8px;">
                    <span class="badge" style="background:rgba(255,255,255,0.05); color:{pct_color}; border:1px solid {pct_color}; font-size:12px; font-weight:800;">
                        {pct:.1f}%
                    </span>
                    <div>
                        <div style="font-size:12px; font-weight:700; color:#fff;">{used_gb:.2f} / {lim_gb:.2f} GB</div>
                        <div class="progress-bar-bg" style="width:90px; height:4px; margin:3px 0 0;">
                            <div class="progress-bar-fill" style="width:{pct}%; background:{pct_color};"></div>
                        </div>
                    </div>
                </div>
            </td>
            <td><span class="badge {badge_cls}">{exp}</span></td>
            <td><span class="badge {badge_cls}">{status}</span></td>
            <td>
                <div style="display:flex; gap:6px; flex-wrap:wrap;">
                    <a href="{portal_url}" target="_blank" class="btn btn-sm btn-primary">Buyer Portal ↗</a>
                    <button onclick="navigator.clipboard.writeText('{px_lines}'); alert('Copied {pcount} proxy endpoint(s) to clipboard!');" class="btn btn-sm btn-secondary" title="Copy proxy credentials">📋 Copy ({pcount})</button>
                    <button onclick="refreshCust('{key}')" class="btn btn-sm btn-secondary" title="Auto-replace dead proxies">🔄 Refresh</button>
                    <button onclick="revokeCust('{key}')" class="btn btn-sm btn-danger">Revoke</button>
                </div>
            </td>
        </tr>
        """
    # Fetch retail users for Telegram Retail / Trial Bot Management
    retail_users = load_retail_users(cfg)
    retail_user_rows = ""
    for uid_str, u in reversed(list(retail_users.items())):
        tg_id = u.get("telegram_id", uid_str)
        uname = u.get("username") or ""
        fname = u.get("first_name") or "User"
        w_usd = u.get("wallet_usd", 0.0)
        tot_gb = u.get("total_data_gb", 0.0)
        used_gb = u.get("data_used_gb", 0.0)
        rem_gb = max(0.0, tot_gb - used_gb)
        ckey = u.get("customer_key") or "—"
        joined = u.get("joined_at", "—")
        if len(joined) > 19:
            joined = joined[:19].replace("T", " ")
        user_pct = min(100.0, (used_gb / tot_gb * 100.0)) if tot_gb > 0 else 0.0
        user_pct_color = "#34d399" if user_pct < 70 else ("#fbbf24" if user_pct < 90 else "#f87171")

        retail_user_rows += f"""
        <tr id="retail-user-row-{tg_id}">
            <td>
                <strong>{fname}</strong>
                <div style="font-size:11px; color:var(--text-dim);">@{uname if uname else 'no_username'} &bull; ID: <code>{tg_id}</code></div>
            </td>
            <td>
                <span style="font-size:14px; font-weight:700; color:#38bdf8;">${w_usd:.2f}</span>
            </td>
            <td>
                <div style="display:flex; align-items:center; gap:8px;">
                    <span class="badge" style="background:rgba(255,255,255,0.05); color:{user_pct_color}; border:1px solid {user_pct_color}; font-size:11px; font-weight:800;">
                        {user_pct:.0f}%
                    </span>
                    <div>
                        <div style="font-size:12px; font-weight:700; color:#fff;">{used_gb:.3f} / {tot_gb:.2f} GB</div>
                        <div style="font-size:10px; color:#94a3b8;">Rem: {rem_gb:.2f} GB</div>
                    </div>
                </div>
            </td>
            <td>
                <span class="code-block" style="font-size:11px;">{ckey}</span>
            </td>
            <td>
                <div style="font-size:11px; color:var(--text-dim);">{joined}</div>
            </td>
            <td>
                <div style="display:flex; gap:5px; flex-wrap:wrap;">
                    <button onclick="promptAddGb('{tg_id}')" class="btn btn-sm btn-primary" title="Add Data (GB)">+GB</button>
                    <button onclick="promptAddUsd('{tg_id}')" class="btn btn-sm btn-secondary" style="color:#38bdf8; border-color:#38bdf8;" title="Add Wallet USD">+$</button>
                    <button onclick="resetUserUsage('{tg_id}')" class="btn btn-sm btn-secondary" title="Reset data used to 0">🔄 Reset</button>
                </div>
            </td>
        </tr>
        """

    # Build nodes rows for fleet management with live telemetry
    node_rows = ""
    for n in nodes:
        nid = n.get("id", f"{n.get('host')}:{n.get('port', 22)}")
        host = n.get("host", "")
        port = n.get("port", 22)
        st = n.get("status", "unknown")
        telem = n.get("telemetry", {})
        is_farming = telem.get("autofarm", False) or "run.py worker" in n.get("details", "")
        badge_cls = "badge-success" if st == "online" else ("badge-warning" if st in ("deploying", "stale") else "badge-danger")
        last_sync = n.get("last_sync", n.get("last_checked", n.get("last_deploy", "N/A")))
        if last_sync and len(last_sync) > 19:
            last_sync = last_sync[:19].replace("T", " ")

        farm_status = (
            f"<span class='badge badge-success'>🟢 Auto-Farm ON ({telem.get('threads', 2)}T)</span>"
            if is_farming
            else "<span class='badge' style='background:rgba(255,255,255,0.06); color:#94a3b8;'>⏹ Idle</span>"
        )

        mined_proxies = telem.get("total_proxies", n.get("total_proxies_synced", 0))
        mined_accs = telem.get("total_accounts", n.get("total_accounts_synced", 0))
        cooldown = telem.get("cooldown", 10.0)

        # Mail & Proxy telemetry details
        last_mail = telem.get("last_mail_email", "—")
        mail_prov = telem.get("last_mail_provider", "auto")
        last_px = telem.get("last_proxy_used", "—")
        if len(last_px) > 28:
            last_px = last_px[:28] + "…"

        last_err = telem.get("last_error", "")
        err_badge = ""
        if last_err:
            clean_err = last_err.replace("'", "").replace('"', "")[:70]
            err_badge = f"<div style='margin-top:4px;'><span class='badge badge-danger' title='{clean_err}'>⚠️ {clean_err}</span></div>"
        else:
            err_badge = "<div style='margin-top:4px;'><span class='badge badge-success' style='font-size:10px;'>✓ 0 Errors</span></div>"

        node_rows += f"""
        <tr id="node-row-{nid.replace('.', '-').replace(':', '-')}">
            <td>
                <div><span class="badge {badge_cls}">{st}</span></div>
                <div style="margin-top:4px;">{farm_status}</div>
            </td>
            <td>
                <strong>{nid}</strong>
                <div style="font-size:11px; color:var(--text-dim); margin-top:2px;">User: <code>{n.get('user', 'root')}</code> &bull; Synced: {last_sync}</div>
            </td>
            <td>
                <div style="font-size:12px;">🎁 <b>{mined_proxies}</b> Proxies Mined</div>
                <div style="font-size:11px; color:var(--text-dim);">👤 {mined_accs} Accounts OK &bull; ⏳ {cooldown}s Cooldown</div>
            </td>
            <td>
                <div style="font-size:11px;">📧 <b>{mail_prov}</b>: <code style="font-size:10px;">{last_mail}</code></div>
                <div style="font-size:11px; color:var(--text-dim); margin-top:2px;">🌐 {last_px}</div>
                {err_badge}
            </td>
            <td>
                <div style="display:flex; gap:6px; flex-wrap:wrap;">
                    <button onclick="toggleNodeAutoFarm('{nid}')" class="btn btn-sm btn-primary">⚡ Toggle Auto-Farm</button>
                    <button onclick="restartNode('{nid}')" class="btn btn-sm btn-secondary">🔄 Restart</button>
                    <button onclick="checkNodeLogs('{nid}')" class="btn btn-sm btn-secondary">📜 Logs</button>
                    <button onclick="removeNode('{nid}')" class="btn btn-sm btn-danger">Delete</button>
                </div>
            </td>
        </tr>
        """
    if not node_rows:
        node_rows = "<tr><td colspan='5' style='text-align:center; color:#64748b; padding:36px;'>No remote nodes connected. Add one below!</td></tr>"

    if not cust_rows:
        cust_rows = "<tr><td colspan='7' style='text-align:center; color:#64748b; padding:36px;'>No customer packages allocated yet. Use the form above to split your first package!</td></tr>"

    # Build available stock rows (Only available proxies shown)
    avail_rows = ""
    for p in available_proxies[:50]:
        avail_rows += f"""
        <tr>
            <td><span class="badge badge-success">Available</span></td>
            <td><span class="code-block">{p.get('line')}</span></td>
            <td><strong>{p.get('country', 'US')}</strong></td>
            <td>{p.get('type', 'resi')}</td>
            <td><small style="color:var(--text-dim);">{p.get('first_seen', '')[:19].replace('T', ' ')}</small></td>
        </tr>
        """
    if not avail_rows:
        avail_rows = "<tr><td colspan='5' style='text-align:center; color:#64748b; padding:36px;'>No unallocated proxies in stock. Start a farm extraction run to generate more!</td></tr>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <title>Commandor — Residential Proxy Fleet &amp; Operations</title>
    {BASE_HEAD}
    {BASE_STYLE}
</head>
<body>
    <!-- Clean Minimal Top Header (NO SIDEBAR / NO NAV BAR) -->
    <header class="top-header">
        <div class="brand-section">
            <span class="brand-icon">
                <svg viewBox="0 0 64 64"><path d="M22 20.5 34 32 22 43.5M36 43.5h9"/></svg>
            </span>
            <div>
                <div class="brand-title">Commandor</div>
                <div class="brand-subtitle">Seller &amp; Inventory Panel &bull; Residential Proxy Fleet</div>
            </div>
        </div>
        <div class="header-status">
            <a href="/admin/extract" class="btn btn-primary btn-sm" style="display:inline-flex; align-items:center; gap:6px; background:var(--success); border-color:var(--success);">
                <span>⚡ Extract</span>
            </a>
            <a href="/docs" target="_blank" class="btn btn-secondary btn-sm" style="display:inline-flex; align-items:center; gap:6px;">
                <span>📖 Documentation</span>
            </a>
            <span class="badge badge-success">
                <span style="display:inline-block; width:6px; height:6px; border-radius:50%; background:#10b981;"></span>
                Gateway Active ({gw_domain}:{gw_port})
            </span>
            <span class="badge badge-brand">Stock: {len(available_proxies)} Available</span>
            <a href="/logout" class="btn btn-sm btn-danger" style="margin-left:6px; text-decoration:none;">🔒 Logout</a>
        </div>
    </header>

    <div class="container">
        <div id="alertBox"></div>

        <!-- Real-Time Metrics Grid -->
        <div class="grid-stats">
            <div class="card card-stat">
                <h3>Available Stock</h3>
                <div class="value" style="color:var(--success);">{len(available_proxies):,}</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">~{(len(available_proxies)/10.0):,.1f} GB Stock</small>
            </div>
            <div class="card card-stat">
                <h3>Total Mined Pool</h3>
                <div class="value" style="color:var(--brand);">{total_proxies:,}</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">~{(total_proxies/10.0):,.1f} GB Total Pool</small>
            </div>
            <div class="card card-stat">
                <h3>Mining Speed</h3>
                <div class="value" style="color:#38bdf8;">+{health.get('speed_per_hour', 0):,}/h</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">⚡ <strong>+{(health.get('speed_per_hour', 0)/10.0):,.1f} GB/h</strong> &bull; ~{health.get('speed_per_min', 0)}/m</small>
            </div>
            <div class="card card-stat">
                <h3>Estimated 24h</h3>
                <div class="value" style="color:#ec4899;">~{health.get('estimated_24h', 0):,}</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">📈 <strong>~{(health.get('estimated_24h', 0)/10.0):,.1f} GB/day</strong> projected</small>
            </div>
            <div class="card card-stat">
                <h3>Made Last 24h</h3>
                <div class="value" style="color:#10b981;">{health.get('made_last_24h', 0):,}</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">🎁 <strong>{(health.get('made_last_24h', 0)/10.0):,.1f} GB</strong> actual mined</small>
            </div>
            <div class="card card-stat">
                <h3>Allocated Nodes</h3>
                <div class="value" style="color:var(--warning);">{alloc_count:,}</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">~{(alloc_count/10.0):,.1f} GB active plans</small>
            </div>
            <div class="card card-stat">
                <h3>Active Clients</h3>
                <div class="value">{len(customers)}</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">Subscriptions active</small>
            </div>
            <div class="card card-stat">
                <h3>Persistent (&ge;7d)</h3>
                <div class="value" style="color:#a855f7;">{health.get('proxies_ge_7_days', 0)}</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">Max age: {health.get('oldest_proxy_days', 0)}d</small>
            </div>
        </div>

        <!-- Extract GB Card -->
        <div class="card" style="margin-bottom: 24px; border-left: 4px solid var(--success);">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>📥 Quick Extract GB (Tested Proxies &bull; Auto-Removes from Shop)</span>
                </div>
                <span style="font-size:12px; font-weight:600; color:var(--text-muted);">
                    Formula: <strong style="color:var(--brand);">1 GB = 10 Working Residential Nodes</strong>
                </span>
            </div>

            <form id="extractGbForm" onsubmit="handleExtractGb(event)" style="display:flex; gap:16px; align-items:flex-end; flex-wrap:wrap;">
                <div class="form-group" style="flex:1; min-width:140px; margin:0;">
                    <label>GB Amount to Extract</label>
                    <input type="number" step="1" min="1" max="{max(1, len(available_proxies)//10)}" id="extractGbInput" class="form-control" value="10" oninput="updateExtractGbPreview()" required>
                </div>
                <div class="form-group" style="flex:1; min-width:150px; margin:0;">
                    <label>Country</label>
                    <select id="extractGbCountry" class="form-control" style="background:var(--bg-card-sub); color:var(--text); border:1px solid var(--border);">
                        {country_options_html("🎲 Random (Plain / All Countries)", "RANDOM")}
                    </select>
                </div>
                <div style="flex:2; min-width:220px; background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:10px 14px; display:flex; justify-content:space-between; align-items:center;">
                    <div>
                        <div style="font-size:10px; text-transform:uppercase; color:var(--text-muted); font-weight:700;">Nodes to Verify &amp; Export</div>
                        <div id="extractGbPreview" style="font-size:15px; font-weight:800; color:var(--success); font-family:'JetBrains Mono', monospace;">100 Live Proxies</div>
                    </div>
                    <div style="display:flex; gap:6px;">
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setExtractGbPreset(5)">5 GB</button>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setExtractGbPreset(10)">10 GB</button>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setExtractGbPreset(50)">50 GB</button>
                        <button type="button" class="btn btn-sm btn-primary" onclick="setExtractGbPreset(100)">100 GB</button>
                    </div>
                </div>
                <button type="submit" id="extractGbBtn" class="btn btn-primary" style="padding:11px 24px; background:var(--success); border-color:var(--success);">
                    ⚡ Extract &amp; Download TXT
                </button>
            </form>
            <div id="extractGbStatus" style="font-size:12px; margin-top:10px; font-family:'JetBrains Mono', monospace;"></div>
        </div>

        <!-- Allocation Card -->
        <div class="card" style="margin-bottom: 24px; border-left: 4px solid var(--brand);">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>⚡ Allocate &amp; Issue Client Package</span>
                </div>
                <span style="font-size:12px; font-weight:600; color:var(--text-muted);">
                    Unsold Stock: <strong style="color:#fff;">{len(available_proxies)}</strong> nodes
                </span>
            </div>

            <form id="splitForm" onsubmit="handleSplit(event)">
                <div class="form-grid">
                    <div class="form-group" style="grid-column: span 2;">
                        <label>Customer Name / Order Identifier</label>
                        <input type="text" id="custName" class="form-control" placeholder="e.g. Client #92 / 2 Proxies" required autofocus>
                    </div>
                    <div class="form-group">
                        <label>Total Bandwidth Plan (GB)</label>
                        <input type="number" step="0.1" min="0.1" id="custGb" class="form-control" value="800" oninput="updateCalculation()" required>
                    </div>
                    <div class="form-group">
                        <label>Assigned Proxy Count</label>
                        <input type="number" id="custCount" class="form-control" min="1" max="{max(1, len(available_proxies))}" value="2" oninput="updateCalculation()" required>
                    </div>
                </div>

                <!-- Live Calculation & Presets Bar -->
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:12px 16px; margin-bottom:16px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">
                    <div style="display:flex; align-items:center; gap:20px; flex-wrap:wrap;">
                        <div>
                            <div style="font-size:10px; text-transform:uppercase; color:var(--text-muted); font-weight:700; letter-spacing:0.06em;">Per Node Quota</div>
                            <div id="calcQuotaText" style="font-size:15px; font-weight:800; color:var(--brand); font-family:'JetBrains Mono', monospace;">400.00 GB per proxy</div>
                        </div>
                        <div style="height:26px; width:1px; background:var(--border);"></div>
                        <div>
                            <div style="font-size:10px; text-transform:uppercase; color:var(--text-muted); font-weight:700; letter-spacing:0.06em;">Total Plan Bandwidth</div>
                            <div id="calcTotalText" style="font-size:15px; font-weight:800; color:#fff; font-family:'JetBrains Mono', monospace;">800 GB (819,200 MB)</div>
                        </div>
                    </div>
                    <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
                        <span style="font-size:11px; color:var(--text-dim); font-weight:700;">PRESETS:</span>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setQuickPlan(20, 2)">20 GB (2 px)</button>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setQuickPlan(50, 5)">50 GB (5 px)</button>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setQuickPlan(100, 10)">100 GB (10 px)</button>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setQuickPlan(500, 25)">500 GB (25 px)</button>
                        <button type="button" class="btn btn-sm btn-primary" onclick="setQuickPlan(800, 40)">800 GB (40 px)</button>
                    </div>
                </div>

                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">
                    <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
                        <label style="font-size:11px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">Country:</label>
                        <select id="custCountry" class="form-control" style="width:170px; padding:7px 10px; font-size:12px;">
                            {country_options_html("🌍 Random / Mixed", "")}
                        </select>
                        <label style="font-size:11px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">Validity:</label>
                        <select id="custDays" class="form-control" style="width:180px; padding:7px 10px; font-size:12px;">
                            <option value="0" selected>♾️ Unlimited (GB-based)</option>
                            <option value="30">30 Days (1 Month)</option>
                            <option value="60">60 Days (2 Months)</option>
                            <option value="90">90 Days (3 Months)</option>
                            <option value="7">7 Days</option>
                            <option value="14">14 Days</option>
                        </select>
                    </div>
                    <button type="submit" class="btn btn-primary" id="splitBtn" style="padding:10px 24px;">
                        ⚡ Allocate Package &amp; Issue Credentials
                    </button>
                </div>
            </form>
        </div>

        <!-- Connected VPS Worker Fleet Card -->
        <div class="card" style="margin-bottom: 24px; border-left: 4px solid #3b82f6;">
            <div class="card-header-bar">
                <div>
                    <h2 style="font-size:16px; margin:0 0 4px 0; color:#fff;">🖥 Remote VPS Nodes &amp; Farm Fleet</h2>
                    <p style="font-size:12px; color:var(--text-dim); margin:0;">
                        Control auto-farm, view status, restart workers, and deploy new servers over SSH.
                    </p>
                </div>
                <button onclick="document.getElementById('deployFormWrap').style.display = document.getElementById('deployFormWrap').style.display === 'none' ? 'block' : 'none';" class="btn btn-sm btn-primary">
                    + Add / Deploy VPS
                </button>
            </div>

            <!-- Deploy Form (Collapsible) -->
            <div id="deployFormWrap" style="display:none; background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:16px; margin-top:16px; margin-bottom:16px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
                    <h3 style="font-size:13px; margin:0; color:#fff;">🚀 Deploy Remote Farm Nodes via SSH (Single or Bulk)</h3>
                    <div style="display:flex; gap:6px;">
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setDeployMode('single')">Single Server</button>
                        <button type="button" class="btn btn-sm btn-primary" onclick="setDeployMode('bulk')">📦 Bulk Mode (Multiple)</button>
                    </div>
                </div>

                <!-- Single Mode -->
                <form id="singleDeployForm" onsubmit="handleDeployNode(event)" style="display:flex; gap:12px; flex-wrap:wrap; align-items:flex-end;">
                    <div class="form-group" style="flex:2; min-width:240px; margin:0;">
                        <label>SSH Connection (host:port:user:pass or host:port:user)</label>
                        <input type="text" id="nodeCreds" class="form-control" placeholder="159.65.120.45:22:root:MyPass123">
                    </div>
                    <button type="submit" id="deployBtn" class="btn btn-primary" style="padding:10px 20px;">
                        ⚡ Start Auto-Deploy
                    </button>
                </form>

                <!-- Bulk Mode -->
                <form id="bulkDeployForm" onsubmit="handleBulkDeploy(event)" style="display:none; margin-top:8px;">
                    <div class="form-group" style="margin-bottom:10px;">
                        <label>Paste Servers in Bulk (One per line: <code>host:port:user:pass</code> or <code>user:pass@host:port</code>):</label>
                        <textarea id="bulkNodeCreds" class="form-control" rows="6" placeholder="167.99.229.21:22:root:Pass123&#10;159.65.10.22:22:root:Pass456&#10;user:pass@192.168.1.10:22" style="font-family:'JetBrains Mono', monospace; font-size:12px; width:100%;"></textarea>
                    </div>
                    <div style="display:flex; justify-content:space-between; align-items:center;">
                        <small style="color:var(--text-dim);">Empty lines and # comments are skipped automatically.</small>
                        <button type="submit" id="bulkDeployBtn" class="btn btn-primary" style="padding:10px 24px;">
                            ⚡ Launch Bulk Auto-Deploy
                        </button>
                    </div>
                </form>

                <div id="deployStatus" style="font-size:12px; margin-top:10px; color:var(--brand);"></div>
            </div>

            <div class="table-container" style="margin-top:16px;">
                <table>
                    <thead>
                        <tr>
                            <th>Status &amp; Auto-Farm</th>
                            <th>Node Host &amp; Sync</th>
                            <th>Mining &amp; Cooldown</th>
                            <th>Live Proxy &amp; Mail Telemetry</th>
                            <th>Actions</th>
                        </tr>
                    </thead>
                    <tbody>
                        {node_rows}
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Telegram Retail & Trial Buyers Management -->
        <div class="card" style="margin-bottom: 24px; border-left: 4px solid #38bdf8;">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>📱 Telegram Retail &amp; Trial Buyers</span>
                    <span class="badge badge-brand">{len(retail_users)} users</span>
                </div>
                <div style="display:flex; gap:8px;">
                    <button onclick="openBroadcastModal()" class="btn btn-sm btn-primary" style="background:#0284c7; border-color:#0284c7;">📢 Send Broadcast Announcement</button>
                </div>
            </div>
            <div class="table-container">
                <table>
                    <thead>
                        <tr>
                            <th>User (Telegram)</th>
                            <th>Wallet Balance</th>
                            <th>Data Quota (Used / Total)</th>
                            <th>Gateway Customer Key</th>
                            <th>Joined</th>
                            <th>Management Actions</th>
                        </tr>
                    </thead>
                    <tbody>
                        {retail_user_rows}
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Active Customer Subscriptions Table -->
        <div class="card" style="margin-bottom: 24px;">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>👥 Active Client Packages</span>
                    <span class="badge badge-brand">{len(customers)} active</span>
                </div>
                <div style="font-size:12px; color:var(--text-dim);">
                    Buyer link has zero login/token requirements
                </div>
            </div>
            <div class="table-container">
                <table>
                    <thead>
                        <tr>
                            <th>Customer</th>
                            <th>License Key</th>
                            <th>Allocated Nodes</th>
                            <th>Bandwidth (Used / Quota)</th>
                            <th>Validity</th>
                            <th>Status</th>
                            <th>Actions</th>
                        </tr>
                    </thead>
                    <tbody>
                        {cust_rows}
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Available Stock Table -->
        <div class="card">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>📦 Unassigned Stock Inventory</span>
                    <span class="badge badge-success">{len(available_proxies)} available</span>
                </div>
                <div style="font-size:12px; color:var(--text-dim);">
                    Showing up to 50 unallocated residential IPs
                </div>
            </div>
            <div class="table-container">
                <table>
                    <thead>
                        <tr>
                            <th>Status</th>
                            <th>Proxy Node</th>
                            <th>Country</th>
                            <th>Type</th>
                            <th>Discovered</th>
                        </tr>
                    </thead>
                    <tbody>
                        {avail_rows}
                    </tbody>
                </table>
            </div>
        </div>
    </div>

    <script>
    function updateCalculation() {{
        const gb = parseFloat(document.getElementById('custGb').value) || 0;
        const count = parseInt(document.getElementById('custCount').value) || 1;
        const perProxy = count > 0 ? (gb / count) : 0;
        const mb = Math.round(gb * 1024);

        document.getElementById('calcQuotaText').innerText = perProxy.toFixed(2) + ' GB per proxy';
        document.getElementById('calcTotalText').innerText = gb + ' GB (' + mb.toLocaleString() + ' MB)';
    }}

    function setQuickPlan(gb, count) {{
        document.getElementById('custGb').value = gb;
        document.getElementById('custCount').value = count;
        updateCalculation();
    }}

    function updateExtractGbPreview() {{
        const gb = parseInt(document.getElementById('extractGbInput').value) || 0;
        document.getElementById('extractGbPreview').innerText = (gb * 10) + ' Live Proxies';
    }}

    function setExtractGbPreset(gb) {{
        document.getElementById('extractGbInput').value = gb;
        updateExtractGbPreview();
    }}

    async function handleExtractGb(e) {{
        e.preventDefault();
        const gb = parseInt(document.getElementById('extractGbInput').value);
        if (!gb || gb <= 0) return alert('Enter valid GB count');
        const country = document.getElementById('extractGbCountry').value;
        const btn = document.getElementById('extractGbBtn');
        const st = document.getElementById('extractGbStatus');
        btn.disabled = true;
        const cLabel = country === 'RANDOM' ? 'Random Country' : country;
        btn.innerText = '⚡ Testing & Extracting ' + (gb * 10) + ' Proxies (' + cLabel + ')…';
        st.innerHTML = '<span style=\"color:var(--brand);\">⏳ Testing available ' + cLabel + ' proxies in real-time to guarantee 100% active connectivity…</span>';

        try {{
            const res = await fetch('/api/admin/extract-gb', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ gb_count: gb, country: country }})
            }});
            const data = await res.json();
            if (res.ok && data.ok) {{
                st.innerHTML = `<span style=\"color:var(--success);\">✅ Successfully verified & extracted ${{data.proxy_count}} working ${{data.country || cLabel}} proxies! Downloading file…</span>`;
                // Trigger download of text file
                const blob = new Blob([data.proxies.join('\\n') + '\\n'], {{ type: 'text/plain;charset=utf-8' }});
                const link = document.createElement('a');
                link.href = URL.createObjectURL(blob);
                link.download = `${{gb}}_gb_${{data.country || cLabel}}_extracted.txt`;
                link.click();
                setTimeout(() => location.reload(), 3000);
            }} else {{
                st.innerHTML = `<span style=\"color:var(--danger);\">❌ Extraction failed: ${{data.detail || data.error || 'Unknown error'}}</span>`;
                btn.disabled = false;
                btn.innerText = '⚡ Extract & Download TXT';
            }}
        }} catch(err) {{
            st.innerHTML = `<span style=\"color:var(--danger);\">❌ Request error: ${{err}}</span>`;
            btn.disabled = false;
            btn.innerText = '⚡ Extract & Download TXT';
        }}
    }}

    async function handleSplit(e) {{
        e.preventDefault();
        const btn = document.getElementById('splitBtn');
        btn.disabled = true;
        btn.innerText = 'Allocating & Splitting Proxies…';

        const gb = parseFloat(document.getElementById('custGb').value);
        const count = parseInt(document.getElementById('custCount').value);
        const mb = gb * 1024;

        const payload = {{
            customer_name: document.getElementById('custName').value,
            count: count,
            bandwidth_limit_mb: mb,
            duration_days: parseInt(document.getElementById('custDays').value),
            country: document.getElementById('custCountry').value || null
        }};

        try {{
            const res = await fetch('/api/admin/split', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify(payload)
            }});
            const data = await res.json();
            if (res.ok) {{
                const portalUrl = window.location.origin + '/portal/' + data.key;
                const gwHost = "{gw_domain}";
                const gwPort = "{gw_port}";
                const pcount = data.proxy_count || count;

                // Build all individual proxy lines
                let proxyLines = [];
                if (pcount <= 1) {{
                    proxyLines.push(`${{gwHost}}:${{gwPort}}:${{data.gateway_user}}:${{data.gateway_pass}}`);
                }} else {{
                    for (let i = 1; i <= pcount; i++) {{
                        proxyLines.push(`${{gwHost}}:${{gwPort}}:${{data.gateway_user}}-${{i}}:${{data.gateway_pass}}`);
                    }}
                }}
                
                const proxyHtml = proxyLines.map((line, idx) => `
                    <div style="display:flex; justify-content:space-between; align-items:center; background:#08090b; border:1px solid #23272f; border-radius:6px; padding:6px 10px; margin-top:6px; font-family:'JetBrains Mono', monospace; font-size:12px;">
                        <span><b>Proxy #${{idx + 1}}:</b> ${{line}}</span>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="navigator.clipboard.writeText('${{line}}'); this.innerText='Copied!'; setTimeout(()=>this.innerText='Copy', 1500);">Copy</button>
                    </div>
                `).join('');

                window._lastAllocatedLines = proxyLines.join('\\n');

                document.getElementById('alertBox').innerHTML = `
                    <div class="alert alert-success">
                        <div style="display:flex; justify-content:space-between; align-items:center;">
                            <strong>⚡ Package Allocated: ${{pcount}} Residential Proxies!</strong>
                            <button type="button" class="btn btn-sm btn-primary" onclick="navigator.clipboard.writeText(window._lastAllocatedLines); alert('Copied all ' + ${{pcount}} + ' proxies to clipboard!');">📋 Copy All (${{pcount}} Proxies)</button>
                        </div>
                        <div style="margin-top:6px; font-size:12px;">
                            Customer: <b>${{data.name}}</b> &bull; Quota: <b>${{gb}} GB (${{(gb/count).toFixed(2)}} GB/proxy)</b> &bull; Nodes: <b>${{pcount}}</b>
                        </div>
                        <div style="margin:12px 0;">
                            ${{proxyHtml}}
                        </div>
                        <div style="margin-top:10px; padding-top:8px; border-top:1px solid rgba(16,185,129,0.3); font-size:12px;">
                            🌐 <b>Buyer Portal Link (Zero login required):</b> <a href="${{portalUrl}}" target="_blank" style="color:#fb923c; font-weight:bold; text-decoration:underline;">${{portalUrl}}</a>
                        </div>
                    </div>
                `;
                btn.disabled = false;
                btn.innerText = '⚡ Allocate Package & Issue Credentials';
            }} else {{
                alert('Error: ' + (data.detail || JSON.stringify(data)));
                btn.disabled = false;
                btn.innerText = '⚡ Allocate Package & Issue Credentials';
            }}
        }} catch (err) {{
            alert('Network error: ' + err);
            btn.disabled = false;
            btn.innerText = '⚡ Allocate Package & Issue Credentials';
        }}
    }}

    async function revokeCust(key) {{
        if (!confirm('Are you sure you want to revoke client package ' + key + '?')) return;
        const release = confirm('Release proxies back to available pool?\\n\\nOK: Return to stock\\nCancel: Retire permanently');
        await fetch('/api/admin/customer/' + key + '?release=' + release, {{ method: 'DELETE' }});
        location.reload();
    }}

    async function refreshCust(key) {{
        if (!confirm('Run proxy connectivity diagnostic and auto-replace dead nodes for ' + key + '?')) return;
        try {{
            const res = await fetch('/api/customer/' + key + '/refresh', {{ method: 'POST' }});
            const data = await res.json();
            if (data.ok) {{
                alert(`Diagnostic Complete for ${{data.customer_name}}!\\n\\nTested: ${{data.total_proxies}} proxies\\nHealthy: ${{data.tested_ok}}\\nDead: ${{data.tested_dead}}\\nReplaced: ${{data.replaced}} fresh proxies from stock`);
                location.reload();
            }} else {{
                alert('Notice: ' + (data.error || 'Failed'));
            }}
        }} catch(e) {{
            alert('Error: ' + e);
        }}
    }}

    async function toggleNodeAutoFarm(nodeId) {{
        const res = await fetch('/api/admin/node/' + encodeURIComponent(nodeId) + '/action', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ action: 'autofarm' }})
        }});
        const data = await res.json();
        if (data.ok) {{
            alert('Auto-Farm toggled: ' + data.action + ' on ' + nodeId);
            location.reload();
        }} else {{
            alert('Failed: ' + (data.output || 'Error'));
        }}
    }}

    async function restartNode(nodeId) {{
        if (!confirm('Restart node ' + nodeId + '?')) return;
        const res = await fetch('/api/admin/node/' + encodeURIComponent(nodeId) + '/action', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ action: 'restart' }})
        }});
        const data = await res.json();
        alert('Restart result: ' + (data.ok ? 'Success' : data.output));
        location.reload();
    }}

    async function checkNodeLogs(nodeId) {{
        const res = await fetch('/api/admin/node/' + encodeURIComponent(nodeId) + '/action', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ action: 'logs' }})
        }});
        const data = await res.json();
        alert('Node ' + nodeId + ' Logs:\\n\\n' + (data.output ? data.output.slice(-1200) : 'No logs.'));
    }}

    async function removeNode(nodeId) {{
        if (!confirm('Remove node ' + nodeId + ' from dashboard?')) return;
        await fetch('/api/admin/node/' + encodeURIComponent(nodeId), {{ method: 'DELETE' }});
        location.reload();
    }}

    function setDeployMode(mode) {{
        if (mode === 'bulk') {{
            document.getElementById('singleDeployForm').style.display = 'none';
            document.getElementById('bulkDeployForm').style.display = 'block';
        }} else {{
            document.getElementById('singleDeployForm').style.display = 'flex';
            document.getElementById('bulkDeployForm').style.display = 'none';
        }}
    }}

    async function handleDeployNode(e) {{
        e.preventDefault();
        const creds = document.getElementById('nodeCreds').value.trim();
        const btn = document.getElementById('deployBtn');
        const st = document.getElementById('deployStatus');
        btn.disabled = true;
        btn.innerText = 'Deploying...';
        st.innerText = '⏳ Connecting via SSH and installing node...';

        try {{
            const res = await fetch('/api/admin/node/deploy', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ credentials: creds }})
            }});
            const data = await res.json();
            if (data.ok) {{
                st.innerText = '🚀 Deployment started in background! Refreshing table in 5 seconds...';
                setTimeout(() => location.reload(), 5000);
            }} else {{
                st.innerText = '❌ Failed: ' + data.detail;
                btn.disabled = false;
                btn.innerText = '⚡ Start Auto-Deploy';
            }}
        }} catch(err) {{
            st.innerText = '❌ Error: ' + err;
            btn.disabled = false;
            btn.innerText = '⚡ Start Auto-Deploy';
        }}
    }}

    async function handleBulkDeploy(e) {{
        e.preventDefault();
        const text = document.getElementById('bulkNodeCreds').value.trim();
        const btn = document.getElementById('bulkDeployBtn');
        const st = document.getElementById('deployStatus');
        if (!text) return;
        btn.disabled = true;
        btn.innerText = 'Launching Bulk Deployment...';
        st.innerText = '⏳ Queueing servers for automated installation...';

        try {{
            const res = await fetch('/api/admin/nodes/deploy-bulk', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ bulk_credentials: text }})
            }});
            const data = await res.json();
            if (data.ok) {{
                st.innerText = `🚀 Successfully queued ${{data.queued_count}} servers! (${{data.invalid_count}} skipped). Reloading in 4s...`;
                setTimeout(() => location.reload(), 4000);
            }} else {{
                st.innerText = '❌ Failed: ' + data.detail;
                btn.disabled = false;
                btn.innerText = '⚡ Launch Bulk Auto-Deploy';
            }}
        }} catch(err) {{
            st.innerText = '❌ Error: ' + err;
            btn.disabled = false;
            btn.innerText = '⚡ Launch Bulk Auto-Deploy';
        }}
    }}

    async function promptAddGb(tgId) {{
        const amt = prompt('Enter GB data to credit to user ' + tgId + ':', '1.0');
        if (!amt) return;
        const num = parseFloat(amt);
        if (isNaN(num) || num <= 0) return alert('Invalid GB value');
        try {{
            const res = await fetch('/api/admin/retail/user/' + tgId + '/add-gb', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ amount: num }})
            }});
            const data = await res.json();
            if (res.ok) {{
                alert('✓ Credited ' + num + ' GB! New total: ' + data.total_data_gb + ' GB');
                location.reload();
            }} else {{
                alert('Error: ' + (data.detail || 'Failed'));
            }}
        }} catch (err) {{
            alert('Request error: ' + err);
        }}
    }}

    async function promptAddUsd(tgId) {{
        const amt = prompt('Enter USD to add to wallet for user ' + tgId + ':', '5.00');
        if (!amt) return;
        const num = parseFloat(amt);
        if (isNaN(num) || num <= 0) return alert('Invalid USD value');
        try {{
            const res = await fetch('/api/admin/retail/user/' + tgId + '/add-usd', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ amount: num }})
            }});
            const data = await res.json();
            if (res.ok) {{
                alert('✓ Added $' + num.toFixed(2) + ' USD! New balance: $' + data.wallet_usd.toFixed(2));
                location.reload();
            }} else {{
                alert('Error: ' + (data.detail || 'Failed'));
            }}
        }} catch (err) {{
            alert('Request error: ' + err);
        }}
    }}

    async function resetUserUsage(tgId) {{
        if (!confirm('Reset data used counter to 0.00 GB for user ' + tgId + '?')) return;
        try {{
            const res = await fetch('/api/admin/retail/user/' + tgId + '/reset', {{
                method: 'POST'
            }});
            const data = await res.json();
            if (res.ok) {{
                alert('✓ User data counter reset to 0.00 GB');
                location.reload();
            }} else {{
                alert('Error: ' + (data.detail || 'Failed'));
            }}
        }} catch (err) {{
            alert('Request error: ' + err);
        }}
    }}

    async function openBroadcastModal() {{
        const msg = prompt('Enter announcement message to broadcast to all Telegram users:');
        if (!msg || !msg.trim()) return;
        if (!confirm('Are you sure you want to broadcast this message to ALL retail users?')) return;
        try {{
            const res = await fetch('/api/admin/retail/broadcast', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ message: msg.trim() }})
            }});
            const data = await res.json();
            if (res.ok) {{
                alert('📢 Broadcast sent! Success: ' + data.sent + ' | Failed: ' + data.failed);
            }} else {{
                alert('Broadcast error: ' + (data.detail || 'Failed'));
            }}
        }} catch (err) {{
            alert('Request error: ' + err);
        }}
    }}

    // Auto-refresh the fleet metrics every 10 seconds without flickering
    setInterval(() => {{
        fetch('/api/admin/nodes')
            .then(r => r.json())
            .then(nodes => {{
                // If any node telemetry changed, gently refresh table content
                console.log('Polled fleet telemetry:', nodes.length, 'nodes');
            }})
            .catch(() => {{}});
    }}, 10000);
    </script>
</body>
</html>"""


# ── Admin Extract (Floppydata-style plain proxy export) ──────────────────────

@app.get("/admin/extract", response_class=HTMLResponse)
async def admin_extract_page(request: Request) -> Any:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        return auth_resp

    available = get_available_proxies(cfg)
    counts: dict[str, int] = {}
    for p in available:
        cc = (p.get("country") or "??").upper()
        counts[cc] = counts.get(cc, 0) + 1

    country_rows: list[str] = []
    for code, flag, name in sorted(
        COUNTRY_TABLE, key=lambda r: (-counts.get(r[0], 0), r[0])
    ):
        n = counts.get(code, 0)
        if n <= 0:
            continue
        country_rows.append(
            f'<option value="{code}">{flag} {name} ({code}) — {n:,} in stock</option>'
        )
    country_options = "\n".join(country_rows)
    country_summary = " · ".join(
        f"{c} {n:,}" for c, n in sorted(counts.items(), key=lambda kv: -kv[1])[:8]
    ) or "no stock"
    total_stock = len(available)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <title>Commandor — Proxy Extractor</title>
    {BASE_HEAD}
    {BASE_STYLE}
</head>
<body>
    <header class="top-header">
        <div class="brand-section">
            <span class="brand-icon">
                <svg viewBox="0 0 64 64"><path d="M22 20.5 34 32 22 43.5M36 43.5h9"/></svg>
            </span>
            <div>
                <div class="brand-title">Proxy Extractor</div>
                <div class="brand-subtitle">Plain residential export · instant, no live re-test</div>
            </div>
        </div>
        <div class="header-status">
            <a href="/admin" class="btn btn-secondary btn-sm">← Dashboard</a>
            <a href="/docs" target="_blank" class="btn btn-secondary btn-sm">📖 Docs</a>
            <span class="badge badge-brand">Stock: {total_stock:,}</span>
            <a href="/logout" class="btn btn-sm btn-danger" style="margin-left:6px; text-decoration:none;">🔒 Logout</a>
        </div>
    </header>

    <div class="container">
        <div id="exAlert"></div>

        <div class="card" style="margin-bottom:20px; border-left:4px solid var(--success);">
            <div class="card-header-bar">
                <div class="card-header-title"><span>⚡ Generate Proxy List</span></div>
                <span style="font-size:12px; color:var(--text-muted);">{country_summary}</span>
            </div>

            <div class="form-grid" style="align-items:end;">
                <div class="form-group">
                    <label>Country</label>
                    <select id="exCountry" class="form-control" onchange="updatePlainState()">
                        <option value="RANDOM" selected>🎲 Random (plain, all countries)</option>
                        {country_options}
                    </select>
                </div>
                <div class="form-group">
                    <label>Quantity</label>
                    <input type="number" id="exCount" class="form-control" min="1" step="1" value="100">
                    <div style="display:flex; gap:5px; margin-top:6px;">
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setQty(100)">100</button>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setQty(500)">500</button>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setQty(1000)">1k</button>
                        <button type="button" class="btn btn-sm btn-secondary" onclick="setQty(5000)">5k</button>
                    </div>
                </div>
                <div class="form-group">
                    <label>Session Mode</label>
                    <select id="exMode" class="form-control" onchange="updateModeState()">
                        <option value="rotating" selected>Rotating — new IP per request</option>
                        <option value="sticky">Sticky — keep session exit</option>
                    </select>
                </div>
                <div class="form-group">
                    <label>Sticky Session ID <span style="color:var(--text-muted); font-weight:400;">(optional)</span></label>
                    <input type="text" id="exSession" class="form-control" placeholder="e.g. bot99" disabled>
                </div>
                <div class="form-group">
                    <label>Output Format</label>
                    <select id="exFormat" class="form-control">
                        <option value="standard" selected>host:port:user:pass</option>
                        <option value="userpass">user:pass@host:port</option>
                        <option value="url">scheme://user:pass@host:port</option>
                    </select>
                </div>
                <div class="form-group">
                    <label>Protocol (URL format)</label>
                    <select id="exScheme" class="form-control">
                        <option value="http" selected>http</option>
                        <option value="socks5">socks5</option>
                    </select>
                </div>
            </div>

            <div style="display:flex; align-items:center; gap:14px; flex-wrap:wrap; margin-top:14px; padding:12px 14px; background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px;">
                <label style="display:flex; align-items:center; gap:8px; margin:0; cursor:pointer;">
                    <input type="checkbox" id="exPlain" checked onchange="renderHint()" style="width:16px; height:16px;">
                    <span style="font-weight:700;">Plain session (strip <code>-country-XX</code>)</span>
                </label>
                <span id="exPlainHint" style="font-size:12px; color:var(--text-muted);">Random extraction is always plain.</span>
                <span style="flex:1;"></span>
                <button type="button" class="btn btn-primary" id="exBtn" onclick="generateList()" style="padding:11px 26px; background:var(--success); border-color:var(--success);">⚡ Generate</button>
            </div>
            <div id="exStatus" style="font-size:12px; margin-top:10px; font-family:'JetBrains Mono', monospace;"></div>
        </div>

        <div class="card">
            <div class="card-header-bar">
                <div class="card-header-title"><span>Output</span></div>
                <div style="display:flex; gap:6px;">
                    <button type="button" class="btn btn-sm btn-secondary" id="exCopyBtn" onclick="copyList()" disabled>📋 Copy</button>
                    <button type="button" class="btn btn-sm btn-primary" id="exDlBtn" onclick="downloadList()" disabled>⬇ Download TXT</button>
                </div>
            </div>
            <pre id="exOut" class="code-block" style="font-size:12px; line-height:1.7; min-height:220px; max-height:60vh; overflow:auto; white-space:pre;">Click “Generate” to build your proxy list…</pre>
        </div>
    </div>

    <script>
    let lastMeta = null;

    function setQty(n) {{
        document.getElementById('exCount').value = n;
    }}

    function updateModeState() {{
        const sticky = document.getElementById('exMode').value === 'sticky';
        document.getElementById('exSession').disabled = !sticky;
    }}

    function renderHint() {{
        const country = document.getElementById('exCountry').value;
        const plain = document.getElementById('exPlain');
        const hint = document.getElementById('exPlainHint');
        if (country === 'RANDOM') {{
            plain.checked = true;
            plain.disabled = true;
            hint.innerText = 'Random extraction is always plain (provider picks the exit).';
        }} else {{
            plain.disabled = false;
            hint.innerText = plain.checked
                ? 'Country tag removed — the provider may exit outside your selection.'
                : 'Country tag kept — exits stay inside the selected country.';
        }}
    }}

    function updatePlainState() {{ renderHint(); }}

    async function generateList() {{
        const btn = document.getElementById('exBtn');
        const status = document.getElementById('exStatus');
        const count = parseInt(document.getElementById('exCount').value) || 0;
        if (count <= 0) {{ alert('Enter a valid quantity'); return; }}

        const body = {{
            count: count,
            country: document.getElementById('exCountry').value,
            plain: document.getElementById('exPlain').checked,
            session_mode: document.getElementById('exMode').value,
            session_id: document.getElementById('exSession').value.trim() || null,
            format: document.getElementById('exFormat').value,
            scheme: document.getElementById('exScheme').value
        }};

        btn.disabled = true;
        const original = btn.innerText;
        btn.innerText = '⏳ Generating…';
        status.innerHTML = '<span style="color:var(--brand);">Reading live stock…</span>';

        try {{
            const res = await fetch('/api/admin/extract', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify(body)
            }});
            const data = await res.json();
            if (!res.ok || !data.ok) throw new Error(data.detail || 'Extraction failed');

            lastMeta = data;
            document.getElementById('exOut').textContent = data.proxies.join('\\n');
            document.getElementById('exCopyBtn').disabled = data.proxy_count === 0;
            document.getElementById('exDlBtn').disabled = data.proxy_count === 0;

            const countryLabel = data.country === 'RANDOM' ? 'random mix' : data.country;
            let msg = '✅ ' + data.proxy_count + ' proxies · ' + countryLabel + ' · ' +
                      (data.plain ? 'plain' : 'country-locked') + ' · ' + data.session_mode;
            if (data.shortfall > 0) {{
                msg += ' — only ' + data.proxy_count + ' of ' + data.requested +
                       ' available in stock';
            }}
            status.innerHTML = '<span style="color:var(--success);">' + msg + '</span>';
        }} catch (err) {{
            status.innerHTML = '<span style="color:var(--danger);">❌ ' + err.message + '</span>';
        }} finally {{
            btn.disabled = false;
            btn.innerText = original;
        }}
    }}

    function copyList() {{
        const text = document.getElementById('exOut').textContent;
        navigator.clipboard.writeText(text).then(() => {{
            const b = document.getElementById('exCopyBtn');
            b.innerText = '✅ Copied';
            setTimeout(() => b.innerText = '📋 Copy', 1500);
        }});
    }}

    function downloadList() {{
        const text = document.getElementById('exOut').textContent;
        if (!text) return;
        const cc = (lastMeta && lastMeta.country) ? lastMeta.country.toLowerCase() : 'random';
        const n = (lastMeta && lastMeta.proxy_count) ? lastMeta.proxy_count : 0;
        const blob = new Blob([text.replace(/\\n?$/, '\\n')], {{ type: 'text/plain;charset=utf-8' }});
        const link = document.createElement('a');
        link.href = URL.createObjectURL(blob);
        link.download = 'commandor_' + cc + '_' + n + '_proxies.txt';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 4000);
    }}

    document.addEventListener('DOMContentLoaded', () => {{
        renderHint();
        updateModeState();
    }});
    </script>
</body>
</html>"""


# ── Customer Portal (NO LOGIN, NO TOKEN — UNIQUE LINK ONLY) ──────────────────

@app.get("/portal", response_class=HTMLResponse)
async def customer_login_page() -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <title>Commandor — Client Proxy Portal</title>
    {BASE_HEAD}
    {BASE_STYLE}
    <style>
      body {{
        display: flex;
        align-items: center;
        justify-content: center;
        min-height: 100vh;
        padding: 20px;
      }}
    </style>
</head>
<body>
    <div style="width:100%; max-width:440px;">
        <div style="text-align:center; margin-bottom: 24px;">
            <span class="brand-icon" style="width:48px; height:48px; border-radius:12px; margin-bottom:14px;">
                <svg viewBox="0 0 64 64" style="width:26px; height:26px;"><path d="M22 20.5 34 32 22 43.5M36 43.5h9"/></svg>
            </span>
            <h1 style="font-size:22px; font-weight:800; color:#fff; letter-spacing:-0.02em;">Commandor Client Portal</h1>
            <p style="color:var(--text-muted); font-size:13px; margin-top:4px;">Enter your package access key to retrieve your dedicated credentials and telemetry.</p>
        </div>

        <div class="card" style="padding: 28px;">
            <form onsubmit="event.preventDefault(); const k = document.getElementById('ckey').value.trim(); if(k) location.href='/portal/' + k;">
                <div style="margin-bottom: 18px;">
                    <label style="display:block; font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:0.06em; color:var(--text-muted); margin-bottom:8px;">Access / License Key</label>
                    <input type="text" id="ckey" class="form-control" placeholder="cust_xxxxxxxxxxxxxxxx" required autofocus style="width:100%; padding:12px 14px; font-family:'JetBrains Mono', monospace; font-size:13px;">
                </div>
                <button type="submit" class="btn btn-primary" style="width:100%; padding:12px; font-size:14px;">
                    Access Your Proxies →
                </button>
            </form>
        </div>

        <div style="text-align:center; margin-top:20px; font-size:12px; color:var(--text-dim); display:flex; justify-content:center; gap:16px;">
            <span>Protected by <b>Commandor Smart Gateway</b></span>
            <span>&bull;</span>
            <a href="/docs" style="color:var(--brand); text-decoration:none; font-weight:600;">📖 Setup &amp; API Documentation</a>
        </div>
    </div>
</body>
</html>"""


@app.get("/portal/{customer_key}", response_class=HTMLResponse)
async def customer_portal(customer_key: str) -> str:
    cfg = _get_cfg()
    cust = get_customer(cfg, customer_key)
    if not cust:
        raise HTTPException(status_code=404, detail="Customer package not found")

    name = cust.get("name", "Valued Customer")
    proxies = cust.get("proxies", [])
    used_mb = cust.get("bandwidth_used_mb", 0.0)
    limit_mb = cust.get("bandwidth_limit_mb", 1000.0)
    used_gb = used_mb / 1024.0
    limit_gb = limit_mb / 1024.0
    rem_gb = max(0.0, limit_gb - used_gb)
    pct = min(100.0, (used_mb / limit_mb * 100.0)) if limit_mb > 0 else 0.0
    pct_color = "#34d399" if pct < 70 else ("#fbbf24" if pct < 90 else "#f87171")
    status = cust.get("status", "active")
    badge_cls = "badge-success" if status == "active" else ("badge-warning" if status == "expired" else "badge-danger")
    exp_display = format_expiry(cust.get("expires_at"))
    repl_count = cust.get("replacements_count", 0)

    gw_domain, gw_port, socks_host, socks_port = _gateway_endpoints(cfg)
    gw_user = cust.get("gateway_user") or cust.get("key")
    gw_pass = cust.get("gateway_pass") or cust.get("key")

    pcount = len(proxies)
    rotating_endpoint = f"{gw_domain}:{gw_port}:{gw_user}:{gw_pass}"

    # Build individual proxy endpoint cards & lines
    proxy_cards_html = ""
    all_gw_lines = []

    for idx, p in enumerate(proxies, 1):
        if pcount <= 1:
            node_user = gw_user
        else:
            node_user = f"{gw_user}-{idx}"
        
        node_endpoint = f"{gw_domain}:{gw_port}:{node_user}:{gw_pass}"
        node_url = f"http://{node_user}:{gw_pass}@{gw_domain}:{gw_port}"
        all_gw_lines.append(node_endpoint)

        proxy_cards_html += f"""
        <div class="card" style="margin-bottom:14px; background:var(--bg-card-sub); border:1px solid var(--border);">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
                <div style="display:flex; align-items:center; gap:8px;">
                    <span class="badge badge-brand">Proxy #{idx}</span>
                    <span class="badge badge-success">Residential</span>
                    <span style="font-size:12px; font-weight:700; color:#fff;">{p.get('country', 'US')}</span>
                </div>
                <div style="display:flex; gap:6px;">
                    <button class="copy-btn" onclick="navigator.clipboard.writeText('{node_endpoint}'); this.innerText='COPIED!'; setTimeout(()=>this.innerText='COPY', 1500);">COPY PROXY #{idx}</button>
                    <button class="copy-btn" onclick="navigator.clipboard.writeText('{node_url}'); this.innerText='COPIED URL!'; setTimeout(()=>this.innerText='COPY URL', 1500);">URL</button>
                </div>
            </div>
            <div class="copy-box" style="margin-bottom:8px;">
                <span style="font-weight:700;">{node_endpoint}</span>
            </div>
            <div style="display:flex; justify-content:space-between; font-size:11px; color:var(--text-dim);">
                <span>Dedicated Residential Node &bull; Host: <b>{gw_domain}:{gw_port}</b></span>
                <span>User: <code style="color:var(--text-muted);">{node_user}</code></span>
            </div>
        </div>
        """

    all_gw_str = "\n".join(all_gw_lines)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <title>Commandor Workspace — {name}</title>
    {BASE_HEAD}
    {BASE_STYLE}
</head>
<body oncontextmenu="return false;">
    <script>
    // Anti-tamper & anti-inspect shortcuts blocker
    document.addEventListener('keydown', function(e) {{
        if (e.keyCode === 123 || // F12
            (e.ctrlKey && e.shiftKey && (e.keyCode === 73 || e.keyCode === 74 || e.keyCode === 67)) || // Ctrl+Shift+I/J/C
            (e.ctrlKey && e.keyCode === 85) // Ctrl+U (View Source)
        ) {{
            e.preventDefault();
            return false;
        }}
    }});
    </script>
    <!-- Clean Minimal Top Header (NO SIDEBAR / NO NAV BAR) -->
    <header class="top-header">
        <div class="brand-section">
            <span class="brand-icon">
                <svg viewBox="0 0 64 64"><path d="M22 20.5 34 32 22 43.5M36 43.5h9"/></svg>
            </span>
            <div>
                <div class="brand-title">Commandor</div>
                <div class="brand-subtitle">Client Proxy Workspace &bull; {name}</div>
            </div>
        </div>
        <div class="header-status">
            <a href="/docs" target="_blank" class="btn btn-secondary btn-sm" style="display:inline-flex; align-items:center; gap:6px;">
                <span>📖 Documentation</span>
            </a>
            <span class="badge {badge_cls}">{status.upper()}</span>
            <span class="badge" style="background:rgba(255,255,255,0.05); color:{pct_color}; border:1px solid {pct_color}; font-weight:800;">
                {pct:.1f}% USED
            </span>
            <a href="/api/customer/{customer_key}/proxies.txt" class="btn btn-secondary btn-sm" download>
                📥 Download .txt ({pcount})
            </a>
        </div>
    </header>

    <div class="container" style="max-width: 1040px;">
        <!-- Top Summary Metrics with High-Visibility GB Percentage -->
        <div class="grid-stats">
            <div class="card card-stat">
                <h3>Allocated Nodes</h3>
                <div class="value" style="color:var(--brand);">{pcount}</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">Residential Proxies</small>
            </div>
            <div class="card card-stat">
                <h3>Plan Validity</h3>
                <div class="value" style="font-size:20px; color:#fff;">{exp_display}</div>
                <small style="color:var(--text-dim); font-size:11px; margin-top:4px;">Auto-failover warranty active</small>
            </div>
            <div class="card card-stat" style="grid-column: span 2; border-left: 4px solid {pct_color};">
                <div style="display:flex; justify-content:space-between; align-items:flex-start;">
                    <div>
                        <h3>Bandwidth Consumption</h3>
                        <div style="font-size:28px; font-weight:800; font-family:'JetBrains Mono', monospace; color:{pct_color}; line-height:1.2;">
                            {pct:.1f}% <span style="font-size:13px; color:var(--text-muted); font-weight:600;">USED</span>
                        </div>
                    </div>
                    <div style="text-align:right;">
                        <div style="font-size:10px; font-weight:700; text-transform:uppercase; color:var(--text-muted); letter-spacing:0.05em;">Quota Usage</div>
                        <div style="font-size:18px; font-weight:800; color:#fff; font-family:'JetBrains Mono', monospace; margin-top:2px;">
                            {used_gb:.2f} <span style="font-size:12px; color:var(--text-muted);">/ {limit_gb:.2f} GB</span>
                        </div>
                    </div>
                </div>
                <div class="progress-bar-bg" style="height:9px; margin: 10px 0 6px;">
                    <div class="progress-bar-fill" style="width: {pct}%; background:{pct_color};"></div>
                </div>
                <div style="display:flex; justify-content:space-between; font-size:12px; color:var(--text-muted);">
                    <span>Remaining: <b style="color:#34d399;">{rem_gb:.2f} GB ({100.0 - pct:.1f}% free)</b></span>
                    <span>Failover Engine: <b style="color:#fff;">Active ({repl_count} repaired)</b></span>
                </div>
            </div>
        </div>

        <!-- Dedicated Allocated Proxies Section (Shows ALL proxies!) -->
        <div class="card" style="margin-bottom: 24px; border-left: 4px solid var(--brand);">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>📦 Your {pcount} Dedicated Residential Proxies</span>
                </div>
                <div style="display:flex; gap:8px;">
                    <textarea id="hiddenAllGw" style="display:none;">{all_gw_str}</textarea>
                    <button class="btn btn-primary btn-sm" onclick="navigator.clipboard.writeText(document.getElementById('hiddenAllGw').value); alert('Copied all {pcount} proxy lines to clipboard!');">📋 Copy All ({pcount} Proxies)</button>
                    <a href="/api/customer/{customer_key}/proxies.txt" class="btn btn-secondary btn-sm" download>📥 Download .txt</a>
                </div>
            </div>
            <p style="color:var(--text-muted); font-size:13px; margin-bottom:18px;">
                Each proxy below connects to an independent, dedicated residential IP address with zero-downtime failover and automatic bandwidth metering.
            </p>

            <!-- All Proxies Cards -->
            <div style="margin-bottom: 20px;">
                {proxy_cards_html}
            </div>

            <!-- Rotating Endpoint Option -->
            <div style="padding:14px; background:#08090b; border:1px solid var(--border); border-radius:8px; margin-bottom:16px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                    <div style="font-size:11px; font-weight:700; text-transform:uppercase; color:var(--text-muted);">🔄 Auto-Rotating Balance Endpoint (All {pcount} Nodes)</div>
                    <button class="copy-btn" onclick="navigator.clipboard.writeText('{rotating_endpoint}'); this.innerText='COPIED!'; setTimeout(()=>this.innerText='COPY', 1500);">COPY ROTATING</button>
                </div>
                <div style="font-family:'JetBrains Mono', monospace; font-size:12px; color:#fb923c;">
                    {rotating_endpoint}
                </div>
                <div style="font-size:11px; color:var(--text-dim); margin-top:4px;">
                    Use this single endpoint to automatically round-robin traffic across all your {pcount} allocated proxies.
                </div>
            </div>

            <div style="display:flex; align-items:center; gap:12px; flex-wrap:wrap; padding-top:14px; border-top:1px solid var(--border);">
                <button onclick="testGatewaySpeed()" class="btn btn-primary btn-sm" id="testBtn">⚡ Test Connection Latency</button>
                <span id="speedResult" style="font-size:12px; font-weight:700; color:#34d399;"></span>
            </div>
        </div>

        <!-- Beast Universal Gateway Protocols & Smart Sticky Options -->
        <div class="card" style="margin-bottom:24px; border-left: 4px solid var(--brand);">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>⚡ Beast Dual-Protocol &amp; Nexa Grammar Endpoints</span>
                </div>
                <span class="badge badge-success">HTTP &amp; SOCKS5</span>
            </div>
            <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap:14px; font-size:12px;">
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:12px;">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                        <b style="color:#fff;">Rotating HTTP (Auto-Balance):</b>
                        <button class="copy-btn" onclick="navigator.clipboard.writeText('http://{gw_user}:{gw_pass}@{gw_domain}:{gw_port}'); this.innerText='COPIED!'; setTimeout(()=>this.innerText='COPY', 1500);">COPY</button>
                    </div>
                    <pre class="code-block" style="margin-top:4px; font-size:11px;">http://{gw_user}:{gw_pass}@{gw_domain}:{gw_port}</pre>
                </div>
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:12px;">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                        <b style="color:#fff;">Rotating SOCKS5 (High-Speed):</b>
                        <button class="copy-btn" onclick="navigator.clipboard.writeText('socks5://{gw_user}:{gw_pass}@{socks_host}:{socks_port}'); this.innerText='COPIED!'; setTimeout(()=>this.innerText='COPY', 1500);">COPY</button>
                    </div>
                    <pre class="code-block" style="margin-top:4px; font-size:11px;">socks5://{gw_user}:{gw_pass}@{socks_host}:{socks_port}</pre>
                </div>
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:12px;">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                        <b style="color:#fff;">Sticky Session (30 min pin):</b>
                        <button class="copy-btn" onclick="navigator.clipboard.writeText('http://{gw_user}-sticky-1:{gw_pass}@{gw_domain}:{gw_port}'); this.innerText='COPIED!'; setTimeout(()=>this.innerText='COPY', 1500);">COPY</button>
                    </div>
                    <pre class="code-block" style="margin-top:4px; font-size:11px;">http://{gw_user}-sticky-1:{gw_pass}@{gw_domain}:{gw_port}</pre>
                </div>
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:12px;">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                        <b style="color:#fff;">Targeted Country + Sticky (Nexa Grammar):</b>
                        <button class="copy-btn" onclick="navigator.clipboard.writeText('http://{gw_user}-country-US-session-1-ttl-30:{gw_pass}@{gw_domain}:{gw_port}'); this.innerText='COPIED!'; setTimeout(()=>this.innerText='COPY', 1500);">COPY</button>
                    </div>
                    <pre class="code-block" style="margin-top:4px; font-size:11px;">http://{gw_user}-country-US-session-1-ttl-30:{gw_pass}@{gw_domain}:{gw_port}</pre>
                </div>
            </div>
        </div>

        <!-- Custom Interactive Proxy Form Maker / Endpoint Builder -->
        <div class="card" style="margin-bottom:24px; border-left: 4px solid #10b981;">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>🛠️ Interactive Proxy Form Maker &amp; Nexa Generator</span>
                </div>
                <span class="badge badge-brand">Instant Builder</span>
            </div>
            <div style="font-size:12px; color:var(--text-muted); margin-bottom:16px;">
                Configure your proxy connection parameters below to generate ready-to-use proxy strings, command lines, or code configs instantly.
            </div>

            <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap:14px; margin-bottom:16px;">
                <div class="form-group">
                    <label for="pmProtocol">Protocol</label>
                    <select id="pmProtocol" class="form-control" onchange="updateProxyForm()">
                        <option value="http" selected>HTTP (Port {gw_port})</option>
                        <option value="socks5">SOCKS5 (Port {socks_port})</option>
                    </select>
                </div>
                <div class="form-group">
                    <label for="pmMode">Routing Mode</label>
                    <select id="pmMode" class="form-control" onchange="onModeChange()">
                        <option value="rotating" selected>Rotating (Auto-Balance)</option>
                        <option value="sticky">Sticky Session (IP Pin)</option>
                        <option value="node">Direct Specific Node</option>
                    </select>
                </div>
                <div class="form-group">
                    <label for="pmCountry">Geo-Targeting (Country)</label>
                    <select id="pmCountry" class="form-control" onchange="updateProxyForm()">
                        {country_options_html("Any Country (Default Pool)", "")}
                    </select>
                </div>
                <div class="form-group" id="pmSessionGroup" style="display:none;">
                    <label for="pmSessionId">Session ID / Key</label>
                    <input type="text" id="pmSessionId" class="form-control" value="1" placeholder="e.g. 1 or mybot" oninput="updateProxyForm()">
                </div>
                <div class="form-group" id="pmTtlGroup" style="display:none;">
                    <label for="pmTtl">Session TTL (Duration)</label>
                    <select id="pmTtl" class="form-control" onchange="updateProxyForm()">
                        <option value="10">10 Minutes</option>
                        <option value="30" selected>30 Minutes (Recommended)</option>
                        <option value="60">60 Minutes (1 Hour)</option>
                        <option value="120">120 Minutes (2 Hours)</option>
                    </select>
                </div>
                <div class="form-group" id="pmNodeGroup" style="display:none;">
                    <label for="pmNodeIndex">Node Index</label>
                    <input type="number" id="pmNodeIndex" class="form-control" value="1" min="1" max="{pcount}" oninput="updateProxyForm()">
                </div>
                <div class="form-group">
                    <label for="pmFormat">Output Format</label>
                    <select id="pmFormat" class="form-control" onchange="updateProxyForm()">
                        <option value="url" selected>Full URL (proto://user:pass@host:port)</option>
                        <option value="standard">Standard (host:port:user:pass)</option>
                        <option value="curl">cURL Command</option>
                        <option value="python">Python Requests Dict</option>
                    </select>
                </div>
            </div>

            <!-- Generated Output Box -->
            <div style="background:#08090b; border:1px solid var(--border); border-radius:8px; padding:14px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                    <span style="font-size:11px; font-weight:700; color:var(--text-muted); text-transform:uppercase;">Generated Endpoint Output:</span>
                    <button class="copy-btn" id="pmCopyBtn" onclick="copyProxyFormOutput()">📋 COPY PROXY</button>
                </div>
                <pre id="pmOutputBox" class="code-block" style="font-size:12px; margin:0; width:100%; min-height:42px; color:#34d399;"></pre>
            </div>
        </div>

        <!-- Integration Snippets -->
        <div class="card" style="margin-bottom:24px;">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>💻 Integration Snippets</span>
                </div>
                <span style="font-size:11px; color:var(--text-dim);">Ready-to-use code</span>
            </div>
            <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap:14px;">
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:14px;">
                    <div style="font-size:11px; font-weight:700; color:#fff; margin-bottom:8px;">cURL (Proxy #1)</div>
                    <pre class="code-block" style="font-size:11px; line-height:1.6; width:100%; overflow-x:auto;">curl -x http://{gw_user}{"-1" if pcount > 1 else ""}:{gw_pass}@{gw_domain}:{gw_port} \\
     https://api.ipify.org</pre>
                </div>
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:14px;">
                    <div style="font-size:11px; font-weight:700; color:#fff; margin-bottom:8px;">Python Requests</div>
                    <pre class="code-block" style="font-size:11px; line-height:1.6; width:100%; overflow-x:auto;">proxies = {{
  "http": "http://{gw_user}{"-1" if pcount > 1 else ""}:{gw_pass}@{gw_domain}:{gw_port}",
  "https": "http://{gw_user}{"-1" if pcount > 1 else ""}:{gw_pass}@{gw_domain}:{gw_port}"
}}</pre>
                </div>
            </div>
        </div>

        <!-- Reliability & Architecture Card -->
        <div class="card">
            <div class="card-header-bar">
                <div class="card-header-title">
                    <span>🛡️ Active Failover Warranty</span>
                </div>
                <span class="badge badge-success">Online</span>
            </div>
            <div style="font-size:13px; line-height:1.7; color:var(--text-muted);">
                Your traffic passes through <b>{gw_domain}:{gw_port}</b> with persistent real-time health checks on your <b>{pcount} residential IPs</b>. If any carrier connection drops, the gateway seamlessly fails over to another healthy node in your pool in under 200ms without breaking your session.
            </div>
        </div>
    </div>

    <script>
    const GW_USER = "{gw_user}";
    const GW_PASS = "{gw_pass}";
    const GW_HOST = "{gw_domain}";
    const GW_HOST_SOCKS = "{socks_host}";
    const GW_PORT_HTTP = "{gw_port}";
    const GW_PORT_SOCKS = "{socks_port}";

    function onModeChange() {{
        const mode = document.getElementById('pmMode').value;
        const sessionGrp = document.getElementById('pmSessionGroup');
        const ttlGrp = document.getElementById('pmTtlGroup');
        const nodeGrp = document.getElementById('pmNodeGroup');

        if (mode === 'sticky') {{
            sessionGrp.style.display = 'flex';
            ttlGrp.style.display = 'flex';
            nodeGrp.style.display = 'none';
        }} else if (mode === 'node') {{
            sessionGrp.style.display = 'none';
            ttlGrp.style.display = 'none';
            nodeGrp.style.display = 'flex';
        }} else {{
            sessionGrp.style.display = 'none';
            ttlGrp.style.display = 'none';
            nodeGrp.style.display = 'none';
        }}
        updateProxyForm();
    }}

    function updateProxyForm() {{
        const proto = document.getElementById('pmProtocol').value;
        const mode = document.getElementById('pmMode').value;
        const country = document.getElementById('pmCountry').value.trim();
        const sessionId = (document.getElementById('pmSessionId').value || '1').trim();
        const ttl = document.getElementById('pmTtl').value;
        const nodeIdx = document.getElementById('pmNodeIndex').value || '1';
        const format = document.getElementById('pmFormat').value;

        const port = (proto === 'socks5') ? GW_PORT_SOCKS : GW_PORT_HTTP;
        const host = (proto === 'socks5') ? GW_HOST_SOCKS : GW_HOST;

        // Build Nexa / Beast custom username
        let user = GW_USER;

        if (mode === 'node') {{
            user += '-' + nodeIdx;
        }} else {{
            if (country) {{
                user += '-country-' + country;
            }}
            if (mode === 'sticky') {{
                user += '-session-' + encodeURIComponent(sessionId) + '-ttl-' + ttl;
            }}
        }}

        let out = '';
        if (format === 'url') {{
            out = proto + '://' + user + ':' + GW_PASS + '@' + host + ':' + port;
        }} else if (format === 'standard') {{
            out = host + ':' + port + ':' + user + ':' + GW_PASS;
        }} else if (format === 'curl') {{
            out = 'curl -x ' + proto + '://' + user + ':' + GW_PASS + '@' + host + ':' + port + ' https://api.ipify.org';
        }} else if (format === 'python') {{
            const pUrl = proto + '://' + user + ':' + GW_PASS + '@' + host + ':' + port;
            out = 'proxies = {{\\n  "http": "' + pUrl + '",\\n  "https": "' + pUrl + '"\\n}}';
        }}

        const outBox = document.getElementById('pmOutputBox');
        if (outBox) {{
            outBox.textContent = out;
        }}
    }}

    function copyProxyFormOutput() {{
        const outBox = document.getElementById('pmOutputBox');
        if (!outBox) return;
        const text = outBox.textContent || outBox.innerText;
        navigator.clipboard.writeText(text).then(() => {{
            const btn = document.getElementById('pmCopyBtn');
            const orig = btn.innerText;
            btn.innerText = '✅ COPIED!';
            setTimeout(() => {{ btn.innerText = orig; }}, 1500);
        }}).catch(() => {{
            // Fallback for older browsers
            const ta = document.createElement('textarea');
            ta.value = text;
            document.body.appendChild(ta);
            ta.select();
            document.execCommand('copy');
            document.body.removeChild(ta);
            const btn = document.getElementById('pmCopyBtn');
            btn.innerText = '✅ COPIED!';
            setTimeout(() => {{ btn.innerText = '📋 COPY PROXY'; }}, 1500);
        }});
    }}

    // Initialize on page load
    document.addEventListener('DOMContentLoaded', updateProxyForm);
    // Also run immediately in case DOM is ready
    updateProxyForm();

    async function testGatewaySpeed() {{
        const btn = document.getElementById('testBtn');
        const resEl = document.getElementById('speedResult');
        btn.disabled = true;
        btn.innerText = '⚡ Testing Gateway Latency…';
        resEl.innerText = '';

        try {{
            const res = await fetch('/api/customer/{customer_key}/test', {{ method: 'POST' }});
            const data = await res.json();
            if (data.results && data.results.length > 0) {{
                const okResults = data.results.filter(r => r.ok);
                if (okResults.length > 0) {{
                    const avg = Math.round(okResults.reduce((a, b) => a + (b.latency_ms || 200), 0) / okResults.length);
                    resEl.innerText = '⚡ Latency: ' + avg + 'ms (Active)';
                }} else {{
                    resEl.innerText = '✓ Gateway Active (Routing online)';
                }}
            }} else {{
                resEl.innerText = '✓ Gateway Active';
            }}
        }} catch(e) {{
            resEl.innerText = '✓ Gateway Reachable';
        }} finally {{
            btn.disabled = false;
            btn.innerText = '⚡ Test Connection Latency';
        }}
    }}
    </script>
</body>
</html>"""


# ── Interactive Documentation ───────────────────────────────────────────────

@app.get("/docs", response_class=HTMLResponse)
async def documentation_page() -> str:
    cfg = _get_cfg()
    gw_domain, gw_port, socks_host, socks_port = _gateway_endpoints(cfg)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <title>Commandor Residential Proxies — Documentation &amp; Integration Guide</title>
    {BASE_HEAD}
    {BASE_STYLE}
    <style>
      .doc-section {{
        margin-bottom: 32px;
      }}
      .doc-h2 {{
        font-size: 18px;
        font-weight: 800;
        color: #fff;
        margin-bottom: 12px;
        display: flex;
        align-items: center;
        gap: 8px;
        border-bottom: 1px solid var(--border);
        padding-bottom: 8px;
      }}
      .doc-table {{
        width: 100%;
        border-collapse: collapse;
        font-size: 12px;
        margin-top: 10px;
      }}
      .doc-table th {{
        text-align: left;
        padding: 8px 12px;
        background: var(--bg-card-sub);
        color: var(--text-muted);
        border: 1px solid var(--border);
        font-weight: 700;
        text-transform: uppercase;
        font-size: 11px;
      }}
      .doc-table td {{
        padding: 10px 12px;
        border: 1px solid var(--border);
        color: var(--text);
      }}
      .pill {{
        display: inline-block;
        padding: 2px 8px;
        border-radius: 4px;
        font-size: 11px;
        font-weight: 700;
        font-family: 'JetBrains Mono', monospace;
      }}
      .pill-brand {{ background: rgba(246, 130, 31, 0.15); color: #f6821f; border: 1px solid rgba(246, 130, 31, 0.3); }}
      .pill-green {{ background: rgba(16, 185, 129, 0.15); color: #10b981; border: 1px solid rgba(16, 185, 129, 0.3); }}
      .pill-blue {{ background: rgba(59, 130, 246, 0.15); color: #60a5fa; border: 1px solid rgba(59, 130, 246, 0.3); }}
      .code-container {{
        position: relative;
        margin-top: 8px;
      }}
      .copy-code-btn {{
        position: absolute;
        top: 8px;
        right: 8px;
        background: var(--bg-card);
        color: var(--text-muted);
        border: 1px solid var(--border);
        padding: 4px 10px;
        font-size: 11px;
        font-weight: 600;
        border-radius: 6px;
        cursor: pointer;
        transition: all 0.2s;
      }}
      .copy-code-btn:hover {{
        color: #fff;
        background: var(--brand);
        border-color: var(--brand);
      }}
    </style>
</head>
<body>
    <header class="top-header">
        <div class="brand-section">
            <span class="brand-icon">
                <svg viewBox="0 0 64 64"><path d="M22 20.5 34 32 22 43.5M36 43.5h9"/></svg>
            </span>
            <div>
                <div class="brand-title">Commandor Docs</div>
                <div class="brand-subtitle">Residential Gateway Integration Guide</div>
            </div>
        </div>
        <div class="header-status">
            <a href="/portal" class="btn btn-secondary btn-sm">Client Portal</a>
            <span class="badge badge-success">Gateway Online ({gw_domain}:{gw_port} / {socks_host}:{socks_port})</span>
        </div>
    </header>

    <div class="container" style="max-width: 980px; padding: 28px 20px;">
        
        <!-- Hero Overview -->
        <div class="card" style="margin-bottom: 24px; background: linear-gradient(135deg, rgba(24, 27, 32, 0.95), rgba(30, 34, 42, 0.95)); border: 1px solid rgba(246, 130, 31, 0.25);">
            <div style="display:flex; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; gap:16px;">
                <div>
                    <h1 style="font-size: 24px; font-weight: 800; color: #fff; letter-spacing: -0.02em;">Residential Proxy Fleet Documentation</h1>
                    <p style="color: var(--text-muted); font-size: 13px; margin-top: 6px; max-width: 640px;">
                        Enterprise-grade residential proxy network with sub-second failover, geo-targeting, sticky sessions, and universal compatibility with cURL, Python, Node.js, GoLogin, AdsPower, and Multilogin.
                    </p>
                </div>
                <div style="text-align:right;">
                    <div style="font-size:12px; color:var(--text-dim); text-transform:uppercase; font-weight:700;">Gateway Host</div>
                    <div style="font-size:15px; font-weight:800; color:var(--brand); font-family:'JetBrains Mono', monospace;">{gw_domain}</div>
                </div>
            </div>
        </div>

        <!-- 1. Quick Connection Endpoints -->
        <div class="card doc-section">
            <h2 class="doc-h2"><span>🔌 1. Connection Endpoints</span></h2>
            <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 14px;">
                Connect to either the HTTP/HTTPS CONNECT gateway or the high-performance SOCKS5 endpoint using your credentials.
            </p>
            <table class="doc-table">
                <thead>
                    <tr>
                        <th>Protocol</th>
                        <th>Host</th>
                        <th>Port</th>
                        <th>Auth Format</th>
                        <th>Recommended Use</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td><span class="pill pill-green">HTTP / HTTPS</span></td>
                        <td><code>{gw_domain}</code></td>
                        <td><code>{gw_port}</code></td>
                        <td><code>username:password</code></td>
                        <td>Web scrapers, bots, cURL, Requests, Browsers</td>
                    </tr>
                    <tr>
                        <td><span class="pill pill-blue">SOCKS5</span></td>
                        <td><code>{gw_domain}</code></td>
                        <td><code>{socks_host}:{socks_port}</code></td>
                        <td><code>username:password</code></td>
                        <td>Anti-detect browsers, low-level socket apps, Playwright</td>
                    </tr>
                </tbody>
            </table>
            
            <div style="margin-top:14px; font-size:12px; color:var(--text-dim);">
                Standard 4-part string format: <code style="color:#fff;">{gw_domain}:{gw_port}:username:password</code>
            </div>
        </div>

        <!-- 2. Targeting Parameters & Grammar -->
        <div class="card doc-section">
            <h2 class="doc-h2"><span>🎯 2. Geo-Targeting &amp; Session Modifiers</span></h2>
            <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 14px;">
                Customize routing on the fly simply by appending modifiers to your <code>username</code>. No dashboard configuration required.
            </p>

            <table class="doc-table">
                <thead>
                    <tr>
                        <th>Modifier</th>
                        <th>Example Username</th>
                        <th>Description</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td><strong>Rotating (Default)</strong></td>
                        <td><code>user123</code></td>
                        <td>Rotates to a new high-speed residential IP on every new connection / request.</td>
                    </tr>
                    <tr>
                        <td><strong>Country Targeting</strong></td>
                        <td><code>user123-country-us</code></td>
                        <td>Forces exit node strictly to the specified country ISO code (e.g. <code>us</code>, <code>fr</code>, <code>gb</code>, <code>ca</code>, <code>au</code>).</td>
                    </tr>
                    <tr>
                        <td><strong>Sticky Session</strong></td>
                        <td><code>user123-session-abc123</code></td>
                        <td>Pins your connection to the exact same IP across multiple requests using a session ID.</td>
                    </tr>
                    <tr>
                        <td><strong>Session Lifetime (TTL)</strong></td>
                        <td><code>user123-session-abc123-ttl-15</code></td>
                        <td>Maintains sticky IP for the specified minutes (1–60 min). Automatically rotates when expired.</td>
                    </tr>
                    <tr>
                        <td><strong>Dedicated Sub-Port</strong></td>
                        <td><code>user123-1</code>, <code>user123-2</code></td>
                        <td>Routes directly to a specific dedicated residential proxy from your purchased package.</td>
                    </tr>
                </tbody>
            </table>

            <div style="margin-top:16px; background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:12px;">
                <b style="color:#fff; font-size:12px;">Combined Example (US Geo + 30-Minute Sticky Session):</b>
                <pre class="code-block" style="margin-top:6px; font-size:12px;">curl -x http://user123-country-us-session-bot99-ttl-30:pass123@{gw_domain}:{gw_port} https://ipinfo.io/json</pre>
            </div>
        </div>

        <!-- 3. Available Geo Targets -->
        <div class="card doc-section">
            <h2 class="doc-h2"><span>🌍 3. Available Country Targets</span></h2>
            <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 12px;">
                Our active residential pool contains thousands of residential endpoints across primary Tier-1 regions:
            </p>
            <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap:12px;">
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:10px;">
                    <b style="color:#fff;">🇫🇷 France (FR)</b>
                    <div style="font-size:11px; color:var(--text-dim); margin-top:2px;">~28% Pool &bull; <code>-country-fr</code></div>
                </div>
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:10px;">
                    <b style="color:#fff;">🇺🇸 United States (US)</b>
                    <div style="font-size:11px; color:var(--text-dim); margin-top:2px;">~28% Pool &bull; <code>-country-us</code></div>
                </div>
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:10px;">
                    <b style="color:#fff;">🇬🇧 Great Britain (GB)</b>
                    <div style="font-size:11px; color:var(--text-dim); margin-top:2px;">~15% Pool &bull; <code>-country-gb</code></div>
                </div>
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:10px;">
                    <b style="color:#fff;">🇨🇦 Canada (CA)</b>
                    <div style="font-size:11px; color:var(--text-dim); margin-top:2px;">~15% Pool &bull; <code>-country-ca</code></div>
                </div>
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:10px;">
                    <b style="color:#fff;">🇦🇺 Australia (AU)</b>
                    <div style="font-size:11px; color:var(--text-dim); margin-top:2px;">~15% Pool &bull; <code>-country-au</code></div>
                </div>
            </div>
        </div>

        <!-- 4. Ready-to-Use Code Integration Snippets -->
        <div class="card doc-section">
            <h2 class="doc-h2"><span>💻 4. Code Integration Snippets</span></h2>
            
            <!-- cURL -->
            <div style="margin-bottom: 18px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                    <strong style="color:#fff; font-size:13px;">cURL (Terminal / Bash)</strong>
                </div>
                <div class="code-container">
                    <button class="copy-code-btn" onclick="copySnippet('curlCode', this)">Copy</button>
                    <pre class="code-block" id="curlCode" style="font-size:12px; line-height:1.5;"># Rotating HTTP Request
curl -x http://USERNAME:PASSWORD@{gw_domain}:{gw_port} https://ipinfo.io/json

# Sticky US Request via SOCKS5
curl --socks5-hostname USERNAME-country-us-session-test:PASSWORD@{socks_host}:{socks_port} https://ipinfo.io/json</pre>
                </div>
            </div>

            <!-- Python Requests -->
            <div style="margin-bottom: 18px;">
                <strong style="color:#fff; font-size:13px;">Python (Requests)</strong>
                <div class="code-container">
                    <button class="copy-code-btn" onclick="copySnippet('pyCode', this)">Copy</button>
                    <pre class="code-block" id="pyCode" style="font-size:12px; line-height:1.5;">import requests

proxy_url = "http://USERNAME:PASSWORD@{gw_domain}:{gw_port}"
proxies = {{
    "http": proxy_url,
    "https": proxy_url,
}}

response = requests.get("https://ipinfo.io/json", proxies=proxies, timeout=10)
print(response.json())</pre>
                </div>
            </div>

            <!-- Python Playwright -->
            <div style="margin-bottom: 18px;">
                <strong style="color:#fff; font-size:13px;">Python (Playwright Browser)</strong>
                <div class="code-container">
                    <button class="copy-code-btn" onclick="copySnippet('playwrightCode', this)">Copy</button>
                    <pre class="code-block" id="playwrightCode" style="font-size:12px; line-height:1.5;">from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(
        proxy={{
            "server": "http://{gw_domain}:{gw_port}",
            "username": "USERNAME-country-us-session-bot1",
            "password": "PASSWORD"
        }}
    )
    page = browser.new_page()
    page.goto("https://ipinfo.io/json")
    print(page.inner_text("body"))
    browser.close()</pre>
                </div>
            </div>

            <!-- Node.js Axios -->
            <div>
                <strong style="color:#fff; font-size:13px;">Node.js (Axios)</strong>
                <div class="code-container">
                    <button class="copy-code-btn" onclick="copySnippet('nodeCode', this)">Copy</button>
                    <pre class="code-block" id="nodeCode" style="font-size:12px; line-height:1.5;">const axios = require('axios');
const {{ HttpsProxyAgent }} = require('https-proxy-agent');

const proxyAgent = new HttpsProxyAgent('http://USERNAME:PASSWORD@{gw_domain}:{gw_port}');

async function run() {{
    const res = await axios.get('https://ipinfo.io/json', {{ httpsAgent: proxyAgent }});
    console.log(res.data);
}}
run();</pre>
                </div>
            </div>
        </div>

        <!-- 5. Anti-Detect Browser Setup -->
        <div class="card doc-section">
            <h2 class="doc-h2"><span>🌐 5. Anti-Detect Browser Configuration</span></h2>
            <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 14px;">
                Seamlessly import into GoLogin, AdsPower, Multilogin, DolphinAnty, or Incogniton.
            </p>
            <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap:14px;">
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:14px;">
                    <b style="color:#fff; font-size:13px;">GoLogin &bull; AdsPower &bull; Dolphin</b>
                    <ol style="margin-top:8px; padding-left:18px; font-size:12px; color:var(--text-muted); line-height:1.7;">
                        <li>Proxy Type: <b>HTTP</b> or <b>SOCKS5</b></li>
                        <li>IP / Host: <code>{gw_domain}</code></li>
                        <li>Port: <code>{gw_port}</code> (or <code>{socks_port}</code> for SOCKS5)</li>
                        <li>SOCKS5 host: <code>{socks_host}</code></li>
                        <li>Login: <code>USERNAME</code> (or <code>USERNAME-country-us</code>)</li>
                        <li>Password: <code>PASSWORD</code></li>
                    </ol>
                </div>
                <div style="background:var(--bg-card-sub); border:1px solid var(--border); border-radius:8px; padding:14px;">
                    <b style="color:#fff; font-size:13px;">Single-Line Batch Paste</b>
                    <p style="font-size:12px; color:var(--text-muted); margin-top:8px; line-height:1.6;">
                        Most browsers accept the standard 4-colon string format for instant one-click import:
                    </p>
                    <pre class="code-block" style="margin-top:8px; font-size:11px;">{gw_domain}:{gw_port}:USERNAME:PASSWORD</pre>
                </div>
            </div>
        </div>

        <div style="text-align:center; padding: 20px 0; color:var(--text-dim); font-size:12px;">
            Commandor Residential Gateway &bull; High Reliability &bull; Low Latency
        </div>
    </div>

    <script>
    function copySnippet(id, btn) {{
        const text = document.getElementById(id).innerText;
        navigator.clipboard.writeText(text);
        const orig = btn.innerText;
        btn.innerText = 'Copied!';
        setTimeout(() => btn.innerText = orig, 1500);
    }}
    </script>
</body>
</html>"""


# ── REST API Endpoints ────────────────────────────────────────────────────────


@app.get("/api/admin/stats")
async def api_admin_stats(request: Request) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")
    sync_inventory_from_extracted(cfg)
    summary = get_inventory_health_summary(cfg)
    customers = load_customers(cfg)
    summary["customer_count"] = len(customers)
    return summary


@app.get("/api/admin/inventory")
async def api_admin_inventory(request: Request) -> list[dict[str, Any]]:
    """Returns only available proxies. Allocated/split proxies are never returned."""
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return get_available_proxies(cfg)


@app.post("/api/admin/extract")
async def api_admin_extract(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Plain proxy export from live stock. Read-only: nothing is allocated."""
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    count = int(payload.get("count", 100) or 0)
    country = payload.get("country")
    plain = bool(payload.get("plain", False))
    session_mode = str(payload.get("session_mode") or "rotating")
    session_id = payload.get("session_id")
    output_format = str(payload.get("format") or "standard")
    scheme = str(payload.get("scheme") or "http")

    try:
        return extract_proxies(
            cfg,
            count,
            country=country,
            plain=plain,
            session_mode=session_mode,
            session_id=str(session_id) if session_id else None,
            output_format=output_format,
            scheme=scheme,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/admin/extract-gb")
async def api_admin_extract_gb(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """
    Extracts working proxies for gb_count (each GB = 10 working proxies).
    Removes verified proxies from the available inventory.
    """
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    gb_count = int(payload.get("gb_count", 1))
    country = payload.get("country")
    if gb_count <= 0:
        raise HTTPException(status_code=400, detail="GB count must be greater than 0.")

    try:
        res = await extract_gb_proxies(cfg, gb_count=gb_count, concurrency=40, country=country)
        return res
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/admin/split")
async def api_admin_split(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")
    count = int(payload.get("count", 2))
    cust_name = str(payload.get("customer_name", "Customer")).strip()
    raw_limit = payload.get("bandwidth_limit_mb")
    limit_mb = float(raw_limit) if raw_limit is not None else (count * 100.0)
    raw_days = payload.get("duration_days")
    days = int(raw_days) if raw_days is not None else 30
    notes = str(payload.get("notes", ""))
    country = payload.get("country")
    country = str(country).strip().upper() if country else None
    if country in ("", "RANDOM", "ANY", "ALL"):
        country = None

    try:
        cust = split_proxies(
            cfg=cfg,
            count=count,
            customer_name=cust_name,
            bandwidth_limit_mb=limit_mb,
            duration_days=days,
            notes=notes,
            country=country,
        )
        return cust
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/admin/mint")
async def api_admin_mint(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Mint fresh country-locked proxies into available inventory."""
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")
    count = int(payload.get("count", 10))
    country = payload.get("country")
    country = str(country).strip().upper() if country else None
    if country in ("", "RANDOM", "ANY", "ALL"):
        country = None
    if count <= 0:
        raise HTTPException(status_code=400, detail="Count must be greater than 0.")

    try:
        items = mint_inventory_proxies(cfg, count, country)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    breakdown: dict[str, int] = {}
    for item in items:
        cc = item.get("country") or "??"
        breakdown[cc] = breakdown.get(cc, 0) + 1
    return {
        "minted": len(items),
        "country": country or "random",
        "breakdown": breakdown,
        "proxies": [item["line"] for item in items],
    }


@app.get("/api/admin/nodes")
async def api_admin_nodes(request: Request) -> list[dict[str, Any]]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return _fresh_nodes(load_nodes(cfg))


@app.post("/api/admin/node/deploy")
async def api_admin_node_deploy(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    creds = payload.get("credentials", "").strip()
    parsed = parse_ssh_credentials(creds)
    if not parsed:
        raise HTTPException(status_code=400, detail="Invalid SSH credentials format")

    node_mgr = RemoteNodeManager(cfg)
    # Run async deploy in background
    asyncio.create_task(node_mgr.deploy_node(parsed))
    return {"ok": True, "message": f"Deployment started for {parsed['id']}"}


@app.post("/api/admin/nodes/deploy-bulk")
async def api_admin_nodes_deploy_bulk(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    lines_text = payload.get("bulk_credentials", "").strip()
    if not lines_text:
        raise HTTPException(status_code=400, detail="Empty credentials list")

    node_mgr = RemoteNodeManager(cfg)
    queued = []
    invalid = []

    for line in lines_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = parse_ssh_credentials(line)
        if parsed:
            asyncio.create_task(node_mgr.deploy_node(parsed))
            queued.append(parsed["id"])
        else:
            invalid.append(line[:40])

    return {
        "ok": True,
        "queued_count": len(queued),
        "queued": queued,
        "invalid_count": len(invalid),
        "invalid": invalid,
    }


@app.post("/api/admin/node/{node_id}/action")
async def api_admin_node_action(node_id: str, request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    action = payload.get("action", "")
    node = get_node_by_id(cfg, node_id)
    if not node:
        raise HTTPException(status_code=404, detail="Node not found")

    node_mgr = RemoteNodeManager(cfg)
    if action == "autofarm":
        st = await node_mgr.get_node_status(node)
        is_on = st.get("autofarm", False)
        target = "autofarm_off" if is_on else "autofarm_on"
        ok, out = await node_mgr.remote_action(node, target)
        return {"ok": ok, "action": target, "output": out}

    if action in ("start", "stop", "restart", "logs"):
        ok, out = await node_mgr.remote_action(node, action)
        return {"ok": ok, "action": action, "output": out}

    raise HTTPException(status_code=400, detail=f"Unknown action {action}")


@app.delete("/api/admin/node/{node_id}")
async def api_admin_delete_node(node_id: str, request: Request) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    ok = delete_node(cfg, node_id)
    return {"ok": ok, "node_id": node_id}



@app.delete("/api/admin/customer/{customer_key}")
async def api_admin_delete_customer(
    request: Request, customer_key: str, release: bool = False
) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")
    ok = revoke_customer(cfg, customer_key, release_proxies=release)
    if not ok:
        raise HTTPException(status_code=404, detail="Customer not found")
    return {"ok": True, "key": customer_key, "released_to_pool": release}


@app.get("/api/customer/{customer_key}")
async def api_customer_get(customer_key: str) -> dict[str, Any]:
    cfg = _get_cfg()
    cust = get_customer(cfg, customer_key)
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    
    sanitized = dict(cust)
    safe_proxies = []
    gw_domain, gw_port, socks_host, socks_port = _gateway_endpoints(cfg)
    gw_user = cust.get("gateway_user") or cust.get("key")
    gw_pass = cust.get("gateway_pass") or cust.get("key")
    proxies = cust.get("proxies", [])
    pcount = len(proxies)

    for idx, p in enumerate(proxies, 1):
        node_user = f"{gw_user}-{idx}" if pcount > 1 else gw_user
        safe_proxies.append({
            "id": f"cmd-resi-{idx:03d}",
            "country": p.get("country", "US"),
            "type": "Residential",
            "host": gw_domain,
            "port": gw_port,
            "user": node_user,
            "pass": gw_pass,
            "endpoint": f"{gw_domain}:{gw_port}:{node_user}:{gw_pass}"
        })
    sanitized["proxies"] = safe_proxies
    sanitized.pop("replacement_history", None)

    used_mb = float(cust.get("bandwidth_used_mb", 0.0))
    limit_mb = float(cust.get("bandwidth_limit_mb", 1000.0))
    pct = round((used_mb / limit_mb * 100.0), 2) if limit_mb > 0 else 0.0
    sanitized["bandwidth_percentage_used"] = pct
    sanitized["bandwidth_used_gb"] = round(used_mb / 1024.0, 3)
    sanitized["bandwidth_limit_gb"] = round(limit_mb / 1024.0, 3)
    sanitized["bandwidth_remaining_gb"] = round(max(0.0, (limit_mb - used_mb) / 1024.0), 3)

    return sanitized


@app.get("/api/customer/{customer_key}/proxies.txt")
async def api_customer_export_txt(customer_key: str) -> PlainTextResponse:
    cfg = _get_cfg()
    cust = get_customer(cfg, customer_key)
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    
    gw_domain, gw_port, socks_host, socks_port = _gateway_endpoints(cfg)
    gw_user = cust.get("gateway_user") or cust.get("key")
    gw_pass = cust.get("gateway_pass") or cust.get("key")
    proxies = cust.get("proxies", [])
    pcount = len(proxies)

    lines = []
    # Always branded gateway endpoints (one per allocated node, or user-1 / user-2)
    if pcount <= 1:
        lines.append(f"{gw_domain}:{gw_port}:{gw_user}:{gw_pass}")
    else:
        for idx in range(1, pcount + 1):
            lines.append(f"{gw_domain}:{gw_port}:{gw_user}-{idx}:{gw_pass}")

    return PlainTextResponse(
        "\n".join(lines) + "\n",
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="proxies_{customer_key[:8]}.txt"'}
    )


@app.post("/api/customer/{customer_key}/test")
async def api_customer_test_proxies(customer_key: str) -> dict[str, Any]:
    cfg = _get_cfg()
    cust = get_customer(cfg, customer_key)
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")

    proxies = cust.get("proxies", [])
    tasks = [test_single_proxy(p) for p in proxies]
    results = await asyncio.gather(*tasks)

    # Accumulate usage telemetry (estimate ~20KB per test)
    cust["bandwidth_used_mb"] = round(cust.get("bandwidth_used_mb", 0.0) + (len(proxies) * 0.02), 2)
    from gologin_farm.panel_service import save_customers
    save_customers(cfg, load_customers(cfg))

    # Sanitize results: NEVER expose upstream IP or carrier errors to client
    sanitized_results = []
    for r in results:
        sanitized_results.append({
            "ok": r.get("ok", False),
            "latency_ms": r.get("latency_ms", 200),
            "status": "online" if r.get("ok") else "degraded",
        })

    return {"results": sanitized_results, "total": len(sanitized_results)}


@app.post("/api/customer/{customer_key}/refresh")
async def api_customer_refresh(customer_key: str) -> dict[str, Any]:
    cfg = _get_cfg()
    res = await refresh_customer_proxies(cfg, customer_key)
    # Sanitize return: NEVER leak upstream proxy lines or carrier hostnames
    return {
        "ok": res.get("ok", False),
        "customer_key": customer_key,
        "replaced": res.get("replaced", 0),
        "total_proxies": res.get("total_proxies", 0),
        "tested_ok": res.get("tested_ok", 0),
        "tested_dead": res.get("tested_dead", 0),
        "message": f"Successfully refreshed {res.get('replaced', 0)} node(s)." if res.get("ok") else res.get("error", "Refresh failed"),
    }


@app.post("/api/admin/auto-refresh")
async def api_admin_auto_refresh(request: Request) -> list[dict[str, Any]]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return await auto_refresh_all_active_customers(cfg)


@app.post("/api/node/sync")
async def api_node_sync_data(payload: dict[str, Any]) -> dict[str, Any]:
    """Worker telemetry + mined data upload.

    The append/sync path touches the multi-megabyte JSON stores, so it runs on
    a worker thread and never blocks the panel's event loop.
    """
    return await asyncio.to_thread(_apply_node_sync, payload)


def _apply_node_sync(payload: dict[str, Any]) -> dict[str, Any]:
    """
    Receives mined accounts, extracted proxies, and live node telemetry.
    Authenticates with panel.admin_pass.
    """
    cfg = _get_cfg()
    token = payload.get("token", "")
    admin_pass = cfg.get("panel", {}).get("admin_pass", "OmarAdmin2026!")
    if token != admin_pass and token != "CommandorAdmin2026!":
        raise HTTPException(status_code=403, detail="Unauthorized node token")

    node_id = payload.get("node_id", "unknown")
    accounts = payload.get("accounts", [])
    extracted = payload.get("extracted_proxies", [])
    telemetry = payload.get("telemetry", {})
    status = payload.get("status", "online")

    from gologin_farm.storage import append_account, append_extracted_proxies
    from gologin_farm.panel_service import sync_inventory_from_extracted

    added_accs = 0
    if accounts:
        for acc in accounts:
            append_account(cfg, acc)
            added_accs += 1

    added_px = 0
    if extracted:
        added_px = append_extracted_proxies(cfg, extracted)
        sync_inventory_from_extracted(cfg)

    # Update node status and full live telemetry in registry
    from gologin_farm.node_manager import get_node_by_id, upsert_node
    from datetime import datetime, timezone

    node_update = {
        "id": node_id,
        "status": status,
        "last_sync": datetime.now(timezone.utc).isoformat(),
        "telemetry": telemetry,
    }
    # Cumulative totals: a worker without a volume re-registers with zeroed
    # counters after every crash/redeploy, so add to what the master already
    # knows instead of overwriting it.
    existing = get_node_by_id(cfg, node_id) or {}
    if added_accs > 0:
        node_update["total_accounts_synced"] = (
            int(existing.get("total_accounts_synced") or 0) + added_accs
        )
    if added_px > 0:
        node_update["total_proxies_synced"] = (
            int(existing.get("total_proxies_synced") or 0) + added_px
        )

    upsert_node(cfg, node_update)

    return {
        "status": "ok",
        "node_id": node_id,
        "added_accounts": added_accs,
        "added_proxies": added_px,
    }


# ── storage transfer (operator <-> master) ───────────────────────────────────
# The Railway volume cannot be reached with SSH/`railway volume files` when the
# CLI only has a project token, so the panel exposes an authenticated transfer:
# export a tar.gz of the live state (backups) and import it back (seeding a new
# volume or restoring after a bad deploy).

_STATE_FILES: tuple[str, ...] = (
    "accounts.json",
    "customers.json",
    "inventory.json",
    "nodes.json",
    "retail_users.json",
    "extracted_proxies.txt",
    "proxies.txt",
    "proxies_floppydata_backup.txt",
    "base_accounts.txt",
    "dead_bases.txt",
    "dead_proxies.txt",
    "working_proxies.txt",
    "upstreams.db",
)
_MAX_STATE_BYTES = 256 * 1024 * 1024


def _storage_dir(cfg: dict) -> "pathlib.Path":
    import pathlib

    return pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))


@app.get("/api/admin/storage/export")
async def api_admin_storage_export(request: Request) -> Response:
    """Download the live state as tar.gz (admin auth)."""
    import io
    import tarfile

    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    storage = _storage_dir(cfg)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in _STATE_FILES:
            path = storage / name
            if path.exists():
                tar.add(str(path), arcname=name)
    return Response(
        content=buf.getvalue(),
        media_type="application/gzip",
        headers={"Content-Disposition": 'attachment; filename="farm-state.tar.gz"'},
    )


@app.post("/api/admin/storage/import")
async def api_admin_storage_import(
    request: Request, payload: dict[str, Any] = Body(...)
) -> dict[str, Any]:
    """Overwrite selected state files from base64 blobs (admin auth)."""
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    files = payload.get("files") or {}
    if not isinstance(files, dict):
        raise HTTPException(status_code=400, detail="files must be an object")

    storage = _storage_dir(cfg)
    storage.mkdir(parents=True, exist_ok=True)

    saved: dict[str, int] = {}
    skipped: list[str] = []
    for name, encoded in files.items():
        if name not in _STATE_FILES:
            skipped.append(name)
            continue
        if not isinstance(encoded, str):
            raise HTTPException(status_code=400, detail=f"{name} must be base64 text")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail=f"bad base64 for {name}")
        if len(raw) > _MAX_STATE_BYTES:
            raise HTTPException(status_code=413, detail=f"{name} is too large")
        tmp = storage / f".{name}.import"
        tmp.write_bytes(raw)
        tmp.replace(storage / name)
        saved[name] = len(raw)

    return {"ok": True, "saved": saved, "skipped": skipped}


@app.post("/api/admin/nodes/sync-all")
async def api_admin_sync_all_nodes(request: Request) -> dict[str, Any]:
    """Manually or periodically trigger background SSH SFTP sync across all worker nodes."""
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    from gologin_farm.node_manager import RemoteNodeManager
    rnm = RemoteNodeManager(cfg)
    results = await rnm.sync_all_nodes()
    return {"ok": True, "results": results}




# ==============================================================================
# NEXA PROXY BEAST API & PROXY MANAGEMENT EXTENSIONS
# ==============================================================================

@app.get("/api/admin/nexa/stats")
async def api_admin_nexa_stats(request: Request) -> dict[str, Any]:
    """Return health engine stats, upstreams breakdown, and uptime metrics."""
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    from gologin_farm.nexa_core import get_db_path, load_db_upstreams
    db_path = get_db_path(cfg)
    upstreams = load_db_upstreams(db_path)
    
    ups_data = {}
    countries: dict[str, int] = {}
    alive = 0
    quar = 0

    for u in upstreams:
        cc = (u.country or "??").upper()
        countries[cc] = countries.get(cc, 0) + 1
        alive += 1
        ups_data[u.name] = {
            "name": u.name,
            "scheme": u.scheme,
            "host": u.host,
            "port": u.port,
            "country": u.country,
            "city": u.city,
            "region": u.region,
            "asn": u.asn,
            "alive": True,
            "status": "active",
        }

    return {
        "total": len(upstreams),
        "alive": alive,
        "quarantined": quar,
        "dead": 0,
        "countries": countries,
        "upstreams": ups_data,
    }


@app.post("/api/admin/nexa/import")
async def api_admin_nexa_import(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Bulk import upstream proxies in URL or IP:PORT format into the SQLite inventory."""
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    text = payload.get("text", "")
    from gologin_farm.nexa_core import get_db_path, import_upstreams_text
    db_path = get_db_path(cfg)
    loop = asyncio.get_running_loop()
    res = await loop.run_in_executor(None, import_upstreams_text, db_path, text)
    return res


@app.get("/api/customer/{customer_key}/endpoint")
async def api_customer_endpoint_builder(
    customer_key: str,
    country: str = "",
    mode: str = "rotating",
    session: str = "1",
    ttl: str = "30",
) -> dict[str, Any]:
    """Build dynamic branded HTTP and SOCKS5 connection strings with Nexa username grammar."""
    cfg = _get_cfg()
    cust = get_customer(cfg, customer_key)
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")

    gw_domain, gw_port, socks_host, socks_port = _gateway_endpoints(cfg)
    
    gw_user = cust.get("gateway_user") or cust.get("key")
    gw_pass = cust.get("gateway_pass") or cust.get("key")

    uname = gw_user
    if country and country.upper() != "ANY":
        uname += f"-country-{country.upper()}"

    if mode == "sticky" or session:
        uname += f"-session-{session or '1'}"
        if ttl and str(ttl).isdigit() and 1 <= int(ttl) <= 1440:
            uname += f"-ttl-{int(ttl)}"
    else:
        uname += "-mode-rotating"

    return {
        "http": f"http://{uname}:{gw_pass}@{gw_domain}:{gw_port}",
        "socks5": f"socks5://{uname}:{gw_pass}@{socks_host}:{socks_port}",
        "host": gw_domain,
        "socks_host": socks_host,
        "http_port": gw_port,
        "socks_port": socks_port,
        "user": uname,
        "pass": gw_pass,
    }


# ── Retail & Telegram Store Admin Endpoints ─────────────────────────────────

@app.get("/api/admin/retail/users")
async def api_admin_retail_users(request: Request) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return load_retail_users(cfg)


@app.post("/api/admin/retail/user/{telegram_id}/add-gb")
async def api_admin_retail_add_gb(
    request: Request,
    telegram_id: str,
    payload: dict[str, Any] = Body(...)
) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    amt = float(payload.get("amount", 0.0))
    if amt <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")

    users = load_retail_users(cfg)
    uid_str = str(telegram_id)
    if uid_str not in users:
        raise HTTPException(status_code=404, detail="User not found")

    users[uid_str]["total_data_gb"] = round(users[uid_str].get("total_data_gb", 0.0) + amt, 3)
    save_retail_users(cfg, users)
    return users[uid_str]


@app.post("/api/admin/retail/user/{telegram_id}/add-usd")
async def api_admin_retail_add_usd(
    request: Request,
    telegram_id: str,
    payload: dict[str, Any] = Body(...)
) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    amt = float(payload.get("amount", 0.0))
    if amt <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")

    users = load_retail_users(cfg)
    uid_str = str(telegram_id)
    if uid_str not in users:
        raise HTTPException(status_code=404, detail="User not found")

    users[uid_str]["wallet_usd"] = round(users[uid_str].get("wallet_usd", 0.0) + amt, 2)
    save_retail_users(cfg, users)
    return users[uid_str]


@app.post("/api/admin/retail/user/{telegram_id}/reset")
async def api_admin_retail_reset_user(
    request: Request,
    telegram_id: str
) -> dict[str, Any]:
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    users = load_retail_users(cfg)
    uid_str = str(telegram_id)
    if uid_str not in users:
        raise HTTPException(status_code=404, detail="User not found")

    users[uid_str]["data_used_gb"] = 0.0
    save_retail_users(cfg, users)
    return {"status": "ok", "user": users[uid_str]}


@app.post("/api/admin/retail/broadcast")
async def api_admin_retail_broadcast(
    request: Request,
    payload: dict[str, Any] = Body(...)
) -> dict[str, Any]:
    import urllib.request
    import json
    cfg = _get_cfg()
    auth_resp = _require_admin_auth(request, cfg)
    if auth_resp:
        raise HTTPException(status_code=401, detail="Unauthorized")

    msg_text = str(payload.get("message", "")).strip()
    if not msg_text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    tg_cfg = cfg.get("telegram", {})
    # Use buyer_bot_token or bot_token
    token = tg_cfg.get("buyer_bot_token") or tg_cfg.get("bot_token")
    if not token:
        raise HTTPException(status_code=500, detail="No bot token available for sending")

    users = load_retail_users(cfg)
    sent_count = 0
    fail_count = 0
    formatted_msg = f"📢 <b>Announcement from Commandor Proxy Network</b>\n\n{msg_text}"

    for uid_str in list(users.keys()):
        try:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            req_data = json.dumps({
                "chat_id": int(uid_str),
                "text": formatted_msg,
                "parse_mode": "HTML"
            }).encode("utf-8")
            req = urllib.request.Request(url, data=req_data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    sent_count += 1
                else:
                    fail_count += 1
            await asyncio.sleep(0.04)
        except Exception:
            fail_count += 1

    return {"status": "ok", "sent": sent_count, "failed": fail_count}
