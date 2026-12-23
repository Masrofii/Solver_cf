# ULP Bot — final build

Telegram bot that turns `.txt` / archive / direct-link dumps into clean
`login:pass` combos, sells VIP access (LTC), and — new in this build — runs a
**Smart Sniper** that verifies extracted combos against each site's login form.

## What's in this build

| Piece | What it does |
| --- | --- |
| **Premium emoji bank** (`emojis.py`) | All UI glyphs come from the verified **NexaMod** custom-emoji bank (45 ids read back with `getCustomEmojiStickers`) plus the earlier verified ids for glyphs the bank doesn't carry. `send_html()` falls back to plain glyphs if Telegram ever rejects an id. |
| **Smart Sniper** (`sniper.py`) | Finds the real login form on a site (GET → parse `<form>` with a password field → fall back to common login paths), learns field names + hidden CSRF tokens per domain, scores verdicts (redirect / session cookie / success-fail wording), caches verdicts 24 h, halves per-domain concurrency on 429/403/503 and pauses a domain that answers every combo with the same page (captcha/WAF). |
| **Login** (`/login`, `/logout`, start-menu button) | Any user can link their own Telegram account (phone → code → 2FA). The MTProto session is stored in the DB and used to speed up large-file downloads. |
| **Smart Data Base** (`smartdb.py`) | One SQLite file with WAL, `synchronous=NORMAL`, 60 s busy timeout, 4 GB mmap, 64 MB page cache. Tables: keys/orders (existing), `check_cache`, `sniper_hits`, `domain_profiles`, `user_sessions`, `snipe_jobs`, `kv`. |
| **Render-ready** | `Dockerfile` (python 3.11-slim + unrar/7z), `health.py` (binds `$PORT` for Render's health check), `render.yaml` blueprint, `deploy_render.py` agent script, `DEPLOY_RENDER.md`. |

## Commands

```
/start          welcome + status (has a Login button)
/help           help
/combo_mode     output format
/logs_ulp       full ULP lines from stealer/log zips
/coupons        promo/coupon codes only
/batch url1 ; url2   batch download links
/batchfiles     collect many Telegram files, then /done
/snipe [domain] Smart Sniper over the loaded file  (VIP)
/login [phone]  link your Telegram account
/logout         unlink your Telegram session
/cancel         stop the current job
/plans /status  VIP plans / account status
/admin /give /revoke /ban /unban /lock /unlock /broadcast   (admin)
```

### Smart Sniper flow in the bot

1. Send a `.txt` / archive / link → extract → the domain menu has a
   **🎯 Smart Sniper** button.
2. Pick a domain (or "All loaded lines" when the lines carry URLs).
3. Live progress card: checked / hits / fails / cached.
4. Hits are saved to `sniper_hits` and sent back as `snipe_<domain>_hits.txt`.

VIP-only (same gate as batch downloads). A combo without any URL needs the
domain chosen from the menu (or `/snipe <domain>`); `android://` ULP lines are
skipped.

## Environment

See `.env.example`. Minimum:

```
TELEGRAM_BOT_TOKEN=...
OWNER_ID=...
ULP_DB_PATH=/data/ulp.db
KEYS_DB_PATH=/data/ulp.db
TELEGRAM_API_ID=...
TELEGRAM_API_HASH=...
LTC_ADDRESS=ltc...
BLOCKCYPHER_TOKEN=...
```

Sniper tuning: `SNIPER_CONCURRENCY` (24), `SNIPER_DOMAIN_CONCURRENCY` (6),
`SNIPER_TIMEOUT` (12 s), `SNIPER_CACHE_TTL` (86400), `SNIPER_MAX_TARGETS` (2000).

## Run locally

```bash
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=...
export ULP_DB_PATH=./data/ulp.db KEYS_DB_PATH=./data/ulp.db
python -u bot.py
```

## Deploy to Render

See **DEPLOY_RENDER.md** — one-click Blueprint (`render.yaml`) or the API
agent (`deploy_render.py`).

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Covers: DB pragmas, cache TTL, hit dedupe, profiles, sessions, ULP line
parsing (incl. `host:port:login:pass`), form parsing, verdict scoring, the
sniper running end-to-end against a local mock login server (hit + fail +
learned form + cache skips network), and the premium emoji bank.
