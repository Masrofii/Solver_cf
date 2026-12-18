# SSH Gateway (Render + Cloudflare Tunnel + sshd)

A self-contained SSH gateway deployed as a Render Docker web service:

- **`sshd`** on port 22 (only reachable through the Cloudflare Tunnel).
- **`cloudflared`** tunnel (`TUNNEL_TOKEN` env, never argv):
  - `ssh.commandor.my.id` -> `ssh://localhost:22`
  - `gateway.commandor.my.id` -> `http://localhost:8080` (login/status page)
- **Isolated accounts**: one Linux user per `GATEWAY_USERS` entry, private home
  `/data/users/<name>` (mode 700), per-user `authorized_keys`, no root, no
  password auth, no forwarding/X11/agent, per-user folder quota.
- **Quotas**: `RLIMIT_FSIZE` caps any single file at the user's quota; a 2-second
  monitor kills sessions exceeding the total folder quota; the next interactive
  login opens a restricted cleanup shell (`ls`, `du`, `rm`, `rmdir`, ...).
- **Login screen**: dynamic MOTD on SSH login and web page showing static address,
  edge IPv6/IPv4, container egress, CPU/RAM/disk/uptime, quotas, host fingerprint.
- **Health check + auto-repair**: 60-second deep health check (`sshd` process +
  TCP 22 + `cloudflared` + tunnel `/ready` + HTTP) and a 1-second supervisor that
  restarts crashed components automatically. `/health` reflects live status.

## Environment variables

| Name | Required | Description |
| --- | --- | --- |
| `TUNNEL_TOKEN` | yes | Cloudflare Tunnel token for the gateway tunnel |
| `GATEWAY_USERS` | yes | JSON: `{"admin":{"pubkeys":["ssh-ed25519 AAAA..."],"quota_mb":128}}` |
| `GATEWAY_ADMIN_TOKEN` | optional | Enables `POST /admin/repair` (`X-Admin-Token` header, `component=sshd|cloudflared`) for live auto-repair testing |
| `HEALTH_INTERVAL_SEC` | no | Deep health check interval (default 60) |
| `GATEWAY_QUOTA_CHECK_INTERVAL_SEC` | no | Quota scan interval (default 2) |
| `GATEWAY_DEFAULT_QUOTA_MB` | no | Default per-user quota when omitted (default 256) |

## Files

- `gateway.py` — orchestrator, HTTP server, supervisor, deep health check, quota monitor
- `gwcommon.py` — config, quota helpers, stats, DNS/network info, offline status
- `gwweb.py` — SSH MOTD renderer and web login/status page
- `gwshell.py` — login shell wrapper, RLIMIT setup, restricted cleanup shell
- `gw-shell` — login shell entrypoint installed as `/usr/local/bin/gw-shell`
- `Dockerfile` — Debian bookworm + OpenSSH + Python 3 + cloudflared
- `test_gateway.py` — local unit tests (`python test_gateway.py`)
