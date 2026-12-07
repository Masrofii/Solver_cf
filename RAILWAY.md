# Running on Railway

Two services, one volume:

```
â”Œâ”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”        â”Œâ”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”
â”‚  solver (Node + xvfb)      â”‚        â”‚  farm (Python + Chromium)   â”‚
â”‚  solver.railway.internal   â”‚â—„â”€â”€â”€â”€â”€â”€â”€â”‚  bot + panel + gateway      â”‚
â”‚  :6767  /solve  /health    â”‚  HTTP  â”‚  $PORT â†’ FastAPI panel      â”‚
â””â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”˜        â”‚  :10000 HTTP proxy gateway  â”‚
                                      â”‚  :1080  SOCKS5 (internal)   â”‚
                                      â””â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”¬â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”˜
                                                     â”‚ volume @ /data
                                                     â–¼
                                          /data/storage
                                          base_accounts.txt
                                          accounts.json / inventory.json
                                          extracted_proxies.txt
```

Everything is driven by environment variables (`gologin_farm/config.py`
applies them on top of `config.yaml`), so no file edits are needed per deploy.

---

## 0. Master on Railway, PC as a worker (migration)

Target layout. Railway owns the data; the PC is just another farm worker.

```
Railway project gologin-farm (production)
  master           RUN_MODE=all     panel ($PORT) + Telegram bots + gateway :10000
                   volume @ /data   -> /data/storage is the real state
  solver           :6767            Turnstile, SOLVER_API_KEY protected
  farm-worker      RUN_MODE=worker 1
  farm-worker-2    RUN_MODE=worker 1
PC (optional)      RUN_MODE=worker 1   MASTER_URL=https://<master-domain>
```

Rules that keep it consistent:

* **Exactly one Telegram poller** - only the master runs `all`. Running `all` on
  the PC as well causes `getUpdates` 409 conflicts.
* **Master stores everything** - `.dockerignore` deliberately excludes
  `storage/accounts.json`, `customers.json`, `inventory.json` and `nodes.json`
  from the image, so without the `/data` volume a redeploy comes back empty.
  The volume is not optional.
* **Workers only push deltas** - their sync cursor starts at the local file
  length, so repointing a worker never duplicates accounts/proxies.
* **Private networking for Railway workers** -
  `MASTER_URL=http://master.railway.internal:$PORT` (no public hop). Only the
  PC needs the public `https://` domain.

Scripts (Windows, run from the repo root with `RAILWAY_TOKEN` set):

| Script | What it does |
|---|---|
| `deploy\railway\master.ps1 -Service <svc> -VolumeId <id>` | seeds the volume from local `storage/`, sets `RUN_MODE=all`/`THREADS=0`, deploys, waits for SUCCESS, probes `/healthz` |
| `deploy\railway\repoint-workers.ps1 -MasterUrl <url>` | sets `MASTER_URL` on the farmers and redeploys them |
| `deploy\railway\set-solver-key.ps1` | puts `SOLVER_API_KEY` (from `storage\solver_api_key.txt`) + `SOLVER_URL` on the farmers and redeploys them |
| `deploy\railway\pc-worker.ps1 -MasterUrl <url>` | stops the local master and runs this PC as `worker 1` |
| `deploy\railway\push-storage.ps1 -MasterUrl <url>` | seeds/overwrites the master's storage over HTTPS (`POST /api/admin/storage/import`) |
| `deploy\railway\pull-storage.ps1 -MasterUrl <url> [-Restore]` | downloads the master's live state (`GET /api/admin/storage/export`) into `D:\Unigram\backups`; `-Restore` also unpacks it over `storage\` |
| `deploy\railway\backup-storage.ps1 -VolumeId <id>` | legacy: pulls `/storage` off the volume (needs an SSH key on the account) |
| `deploy\railway\smoke-test.ps1 [-SkipRailway]` | read-only end-to-end check: public routes, auth walls, solver key, admin APIs, node freshness, customer portal, bot tokens, Railway deployments + IaC drift. Exits 1 on any failure |
| `deploy\railway\proxy-health.py --count 12` | samples the master's live inventory, CONNECT-tests each proxy and then fetches `api.ipify.org` through them to prove real traffic + exit IPs |
| `deploy\railway\gateway-e2e.py` | boots the real `ProxyGateway` on loopback with a freshly mined proxy and verifies HTTP CONNECT, SOCKS5, wrong-password and unknown-user rejection |
| `deploy\railway\cloudflare-dns.ps1` | idempotently points `panel`/`solver` at Railway, writes the verification TXTs, drops the dead PC A records and adds the apex redirect (token in `storage\cloudflare_api_token.txt`) |

Backups (proxies + accounts + customers + inventory):

* `D:\Unigram\backups\farm-backup-<ts>.zip` - timestamped snapshot, outside the
  working directory.
* `C:\Users\<user>\OneDrive\farm-backups\` - off-PC copy (OneDrive client must be
  running).
* `d:\Unigram\gologin_farm_windows\storage\proxies_floppydata_backup.txt` - the
  raw FloppyData stock, also baked into the image seed.

### Public links

Everything hangs off `commandor.my.id`, proxied by Cloudflare to Railway.
**No tunnel is needed** (the old `trycloudflare` quick tunnel pointed at the
stopped local panel and is gone).

| What | Link |
|---|---|
| Admin dashboard | `https://panel.commandor.my.id/omar` (Basic auth `omar`) |
| Customer portal | `https://panel.commandor.my.id/portal/<customer-key>` |
| Health probe | `https://panel.commandor.my.id/healthz` |
| Root domain | `https://commandor.my.id` -> 301 -> `https://panel.commandor.my.id` |
| Solver (key required) | `https://solver.commandor.my.id` |
| Railway fallbacks | `https://master-production-abfd48e9.up.railway.app`, `https://solver-production-af1c7ff7.up.railway.app` |
| Proxy data plane (HTTP) | `proxy.commandor.my.id:52342` -> Railway TCP proxy -> master `:10000` |
| Proxy data plane (SOCKS5) | `socks.commandor.my.id:33278` -> Railway TCP proxy -> master `:1080` |

Cloudflare records (`deploy\railway\cloudflare-dns.ps1` applies them all):

| Type | Name | Value | Proxy |
|---|---|---|---|
| CNAME | `panel` | `wwuudma3.up.railway.app` | off |
| CNAME | `solver` | `shrvr721.up.railway.app` | off |
| TXT | `_railway-verify.panel` | `railway-verify=a738...` (in the script) | - |
| TXT | `_railway-verify.solver` | `railway-verify=6969...` (in the script) | - |
| A | `www` | `192.0.2.1` (dummy, redirect-only) | on |
| Page rule | `commandor.my.id/*` | 301 -> `https://panel.commandor.my.id/$1` | - |
| Page rule | `www.commandor.my.id/*` | 301 -> `https://panel.commandor.my.id/$1` | - |

Notes:

* `PANEL_PUBLIC_URL` is what the bots print as the admin/portal base
  (`gologin_farm/telegram_bot.py::_public_base`), so rotating the domain only
  means updating that variable (currently `https://panel.commandor.my.id`).
* The plan allows **one custom domain per service**, so `panel` and `solver` are
  the only branded names on Railway; `commandor.my.id` is a Cloudflare redirect.
  `proxy.commandor.my.id` is deliberately left unresolvable until the data plane
  exists - point its CNAME at the Railway TCP proxy host when it does.
* The Cloudflare token (Zone.DNS Edit, Zone.Zone Read, Zone.Page Rules Edit on
  `commandor.my.id`) lives in `storage\cloudflare_api_token.txt` and is excluded
  from the image by `.dockerignore`.
* The proxy ports are reached through a Railway **TCP proxy**, which the project
  token cannot create (`tcpProxyDelete` is the only proxy mutation exposed); add
  it in the dashboard and mirror it with `GATEWAY_PUBLIC_HOST` /
  `GATEWAY_PUBLIC_PORT` (+ `GATEWAY_PUBLIC_SOCKS_PORT`).

### Status

The migration is complete and live:

* `master` owns the state on the `master-data` volume (500 MB - the plan
  maximum), and the three Railway farmers plus the PC worker push deltas to it.
* The PC no longer runs `run.py all`; `keep_alive.ps1` supervises
  `run_worker.bat` instead, so only the master polls Telegram.
* The solver is keyed: `SOLVER_API_KEY` is set on the solver and on every farmer,
  and `gologin_farm/turnstile.py` forwards it as `x-api-key`.
* Every `/api/admin/*` route except `/api/admin/login` requires auth. `/stats`,
  `/inventory`, `/split`, `/auto-refresh` and `DELETE /customer/{key}` used to be
  open (they leaked stock, credentials and could create/delete customers);
  `deploy\railway\smoke-test.ps1` asserts the 401 wall so it cannot regress.
* Last full pass: 34/34 remote checks against `https://panel.commandor.my.id` and
  `https://solver.commandor.my.id`, 86/86 unit tests.

Two Railway quirks worth remembering:

* The project token can deploy, set variables, create domains and read logs, but
  **cannot create a service, volume or bucket** (`Not Authorized`) and cannot use
  `railway ssh`. The volume came from Infrastructure as Code
  (`.railway/railway.ts`); `railway add` and `volume add` both fail on the plan.
* Because SSH is unavailable, state moves over the panel's
  `/api/admin/storage/{export,import}` endpoints (Basic auth) instead of
  `railway volume files`.

If Railway is lost, the PC still holds a full copy of the state: point it back at
`run.py all` and it behaves exactly as it did before the migration.

---

## 1. Push the repo

```bash
git init
git add .
git commit -m "railway deploy"
railway login
railway init          # create a project
```

> The image bakes `storage/*.txt` (proxy stock + base accounts) as seed data and
> copies it to the volume once. If you don't want credentials in the image,
> delete the seed files before `railway up` and upload them to the volume
> instead (see Â§6). The same applies to `config.yaml`: it already contains your
> live Telegram tokens and panel password, so it ships inside the image. Every
> value can be overridden with the env vars in `railway.env.example`, so rotate
> secrets there rather than editing the file.

## 2. Deploy the Turnstile solver

```bash
railway up --service solver --path deploy/railway/solver
```

The hosted instance is public:

```
https://solver-production-af1c7ff7.up.railway.app     # Railway domain, port 6767
```

Auth: set `SOLVER_API_KEY` and callers must pass it as `?key=`,
`Authorization: Bearer <key>` or `x-api-key: <key>`. `/health` stays open and
reports `{"ok":true,"pool":3,"active":0,"queued":0,"auth":"key"}`.

```bash
# GET (same shape as the farm uses)
curl -s "$URL/solve?url=https://app.gologin.com/sign_up&sitekey=0x4AAAA...&key=$KEY"
# {"success":true,"token":"0.xxx...","time":31.4,"by":"@yeatdiddy"}

# POST for API clients
curl -s -X POST "$URL/api/solve" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"url":"https://app.gologin.com/sign_up","sitekey":"0x4AAAA...","timeout":90}'
```

The key is stored locally in `storage\solver_api_key.txt`. CORS is open, so a
browser page can call it too. Leave `SOLVER_API_KEY` unset for an unauthenticated
solver (not recommended on a public domain).

The farm client sends the key automatically: `gologin_farm/config.py` maps
`SOLVER_API_KEY` onto `turnstile.solver_api_key`, and
`gologin_farm/turnstile.py` adds it to `/solve` (sync + async) and `/health` as
`x-api-key`. A caller without the key gets `401` and the batch fails with
`SOLVER_FAILED: All solver endpoints failed`, so after enabling or rotating the
key re-run `deploy\railway\set-solver-key.ps1`.

If you deploy from a GitHub repo instead of the CLI, create the service and set
its **Root Directory** to `deploy/railway/solver` (Settings â†’ Source). The farm
service uses the repo root.

- Root directory: `deploy/railway/solver`
- It exposes `/health` and `/solve` on `:6767`.
- Do **not** generate a public domain; the farm reaches it over the private
  network as `http://solver.railway.internal:6767`.
- The service name must be `solver` (or set `SOLVER_URL` to the real name).
- Railway injects `PORT` for its healthcheck. `server.js` listens on both the
  injected port and a fixed `6767`, so `SOLVER_URL` keeps working either way.
  Setting `PORT=6767` in the service variables keeps everything aligned.
- Capacity on a 1 GB service: `POOL_SIZE=4` and `MAX_CONCURRENT=4`. Extra solve
  requests **queue** (the `/solve` handler holds a slot) instead of spawning
  more pages. Every solve is logged:

  ```
  headless=false  pool=4  max_concurrent=4
  [solve] ok 42.0s queued=3 active=4
  [solve] ok 56.0s queued=2 active=4
  ```

  Raising `POOL_SIZE`/`MAX_CONCURRENT` on 1 GB makes contexts compete for RAM
  and the workers start reporting `SOLVER_FAILED` timeouts. `GET /health`
  returns `{ok, pool, active, queued}`.

## 3. Deploy the farm

```bash
railway up --service farm
railway volume add --service farm --mount-path /data
```

Then in **farm â†’ Variables** add the values from `railway.env.example`.
Minimum needed:

| variable | example | why |
|---|---|---|
| `STORAGE_DIR` | `/data/storage` | persistent state |
| `SOLVER_URL` | `http://solver.railway.internal:6767` | captcha solving |
| `TELEGRAM_BOT_TOKEN` | `123:AAâ€¦` | admin bot |
| `PANEL_ADMIN_PASS` | `â€¦` | panel login |
| `PANEL_ADMIN_TOTP` | `â€¦` | 2FA |
| `EMAIL_API_BASE` / `EMAIL_API_KEY` / `EMAIL_DOMAIN` | | burner emails |

`PORT` is injected by Railway â€” the panel binds it automatically. Generate a
domain for the farm service (Settings â†’ Networking â†’ Generate Domain); that is
your admin panel: `https://<domain>/<PANEL_ADMIN_PATH>`.

## 4. Expose the proxy gateway to buyers

The farm also listens on **:10000** (HTTP proxy) inside the container.

1. Farm service â†’ Settings â†’ Networking â†’ **TCP Proxy**
2. Target port `10000`
3. Copy the generated `host:port`
4. Set:
   - `GATEWAY_DOMAIN=<tcp host>`
   - `GATEWAY_PUBLIC_HOST=<tcp host>`
   - `GATEWAY_PUBLIC_PORT=<tcp port>`

The panel now prints customer credentials with the public TCP endpoint while
the gateway keeps binding `10000` internally.

> Railway allows one TCP proxy per service, so SOCKS5 (`:1080`) stays
> internal. HTTP proxy (`:10000`) is what buyers get.

## 5. First boot

Watch the logs:

```bash
railway logs --service farm
```

Expected sequence:

```
[seed] base_accounts.txt -> /data/storage/base_accounts.txt
[boot] storage=/data/storage panel_port=<railway PORT> mode=all
A-shape bases: 5076 loaded from store /data/storage/base_accounts.txt
A-shape pool: 100 exits (100 minted) country=random ...
Telegram bot polling started successfully
Uvicorn running on http://0.0.0.0:<railway PORT>
```

`/healthz` returns `{"ok": true}` when the panel is up (Railway healthcheck).

Disable farming until you're happy with the config:

```
AUTO_FARM_ON_BOOT=false
```

then start it from the bot (`/run 5` or `/autofarm`).

## 6. Replacing the proxy data on the volume

The seed copy happens **only when the target file is missing**. To swap in new
stock later, use a one-off shell on the running container:

```bash
railway ssh --service farm
# inside the container:
cat > /data/storage/base_accounts.txt <<'EOF'
user-XXXX:password
EOF
exit
```

Or upload from your machine:

```bash
railway ssh --service farm "cat > /data/storage/base_accounts.txt" < storage/base_accounts.txt
```

Then restart the service so the pool re-reads the store.

## 7. Commands / scaling

| setting | farm | solver |
|---|---|---|
| Start command | default (`entrypoint.sh all`) | default (`node server.js` under xvfb) |
| Replicas | **1** â€” Telegram polling and the farm must not be duplicated | 1 (browser pool is stateful) |
| RAM | 2 GB minimum, 4 GB comfortable (Chromium Ã— threads) | 1 GB minimum, 2 GB comfortable |
| CPU | 2 vCPU | 1â€“2 vCPU |
| Restart policy | `ON_FAILURE` (already in `railway.toml`) | `ON_FAILURE` (already set) |
| Volume | `/data` | none |

Run a single mode instead of everything by overriding the start command with an
argument â€” the entrypoint passes known modes to `run.py`:

| Railway start command | runs |
|---|---|
| `all` | bot + panel + gateway + auto-farm (default) |
| `panel` | panel only |
| `bot` | admin bot only |
| `gateway` | proxy gateway only |
| `bases` | convert old lines into the base store, then exit |

## 8. Adding the Railway instance as a worker of your main farmer

The fleet page deploys workers over SSH, but Railway containers have no
inbound SSH. That's fine: worker mode is **outbound HTTP**. `run.py worker`
mines locally and POSTs mined accounts + proxies + telemetry to
`POST /api/node/sync` on the main panel, and the node appears in the fleet
table on its first push.

Deploy the same repo as a second service:

```bash
railway up --service farm-worker
```

Then on that service:

| setting | value |
|---|---|
| Start command | *(none â€” the image ENTRYPOINT defaults to `all` and honours `RUN_MODE`)* |
| Variables | `RUN_MODE=worker 8`, `MASTER_URL`, `MASTER_TOKEN`, `MASTER_NODE_ID`, `SOLVER_URL` |
| Volume | none (the master owns the data) |
| Healthcheck | `/healthz` â€” worker mode serves a tiny probe on `$PORT` |

The image has **no** `CMD`, so `RUN_MODE` decides the mode. `RUN_MODE="worker 8"`
starts worker mode with 8 max threads; leaving it unset starts `all` (bot +
panel + gateway). The boot line prints the effective mode, and worker mode
probes the solver and prints the result:

```
[boot] storage=/data/storage panel_port=8080 mode=worker 8
[WORKER] Smart Auto-Scaling Worker started (Range: 2T -> 8T max, active: 4T)
[WORKER] Master: https://<tunnel-host>.trycloudflare.com (node: railway-worker-1)
[WORKER] Solver: http://solver.railway.internal:6767
[WORKER] Solver health: HTTP 200 {"ok":true,"pool":8}
```

- `MASTER_URL` â€” the main farmer panel, reachable from the internet.
  On this machine the panel listens on **:8081** (`panel.port`), not :8080 â€”
  the `74.248.38.38:8080` default inside `node_manager.py` is stale. If the box
  is behind WARP/CGNAT (no inbound port), use the Cloudflare tunnel below.
- `MASTER_TOKEN` â€” the main panel's `admin_pass` (`/api/node/sync` auth).
- `MASTER_NODE_ID` â€” the name shown in the fleet table, e.g. `railway-1`.

Verify the URL from outside the network before deploying the worker:

```bash
curl -X POST "$MASTER_URL/api/node/sync" \
  -H 'Content-Type: application/json' \
  -d '{"token":"<admin_pass>","node_id":"probe","status":"online"}'
# {"status":"ok", ...,"added_accounts":0,"added_proxies":0}
```

### Tunnel to this PC

`tunnel_keep_alive.ps1` keeps a Cloudflare quick tunnel to `localhost:8081`
alive, publishes the current hostname to `storage\tunnel_url.txt`, and logs to
`storage\tunnel_watchdog.log`. A scheduled task `GoLoginTunnelWatchdog` runs it
every minute; `start_tunnel.bat` runs it in the foreground manually.

```powershell
Get-Content storage\tunnel_url.txt        # current public URL
Get-ScheduledTaskInfo GoLoginTunnelWatchdog
```

Quick-tunnel hostnames change on every cloudflared restart. The watchdog handles
that automatically: when `tunnel_url.txt` changes it calls
`railway variable set --service farm-worker MASTER_URL=<new>` (token read from
`rw_project_token.txt`), which redeploys the worker with the new URL. Without
that token file it only logs `MASTER_URL not updated` â€” set it by hand then.

For a fixed name (`panel.commandor.my.id`) use a named tunnel:
`cloudflared tunnel login`, `cloudflared tunnel create gologin-panel`,
`cloudflared tunnel route dns gologin-panel panel.commandor.my.id`, then a
`config.yml` with an ingress rule to `http://localhost:8081` and
`cloudflared service install`. A DNS-only record pointing at a public IP will
not work behind WARP/CGNAT.

### More farmers

Each worker is its own Railway service (separate service = separate container,
own `MASTER_NODE_ID`). One-shot helper:

```powershell
$env:RAILWAY_WKSP_TOKEN = "rlwy_wksp_..."        # workspace token: create + policy
.\deploy\railway\add-worker.ps1 -Name farm-worker-4 -Threads 1
```

It reuses the service if it exists, sets `restartPolicyType=ALWAYS`,
`numReplicas=1`, writes `RUN_MODE/MASTER_URL/MASTER_TOKEN/MASTER_NODE_ID/
SOLVER_URL`, then uploads the image. `-New` forces a fresh service (appends a
random suffix if the name is taken).

Do it by hand instead:

```bash
railway variable set --service farm-worker-4 --skip-deploys \
  "RUN_MODE=worker 1" \
  "MASTER_URL=$(cat storage/tunnel_url.txt)" \
  "MASTER_TOKEN=<admin_pass>" \
  "MASTER_NODE_ID=railway-worker-4" \
  "SOLVER_URL=http://solver.railway.internal:6767"
railway up . --path-as-root --service farm-worker-4 -d -y
```

Keep **one replica per service** â€” two replicas share `MASTER_NODE_ID` and
overwrite each other in `nodes.json`.

Budget: each worker peaks near 1 GB (3 headless Chromium). More workers than
the plan's RAM/credit allows will OOM â€” `restartPolicyType=ALWAYS` makes them
come back, but they will keep cycling.

Do **not** run `all` on this service: that would start a second Telegram poller
and a second panel.

### Current deployment (2026-11-19)

| object | id |
|---|---|
| project `gologin-farm` | `dbab2c4b-45fb-46d3-a695-313061482298` |
| env `production` | `a095abb2-dd84-4efa-b9b9-781f09184037` |
| service `solver` | `8c1f6d0d-b468-40e9-bee3-c492609b5f78` (`PORT=6767`, `POOL_SIZE=8`) |
| service `farm-worker` | `a3979162-c294-4aa5-8e59-84d0f8bd5e25` (`RUN_MODE=worker 8`) |
| master URL | current contents of `storage\tunnel_url.txt` |

The workspace token (`rlwy_wksp_â€¦`) is rejected by the Railway CLI; a project
token was minted for deploys and lives in `rw_project_token.txt`
(`RAILWAY_TOKEN=$(cat rw_project_token.txt) railway up â€¦`).

Caveats for a worker:

- **1 GB is a hard per-service cap** on this plan (`serviceInstanceLimitsUpdate`
  refuses more: *"The maximum allowed memory for this service is 1 GB"*).
  Measured peaks: 1 thread â‰ˆ 550â€“700 MB, 2 threads â‰ˆ 1.0â€“1.3 GB (OOM).
  `RUN_MODE="worker 1"` is the stable setting â€” add **more services**, not more
  threads, to scale.
- **Redeploy with `railway up`, not a variable change.** A variable edit makes
  Railway rebuild the service as RAILPACK (no Dockerfile), and that deployment
  fails. `add-worker.ps1` already sets variables with `--skip-deploys` and then
  uploads the image.
- The shared solver runs 4 headful contexts (`POOL_SIZE=4`,
  `MAX_CONCURRENT=4`) and queues the rest â€” its log line is
  `[solve] ok 42.0s queued=3 active=4`. More than ~4 concurrent solves on 1 GB
  ends in `SOLVER_FAILED` timeouts in the workers.

- It keeps its own `base_accounts.txt` seed, so it mints from the same
  Floppydata accounts as the main farmer. The master's `dead_bases.txt` is not
  pushed to workers, so expect more 402s / duplicate base use.
- Same email provider key â†’ the signup quota is shared.
- Mined accounts/proxies are pushed after every batch but live in the worker's
  ephemeral disk until then; a redeploy loses the local copy (the master keeps
  what was already synced).

## 9. Local Docker test

```bash
docker build -t gologin-farm .
docker run --rm -p 8080:8080 -p 10000:10000 \
  -e PORT=8080 \
  -e STORAGE_DIR=/data/storage \
  -e SOLVER_URL=http://host.docker.internal:6767 \
  -v "$PWD/.docker-data:/data" \
  gologin-farm all
```

## 10. Caveats

- **Single replica.** Two bot processes on the same token fight over
  `getUpdates`; two farmers burn the same proxies. Keep replicas at 1.
- **Volume is per service.** Don't split the farm into `panel` + `gateway`
  services â€” they would each get a different `/data` and diverge. One farm
  service, many ports.
- **Solver is stateful.** The solver keeps a warm browser pool; cold starts
  take ~30â€“60 s. `healthcheckTimeout = 300` covers it.
- **Public proxy egress.** Selling proxy access through a PaaS may conflict
  with the provider's acceptable-use policy. Check Railway's terms for your
  use case.
- **Headless Chromium.** `HEADLESS=true` is required in containers. Headed mode
  (the solver) runs under `xvfb-run`.
- **Image size.** ~1.2 GB (Chromium + deps). Builds take a few minutes the
  first time.
- **Build config lives in IaC now.** `railway.toml` (Config as Code) stops being
  read on 2026-12-01, and Railpack cannot build this image. `.railway/railway.ts`
  therefore pins `builder=DOCKERFILE` + `dockerfilePath=/Dockerfile` on `master`
  and the three farmers, and puts the `/healthz` probe only on `master` (workers
  never bind `$PORT`, so inheriting the probe would crash-loop them). The solver
  keeps RAILPACK in IaC because `railway up --path deploy/railway/solver` ships
  its own Dockerfile.
  Run IaC with the CLI path pinned, or the SDK version check fails:

  ```powershell
  $env:_ = "C:\Users\Administrator\AppData\Roaming\npm\node_modules\@railway\cli\bin\railway.exe"
  railway config plan --verbose     # dry run
  railway config apply --yes        # note: this can trigger a redeploy
  ```

  `variables: { managed: false }` keeps CLI-set variables (tokens, keys) out of
  the plan, so `apply` never wipes them.

## Local PC mode (current)

With the Railway trial expired, the master runs on this PC and is published
through the `farm-pc` Cloudflare Tunnel:

| Piece | Where |
| --- | --- |
| Master (`run.py all`) | panel `:8081`, gateway `:10000` + `:1080`, all three bots |
| Panel | https://panel.commandor.my.id |
| Solver | https://solver.commandor.my.id (tunnel -> `127.0.0.1:6767`) |
| Worker | `run.py worker 1`, node id `pc-worker`, syncs to the master |
| Data plane | **not public yet**: `proxy.commandor.my.id:10000` / `socks...:1080` need a TCP ingress (router port-forward, VPS, or paid Railway) |

Start the master with the agent/VPN proxy variables removed; `run.py` also
strips `HTTP(S)_PROXY` / `ALL_PROXY` itself unless `FARM_USE_SYSTEM_PROXY=1`:

```powershell
$env:AUTO_FARM_ON_BOOT = "false"
$env:PANEL_PUBLIC_URL = "https://panel.commandor.my.id"
$env:GATEWAY_PUBLIC_HOST = "proxy.commandor.my.id"
$env:GATEWAY_PUBLIC_PORT = "10000"
$env:GATEWAY_PUBLIC_SOCKS_HOST = "socks.commandor.my.id"
$env:GATEWAY_PUBLIC_SOCKS_PORT = "1080"
.\.venv\Scripts\python.exe run.py all
```

Bot processes are supervised: a Telegram network error now restarts the bot
instead of tearing down the whole master.

### Admin extract page

`/admin/extract` exports already-mined stock instantly (no allocation):

- Country picker with live counts; **Random is always "plain"** - the
  `-country-XX` tag is stripped so the provider picks the exit.
- Rotating (drops `-session-...`) or sticky (keeps/overrides the session id).
- Formats: `host:port:user:pass`, `user:pass@host:port`, `scheme://...`.
- Copy / download TXT.

`/extractgb` (bot + dashboard card) now also returns plain lines when no
country is given; it still live-tests and allocates because it represents a
sale.

### Smoke test

```powershell
.\deploy\railway\smoke-test.ps1 -SkipRailway -SkipDataPlane
```

Checks the public panel/solver, admin auth, the `pc-worker` node freshness
(`-NodeID`), the customer API and bot tokens. Railway TCP ports default to
`52342`/`33278`; pass `-ProxyPort 10000 -SocksPort 1080` once a TCP ingress
exists (drop `-SkipDataPlane`).
