# Farm Fix — Exit Rotation & Stock Pool

## What was broken

1. **Active pool had 1 exit.** `storage/proxies.txt` held a single datacenter
   proxy (`130.110.103.245:3128`). GoLogin/Cloudflare silently blocks that IP
   after ~3–4 signups, which is exactly the `4 OK → mass FAILED` pattern in
   the logs.
2. **162k residential exits sat unused.** `storage/proxies_floppydata_backup.txt`
   contains 162,729 live floppydata residential endpoints (verified 5/5 alive
   with distinct exit IPs). The pool never read the file.
3. **Extracted proxies were excluded.** `include_extracted_in_pool: false` and
   `auto_replenish_signup_pool: false`, so freshly mined resi exits were written
   to disk but never reused.
4. **Burnt IP stall.** On failure the runner banned the single exit and waited
   up to 512s for the *same* IP to cool down instead of rotating.

## What changed

- `gologin_farm/proxy_pool.py` — streamed stock loading, live refill, ban
  eviction, per-type round-robin, `warp` fallback, `playwright_dict()`.
  - New config keys: `stock_files`, `min_pool_size`, `max_pool_size`,
    `warp.enabled`, `warp.url`.
- `gologin_farm/runner.py` — bounded 30s re-arm instead of long stalls; freshly
  extracted proxies are pushed straight into the live rotation.
- `gologin_farm/signup.py` — context proxy built from
  `proxy.playwright_dict()` (HTTP + SOCKS5).
- `config.yaml` — stock wired in, extracted reuse on, 100/2500 pool bounds,
  3 workers, 25 per run.

## Verified

```
Loaded 2500 proxies (2499 resi, 1 dc) ... + stock(2475)
3 signups -> 3 OK, 0 failed, each on a different resi exit
24 extracted proxies harvested from 3 accounts
```

## Run

```
start_all.bat          # watchdog loop: solver :6767 + run.py all
```

or manually:

```
run_solver.bat         # turnstile engine on :6767
run_bot.bat            # bot + panel + gateway + auto-farm
```

## Notes

- Residential exits rotate per signup (round-robin). The DC proxy is now a
  last-resort fallback, not the primary.
- When the live pool runs thin, cooling exits are evicted and fresh ones are
  streamed from the 162k stock — no more waiting on a burnt IP.
- `warp` is off by default. To use a local Cloudflare WARP SOCKS5 exit as a
  last resort, set `proxy.warp.enabled: true` and `proxy.warp.url`.

---

# Country Targeting (A-shape base store)

## Which accounts can be country-targeted

| Line shape | Example user | Country token honored? |
|---|---|---|
| A-shape (GoLogin/floppydata session creds) | `user-RBGcKv…-type-residential-session-<sid>-country-US` | **yes**, on a fresh session |
| B-shape (raw stock creds) | `jONV11InKtbMsDGp` | **no** — any directive returns `407 Proxy Authentication Required` |

Verified on the stock file: 162,729 lines, none with directives, ~162k distinct
raw accounts. Wrapping a raw account as `user-<acct>-type-residential-…` fails
auth, so the stock set cannot be geo-forced.

## Base store (canonical form)

Old/long A-shape lines are **converted to base form**:

```
storage/extracted_proxies.txt        (old, full lines)
storage/proxies.txt                  (old, full lines)
        ↓  convert + dedupe
storage/base_accounts.txt            base:password  (one per line)
storage/dead_bases.txt               bases retired after 3 failures
```

- Conversion is automatic on every pool start / reload, and idempotent.
- `python run.py bases` forces a conversion and prints the store stats.
- New bases harvested from successful signups are appended to the store
  immediately (`Base store: +N accounts`).
- A base that kills 3 minted sessions is retired to `dead_bases.txt` and never
  re-minted.

Current store: **3,446 bases** (98% alive in a 40-account probe).

## Country behaviour

```yaml
proxy:
  target_country: null     # null/"random" = mixed countries; "US"/"JP"/... = fixed
  a_shape:
    enabled: true
    sources: [storage/extracted_proxies.txt]
    store_file: storage/base_accounts.txt
    dead_store_file: storage/dead_bases.txt
    countries: [US, GB, DE, FR, CA, AU, NL, ES, IT, SE, PL, JP, BR, IN, MX, TR, VN, SG, ZA, IE]
    fallback_to_stock: false
```

- **No country chosen (`null`) → random.** Every minted exit picks a country
  from `a_shape.countries`. Confirmed live: VN, MX, IE, ZA, GB… in one pool.
- **`target_country: "US"` → fixed.** Every signup lands on a US exit; burnt
  sessions are evicted and re-minted in the same country.
- Set `a_shape.enabled: false` to go back to the raw 162k stock rotation.

## Session rule

- New `session-<id>` + `country-XX` → that country, sticky for that session.
- Same session + different `country-XX` → ignored, exit stays where the session
  first bound.

## Verified

```
base store converted: 3,441 bases from old lines (idempotent on re-run)
base health probe:    39/40 alive
1 account × 8 US sessions -> 8 distinct US exits
1 account × 10 countries  -> TR VN SG ZA MX PL NL ES IT SE all honored
random pool (no country)  -> VN MX IE ZA GB in 5 picks
real signups on random minted exits -> OK (US, FR, CA)
```
## Minting on demand (bot + panel)

Telegram (admin bot):

```
/mint 50 DE          mint 50 Germany proxies into inventory
/mint 100 GB         mint 100 UK proxies
/mint 200 random     mint 200 mixed-country proxies
/countries           stock per country + current mint target
```

Web seller panel (Allocate card) now has a **Country** selector
(Random/Mixed by default), and the split API forwards it:

```
POST /api/admin/split  {count, customer_name, country: "DE"|null, ...}
POST /api/admin/mint   {count: 50, country: "DE"|null}   (admin auth)
```

Selling paths self-heal:

- `/split 5 DE` with no German stock mints 5 DE first, then sells them.
- `/extractgb 2 JP` mints JP stock, live-tests it, then returns 20 proxies.
- Extraction keeps a 20% headroom (min 10) and tops up for up to 6 rounds when
  live tests fail, so one dead exit can no longer abort a 200-proxy order
  (`Could only verify 199/200`). Failed candidates are marked `dead` and
  replaced on the next round.
- If minting is impossible (empty base store / `a_shape.enabled: false`) the
  old `Not enough available proxies` error is raised unchanged.

Base parsing is strict: only `base:password` / `base|password` (or a real
A-shape proxy line) is accepted, so unrelated `type|host|port|user|pass` lines
can never be mistaken for base accounts.
