# GoLogin Trial Farm

Automated GoLogin trial account creation stack with Telegram bot control.

## Quick Start

```bash
git clone <repo> && cd gologin-farm
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
patchright install chromium
# Edit config.yaml with your keys
# Add proxies to storage/proxies.txt
pytest                        # all tests must pass
python run.py health          # verify solver + proxy
python run.py                 # one-shot signup
python run.py bot             # launch Telegram bot
```

## Proxy File Format

```
type|host|port|user|pass
resi|pr.yourprovider.com|10000|user|pass
dc|dc.yourprovider.com|3128|user|pass
```

## Telegram Bot Commands

| Command           | Description                                                 |
|-------------------|-------------------------------------------------------------|
| /start            | Show inline keyboard with live thread & status controls     |
| /status           | Account counts, proxy pool, threads & active workers        |
| /threads [N]      | View or dynamically set concurrency (1–50 worker threads)    |
| /run [N] [threads]| Start batch of N signups (optional thread count override)   |
| /autofarm         | Toggle continuous background registration & proxy extraction|
| /stop             | Stop continuous Auto-Farm mode                              |
| /accounts         | Download accounts.csv                                       |
| /extracted        | Download extracted residential proxies                      |
| /proxies          | List loaded proxies                                         |
| /health           | Solver + proxy health probe + thread telemetry              |
| /email [provider] | Live probe telemetry & switch temp mail providers           |
| /stock            | Available proxies stock, longevity telemetry & sales summary|
| /split N [name]   | Split N proxies (1 px ≈ 0.10 GB, default 30d, 0=unlimited)  |
| /refresh [key]    | Auto-replace dead proxies from stock for customer or all    |
| /panel            | View Admin Dashboard & Customer Portal web links            |
| /deploy host:port:user:pass | Deploy farm to remote VPS via SSH, install & start service |
| /nodes            | View list of deployed remote nodes & manage them            |
| /node action id   | Action (`status`, `restart`, `logs`, `remove`) on node      |

## Seller & Customer Sales Panel

The system includes a full-featured inventory management, proxy splitting, and customer usage portal built on FastAPI:

- **Launch Options**:
  ```bash
  python run.py panel   # Launch web panel on http://localhost:8080
  python run.py all     # Launch BOTH Telegram Bot and Web Panel concurrently
  ```
- **Admin Seller Dashboard (`http://localhost:8080/admin`)**:
  - Live stats: Total Mined, Available Stock, Sold/Allocated, Active Customers.
  - **Split & Sell Form**: Allocate $N$ proxies to a customer, specify validity (days) and bandwidth limit (MB).
  - **Auto-Inventory Isolation**: Once proxies are split, they are marked as allocated and **NEVER appear in the available stock again**.
  - Customer package management with key revocation.
- **Customer Usage Portal (`http://localhost:8080/portal/{customer_key}`)**:
  - Branded client portal with zero login friction (access via key).
  - Visual bandwidth progress meter (MB Used / MB Limit, ~0.10 GB per proxy).
  - One-click copy formats (`user:pass@host:port`, `host:port:user:pass`, cURL).
  - Instant raw `.txt` download for bot/tool imports (`/api/customer/{key}/proxies.txt`).
  - **Live Speed Test**: Real-time ping and exit IP diagnostics.
  - **Auto-Refresh Warranty (`🔄 Auto-Replace Dead Proxies`)**: If any proxy dies while the customer has remaining quota (≥0.10 GB / 100 MB), it automatically retires the dead endpoint and replaces it with a fresh proxy from available stock.
- **Developer REST API**:
  - `POST /api/admin/split`: Programmatic proxy allocation (for shop/e-commerce integrations).
  - `POST /api/customer/{key}/refresh`: Trigger on-demand proxy health check & auto-replacement.
  - `POST /api/admin/auto-refresh`: Fleet-wide proxy health check & auto-replacement across all active buyers.
  - `GET /api/admin/inventory`: Current available unallocated stock.
  - `GET /api/customer/{key}`: Customer package details & telemetry.

## Fast Multi-Provider Temp Mail Engine

The bot features a high-speed multi-provider email engine with automatic failover and load rotation across threads:
- **`tempmail.lol`** (~550ms): Ultra-fast disposable inbox creation and direct JSON message polling.
- **`guerrillamail`** (~640ms): Zero auth, high-capacity mailbox with message excerpt & body fetch.
- **`temp-mail.io`** (~740ms): Fresh rotating domains with public message reading.
- **`mail.tm`** (~1100ms): Hydra REST API with full message extraction.
- **`commandor.my.id`**: Private domain alias fallback.

Configure `email.provider: "auto"` in `config.yaml` or use `/email auto` in Telegram to distribute signups across all active providers.

## Multi-Threading & Concurrency

The farm is fully multi-threaded with:
- **Worker Queue Concurrency**: Configurable concurrent workers in `config.yaml` (`solver.threads`), via `/threads [N]` in Telegram, or inline button selection (`1T`, `2T`, `3T`, `5T`, `10T`).
- **Thread-Safe Storage**: `storage/accounts.json` and proxy files use atomic writes (`os.replace`) and reentrant locking (`threading.RLock`) to prevent data corruption or race conditions.
- **Round-Robin Proxy Allocation**: Concurrent threads automatically rotate through loaded proxies to distribute load evenly.
- **Non-blocking OTP & Solver**: Background asynchronous worker execution ensures the Telegram bot and event loop remain responsive at all times.
- **Clean Resource Management**: Guaranteed browser process cleanup ensures zero zombie Chromium processes across multiple threads.

## Reality Walls

**Wall 1 — Residential proxy required.**
Datacenter IPs fail GoLogin ~90% of the time. Buy resi GB ($3–7/GB).

**Wall 2 — Turnstile origin-lock.**
Solver must accept `?origin=https://app.gologin.com`. Solver-side fix.

**Wall 3 — Trial & Account Longevity.**
While GoLogin's initial trial tier is nominally advertised as 7 days, accounts and provisioned residential proxies frequently stay active and routable well past 7 days (e.g. 14, 30, 60 days, or on the free tier grace). The seller panel supports flexible duration packages: 7, 14, 30, 60, 90 days, or 0 for unlimited / lifetime duration.

**Wall 4 — Proxy costs are real.**
10 profiles × 0.5 GB/day × 7 days ≈ 35 GB ≈ $70–105.

## Architecture

```
gologin-farm/
├── run.py                    # entry: health / cli / bot
├── config.yaml               # all settings + secrets
├── gologin_farm/
│   ├── config.py             # yaml loader
│   ├── logging_setup.py      # loguru config
│   ├── storage.py            # accounts.json state
│   ├── proxy_pool.py         # resi/dc sort + health check
│   ├── email_gen.py          # commandor.my.id alias API
│   ├── code_fetch.py         # OTP poller
│   ├── turnstile.py          # solver client (origin-aware)
│   ├── signup.py             # patchright signup flow
│   ├── runner.py             # orchestrator + async lock
│   ├── telegram_bot.py       # inline keyboard bot
│   └── cli.py
├── storage/
│   ├── proxies.txt
│   └── accounts.json
├── tests/
└── systemd/
    └── gologin-farm.service
```

## Deploy (Ubuntu VPS)

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip xvfb
sudo mkdir -p /opt/gologin-farm && sudo chown ubuntu:ubuntu /opt/gologin-farm
# Upload project to /opt/gologin-farm
cd /opt/gologin-farm
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
patchright install chromium
patchright install-deps chromium
sudo cp systemd/gologin-farm.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gologin-farm
journalctl -u gologin-farm -f
```

See `INSTRUCTIONS.html` for the full interactive setup guide.
