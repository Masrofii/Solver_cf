#!/usr/bin/env python3
"""Dynamic SSH login screen (MOTD) and public web login/status page for the gateway."""
from __future__ import annotations

import argparse
import html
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
    Open-source trust: verify the host key fingerprint on first connect.
  </div>
</div>
<script>setTimeout(function(){{location.reload();}},15000);</script>
"""
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>SSH Gateway · " + _esc(ssh_host) + "</title><style>" + CSS + "</style></head><body>"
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
