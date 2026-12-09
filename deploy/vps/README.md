# VPS workers

The PC is the master only. Each Linux VPS runs two containers:

```
  PC (master)                                VPS (worker)
  ┌──────────────────────────┐               ┌──────────────────────────┐
  │ panel 127.0.0.1:8081     │◄── SSH ───────│ 127.0.0.1:18081          │
  │ tunnel.py (one per VPS)  │   reverse     │   │                      │
  └──────────────────────────┘   tunnel      │   ▼                      │
                                             │ worker (run.py worker N) │
                                             │   │              │       │
                                             │   ▼              ▼       │
                                             │ solver :6767  storage    │
                                             └──────────────────────────┘
```

The worker container uses host networking, so `127.0.0.1:6767` (solver) and
`127.0.0.1:18081` (master tunnel) are the VPS's own loopback. No inbound ports
are opened beyond SSH, and no public master URL is needed.

## 1. PC (master)

Start the panel and one tunnel per worker:

```powershell
.venv\Scripts\python.exe run.py panel

.venv\Scripts\python.exe deploy\vps\tunnel.py `
  --host 206.189.153.216 --user admin `
  --key $env:USERPROFILE\.ssh\gologin_farm_ed25519 `
  --remote-port 18081 --local-port 8081
```

Run one tunnel process per VPS; `18081` is bound on each VPS's own loopback,
so the same port can be reused on every worker. The tunnel reconnects
automatically and must stay running whenever workers are up.

Verify from the VPS: `curl http://127.0.0.1:18081/healthz` → `{"ok":true}`.

## 2. New worker VPS

### 2.1 Bootstrap Docker

Upload the repo first (see 2.2), then:

```bash
sudo bash /opt/gologin/deploy/vps/bootstrap.sh
```

The script is idempotent. CentOS/RHEL 7 gets static Docker 24.0.9 (yum is
EOL); Debian/Ubuntu gets `docker.io` from apt.

### 2.2 Upload the repo

On the PC, from the repository root:

```powershell
git archive --format=tar.gz -o $env:TEMP\gologin.tar.gz HEAD
scp $env:TEMP\gologin.tar.gz admin@206.189.153.216:/tmp/gologin.tar.gz
ssh admin@206.189.153.216 "sudo mkdir -p /opt/gologin && sudo tar -xzf /tmp/gologin.tar.gz -C /opt/gologin && sudo chown -R admin:admin /opt/gologin"
```

### 2.3 Configure the worker

```bash
sudo install -d -m 700 /etc/gologin
sudo cp /opt/gologin/deploy/vps/worker.env.example /etc/gologin/worker.env
sudo chmod 600 /etc/gologin/worker.env
sudo nano /etc/gologin/worker.env
```

Set:

- `MASTER_TOKEN` — the panel `admin_pass` from the PC's `config.yaml`
- `MASTER_NODE_ID` — unique per worker (`vps1`, `vps2`, …)
- `RUN_MODE` — `worker 3` means 3 signup threads

### 2.4 Build and start

```bash
cd /opt/gologin
sudo bash deploy/vps/manage.sh build
sudo bash deploy/vps/manage.sh up
sudo bash deploy/vps/manage.sh status
```

`up` starts the solver, waits for `/health`, then starts the worker. Both
containers use `--restart unless-stopped`.

## 3. Operations

```bash
sudo bash deploy/vps/manage.sh status      # containers + solver + tunnel
sudo bash deploy/vps/manage.sh logs worker # follow worker logs
sudo bash deploy/vps/manage.sh logs solver
sudo bash deploy/vps/manage.sh restart
sudo bash deploy/vps/manage.sh solve-test  # one real Turnstile solve
sudo bash deploy/vps/manage.sh down        # keep the storage volume
```

The worker stores state in the `gologin-storage` Docker volume (`/data/storage`
inside the container), so rebuilding or recreating containers preserves
accounts, proxies and logs.

### Backups (the VPS is disposable)

Accounts and extracted proxies sync to the master every ~60s. The worker keeps
a retry cursor and only advances it after the master accepts the data, so a
brief master outage does not lose mined accounts.

For a full point-in-time copy of the worker volume:

```powershell
.venv\Scripts\python.exe deploy\vps\snapshot.py `
  --host 206.189.153.216 --user admin `
  --key $env:USERPROFILE\.ssh\gologin_farm_ed25519 --node-id vps1
```

Snapshots land in `storage/worker_snapshots/`; the newest 10 per node are
kept. To automate it, register a SYSTEM task that runs every 30 minutes:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\vps\register-snapshot-task.ps1 `
  -VpsHost 206.189.153.216 -NodeId vps1
```

Restore into a fresh volume while the containers are stopped:

```bash
sudo bash deploy/vps/manage.sh down
sudo docker run --rm -v gologin-storage:/data -v /tmp:/backup \
  gologin-worker:local tar -xzf /backup/vps1-YYYYmmdd-HHMMSS.tar.gz -C /data
sudo bash deploy/vps/manage.sh up
```

## 4. Upgrade

```powershell
git archive --format=tar.gz -o $env:TEMP\gologin.tar.gz HEAD
scp $env:TEMP\gologin.tar.gz admin@206.189.153.216:/tmp/gologin.tar.gz
ssh admin@206.189.153.216 "sudo tar -xzf /tmp/gologin.tar.gz -C /opt/gologin && sudo chown -R admin:admin /opt/gologin"
```

```bash
cd /opt/gologin
sudo bash deploy/vps/manage.sh build
sudo bash deploy/vps/manage.sh restart
```

## 5. Troubleshooting

**`set: pipefail: invalid option name`** — the entrypoint has CRLF line
endings. The repo now pins `*.sh` to LF via `.gitattributes`; if an old
archive is deployed, normalize with
`sudo find /opt/gologin -name '*.sh' -exec sed -i 's/\r$//' {} +` and rebuild.

**Solver unhealthy / connection reset** — `manage.sh logs solver`. The image's
`xvfb-run` wrapper can stall under old kernels; `manage.sh up` starts Xvfb
explicitly and execs `node server.js`, which is the tested path.

**Worker cannot reach the master** — `manage.sh status` shows the tunnel
check. Restart `deploy/vps/tunnel.py` on the PC and confirm
`http://127.0.0.1:18081/healthz` from the VPS.

**Disk pressure** — `docker system prune -af` removes unused images and build
cache; it does not remove the `gologin-storage` volume. Do not prune volumes.

**Kernel 3.10** — static Docker 24.0.9 with `overlay2` is verified on CentOS 7
(kernel `3.10.0-957`); Chromium 156 and Turnstile solving work there.
