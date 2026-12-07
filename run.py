"""
Entry point:
  python run.py             # CLI one-shot
  python run.py bot         # Telegram Bot only
  python run.py panel       # Seller & Customer Web Panel only (FastAPI)
  python run.py all         # Bot + Web Panel concurrently
  python run.py health      # System & Solver probe
"""
import asyncio
import json
import os
import sys
import time

if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from gologin_farm.config import load_config
from gologin_farm.logging_setup import configure_logging

_PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def clear_inherited_proxy_env() -> None:
    """Drop inherited HTTP proxy variables before httpx builds any client.

    Agent shells and VPN clients often export HTTP(S)_PROXY / ALL_PROXY. httpx
    (and therefore python-telegram-bot, the panel's outbound calls and the
    scrapers) honours those variables, so a dead proxy silently breaks bot
    polling, telemetry and URL fetching. Per-request proxies from the pool are
    unaffected: they are passed explicitly. Set ``FARM_USE_SYSTEM_PROXY=1`` to
    keep the inherited values (e.g. when the host really needs an egress proxy).
    """
    keep = os.environ.get("FARM_USE_SYSTEM_PROXY", "").strip().lower()
    if keep in ("1", "true", "yes", "on", "y"):
        return
    for name in _PROXY_ENV_VARS:
        os.environ.pop(name, None)


def reset_storage(cfg: dict) -> dict:
    """Archive runtime data and start with a clean accounts/inventory/proxy state."""
    import pathlib
    import shutil
    import time

    storage = pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))
    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive = storage / f"archive_{stamp}"
    archive.mkdir(parents=True, exist_ok=True)

    files = [
        "accounts.json",
        "inventory.json",
        "extracted_proxies.txt",
        "dead_proxies.txt",
        "working_proxies.txt",
        "proxies.txt",
        "farm.log",
        "nodes.json",
    ]
    moved: list[str] = []
    for name in files:
        src = storage / name
        if not src.exists():
            continue
        try:
            shutil.move(str(src), str(archive / name))
            moved.append(name)
        except PermissionError:
            # Open log handlers keep farm.log locked; truncate it in place.
            try:
                src.write_text("", encoding="utf-8")
                moved.append(f"{name} (truncated)")
            except Exception:
                pass

    debug_dir = storage / "debug"
    if debug_dir.exists():
        try:
            shutil.move(str(debug_dir), str(archive / "debug"))
            moved.append("debug/")
        except Exception:
            pass

    (storage / "accounts.json").write_text("[]", encoding="utf-8")
    (storage / "inventory.json").write_text("[]", encoding="utf-8")
    for name in (
        "extracted_proxies.txt",
        "dead_proxies.txt",
        "working_proxies.txt",
        "proxies.txt",
    ):
        (storage / name).write_text("", encoding="utf-8")

    return {"archive": str(archive), "moved": moved}


def main() -> None:
    clear_inherited_proxy_env()
    cfg = load_config()

    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "all"

    if mode == "reset":
        print(json.dumps(reset_storage(cfg), indent=2))
        return

    configure_logging(cfg)

    # One-time hygiene: drop inventory rows minted for invalid country codes
    # (e.g. the old `/extractgb 20 DU` rows) before anything reads the store.
    if mode in ("all", "bot", "buyer-bot", "panel", "worker", "gateway"):
        try:
            from gologin_farm.panel_service import purge_invalid_inventory
            purged = purge_invalid_inventory(cfg)
            if purged:
                print(f"[CLEANUP] Removed {purged} inventory rows with invalid country codes")
        except Exception as exc:
            print(f"[CLEANUP] Inventory purge skipped: {exc}")

    if mode == "health":
        from gologin_farm.runner import Runner
        runner = Runner(cfg)
        result = asyncio.run(runner.health_check())
        print(json.dumps(result, indent=2))

    elif mode in ("batch", "run"):
        from gologin_farm.runner import Runner
        count = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 10
        threads = int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3].isdigit() else None
        runner = Runner(cfg)
        summary = asyncio.run(runner.run_batch(count, threads=threads))
        print(json.dumps(summary, indent=2))

    elif mode in ("audit", "test-proxies"):
        from gologin_farm.proxy_checker import ProxyAuditor
        limit = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 0
        target = sys.argv[3] if len(sys.argv) > 3 else "new"
        concurrency = int(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4].isdigit() else 100
        auditor = ProxyAuditor(cfg)
        result = asyncio.run(
            auditor.run_audit_async(
                target=target,
                limit=limit,
                concurrency=concurrency,
            )
        )
        result["working_file"] = auditor.working_file
        print(json.dumps(result, indent=2))

    elif mode == "bases":
        # Convert old A-shape lines into the canonical base store and report.
        from gologin_farm.proxy_pool import ProxyPool
        pool = ProxyPool(cfg)
        print(json.dumps(pool.base_stats(), indent=2))

    elif mode == "bot":
        from gologin_farm.telegram_bot import run_bot
        asyncio.run(run_bot(cfg, mode="admin"))

    elif mode == "buyer-bot":
        from gologin_farm.telegram_bot import run_bot
        buyer_token = cfg.get("telegram", {}).get("buyer_bot_token")
        asyncio.run(run_bot(cfg, mode="buyer", custom_token=buyer_token))

    elif mode == "panel":
        import uvicorn
        panel_cfg = cfg.get("panel", {})
        host = panel_cfg.get("host", "0.0.0.0")
        port = int(panel_cfg.get("port", 8080))
        print(f"[PANEL] Starting Seller & Customer Panel on http://{host}:{port}")
        uvicorn.run("gologin_farm.panel_app:app", host=host, port=port, log_level="info")

    elif mode == "gateway":
        from gologin_farm.gateway import ProxyGateway
        gw = ProxyGateway(cfg)
        print(f"[GATEWAY] Starting Dedicated Proxy Gateway on {gw.host}:{gw.port} (Domain: {gw.domain})")
        asyncio.run(gw.start())
        try:
            asyncio.get_event_loop().run_forever()
        except (KeyboardInterrupt, SystemExit):
            pass

    elif mode == "worker":
        import httpx
        from gologin_farm.runner import Runner
        from gologin_farm.storage import append_extracted_proxies, count_extracted_proxies, load_accounts, load_extracted_proxies
        
        # The CLI argument is the hard thread cap: on a small Railway container
        # (1 GB) the auto-scaler must not grow past what the RAM can hold.
        target_threads = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 8
        max_threads = max(target_threads, 1)
        min_threads = min(2, max_threads)
        cur_threads = min(4, max_threads)

        cfg.setdefault("solver", {})["threads"] = cur_threads
        cfg["solver"]["concurrency"] = cur_threads
        cfg["solver"]["per_run_limit"] = max_threads
        runner = Runner(cfg)

        master_url = cfg.get("master", {}).get("url")
        master_token = cfg.get("master", {}).get("token")
        node_id = cfg.get("master", {}).get("node_id", "remote-worker")

        async def _sync_telemetry(status="online", telemetry=None, accounts=None, proxies=None) -> bool:
            """Push state to the master. True only when the master accepted it."""
            if not master_url or not master_token:
                return True
            try:
                payload = {
                    "token": master_token,
                    "node_id": node_id,
                    "status": status,
                    "telemetry": telemetry or {},
                    "accounts": accounts or [],
                    "extracted_proxies": proxies or [],
                }
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(f"{master_url.rstrip('/')}/api/node/sync", json=payload)
                    resp.raise_for_status()
                return True
            except Exception as e:
                print(f"[WORKER] Telemetry sync failed ({e}); will retry next batch")
                return False

        solver_base = (cfg.get("turnstile", {}).get("solver_base") or "").rstrip("/")

        async def _probe_solver() -> None:
            """Log whether the Turnstile solver is reachable from this worker."""
            if not solver_base:
                print("[WORKER] Solver: not configured (signups will fail Turnstile)")
                return
            print(f"[WORKER] Solver: {solver_base}")
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(f"{solver_base}/health")
                print(f"[WORKER] Solver health: HTTP {resp.status_code} {resp.text[:120]}")
            except Exception as exc:
                print(f"[WORKER] Solver health FAILED ({exc}) — signups cannot pass Turnstile")

        async def _worker_loop():
            nonlocal cur_threads
            print(f"[WORKER] Smart Auto-Scaling Worker started (Range: {min_threads}T -> {max_threads}T max, active: {cur_threads}T)")
            print(f"[WORKER] Master: {master_url or 'not configured'} (node: {node_id})")
            await _probe_solver()
            cooldown = 3.0
            last_account_count = len(load_accounts(cfg))
            last_proxy_count = count_extracted_proxies(cfg)
            last_data_sync = 0.0
            last_sync_ts = 0.0
            consecutive_ok = 0

            # Register in the master's fleet table before the first batch.
            await _sync_telemetry(
                status="online",
                telemetry={
                    "autofarm": True,
                    "threads": cur_threads,
                    "max_threads": max_threads,
                    "note": "worker started",
                    "total_accounts": last_account_count,
                    "total_proxies": last_proxy_count,
                },
            )

            last_mail_provider = "unknown"
            last_mail_email = "none"
            last_proxy_used = "none"
            last_error = ""

            while True:
                try:
                    runner.threads = cur_threads
                    cfg["solver"]["threads"] = cur_threads
                    cfg["solver"]["concurrency"] = cur_threads
                    summary = await runner.run_batch(cur_threads, threads=cur_threads)
                    ok = summary.get("ok", 0)
                    failed = summary.get("failed", 0)
                    extracted = count_extracted_proxies(cfg)
                    details = summary.get("details", [])

                    # Extract telemetry from latest batch
                    if details:
                        latest = details[-1]
                        last_mail_email = latest.get("email") or last_mail_email
                        last_mail_provider = latest.get("email_provider") or cfg.get("email", {}).get("provider", "auto")
                        last_proxy_used = latest.get("proxy") or last_proxy_used
                        if latest.get("err"):
                            last_error = str(latest.get("err"))[:160]
                        elif ok > 0:
                            last_error = ""

                    # Smart dynamic auto-scaling (Auto-High / Auto-Low)
                    if ok > 0 and failed == 0:
                        consecutive_ok += 1
                        cooldown = max(2.0, cooldown - 2.0)
                        if cur_threads < max_threads:
                            cur_threads = min(cur_threads + 2, max_threads)
                            print(f"[AUTO-SCALE 🚀] 100% OK! Scaling UP threads to {cur_threads}/{max_threads}")
                    elif ok > 0 and failed > 0:
                        if ok >= failed:
                            consecutive_ok += 1
                            if consecutive_ok >= 2 and cur_threads < max_threads:
                                cur_threads = min(cur_threads + 1, max_threads)
                                print(f"[AUTO-SCALE 📈] Yield stable: Scaling UP threads to {cur_threads}/{max_threads}")
                        else:
                            consecutive_ok = 0
                            cur_threads = max(cur_threads - 1, min_threads)
                            print(f"[AUTO-SCALE 📉] Errors detected: Scaling DOWN threads to {cur_threads}/{max_threads}")
                    elif failed > 0 and ok == 0:
                        consecutive_ok = 0
                        cooldown = min(cooldown + 10.0, 60.0)
                        if cur_threads > min_threads:
                            cur_threads = max(cur_threads - 2, min_threads)
                            print(f"[AUTO-SCALE ⚠️] All signups failed: Throttling DOWN threads to {cur_threads}/{max_threads} (cooldown: {cooldown}s)")

                    # Gather sync payload. Cursors only move forward once the
                    # master has actually accepted the data, so a master that is
                    # briefly down does not cost us mined accounts/proxies.
                    # Upload mined accounts/proxies at most once a minute.
                    # Fast batches (2 s cooldown) used to rewrite the master's
                    # 20 MB stores on every loop and starve its event loop.
                    now_ts = time.time()
                    send_data = (now_ts - last_data_sync) >= 60.0
                    if send_data:
                        cur_accounts = load_accounts(cfg)
                        cur_proxies = load_extracted_proxies(cfg)
                        if len(cur_accounts) < last_account_count:
                            last_account_count = 0  # worker storage was reset
                        if len(cur_proxies) < last_proxy_count:
                            last_proxy_count = 0
                        new_accs = cur_accounts[last_account_count:]
                        new_px = cur_proxies[last_proxy_count:]
                        total_accounts = len(cur_accounts)
                    else:
                        cur_accounts = []
                        cur_proxies = []
                        new_accs = []
                        new_px = []
                        total_accounts = last_account_count

                    # Report full live state to Master panel
                    telemetry_data = {
                        "autofarm": True,
                        "threads": cur_threads,
                        "max_threads": max_threads,
                        "active_workers": runner.active_workers,
                        "cooldown": round(cooldown, 1),
                        "total_proxies": extracted,
                        "total_accounts": total_accounts,
                        "last_batch_ok": ok,
                        "last_batch_failed": failed,
                        "last_mail_email": last_mail_email,
                        "last_mail_provider": last_mail_provider,
                        "last_proxy_used": last_proxy_used,
                        "last_error": last_error,
                    }
                    if not send_data and (now_ts - last_sync_ts) < 10.0:
                        pass  # heartbeat already sent recently
                    elif await _sync_telemetry(
                        status="online",
                        telemetry=telemetry_data,
                        accounts=new_accs,
                        proxies=new_px,
                    ):
                        last_sync_ts = now_ts
                        if send_data:
                            last_account_count = len(cur_accounts)
                            last_proxy_count = len(cur_proxies)
                            last_data_sync = now_ts

                    print(f"[WORKER] Batch complete: {ok} OK, {failed} Failed. Total mined: {extracted}. Running: {cur_threads}/{max_threads}T. Cooldown: {cooldown}s")
                except Exception as exc:
                    print(f"[WORKER] Loop error: {exc}")
                    await _sync_telemetry(status="online", telemetry={"last_error": str(exc)[:160]})
                await asyncio.sleep(cooldown)

        async def _health_server(port: int) -> None:
            """Railway/Docker liveness probe; worker mode has no panel."""
            import uvicorn
            from fastapi import FastAPI

            health_app = FastAPI()

            @health_app.get("/healthz")
            async def _healthz() -> dict:
                return {"ok": True, "mode": "worker", "node_id": node_id}

            server = uvicorn.Server(
                uvicorn.Config(
                    health_app,
                    host="0.0.0.0",
                    port=port,
                    log_level="warning",
                    access_log=False,
                )
            )
            await server.serve()

        async def _run_worker() -> None:
            import os

            try:
                port = int(os.environ.get("PORT", "0") or 0)
            except ValueError:
                port = 0
            tasks = [_worker_loop()]
            if port:
                print(f"[WORKER] Health probe on :{port}/healthz")
                tasks.append(_health_server(port))
            await asyncio.gather(*tasks)

        asyncio.run(_run_worker())

    elif mode == "all":
        import uvicorn
        from gologin_farm.telegram_bot import run_bot
        from gologin_farm.gateway import ProxyGateway
        panel_cfg = cfg.get("panel", {})
        host = panel_cfg.get("host", "0.0.0.0")
        port = int(panel_cfg.get("port", 8080))

        async def _supervise(name: str, factory, delay: float = 5.0) -> None:
            """Keep a bot task alive: restart it instead of killing the master."""
            while True:
                try:
                    await factory()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"[BOT] {name} crashed ({exc}); restarting in {delay:.0f}s")
                else:
                    print(f"[BOT] {name} stopped; restarting in {delay:.0f}s")
                await asyncio.sleep(delay)

        async def _run_all() -> None:
            config = uvicorn.Config(
                "gologin_farm.panel_app:app",
                host=host,
                port=port,
                log_level="info",
                access_log=False,
            )
            server = uvicorn.Server(config)
            print(f"[PANEL] Admin Dashboard: http://localhost:{port}/admin")
            print(f"[PANEL] Customer Portal: http://localhost:{port}/portal")
            print(f"[BOT] Telegram Bot starting...")

            # The proxy gateway needs public raw TCP ports. Render only
            # exposes HTTP(S) on one port, so it stays disabled there.
            if cfg.get("gateway", {}).get("enabled", True):
                gateway = ProxyGateway(cfg)
                await gateway.start()
            else:
                print("[GATEWAY] Disabled (GATEWAY_ENABLED=false)")

            async def _bg_auto_refresh() -> None:
                from gologin_farm.panel_service import auto_refresh_all_active_customers
                while True:
                    await asyncio.sleep(600)  # Check every 10 minutes
                    try:
                        await auto_refresh_all_active_customers(cfg)
                    except Exception:
                        pass

            async def _bg_auto_node_sync() -> None:
                from gologin_farm.node_manager import RemoteNodeManager
                rnm = RemoteNodeManager(cfg)
                while True:
                    await asyncio.sleep(60)  # Auto-sync remote nodes every 60 seconds
                    try:
                        await rnm.sync_all_nodes()
                    except Exception as e:
                        print(f"[SYNC] Background sync warning: {e}")

            bot_tasks = [("admin bot", lambda: run_bot(cfg, mode="admin"))]
            buyer_token = cfg.get("telegram", {}).get("buyer_bot_token")
            if buyer_token:
                print(f"[BOT] Starting dedicated Buyer & Trial Bot...")
                bot_tasks.append(
                    ("buyer bot", lambda: run_bot(cfg, mode="buyer", custom_token=buyer_token))
                )

            proxy_token = cfg.get("telegram", {}).get("proxy_bot_token")
            if proxy_token:
                from gologin_farm.proxy_bot import run_proxy_bot
                print(f"[BOT] Starting Scraped Proxy Bot (@Old_go_proxy_bot)...")
                bot_tasks.append(("proxy bot", lambda: run_proxy_bot(proxy_token)))

            await asyncio.gather(
                *[_supervise(name, factory) for name, factory in bot_tasks],
                server.serve(),
                _bg_auto_refresh(),
                _bg_auto_node_sync(),
            )

        asyncio.run(_run_all())

    else:
        from gologin_farm.cli import run_cli
        count = int(mode) if mode.isdigit() else None
        asyncio.run(run_cli(cfg, count))


if __name__ == "__main__":
    main()
