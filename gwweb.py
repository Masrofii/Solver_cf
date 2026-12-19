#!/usr/bin/env python3
"""Dynamic SSH login screen (MOTD) and public web login/status page for the gateway."""
from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time

import gwcommon as C

CSS = """
:root{--bg:#070b14;--panel:#0e1626;--panel2:#121d33;--line:#1e2d4a;--txt:#e6edf7;
--muted:#8aa0c2;--accent:#38bdf8;--accent2:#a78bfa;--ok:#34d399;--warn:#fbbf24;--bad:#f87171}
*{box-sizing:border-box}html,body{margin:0;padding:0}
body{font-family:'Segoe UI',Tahoma,system-ui,-apple-system,sans-serif;background:
radial-gradient(1100px 600px at 85% -10%,rgba(56,189,248,.16),transparent 60%),
radial-gradient(900px 500px at -10% 20%,rgba(167,139,250,.14),transparent 60%),var(--bg);
color:var(--txt);min-height:100vh;padding:28px 18px 44px}
.wrap{max-width:1080px;margin:0 auto}
header{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:14px;margin-bottom:22px}
.brand{display:flex;align-items:center;gap:12px}
.logo{width:46px;height:46px;border-radius:13px;background:linear-gradient(135deg,var(--accent),var(--accent2));
display:grid;place-items:center;font-weight:800;font-size:19px;color:#06101f;box-shadow:0 8px 28px rgba(56,189,248,.35)}
h1{font-size:22px;margin:0;letter-spacing:.2px}
.sub{color:var(--muted);font-size:13px;margin-top:3px}
.pill{display:inline-flex;align-items:center;gap:8px;padding:8px 14px;border-radius:999px;font-weight:700;
font-size:13px;border:1px solid var(--line);background:var(--panel)}
.pill .dot{width:9px;height:9px;border-radius:50%;background:var(--ok);box-shadow:0 0 12px var(--ok)}
.pill.bad .dot{background:var(--bad);box-shadow:0 0 12px var(--bad)}
.pill.bad{border-color:rgba(248,113,113,.5);color:#fecaca}
.pill.ok{border-color:rgba(52,211,153,.4);color:#bbf7d0}
.grid{display:grid;grid-template-columns:1.15fr .85fr;gap:16px}
@media(max-width:840px){.grid{grid-template-columns:1fr}}
.card{background:linear-gradient(180deg,rgba(255,255,255,.025),rgba(255,255,255,0));background-color:var(--panel);
border:1px solid var(--line);border-radius:16px;padding:18px 20px;box-shadow:0 10px 30px rgba(0,0,0,.25)}
.card h2{font-size:13px;text-transform:uppercase;letter-spacing:1.1px;color:var(--muted);margin:0 0 12px}
.big{font-family:Consolas,'Cascadia Mono',monospace;font-size:20px;font-weight:700;color:#7dd3fc;word-break:break-all}
.addr{font-family:Consolas,'Cascadia Mono',monospace;font-size:14px;color:#c7d8f2;word-break:break-all;line-height:1.75}
.lbl{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.8px;margin-top:12px;display:block}
.ar{color:var(--muted);font-size:12px;font-weight:400;letter-spacing:0}
code,pre{font-family:Consolas,'Cascadia Mono',monospace}
pre.cmd{background:#060a12;border:1px solid var(--line);border-radius:11px;padding:12px 14px;overflow-x:auto;
font-size:12.5px;color:#a5f3fc;margin:8px 0 0;line-height:1.6}
.copy{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:9px;padding:7px 11px;
cursor:pointer;font-size:12px;margin-top:10px}.copy:hover{border-color:var(--accent)}
.stats{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-top:4px}
.stat{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:11px 12px}
.stat .k{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.8px}
.stat .v{font-size:17px;font-weight:700;margin-top:4px}
.stat .s{color:var(--muted);font-size:12px;margin-top:2px}
.meter{height:8px;background:#081120;border-radius:99px;overflow:hidden;margin-top:7px;border:1px solid #16243d}
.meter span{display:block;height:100%;border-radius:99px;background:linear-gradient(90deg,var(--accent),var(--accent2))}
.meter.warn span{background:linear-gradient(90deg,#fbbf24,#f59e0b)}
.meter.bad span{background:linear-gradient(90deg,#f87171,#ef4444)}
.row{display:flex;justify-content:space-between;gap:10px;align-items:baseline}
.users{margin-top:6px}
.user{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:11px 13px;margin-top:9px}
.mono{font-family:Consolas,'Cascadia Mono',monospace}
.tags{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
.tag{font-size:12px;padding:4px 9px;border-radius:99px;border:1px solid var(--line);background:var(--panel2);color:var(--muted)}
.tag.ok{color:#bbf7d0;border-color:rgba(52,211,153,.35)}
.tag.bad{color:#fecaca;border-color:rgba(248,113,113,.45)}
.foot{color:var(--muted);font-size:12px;text-align:center;margin-top:22px;line-height:1.7}
.kv{display:grid;grid-template-columns:165px 1fr;gap:5px 10px;font-size:13.5px;line-height:1.6}
.kv .k{color:var(--muted)}
.full{grid-column:1/-1}
.layout{display:grid;grid-template-columns:240px 1fr;gap:16px}
.side{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:16px 14px;align-self:start;position:sticky;top:16px}
.brand2{display:flex;gap:11px;align-items:center;margin-bottom:14px}
.nav{display:flex;flex-direction:column;gap:4px}
.nav a{display:flex;gap:10px;align-items:center;padding:9px 12px;border-radius:10px;color:var(--txt);text-decoration:none;font-size:14px;cursor:pointer;border:1px solid transparent}
.nav a:hover{background:var(--panel2)}
.nav a.on{background:rgba(56,189,248,.10);border-color:rgba(56,189,248,.35)}
.side .tok{margin-top:16px;border-top:1px solid var(--line);padding-top:12px}
.view{display:none}.view.on{display:block}
.card2{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:18px 20px;margin-top:16px}
.card2 h2{font-size:13px;text-transform:uppercase;letter-spacing:1.1px;color:var(--muted);margin:0 0 12px}
table.t{width:100%;border-collapse:collapse;font-size:13.5px}
table.t th{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.8px;text-align:left;padding:8px 10px;border-bottom:1px solid var(--line)}
table.t td{padding:10px;border-bottom:1px solid rgba(30,45,74,.5);vertical-align:middle}
.btn{background:var(--panel2);border:1px solid var(--line);color:var(--txt);border-radius:9px;padding:6px 12px;cursor:pointer;font-size:12.5px}
.btn:hover{border-color:var(--accent)}
.btn.pr{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#06101f;border:none;font-weight:700}
.btn.dng{color:#fecaca;border-color:rgba(248,113,113,.45)}
.btn:disabled{opacity:.45;cursor:not-allowed}
.inp{background:#060a12;border:1px solid var(--line);border-radius:9px;color:var(--txt);padding:8px 10px;font-size:13px;width:100%}
.inp:focus{outline:none;border-color:var(--accent)}
textarea.inp{font-family:Consolas,'Cascadia Mono',monospace;min-height:84px;resize:vertical}
.frm{display:grid;gap:10px;max-width:520px}
.msg{font-size:13px;margin-top:10px;line-height:1.6;white-space:pre-wrap;word-break:break-word}
.msg.err{color:#fecaca}.msg.ok{color:#bbf7d0}
.logbox{background:#04070d;border:1px solid var(--line);border-radius:11px;padding:12px;font-family:Consolas,'Cascadia Mono',monospace;font-size:12px;line-height:1.55;max-height:430px;overflow:auto;white-space:pre-wrap;color:#9fb6dd}
.statgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.dotsm{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--ok);box-shadow:0 0 10px var(--ok);margin-right:7px}
.dotsm.bad{background:var(--bad);box-shadow:0 0 10px var(--bad)}
@media(max-width:900px){.statgrid{grid-template-columns:repeat(2,1fr)}.layout{grid-template-columns:1fr}.side{position:static}}
"""


def _esc(v) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def _meter(pct: float) -> str:
    try:
        p = max(0.0, min(100.0, float(pct)))
    except (TypeError, ValueError):
        p = 0.0
    cls = "bad" if p >= 90 else ("warn" if p >= 75 else "")
    return f'<div class="meter {cls}"><span style="width:{p:.1f}%"></span></div>'


def _component_tag(label: str, ok: bool, detail: str = "") -> str:
    cls = "ok" if ok else "bad"
    mark = "●" if ok else "○"
    extra = f" {detail}" if detail else ""
    return f'<span class="tag {cls}">{mark} {_esc(label)}{_esc(extra)}</span>'


# --------------------------------------------------------------------------- MOTD
def render_motd(status: dict, color: bool = False, user: str | None = None) -> str:
    net = status.get("network", {}) or {}
    res = status.get("resources", {}) or {}
    health = status.get("health", {}) or {}
    users = status.get("users", []) or []
    gw = status.get("gateway", {}) or {}
    ssh_host = gw.get("ssh_host") or net.get("ssh_host") or C.ssh_hostname()
    web_host = gw.get("web_host") or net.get("web_host") or C.web_hostname()
    cur = user or status.get("current_user")
    mem = res.get("memory", {}) or {}
    disk = res.get("disk", {}) or {}
    load = res.get("load", [0, 0, 0]) or [0, 0, 0]
    edge_v6 = ", ".join(net.get("edge_ipv6", []) or []) or "resolving..."
    edge_v4 = ", ".join(net.get("edge_ipv4", []) or []) or "resolving..."
    cont_v6 = ", ".join(net.get("container_ipv6", []) or []) or "none (IPv4-only container)"
    egress = net.get("egress_ip") or "unknown"
    egress_family = net.get("egress_family") or ("IPv6" if ":" in egress else "IPv4")
    user_entry = None
    for u in users:
        if u.get("name") == cur:
            user_entry = u
            break
    ok = bool(health.get("ok"))
    interval = health.get("interval_sec", C.health_interval_sec())
    last_repair = health.get("last_repair")
    repair_txt = "none"
    if isinstance(last_repair, dict):
        repair_txt = f"{last_repair.get('component', '?')} at {last_repair.get('at', '?')} ({last_repair.get('reason', '')})"
    last_check = health.get("last_check_iso") or health.get("last_check") or "pending"
    checks = health.get("checks", 0)
    repairs = health.get("repairs", 0)
    comps = health.get("components", {}) or {}
    sshd_ok = bool((comps.get("sshd") or {}).get("alive"))
    cf_ok = bool((comps.get("cloudflared") or {}).get("alive"))

    def paint(code: str, text: str) -> str:
        if not color:
            return text
        return f"\033[{code}m{text}\033[0m"

    line = "═" * 78
    out: list[str] = []
    out.append(paint("1;36", "╔" + line + "╗"))
    title = "  SSH GATEWAY  ·  " + ssh_host + "  ·  " + web_host
    out.append(paint("1;36", "║") + paint("1;36", title.ljust(78)) + paint("1;36", "║"))
    out.append(paint("1;36", "╚" + line + "╝"))
    if user_entry:
        out.append(paint("1;32", f"  ● Authenticated: {user_entry['name']}  (isolated account, uid-only access)"))
    elif cur:
        out.append(paint("1;32", f"  ● Authenticated: {cur}"))
    out.append("")
    out.append(paint("1;34", "  [ STATIC ADDRESS & IPv6 ]"))
    out.append(f"  SSH address    : {paint('1;37', ssh_host)}  (port 22 via Cloudflare Tunnel)")
    out.append(f"  Web login      : https://{web_host}")
    out.append(f"  Edge IPv6      : {paint('1;36', edge_v6)}")
    out.append(f"  Edge IPv4      : {edge_v4}")
    out.append(f"  Container IPv6 : {cont_v6}")
    out.append(f"  Container egress: {egress} ({egress_family})")
    out.append("")
    out.append(paint("1;34", "  [ RESOURCES ]"))
    out.append(f"  Host           : {res.get('hostname', '?')}  ·  kernel {res.get('kernel', '?')}  ·  up {C.format_duration(res.get('uptime_seconds', 0))}")
    out.append(f"  CPU            : {res.get('cpu_count', '?')} vCPU  ·  load {load[0]} {load[1]} {load[2]}")
    out.append(f"  Memory         : {C.format_bytes(mem.get('used_bytes', 0))} / {C.format_bytes(mem.get('total_bytes', 0))} ({mem.get('percent', 0)}%)")
    out.append(f"  Disk ({disk.get('mount', C.data_dir())})   : {C.format_bytes(disk.get('used_bytes', 0))} / {C.format_bytes(disk.get('total_bytes', 0))} ({disk.get('percent', 0)}%)")
    if user_entry:
        out.append(f"  Your folder    : {user_entry.get('home')}  ·  {C.format_bytes(user_entry.get('used_bytes', 0))} / {user_entry.get('quota_mb')} MB ({user_entry.get('percent', 0)}%)")
        if user_entry.get("over_quota"):
            out.append(paint("1;31", "  ⚠ QUOTA EXCEEDED: next interactive login opens the restricted cleanup shell."))
    else:
        out.append(f"  Accounts       : {len(users)} isolated account(s), per-user quotas enabled")
    out.append("")
    out.append(paint("1;34", "  [ HEALTH & AUTO-REPAIR ]"))
    status_txt = paint("1;32", "HEALTHY") if ok else paint("1;31", "DEGRADED")
    out.append(f"  Overall        : {status_txt}  ·  deep check every {interval}s  ·  checks={checks} repairs={repairs}")
    out.append(f"  Last check     : {last_check}  ·  next {health.get('next_check_iso') or 'pending'}")
    out.append(f"  Components     : sshd={'up' if sshd_ok else 'down'}  cloudflared={'up' if cf_ok else 'down'}  quota-monitor={C.quota_interval_sec():g}s")
    out.append(f"  Last repair    : {repair_txt}")
    fp = status.get("host_key_fingerprint") or "(starting)"
    out.append(f"  Host key       : {fp}  (verify with: ssh-keygen -lf known_hosts / -F {ssh_host})")
    out.append("")
    out.append(paint("0;36", "  Connect from your device:"))
    out.append(f"    ssh -o ProxyCommand=\"cloudflared access ssh --hostname %h\" {cur or 'user'}@{ssh_host}")
    out.append("  Inside: `gw-status` shows this screen · `df -h /data` · `du -sh ~` · `exit` logs out")
    out.append("")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- HTML
def render_html(status: dict) -> str:
    net = status.get("network", {}) or {}
    res = status.get("resources", {}) or {}
    health = status.get("health", {}) or {}
    users = status.get("users", []) or []
    gw = status.get("gateway", {}) or {}
    ssh_host = gw.get("ssh_host") or C.ssh_hostname()
    web_host = gw.get("web_host") or C.web_hostname()
    mem = res.get("memory", {}) or {}
    disk = res.get("disk", {}) or {}
    load = res.get("load", [0, 0, 0]) or [0, 0, 0]
    ok = bool(health.get("ok"))
    interval = health.get("interval_sec", C.health_interval_sec())
    comps = health.get("components", {}) or {}
    sshd_c = comps.get("sshd", {}) or {}
    cf_c = comps.get("cloudflared", {}) or {}
    http_ok = bool((comps.get("http") or {}).get("alive", True))
    last_repair = health.get("last_repair")
    if isinstance(last_repair, dict):
        repair_txt = f"{last_repair.get('component', '?')} · {last_repair.get('at', '?')} · {last_repair.get('reason', '')}"
    else:
        repair_txt = "no repairs needed yet"
    edge_v6 = net.get("edge_ipv6", []) or []
    edge_v4 = net.get("edge_ipv4", []) or []
    cont_v6 = net.get("container_ipv6", []) or []
    egress = net.get("egress_ip") or "unknown"
    egress_family = net.get("egress_family") or "?"
    v6_main = edge_v6[0] if edge_v6 else "resolving…"
    v6_all = "  ·  ".join(edge_v6) if edge_v6 else "DNS AAAA lookup pending"
    v4_all = "  ·  ".join(edge_v4) if edge_v4 else "DNS A lookup pending"
    cont_v6_txt = ", ".join(cont_v6) if cont_v6 else "none (IPv4-only container)"
    fp = status.get("host_key_fingerprint") or "(starting)"

    user_cards = []
    for u in users:
        over = bool(u.get("over_quota"))
        cls = "bad" if over else ""
        badge = '<span class="tag bad">OVER QUOTA</span>' if over else '<span class="tag ok">within quota</span>'
        used = C.format_bytes(u.get("used_bytes", 0))
        quota = f"{u.get('quota_mb', 0)} MB"
        user_cards.append(
            '<div class="user"><div class="row"><strong class="mono">' + _esc(u.get("name")) + '</strong>' + badge + '</div>'
            + '<div class="row" style="margin-top:5px;font-size:13px"><span class="mono">' + _esc(u.get("home")) + '</span>'
            + '<span class="mono">' + _esc(used) + ' / ' + _esc(quota) + ' (' + _esc(u.get("percent", 0)) + '%)</span></div>'
            + f'<div class="meter {cls}"><span style="width:{min(100.0, float(u.get("percent", 0) or 0)):.1f}%"></span></div></div>'
        )
    if not user_cards:
        user_cards.append('<div class="user">No users configured yet.</div>')

    status_pill = ('<span class="pill ok"><span class="dot"></span>HEALTHY</span>' if ok
                   else '<span class="pill bad"><span class="dot"></span>DEGRADED / STARTING</span>')
    checks = health.get("checks", 0)
    repairs = health.get("repairs", 0)
    last_check = health.get("last_check_iso") or "pending"
    next_check = health.get("next_check_iso") or "pending"

    cmd = 'ssh -o ProxyCommand="cloudflared access ssh --hostname %h" admin@' + ssh_host
    if len(users) == 1:
        cmd = 'ssh -o ProxyCommand="cloudflared access ssh --hostname %h" ' + users[0].get("name", "admin") + "@" + ssh_host

    components = (
        _component_tag("sshd", bool(sshd_c.get("alive")), f"pid {sshd_c.get('pid') or '—'}")
        + _component_tag("cloudflared", bool(cf_c.get("alive")), "tunnel " + ("ready" if cf_c.get("tunnel_ready") else "connecting"))
        + _component_tag("http", http_ok)
        + _component_tag("quota monitor", True, f"{C.quota_interval_sec():g}s")
    )

    body = f"""
<div class="wrap">
  <header>
    <div class="brand">
      <div class="logo">SSH</div>
      <div>
        <h1>SSH Gateway <span style="color:var(--muted);font-weight:500;font-size:15px">· بوابة SSH</span></h1>
        <div class="sub">Static address over Cloudflare Tunnel · isolated accounts &amp; quotas · self-repairing</div>
      </div>
    </div>
    {status_pill}
  </header>

  <div class="grid">
    <div class="card">
      <h2>Static address &amp; IPv6 <span class="ar">· العنوان الثابت وعنوان IPv6</span></h2>
      <div class="big">{_esc(ssh_host)}</div>
      <div class="sub" style="margin-top:4px">SSH over Cloudflare Tunnel (standard port 22 on the client; TLS 443 to Cloudflare edge)</div>
      <span class="lbl">Edge IPv6 <span class="ar">(IPv6 للطرف الثابت)</span></span>
      <div class="addr">{_esc(v6_main)}</div>
      <div class="addr" style="font-size:12px;color:var(--muted)">{_esc(v6_all)}</div>
      <span class="lbl">Edge IPv4</span>
      <div class="addr">{_esc(v4_all)}</div>
      <span class="lbl">Container IPv6 · egress</span>
      <div class="addr">{_esc(cont_v6_txt)} · egress {_esc(egress)} ({_esc(egress_family)})</div>
      <span class="lbl">Web status page</span>
      <div class="addr">https://{_esc(web_host)}</div>
    </div>

    <div class="card">
      <h2>SSH connection <span class="ar">· طريقة الاتصال</span></h2>
      <div style="font-size:13px;color:var(--muted);line-height:1.7">
        Client needs <span class="mono" style="color:#a5f3fc">cloudflared</span> (Cloudflare Tunnel). Run:
      </div>
      <pre class="cmd" id="sshcmd">{_esc(cmd)}</pre>
      <button class="copy" onclick="navigator.clipboard&&navigator.clipboard.writeText(document.getElementById('sshcmd').innerText);this.innerText='Copied ✓';setTimeout(()=>this.innerText='Copy command',1400)">Copy command</button>
      <div class="sub" style="margin-top:12px;line-height:1.7">
        Authentication: SSH public key only (password &amp; root disabled).<br>
        Every account is isolated in its own home with forwarding disabled.
      </div>
      <span class="lbl">Host key fingerprint</span>
      <div class="addr" style="font-size:12px">{_esc(fp)}</div>
    </div>

    <div class="card">
      <h2>Resources <span class="ar">· الموارد</span></h2>
      <div class="stats">
        <div class="stat"><div class="k">CPU</div><div class="v">{_esc(res.get('cpu_count', '?'))} vCPU</div><div class="s">load {load[0]} · {load[1]} · {load[2]}</div></div>
        <div class="stat"><div class="k">Uptime</div><div class="v">{_esc(C.format_duration(res.get('uptime_seconds', 0)))}</div><div class="s">{_esc(res.get('kernel', '?'))}</div></div>
        <div class="stat full"><div class="row"><span class="k">Memory</span><span class="mono" style="font-size:12px">{_esc(mem.get('used_mb', 0))} / {_esc(mem.get('total_mb', 0))} MB · {_esc(mem.get('percent', 0))}%</span></div>{_meter(mem.get('percent', 0))}</div>
        <div class="stat full"><div class="row"><span class="k">Disk {_esc(disk.get('mount', '/data'))}</span><span class="mono" style="font-size:12px">{_esc(disk.get('used_gb', 0))} / {_esc(disk.get('total_gb', 0))} GB · {_esc(disk.get('percent', 0))}%</span></div>{_meter(disk.get('percent', 0))}</div>
      </div>
      <div class="sub" style="margin-top:11px">{_esc(res.get('hostname', '?'))} · {_esc(res.get('cpu_model', '?'))} · Python {_esc(res.get('python', '?'))}</div>
    </div>

    <div class="card">
      <h2>Isolated accounts &amp; quotas <span class="ar">· الحسابات والحصص</span></h2>
      <div class="users">{''.join(user_cards)}</div>
      <div class="sub" style="margin-top:11px;line-height:1.7">
        Per-file write limit + total-folder quota checked every {C.quota_interval_sec():g}s.
        Exceeding a quota ends the session; next login opens a restricted cleanup shell to delete files.
      </div>
    </div>

    <div class="card full">
      <h2>Health check &amp; auto-repair <span class="ar">· الفحص الدوري والإصلاح الذاتي</span></h2>
      <div class="tags">{components}</div>
      <div class="kv" style="margin-top:13px">
        <div class="k">Deep check interval</div><div>every {_esc(interval)} seconds (per-minute watchdog)</div>
        <div class="k">Last check</div><div class="mono">{_esc(last_check)}</div>
        <div class="k">Next check</div><div class="mono">{_esc(next_check)}</div>
        <div class="k">Checks / repairs</div><div class="mono">{_esc(checks)} checks · {_esc(repairs)} auto-repairs</div>
        <div class="k">Last repair</div><div>{_esc(repair_txt)}</div>
        <div class="k">Self-repair policy</div><div>Crashed sshd/cloudflared restarted within ~1s; hung/unready components restarted by the deep check.</div>
      </div>
    </div>
  </div>

  <div class="foot">
    SSH Gateway v{_esc(gw.get('version', C.VERSION))} · page refreshes every 15s · {_esc(gw.get('generated_at', ''))}<br>
    Open-source trust: verify the host key fingerprint on first connect. · <a href="/admin" style="color:var(--accent)">Admin manager</a>
  </div>
</div>
<script>setTimeout(function(){{location.reload();}},15000);</script>
"""
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>SSH Gateway · " + _esc(ssh_host) + "</title><style>" + CSS + "</style></head><body>"
            + body + "</body></html>")


# --------------------------------------------------------------------------- admin manager
ADMIN_JS = r"""
"use strict";
var TKEY = "gwAdminToken";
function $(id){return document.getElementById(id);}
function token(){return localStorage.getItem(TKEY)||"";}
function esc(s){var d=document.createElement("span");d.textContent=(s==null?"":String(s));return d.innerHTML;}
function fmtBytes(n){n=+n||0;if(!isFinite(n))return "?";var u=["B","KB","MB","GB","TB"];var i=0;while(n>=1024&&i<u.length-1){n/=1024;i++;}return n.toFixed(n<10&&i>0?1:0)+" "+u[i];}
function fmtDur(s){s=Math.max(0,Math.floor(+s||0));var d=Math.floor(s/86400);s%=86400;var h=Math.floor(s/3600);s%=3600;var m=Math.floor(s/60);var ss=s%60;if(d)return d+"d "+h+"h "+m+"m";if(h)return h+"h "+m+"m";if(m)return m+"m "+ss+"s";return ss+"s";}
function setMsg(txt,ok){var el=$("msg");el.textContent=txt||"";el.className="msg "+(ok?"ok":"err");}
function toast(txt,ok){setMsg(txt,ok===true);setTimeout(function(){if($("msg").textContent===txt)$("msg").textContent="";},8000);}
function api(path,method,body){
  var h={"Content-Type":"application/json"};
  var t=token();if(t)h["X-Admin-Token"]=t;
  var o={method:method||"GET",headers:h};
  if(body!==undefined)o.body=JSON.stringify(body);
  return fetch(path,o).then(function(r){
    return r.json().catch(function(){return null;}).then(function(j){return{status:r.status,doc:j||{}};});
  });
}
function showView(id){
  document.querySelectorAll(".view").forEach(function(v){v.classList.remove("on");});
  document.querySelectorAll(".nav a").forEach(function(a){a.classList.toggle("on",a.dataset.view===id);});
  var v=$("view-"+id);if(v)v.classList.add("on");
  if(id==="logs")loadLogs();
  if(id==="users")refreshAdminUsers();
  if(id==="processes")loadProcesses();
}
function meterPct(p){var c=p>=90?"bad":(p>=75?"warn":"");return '<div class="meter '+c+'"><span style="width:'+Math.min(100,p).toFixed(1)+'%"></span></div>';}
function renderStatus(s){
  var gw=s.gateway||{},h=s.health||{},comps=h.components||{},res=s.resources||{};
  var ok=!!h.ok;
  $("pill").className="pill "+(ok?"ok":"bad");
  $("pill").innerHTML='<span class="dot"></span>'+(ok?"HEALTHY":"DEGRADED / STARTING");
  $("sidePill").textContent=ok?"HEALTHY":"DEGRADED";
  $("sidePill").className="tag "+(ok?"ok":"bad");
  $("sideUp").textContent="up "+fmtDur(res.uptime_seconds||0);
  $("stChecks").textContent=h.checks!=null?String(h.checks):"–";
  $("stRepairs").textContent=h.repairs!=null?String(h.repairs):"–";
  $("stTunnels").textContent=(comps.cloudflared&&comps.cloudflared.connections!=null)?String(comps.cloudflared.connections):"–";
  $("stUptime").textContent=fmtDur(res.uptime_seconds||0);
  var rows=[["sshd",comps.sshd],["cloudflared",comps.cloudflared],["http",comps.http]];
  var ts=comps.tailscale;
  if(ts&&ts.configured)rows.push(["tailscale relay",ts]);
  var body="";
  rows.forEach(function(r){
    var name=r[0],c=r[1]||{};
    var alive=!!c.alive;
    body+="<tr><td><span class='dotsm"+(alive?"":" bad")+"'></span>"+esc(name)+"</td><td class='mono'>"+(c.pid!=null?String(c.pid):"—")+"</td><td>"+(c.restarts!=null?String(c.restarts):"0")+"</td><td class='mono' style='font-size:12px'>"+esc(c.last_restart||"—")+"</td><td>"+('<button class="btn" onclick="doRepair(\''+name+'\')">Restart</button>')+"</td></tr>";
  });
  $("compBody").innerHTML=body;
  var mem=res.memory||{},disk=res.disk||{};
  $("resBody").innerHTML=
    "<div class='stat'><div class='k'>CPU</div><div class='v'>"+esc(res.cpu_count||"?")+" vCPU</div><div class='s'>load "+((res.load||[]).join(" · "))+"</div></div>"+
    "<div class='stat'><div class='k'>Uptime</div><div class='v'>"+fmtDur(res.uptime_seconds)+"</div><div class='s'>"+esc(res.kernel||"")+"</div></div>"+
    "<div class='stat full'><div class='row'><span class='k'>Memory</span><span class='mono' style='font-size:12px'>"+fmtBytes(mem.used_bytes)+" / "+fmtBytes(mem.total_bytes)+" · "+(mem.percent||0)+"%</span></div>"+meterPct(mem.percent||0)+"</div>"+
    "<div class='stat full'><div class='row'><span class='k'>Disk "+esc(disk.mount||"/data")+"</span><span class='mono' style='font-size:12px'>"+fmtBytes(disk.used_bytes)+" / "+fmtBytes(disk.total_bytes)+" · "+(disk.percent||0)+"%</span></div>"+meterPct(disk.percent||0)+"</div>";
  var lr=h.last_repair;
  $("repBody").innerHTML=(lr&&lr.component)?("<div class='mono'>"+esc(lr.at)+" · "+esc(lr.component)+" · "+esc(lr.reason||"")+" <span class='tag'>(via "+esc(lr.via||"auto")+")</span></div>"):'<div class="sub">no repairs needed yet</div>';
  $("chkBody").innerHTML=
    "<div class='kv'>"+
    "<div class='k'>Deep check</div><div>every "+esc(h.interval_sec||60)+"s · checks "+(h.checks!=null?h.checks:0)+" · repairs "+(h.repairs!=null?h.repairs:0)+"</div>"+
    "<div class='k'>Last check</div><div class='mono'>"+esc(h.last_check_iso||"pending")+"</div>"+
    "<div class='k'>Next check</div><div class='mono'>"+esc(h.next_check_iso||"pending")+"</div>"+
    "<div class='k'>Host key</div><div class='mono' style='font-size:12px'>"+esc(s.host_key_fingerprint||"(starting)")+"</div>"+
    "<div class='k'>Quota monitor</div><div>every "+esc((h.quota||{}).interval_sec||2)+"s · over quota: "+esc(((h.quota||{}).over_quota||[]).join(", ")||"none")+"</div>"+
    "</div>";
  var net=s.network||{};
  var tsr=(s.relay||{}).tailscale||{};
  var conn="";
  conn+="<span class='lbl'>SSH address</span><div class='addr'>"+esc(gw.ssh_host||"")+" (port 22 via Cloudflare Tunnel)</div>";
  conn+="<span class='lbl'>Web</span><div class='addr'>https://"+esc(gw.web_host||"")+"</div>";
  conn+="<span class='lbl'>Edge IPv6 / IPv4</span><div class='addr'>"+esc((net.edge_ipv6||[]).join(", ")||"—")+" · "+esc((net.edge_ipv4||[]).join(", ")||"—")+"</div>";
  conn+="<span class='lbl'>Host key fingerprint</span><div class='addr' style='font-size:12px'>"+esc(s.host_key_fingerprint||"(starting)")+"</div>";
  conn+="<span class='lbl'>Termius / any device — local listener</span><pre class='cmd' id='cmd1'>cloudflared access tcp --hostname "+esc(gw.ssh_host||"")+" --url 127.0.0.1:2222</pre><div class='sub'>then connect Termius to 127.0.0.1:2222 with the user's key</div>";
  if(tsr.configured){
    var addr=tsr.address||"(bootstrapping — see Logs: tailscale.log)";
    var cmd2="ssh -p 443 user@"+addr;
    conn+="<span class='lbl'>Tailscale direct (no local software)</span>"+
      (tsr.funnel?"<span class='tag ok'>funnel active</span> ":"")+
      "<div class='addr'>"+esc(addr)+" : 443</div>"+
      "<pre class='cmd' id='cmd2'>"+esc(cmd2)+"</pre>"+
      "<div class='sub'>In Termius: host <b>"+esc(addr)+"</b>, port <b>443</b>, user + key. If plain ssh is refused, set TAILSCALE_FUNNEL_ARGS=--tcp in the Render env.</div>";
  }
  $("connBody").innerHTML=conn;
}
function refreshAdminUsers(){
  if(!token()){
    $("uNote").innerHTML="<div class='user'><span class='tag bad'>admin token required</span> <span class='sub'>Enter the gateway admin token (GATEWAY_ADMIN_TOKEN) in the sidebar to manage users.</span></div>";
    $("uBody").innerHTML="";return;
  }
  api("/admin/users").then(function(r){
    if(r.status===404){$("uNote").innerHTML="<div class='user'>Admin API is disabled on this gateway (GATEWAY_ADMIN_TOKEN env not set).</div>";$("uBody").innerHTML="";return;}
    if(r.status===403){$("uNote").innerHTML="<div class='user'><span class='tag bad'>token rejected</span> <span class='sub'>The admin token in the sidebar is wrong.</span></div>";$("uBody").innerHTML="";return;}
    if(r.status!==200){$("uNote").innerHTML="";return;}
    var doc=r.doc,env=new Set(doc.env_users||[]);
    var body="";
    (doc.users||[]).forEach(function(u){
      var isEnv=env.has(u.name);
      var st=u.over_quota?"<span class='tag bad'>OVER QUOTA</span>":(u.cleanup_active?"<span class='tag bad'>CLEANUP SHELL</span>":"<span class='tag ok'>within quota</span>");
      body+="<tr><td><b class='mono'>"+esc(u.name)+"</b> "+(isEnv?"<span class='tag'>env</span>":"")+"</td>"+
        "<td class='mono'>"+u.quota_mb+" MB</td>"+
        "<td style='min-width:140px'><span class='mono' style='font-size:12px'>"+fmtBytes(u.used_bytes)+" · "+(u.percent||0)+"%</span><div>"+meterPct(u.percent||0)+"</div></td>"+
        "<td class='mono' style='font-size:12px'>"+(u.pubkeys||[]).length+" key(s)</td>"+
        "<td>"+st+"</td>"+
        "<td style='white-space:nowrap'>"+
          (isEnv?"<span class='sub' style='font-size:12px'>edit via Render env</span>":
            "<button class='btn' onclick='editUser(\""+esc(u.name)+"\")'>Edit</button> "+
            "<button class='btn dng' onclick='delUser(\""+esc(u.name)+"\")'>Delete</button>")+"</td></tr>";
    });
    $("uBody").innerHTML=body||"<tr><td colspan='6' class='sub'>no users</td></tr>";
    window._adminUsers=doc.users||[];
  });
}
function editUser(name){
  var u=(window._adminUsers||[]).find(function(x){return x.name===name;});
  if(!u)return;
  showView("users");
  $("fEdit").value=u.name;
  $("fName").value=u.name;$("fName").disabled=true;
  $("fKeys").value=(u.pubkeys||[]).join("\n");
  $("fQuota").value=u.quota_mb;
  $("fTitle").textContent="Update user · "+u.name;
  $("fSubmit").value="Save changes";
}
function resetForm(){
  $("fEdit").value="";$("fName").disabled=false;$("fKeys").value="";$("fQuota").value="";
  $("fTitle").textContent="Add user";$("fSubmit").value="Create user";setMsg("");
}
function submitUser(){
  var name=$("fName").value.trim().toLowerCase();
  var keys=$("fKeys").value.trim();
  var quota=$("fQuota").value.trim();
  var body={name:name};
  if(keys)body.pubkeys=keys;
  if(quota)body.quota_mb=parseInt(quota,10);
  if($("fEdit").value&&!keys&&!quota){setMsg("nothing to update",false);return;}
  api("/admin/users","POST",body).then(function(r){
    var d=r.doc||{};
    if(r.status===200&&d.ok){
      toast((d.user)+" saved — sshd restarting (~1s)",true);
      resetForm();refreshStatus();refreshAdminUsers();
    }else{
      setMsg("HTTP "+r.status+": "+(d.error||d.message||"unknown error"),false);
    }
  });
}
function delUser(name){
  if(!confirm("Remove SSH user '"+name+"'?\nTheir home data folder is kept on disk."))return;
  api("/admin/users?name="+encodeURIComponent(name),"DELETE").then(function(r){
    var d=r.doc||{};
    if(r.status===200&&d.ok){toast(name+" removed — home data kept on disk",true);refreshAdminUsers();}
    else setMsg("HTTP "+r.status+": "+(d.error||"delete failed"),false);
  });
}
function doRepair(comp){
  api("/admin/repair?component="+encodeURIComponent(comp),"POST",{}).then(function(r){
    var d=r.doc||{};
    if(r.status===200&&d.ok)toast(comp+" "+(d.message||""),true);
    else setMsg(comp+": "+(d.message||"HTTP "+r.status),false);
  });
}
function loadLogs(){
  var f=$("logFile").value,n=$("logN").value||"300";
  $("logBox").textContent="loading…";
  api("/admin/logs?file="+encodeURIComponent(f)+"&n="+encodeURIComponent(n)).then(function(r){
    var d=r.doc||{};
    if(r.status===403){$("logBox").textContent="admin token required or wrong";return;}
    if(r.status===404){$("logBox").textContent="admin API disabled (GATEWAY_ADMIN_TOKEN not set)";return;}
    var lines=d.lines||[];
    $("logBox").textContent=lines.length?lines.join("\n"):"(empty "+d.file+")";
  });
}
function loadProcesses(){
  api("/admin/processes").then(function(r){
    var d=r.doc||{};
    if(r.status===403){$("procBody").innerHTML="<tr><td colspan='8' class='sub'>admin token required or wrong</td></tr>";return;}
    if(r.status===404){$("procBody").innerHTML="<tr><td colspan='8' class='sub'>admin API disabled (GATEWAY_ADMIN_TOKEN not set)</td></tr>";return;}
    window._procs=d.processes||[];
    renderProcTable();
  });
}
function renderProcTable(){
  var procs=window._procs||[];
  var f=($("procFilter").value||"").toLowerCase();
  var managedOnly=$("procManaged").checked;
  var body="";
  procs.forEach(function(p){
    if(f&&(p.cmdline||"").toLowerCase().indexOf(f)<0)return;
    if(managedOnly&&!p.managed)return;
    var mark=p.managed?"<span class='tag ok'>managed</span>":"<span class='tag'>host</span>";
    var hl=(+p.cpu_seconds)>60?" style='border-left:3px solid #f59e0b'":"";
    body+="<tr"+hl+"><td class='mono'>"+p.pid+"</td><td class='mono' style='font-size:12px'>"+(p.uid!=null?p.uid:"—")+"</td><td>"+esc(p.state)+"</td><td class='mono' style='font-size:12px'>"+p.cpu_seconds+"</td><td class='mono' style='font-size:12px'>"+p.rss_mb+"</td><td style='font-size:12px'>"+(p.age_seconds!=null?fmtDur(p.age_seconds):"—")+"</td><td class='mono' style='font-size:12px;max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' title=''>"+esc(p.cmdline)+"</td><td style='white-space:nowrap'>"+mark+"</td></tr>";
  });
  $("procBody").innerHTML=body||"<tr><td colspan='8' class='sub'>no processes</td></tr>";
}
function saveToken(){localStorage.setItem(TKEY,$("tokIn").value.trim());toast("token saved",true);refreshAdminUsers();}
function clearToken(){localStorage.removeItem(TKEY);$("tokIn").value="";toast("token cleared",true);refreshAdminUsers();}
function refreshStatus(){return fetch("/api/status").then(function(r){return r.json();}).then(function(s){window._status=s;renderStatus(s);});}
function init(){
  $("tokIn").value=token();
  document.querySelectorAll(".nav a").forEach(function(a){a.addEventListener("click",function(){showView(a.dataset.view);});});
  $("fCancel").addEventListener("click",resetForm);
  $("fForm").addEventListener("submit",function(e){e.preventDefault();submitUser();});
  refreshStatus().then(refreshAdminUsers).catch(function(){});
  setInterval(function(){refreshStatus().then(refreshAdminUsers).catch(function(){});},15000);
}
document.addEventListener("DOMContentLoaded",init);
"""


def render_admin(status: dict) -> str:
    """Hosted single-page admin manager for the gateway (token-gated API)."""
    gw = status.get("gateway", {}) or {}
    ts = status.get("relay", {}).get("tailscale", {}) or {}
    if ts.get("configured"):
        ts_note = (" · Tailscale relay ON: " + str(ts.get("address")) + " :443"
                   if ts.get("address") else " · Tailscale relay ON (bootstrapping)")
    else:
        ts_note = ""
    relay_note = _esc(ts_note)
    try:
        initial = json.dumps(status).replace("</", "<\\/")
    except (TypeError, ValueError):
        initial = "{}"
    body = f"""
<div class="wrap" style="max-width:1360px">
  <header style="margin-bottom:14px">
    <div class="brand">
      <div class="logo">SSH</div>
      <div>
        <h1>SSH Gateway Manager</h1>
        <div class="sub">gateway · {_esc(gw.get('web_host', ''))} · isolated accounts &amp; quotas</div>
      </div>
    </div>
    <div style="display:flex;gap:10px;align-items:center">
      <span class="pill ok" id="pill"><span class="dot"></span>…</span>
      <button class="btn pr" onclick="refreshStatus().then(refreshAdminUsers)">Refresh</button>
    </div>
  </header>

  <div class="layout">
    <aside class="side">
      <div class="nav">
        <a data-view="overview" class="on">▣ Overview</a>
        <a data-view="users">⛁ Users</a>
        <a data-view="processes">⚙ Processes</a>
        <a data-view="health">✚ Health &amp; Repairs</a>
        <a data-view="logs">☰ Logs</a>
        <a data-view="connection">⇢ Connection Info</a>
      </div>
      <div class="tok">
        <span class="lbl" style="margin-top:0">Admin token</span>
        <input id="tokIn" class="inp" type="password" placeholder="GATEWAY_ADMIN_TOKEN" autocomplete="off" style="margin-top:7px">
        <div style="display:flex;gap:8px;margin-top:8px">
          <button class="btn pr" onclick="saveToken()" style="flex:1">Save</button>
          <button class="btn" onclick="clearToken()">Clear</button>
        </div>
        <div class="sub" style="font-size:11.5px;margin-top:8px;line-height:1.5">Stored only in this browser (localStorage). Never shown on the public page.</div>
      </div>
      <div style="margin-top:16px;border-top:1px solid var(--line);padding-top:12px">
        <span class="tag ok" id="sidePill">…</span>
        <div class="sub" id="sideUp" style="margin-top:7px">…</div>
      </div>
    </aside>

    <main>
      <div id="msg" class="msg"></div>

      <section id="view-overview" class="view on">
        <div class="card2">
          <h2>Overview</h2>
          <div class="statgrid" style="margin-bottom:14px">
            <div class="stat"><div class="k">Health checks</div><div class="v" id="stChecks">–</div></div>
            <div class="stat"><div class="k">Auto-repairs</div><div class="v" id="stRepairs">–</div></div>
            <div class="stat"><div class="k">Tunnel connections</div><div class="v" id="stTunnels">–</div></div>
            <div class="stat"><div class="k">Uptime</div><div class="v" id="stUptime">–</div></div>
          </div>
          <table class="t"><thead><tr><th>Component</th><th>PID</th><th>Restarts</th><th>Last restart</th><th></th></tr></thead>
          <tbody id="compBody"></tbody></table>
        </div>
        <div class="card2">
          <h2>Resources</h2>
          <div class="stats" id="resBody"></div>
        </div>
      </section>

      <section id="view-users" class="view">
        <div class="card2">
          <h2 id="fTitle">Add user</h2>
          <div class="frm" id="fForm">
            <input type="hidden" id="fEdit">
            <div><span class="lbl" style="margin-top:0">Username</span><input id="fName" class="inp" pattern="[a-z_][a-z0-9_-]{0,31}" title="lowercase letters/digits/_/-" required></div>
            <div><span class="lbl" style="margin-top:0">SSH public keys (one per line)</span><textarea id="fKeys" class="inp" placeholder="ssh-ed25519 AAAA... user@host"></textarea></div>
            <div style="max-width:180px"><span class="lbl" style="margin-top:0">Quota (MB)</span><input id="fQuota" class="inp" type="number" min="1" max="4096" placeholder="default"></div>
            <div style="display:flex;gap:10px">
              <button type="submit" class="btn pr" id="fSubmit">Create user</button>
              <button type="button" class="btn" id="fCancel">Reset</button>
            </div>
          </div>
        </div>
        <div class="card2">
          <h2>Users</h2>
          <div id="uNote"></div>
          <table class="t"><thead><tr><th>User</th><th>Quota</th><th>Used</th><th>Keys</th><th>Status</th><th>Actions</th></tr></thead>
          <tbody id="uBody"></tbody></table>
          <div class="sub" style="margin-top:10px">Delete keeps the user's data folder. Users from the GATEWAY_USERS env are managed in the Render dashboard, not here.</div>
        </div>
      </section>

      <section id="view-processes" class="view">
        <div class="card2">
          <h2>Processes</h2>
          <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:10px">
            <button class="btn pr" onclick="loadProcesses()">Refresh</button>
            <input id="procFilter" class="inp" style="width:220px" placeholder="filter command…" oninput="renderProcTable()">
            <label class="sub" style="font-size:12.5px"><input type="checkbox" id="procManaged" onchange="renderProcTable()"> managed only</label>
          </div>
          <table class="t"><thead><tr><th>PID</th><th>User</th><th>State</th><th>CPU s</th><th>Mem MB</th><th>Age</th><th>Command</th><th></th></tr></thead>
          <tbody id="procBody"></tbody></table>
          <div class="sub" style="margin-top:10px">Rows marked <span class="tag ok">managed</span> are gateway components — restart them from the Overview components table.</div>
        </div>
      </section>

      <section id="view-health" class="view">
        <div class="card2">
          <h2>Repairs &amp; deep checks</h2>
          <span class="lbl">Last repair</span><div id="repBody" class="sub"></div>
          <div style="margin-top:14px" id="chkBody"></div>
          <div class="sub" style="margin-top:12px">Restart actions live on the Overview components table. Repairs are recorded in gateway.log.</div>
        </div>
      </section>

      <section id="view-logs" class="view">
        <div class="card2">
          <h2>Logs</h2>
          <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
            <select id="logFile" class="inp" style="width:auto">
              <option value="gateway.log">gateway.log</option>
              <option value="sshd.log">sshd.log</option>
              <option value="cloudflared.log">cloudflared.log</option>
              <option value="tailscale.log">tailscale.log</option>
            </select>
            <input id="logN" class="inp" type="number" min="10" max="2000" value="300" style="width:100px" title="line count">
            <button class="btn pr" onclick="loadLogs()">Load</button>
            <button class="btn" onclick="setTimeout(loadLogs,2000)">Refresh in 2s</button>
          </div>
          <div class="logbox" id="logBox" style="margin-top:12px">loading…</div>
        </div>
      </section>

      <section id="view-connection" class="view">
        <div class="card2">
          <h2>Connection info</h2>
          <div id="connBody"></div>
        </div>
      </section>
    </main>
  </div>

  <div class="foot">
    SSH Gateway Manager · v{_esc(gw.get('version', C.VERSION))} · Render Frankfurt · Cloudflare Tunnel{relay_note}<br>
    Host key: verify before first connect — trust on first use is your responsibility.
  </div>
</div>
<script>window.GW_INITIAL = {initial};</script>
<script>{ADMIN_JS}</script>
"""
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>SSH Gateway Manager · " + _esc(gw.get("web_host", "")) + "</title><style>" + CSS + "</style></head><body>"
            + body + "</body></html>")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="SSH Gateway MOTD / web renderer")
    parser.add_argument("--motd", action="store_true", help="print the SSH login screen")
    parser.add_argument("--color", action="store_true", help="force ANSI colors")
    parser.add_argument("--user", default=None)
    args = parser.parse_args(argv)
    if args.motd:
        status = C.collect_status_offline(username=args.user)
        use_color = args.color or (sys.stdout.isatty() and not os.environ.get("NO_COLOR"))
        sys.stdout.write(render_motd(status, color=use_color, user=args.user))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
