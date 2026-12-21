# STATUS — ulp-bot (Telegram service)

- **Version:** 1.0.0
- **Stack:** Python 3.11 · python-telegram-bot 21.11.1 (polling) · Pyrogram 2.0.106
- **Store:** one SQLite file (combos + claim queue + 24 h check cache), WAL

## Build history
- v1.0.0 — all 19 modules from the spec: bot, combo, db_dump, checkers,
  tg_downloader, downloader, archiver, extractor, logparser, keys, plans,
  ltc_verify, ltcpay, drain_queue, forward_drain, ulp_dump, setup_session, emojis.
- Fixed: `conn()` handed one shared connection to every thread → concurrent
  claimers died with `cannot commit - no transaction is active`. Now one handle
  per thread; concurrent claimers no longer overlap (7/8 → 8/8).
- Fixed: redeem window assertion measured parallel wall-clock instead of credit.
- Aligned the spec name `_access_gate` as the single gate entry point (aliases
  `keys.gate`); 16 gated handlers, 6 admin-only, flat pay commands open.
- Fixed: drain worker opened a **file** session, ignoring `USER_SESSION`, so an
  ephemeral worker would need re-auth every deploy → shared `user_client()` uses
  the string session in memory.
- Added: `forward_drain.run_forever()` runner (fast path actually ran nothing
  before) + `mark_queue_requeued()` so a file that cannot be forwarded falls back
  to the download path and parks as `failed` after 3 attempts.
- Added: `INLINE_DRAIN=1` runs the claim loop in a daemon thread so the single
  Render worker both serves and ingests. Failures are logged, never kill polling.
- Added deploy scaffolding: `requirements.txt`, `.env.example`, `render.yaml`
  (worker + 100 GB disk at /var/data, secrets `sync: false`), `README.md`.

## Verified (this build)
- `python -m py_compile *.py` — clean (19 modules).
- `python -m unittest discover -s tests` — **40 tests OK** (~30 s).
  - classifier: exactly 36 types, collision guards (deepseek before openai,
    google_maps before gemini, 0x+64 before 0x+40, generic last), JWT exp,
    Discord uid/mfa, wallet + telegram + webhook structural-only, ip:port.
  - live engine: 200 k lines never exceeds 500 calls, per-domain 8, 10 s timeout,
    dead host stops the run, cache round-trip with `(cached)`, hashed values,
    `check_stats` tallies, webhook/wallet never probed.
  - queue: 50/batch, concurrent claimers never overlap, crash mid-batch no
    duplicate, stale reclaim at 900 s, done+ingest in one transaction, rollback,
    failed job visible.
  - forward: copies only `forward` rows, requeue then park after cap.
  - keys: one handle per thread, single gate chain, atomic redeem, ban/lock.
- `bot.py` imports and builds the PTB app with the spec builder settings
  (read timeout 40 s, pool timeout 5 s, pool size 2); inline drain verified to
  start, stay alive, and leave the main thread untouched.
- Forward path exercised against a stub client on a throwaway DB.

## Not verified
- No live Telegram call was made (no real bot token / user session here).
  Live probes, Pyrogram downloads and on-chain LTC verification need real creds.
- Load behaviour beyond the 200 k-line synthetic run.

## Next
- Provide `BOT_TOKEN`, `API_ID`/`API_HASH`, `USER_SESSION` (`python setup_session.py`),
  `OWNER_ID`, `LTC_ADDRESS`; then deploy.
