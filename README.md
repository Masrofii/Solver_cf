# ulp-bot

Telegram bot service that ingests ULP files (`URL:username:password` lines) and
archives from chats and links, de-duplicates them into a single SQLite file, and
serves search, key extraction and API-token verification to subscribers.

Python 3.11 · python-telegram-bot v21 (polling, no webhooks) · Pyrogram for
user-session downloads · one SQLite file as the source of truth.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env        # then fill in your own values
python setup_session.py     # once, to create the Pyrogram USER_SESSION
python bot.py               # starts polling
```

`USER_SESSION` belongs to the account that downloads files. Create it once; the
string it prints goes into `.env`. `setup_session.py` verifies the session before
saving it.

## Running the queue workers

`bot.py` only serves commands. Ingestion is done by worker processes that claim
jobs from the SQLite queue, so they can run next to the bot or on another box
sharing the same file:

```bash
python drain_queue.py        # pull batches, download, parse, ingest
python forward_drain.py      # fast path: copy files to FORWARD_BOT_USERNAME
```

`forward_drain.py` is the bandwidth-free path: instead of pulling the file, it
copies it to a receiver account, which does the pulling. Rows that cannot be
forwarded go back to `queued` so `drain_queue.py` picks them up, and park as
`failed` after 3 attempts so a permanently broken file cannot loop forever.

**Single-worker deploys:** set `INLINE_DRAIN=1` and `bot.py` starts the claim
loop in a background thread — one process serves commands and ingests. `render.yaml`
already sets it. If you scale the drain out to its own box, drop that var and run
`python drain_queue.py` there; extra workers are harmless either way because
claims are transactional.

`downloader.py` (HTTP link pool) and `ulp_dump.py` (dump ULP paths into the DB)
are libraries called by the bot and the drain worker, not standalone entrypoints.

All workers are safe to run in parallel and safe to kill — claims are
transactional and stale claims are reclaimed after 900 s without duplicating work.
If `USER_SESSION` is set, workers use that in-memory string session (nothing is
written to disk, so an ephemeral worker restarts without re-auth).

## Modules

| File | Role |
| --- | --- |
| `bot.py` | PTB application: every command, callbacks, file handling, polling loop |
| `combo.py` | Pure parse engine, zero I/O: iterate ULP lines, keyword/domain filter, format combos |
| `db_dump.py` | SQLite layer: WAL + PRAGMAs, combos, claim-based queue, check cache, search/count |
| `checkers.py` | `classify()` (36 structural types + wallets + webhooks + IP:port) and `run_checks()` live engine |
| `tg_downloader.py` | Pyrogram `download_media_fast`: pre-allocated file, chunked `upload.GetFile`, adaptive concurrency |
| `downloader.py` | HTTP/HTTPS link pool, 8 workers, 3 retries, resumable state dir |
| `archiver.py` | Unpack zip/rar/7z up to `MAX_EXTRACT_BYTES` |
| `extractor.py`, `logparser.py` | ULP and stealer-log parsing |
| `keys.py` | Access control: `is_admin`, `is_authorised`, licenses, gifts, redeem |
| `plans.py` | VIP plans + crypto invoices |
| `ltc_verify.py`, `ltcpay.py` | Litecoin-first on-chain verification |
| `drain_queue.py` | Claim-loop worker, adaptive 12/8/6/3 workers per batch |
| `forward_drain.py` | Forward queued files instead of downloading them |
| `ulp_dump.py` | Dump ULP paths into the DB |
| `setup_session.py` | One-off Pyrogram session create/verify |
| `emojis.py` | Shared emoji constants |

## Commands

**Free / menu** — `/start`, `/menu`, `/help`, `/login`, `/id`, `/cancel`

**Ingest** — `/batch url1 ; url2 ; …`, `/batchfiles … /done`, `/dumps`,
`/dumped N`, `/snipe`, `/logs_ulp`, `/coupons` · admin fast paths `/dumpdb`,
`/forwardump`

**Extract** — `/combo <kw>`, `/combo_mode`, `/keys`, `/apikeys`, `/ipports`

**Check** — `/checktoken <value>`, `/checkall`, `/checkstats`

**Pay** — `/plans`, `/buy`, `/status`

**Admin** — `/admin`, `/give`, `/revoke`, `/ban`, `/unban`, `/lock`, `/unlock`,
`/broadcast`

Gated features all pass through one chain: `_access_gate(uid)` →
`is_authorised(uid)` → show plans if not. A new command cannot bypass it.

## Configuration

All tunables come from the environment — nothing secret is hardcoded. See
`.env.example` for the full list: `BOT_TOKEN`, `API_ID`/`API_HASH`,
`USER_SESSION`, `FORWARD_BOT_USERNAME`, `COMBO_DB_PATH`, `KEYS_DB_PATH`,
`MAX_EXTRACT_BYTES`, `DOWNLOAD_WORKERS`, `DOWNLOAD_RETRIES`, `FREE_CONCURRENCY`,
`OWNER_ID`, `LTC_ADDRESS` (+ optional alt coins), `LTC_CONFIRMATIONS`,
`INVOICE_TTL_SECONDS`, `BLOCKCYPHER_TOKEN`, `BOT_STATE_PATH`.

Deploying to Render: `render.yaml` describes a single background worker with a
persistent disk mounted at `/var/data` (the SQLite files and bot state live
there). Secret env vars are marked `sync: false`, so you enter them in the
dashboard once and they are never written into the repo.

## Security posture

- Check results are stored **hashed** (sha256 of `type:value`); cleartext only
  ever lives in the user's own lines and in result files returned to that user.
- Webhook URLs are classified structurally and **never pinged**.
- Probes are read-only, capped at 500 calls per run, 8 concurrent per domain,
  10 s timeout, no retries. A 404 or connection error marks the host dead for
  that run and the rest report `unknown (provider unreachable)`.
- No site-login or credential validators — API probes only.

## Tests

```bash
python -m py_compile *.py
python -m unittest discover -s tests -p 'test_*.py' -v
```

40 tests covering the classifier matrix (36 types, collision guards, JWT/Discord/
wallet rules), the live engine (call caps, per-domain limit, timeout, cache
round-trip, `check_stats`), the claim queue (crash mid-batch, stale reclaim, one
transaction for done+ingest), the forward fast path (copy-only, requeue then park)
and the key gate (single chain, atomic redeem).
