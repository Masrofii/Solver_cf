# Deploy to Render

The bot runs as a **Web Service** (Docker). It long-polls Telegram and serves
`/healthz` on `$PORT` so Render's health check passes.

> Why not the free plan: free web services sleep after ~15 min without traffic
> and free instances have no persistent disk. A bot that sleeps is offline and
> its SQLite DB resets on every deploy. Use `starter` (paid) with the 1 GB disk
> at `/data` — that's what `render.yaml` sets up.

## Option A — Blueprint (one click)

1. Push this folder to a GitHub/GitLab repo you own.
2. Render dashboard → **New → Blueprint** → pick the repo.
3. Render reads `render.yaml` and asks for the `sync: false` secrets:

   | Key | Value |
   | --- | --- |
   | `TELEGRAM_BOT_TOKEN` | your bot token from @BotFather |
   | `OWNER_ID` | your numeric Telegram id |
   | `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` | from my.telegram.org (used by /login and big downloads) |
   | `LTC_ADDRESS` | your Litecoin address (or leave blank and set it in /admin) |
   | `BLOCKCYPHER_TOKEN` | optional, on-chain watcher |
   | `DATABASE_URL` | optional Postgres; leave empty to stay on SQLite |

4. **Apply** → Render builds the Dockerfile, mounts the disk at `/data`, starts
   the bot and checks `/healthz`.
5. Open `https://<service>.onrender.com/healthz` → `ok`, and `/status` → JSON
   with the DB stats. Then `/start` in Telegram.

## Option B — deploy agent (API)

`deploy_render.py` creates the service, copies env vars, attaches the disk and
waits for the deploy to go live.

```bash
export RENDER_API_KEY=rnd_...           # Render → Account Settings → API Keys
export TELEGRAM_BOT_TOKEN=... OWNER_ID=... TELEGRAM_API_ID=... TELEGRAM_API_HASH=...

python deploy_render.py inspect
python deploy_render.py create \
    --repo https://github.com/you/ulp-bot --branch main \
    --plan starter --region oregon --disk-gb 1
```

It prints the service id and URL, then the health URL. Later deploys:

```bash
python deploy_render.py deploy <service_id>
python deploy_render.py env <service_id>      # keys + masked values
```

Use `--plan free --disk-gb 0` for a throwaway test instance.

## Option C — manual

Render → **New → Web Service** → connect repo → Runtime **Docker** →
Dockerfile path `./Dockerfile` → Health check path `/healthz` → add the env
vars above → add a Disk, mount path `/data`, 1 GB → Deploy.

## Notes

- **Disk**: everything persistent is under `/data` — `ULP_DB_PATH=/data/ulp.db`,
  `KEYS_DB_PATH=/data/ulp.db`, `ADDR_CONFIG_PATH=/data/addr_config.json`,
  `BOT_STATE_PATH=/data/bot_state.pkl`. Don't move them off `/data` or redeploys
  wipe keys, orders, hit lists, learned login forms and user sessions.
- **Postgres**: set `DATABASE_URL` if you prefer managed storage for keys/orders
  (keys.py switches automatically). The sniper tables stay in SQLite.
- **One instance only**: never scale the bot to 2+ instances — two pollers on
  the same token fight over `getUpdates` (409 Conflict).
- **Rotate the token** in @BotFather if it was ever pasted into chat/config, and
  set the new value in Render → Environment.
- After deploy, check: `/healthz` returns `ok`, `/status` shows
  `"pragmas": {"journal_mode": "wal", ...}`, and the bot answers `/start`.
- The bot logs to stdout — view them in Render → Logs.
