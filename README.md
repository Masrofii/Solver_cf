# SSH Gateway (Render + Cloudflare Tunnel + sshd)

A self-contained SSH gateway deployed as a Render Docker web service:

- **`sshd`** on port 22 (only reachable through the Cloudflare Tunnel).
- **`cloudflared`** tunnel (`TUNNEL_TOKEN` env, never argv):
  - `ssh.commandor.my.id` -> `ssh://localhost:22`
  - `gateway.commandor.my.id` -> `http://localhost:8080` (login/status page + admin manager)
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
- **Admin manager**: hosted single-page dashboard at `/admin` (users CRUD with
  safety guards, live logs, component restarts, connection info). User create/
  update/delete rewrites the persistent `users.json`, syncs Linux accounts,
  regenerates `sshd_config` and restarts sshd. Deletion refuses env-managed and
  last users and keeps the user's data folder.
- **Optional Tailscale relay** (`TAILSCALE_AUTHKEY`): userspace `tailscaled` +
  Tailscale Funnel expose sshd on the node's `*.ts.net` address (port 443) so
  Termius/any client can connect directly with no local `cloudflared` listener.

## Environment variables

| Name | Required | Description |
| --- | --- | --- |
| `TUNNEL_TOKEN` | yes | Cloudflare Tunnel token for the gateway tunnel |
| `GATEWAY_USERS` | yes | JSON: `{"admin":{"pubkeys":["ssh-ed25519 AAAA..."],"quota_mb":128}}` |
| `GATEWAY_ADMIN_TOKEN` | optional | Enables the admin API + `/admin` actions: `GET/POST/DELETE /admin/users`, `GET /admin/logs`, `POST /admin/repair` (`X-Admin-Token` header, `component=sshd|cloudflared|tailscale`), `GET /admin/diagnostics` |
| `TAILSCALE_AUTHKEY` | optional | Tailscale auth key; enables the optional tailscale relay component (direct Termius access via Tailscale Funnel) |
| `TAILSCALE_FUNNEL_PORT` | no | Node port exposed by Tailscale Funnel (default 22 = sshd) |
| `TAILSCALE_FUNNEL_ARGS` | no | Extra args appended to `tailscale funnel` (e.g. `--tcp` for raw TCP/SSH on port 443) |
| `HEALTH_INTERVAL_SEC` | no | Deep health check interval (default 60) |
| `GATEWAY_QUOTA_CHECK_INTERVAL_SEC` | no | Quota scan interval (default 2) |
| `GATEWAY_DEFAULT_QUOTA_MB` | no | Default per-user quota when omitted (default 256) |

## Files

- `gateway.py` — orchestrator, HTTP server, supervisor, deep health check, quota monitor, admin API, tailscale relay
- `gwcommon.py` — config, quota helpers, stats, DNS/network info, offline status, admin guards
- `gwweb.py` — SSH MOTD renderer, web login/status page, hosted admin manager page
- `gwshell.py` — login shell wrapper, RLIMIT setup, restricted cleanup shell
- `gw-shell` — login shell entrypoint installed as `/usr/local/bin/gw-shell`
- `Dockerfile` — Debian bookworm + OpenSSH + Python 3 + cloudflared + tailscale
- `test_gateway.py` — local unit tests (`python test_gateway.py`)
