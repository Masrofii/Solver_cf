"""
Orchestrator: multi-threaded worker pool, async lock, batch runner, health check.
One Runner per process — manages concurrent worker tasks and thread-safe operations.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable

from loguru import logger

from gologin_farm.code_fetch import CodeFetcher
from gologin_farm.email_gen import EmailGen
from gologin_farm.proxy_pool import ProxyPool
from gologin_farm.signup import signup_one
from gologin_farm.storage import (
    append_account,
    append_extracted_proxies,
    count_extracted_proxies,
    count_failed,
    count_ok,
)
from gologin_farm.turnstile import TurnstileSolver


class Runner:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg
        self._lock = asyncio.Lock()
        self._running = False
        self._pool = ProxyPool(cfg)
        self._email_gen = EmailGen(cfg)
        self._code_fetcher = CodeFetcher(cfg)
        self._solver = TurnstileSolver(cfg)

        solver_cfg = cfg.get("solver", {})
        self._threads: int = max(
            1,
            int(solver_cfg.get("threads") or solver_cfg.get("concurrency", 2)),
        )
        self._active_workers: int = 0
        self._stop_requested: bool = False

    @property
    def is_running(self) -> bool:
        return self._running

    def stop(self) -> None:
        """Signal all running batch workers to abort remaining tasks."""
        self._stop_requested = True

    @property
    def threads(self) -> int:
        return self._threads

    @threads.setter
    def threads(self, val: int) -> None:
        self._threads = max(1, int(val))

    def set_threads(self, val: int) -> int:
        self.threads = val
        return self._threads

    @property
    def active_workers(self) -> int:
        return self._active_workers

    async def run_batch(
        self,
        count: int,
        notifier: Callable | None = None,
        threads: int | None = None,
    ) -> dict[str, Any]:
        if self._lock.locked():
            return {"error": "Already running — wait for current batch to finish"}

        async with self._lock:
            self._running = True
            self._stop_requested = False
            try:
                return await self._execute_batch(count, notifier, threads=threads)
            finally:
                self._running = False
                self._stop_requested = False

    async def _preflight_pool(self) -> None:
        """Probe every proxy against GoLogin's register endpoint before a batch."""
        proxy_cfg = self._cfg.get("proxy", {})
        if not proxy_cfg.get("preflight_check", False):
            return
        proxies = self._pool.proxies_snapshot()
        if not proxies:
            return

        logger.info(f"Proxy preflight: probing {len(proxies)} exit(s) against GoLogin...")
        results = await asyncio.gather(
            *(self._pool.probe_signup_api(p) for p in proxies),
            return_exceptions=True,
        )
        ban_secs = int(proxy_cfg.get("ban_seconds", 1800))
        ready = 0
        for proxy, res in zip(proxies, results):
            ok, detail = res if isinstance(res, tuple) else (False, str(res))
            if ok:
                ready += 1
                logger.info(f"Proxy preflight OK: {proxy.label()} ({detail})")
            else:
                logger.warning(f"Proxy preflight FAIL: {proxy.label()} ({detail})")
                self._pool.ban(proxy, seconds=ban_secs, reason=f"preflight: {detail}")
        logger.info(f"Proxy preflight complete: {ready}/{len(proxies)} ready")

    async def _execute_batch(
        self,
        count: int,
        notifier: Callable | None,
        threads: int | None = None,
    ) -> dict[str, Any]:
        solver_cfg = self._cfg.get("solver", {})
        worker_threads: int = threads if threads is not None else self._threads
        worker_threads = max(1, int(worker_threads))

        cap: int = min(count, solver_cfg.get("per_run_limit", 10))
        cooldown: float = float(solver_cfg.get("batch_cooldown_sec", 10))
        prefer_resi: bool = self._cfg.get("proxy", {}).get("prefer_resi_for_signup", True)
        proxy_cfg = self._cfg.get("proxy", {})
        direct_cooldown = float(proxy_cfg.get("direct_cooldown_sec", 240))
        max_rate_wait = float(proxy_cfg.get("max_rate_limit_wait_sec", 900))

        # Verify/cached premium lists first; A-shape stock is only a top-up.
        premium_ready = 0
        try:
            premium = await self._pool.refresh_premium()
            premium_ready = int(premium.get("ready", 0) or 0)
            if premium.get("enabled"):
                logger.info(
                    f"Premium inventory: {premium_ready} ready exits "
                    f"(live={premium.get('live', 0)}, "
                    f"low_risk={premium.get('low_risk', 0)}, "
                    f"added={premium.get('added', 0)})"
                )
        except Exception as exc:
            logger.warning(f"Premium proxy refresh failed: {exc}")

        await self._preflight_pool()

        # Classify a bounded sample of base accounts before minting, so the
        # pool draws from exits that actually answer instead of 402-dead stock.
        if premium_ready > 0:
            logger.info(
                "Skipping A-shape base warm-up: verified premium exits are active"
            )
        else:
            try:
                await self._pool.warm_live_bases()
            except Exception as exc:
                logger.debug(f"Base warm-up skipped: {exc}")

        num_workers = min(cap, worker_threads)
        allow_direct = bool(
            self._cfg.get("proxy", {}).get("allow_direct_fallback", False)
        )
        proxy_counts = self._pool.count()
        proxy_total = proxy_counts.get("available", 0)
        country_target = self._pool.country_target
        logger.info(
            f"Batch armed: {proxy_total} available exits "
            f"({proxy_counts.get('resi', 0)} resi / {proxy_counts.get('dc', 0)} dc / "
            f"{proxy_counts.get('warp', 0)} warp)"
            + (
                f", country={country_target} "
                f"({proxy_counts.get('a_shape_bases', 0)} base accounts, "
                f"{proxy_counts.get('a_shape_minted', 0)} minted, "
                f"{proxy_counts.get('a_shape_dead', 0)} dead)"
                if country_target != "off"
                else f", stock cursor "
                     f"{proxy_counts.get('stock_cursor', 0)}/{proxy_counts.get('stock_total', 0)}"
            )
        )

        if (
            proxy_total > 0
            and self._cfg.get("proxy", {}).get("preflight_check", False)
        ):
            # Never start more workers than verified signup-ready exits.
            num_workers = min(num_workers, proxy_total)

        # Never burn the same public IP with parallel workers. If the pool is
        # empty and proxyless mode is disabled, fail fast instead of starting
        # a batch that is guaranteed to be rate-limited after ~4 signups.
        if proxy_total == 0 and not allow_direct:
            msg = "proxy pool empty, refusing proxyless parallel signup"
            logger.error(msg)
            results = []
            for i in range(cap):
                rec = {
                    "idx": i,
                    "email": "",
                    "password": "",
                    "proxy": "none",
                    "status": "failed",
                    "err": f"NO_PROXIES: {msg}",
                    "error_code": "NO_PROXIES",
                }
                append_account(self._cfg, rec)
                results.append(rec)
            return {
                "total": len(results),
                "ok": 0,
                "failed": len(results),
                "results": results,
                "threads_used": 0,
            }

        # Proxyless mode is intentionally serialized: one public IP must not
        # be hit by several concurrent signup flows.
        if proxy_total == 0 and allow_direct:
            logger.warning(
                "Proxy pool empty — running DIRECT signups serially (1 worker) to avoid IP bans"
            )
            num_workers = 1

        queue: asyncio.Queue[int] = asyncio.Queue()
        for i in range(cap):
            queue.put_nowait(i)

        results: list[dict | None] = [None] * cap

        # High-speed browser pool reuse: start 1 shared warm browser instance
        shared_browser = None
        pw_instance = None
        try:
            from patchright.async_api import async_playwright
            pw_instance = await async_playwright().start()
            shared_browser = await pw_instance.chromium.launch(
                headless=bool(solver_cfg.get("headless", True)),
                args=[
                    "--no-sandbox",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ],
            )
        except Exception as e:
            logger.debug(f"Shared browser startup notice (fallback to per-task): {e}")

        async def _worker(worker_id: int) -> None:
            while not queue.empty() and not self._stop_requested:
                try:
                    idx = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

                self._active_workers += 1
                try:
                    proxy = self._pool.pick(prefer_resi=prefer_resi)
                    allow_proxyless = self._cfg.get("proxy", {}).get("allow_direct_fallback", False)
                    if proxy is None and not allow_proxyless:
                        # The pool refills itself from stock on pick(). If it is
                        # still empty, everything is cooling down. Wait briefly
                        # and retry once instead of stalling the batch for the
                        # full ban window on a single burnt exit.
                        wait_s = min(self._pool.next_available_in(), 30.0)
                        if wait_s > 0:
                            logger.warning(
                                f"[Worker-{worker_id}] No free exit — waiting "
                                f"{wait_s:.0f}s then re-arming the pool"
                            )
                            await asyncio.sleep(wait_s + 1)
                            self._pool.reload()
                            proxy = self._pool.pick(prefer_resi=prefer_resi)
                    if proxy is None and not allow_proxyless:
                        logger.error(f"[Worker-{worker_id}][{idx}] No proxies available")
                        rec = {
                            "idx": idx,
                            "email": "",
                            "password": "",
                            "proxy": "none",
                            "status": "failed",
                            "err": "NO_PROXIES: No proxies in pool",
                            "error_code": "NO_PROXIES",
                        }
                        append_account(self._cfg, rec)
                        results[idx] = rec
                        continue

                    proxy_lbl = proxy.label() if proxy else "DIRECT (Proxyless)"
                    logger.info(
                        f"[Worker-{worker_id}] Starting signup #{idx+1}/{cap} on proxy {proxy_lbl}"
                    )
                    # GoLogin answers disposable domains with 403 EMAIL_REJECTED.
                    # That is not the exit's fault: keep the proxy and retry the
                    # signup with a fresh address instead of banning it.
                    email_retries = int(
                        (self._cfg.get("signup", {}) or {}).get("email_retries", 3)
                    )
                    email_attempt = 0
                    while True:
                        result = await signup_one(
                            cfg=self._cfg,
                            proxy=proxy,
                            email_gen=self._email_gen,
                            code_fetcher=self._code_fetcher,
                            turnstile_solver=self._solver,
                            idx=idx,
                            notifier=notifier,
                            browser=shared_browser,
                        )
                        if (
                            str(result.get("error_code") or "") != "EMAIL_REJECTED"
                            or email_attempt >= email_retries
                            or self._stop_requested
                        ):
                            break
                        email_attempt += 1
                        logger.warning(
                            f"[Worker-{worker_id}] GoLogin rejected email "
                            f"{result.get('email')} — retrying #{idx+1} with a fresh "
                            f"address ({email_attempt}/{email_retries})"
                        )
                        await asyncio.sleep(1.0)
                    results[idx] = result
                    append_account(self._cfg, result)

                    # If proxy reached 0.095 GB threshold or failed with tunnel / network error, retire it from active pool
                    err_msg = str(result.get("err") or "")
                    if proxy:
                        network_dead = any(
                            err in err_msg
                            for err in (
                                "ERR_TUNNEL_CONNECTION_FAILED",
                                "ERR_PROXY_CONNECTION_FAILED",
                                "ERR_CONNECTION_RESET",
                                "ERR_EMPTY_RESPONSE",
                                "ERR_TIMED_OUT",
                                "Timeout 45000ms exceeded",
                            )
                        )
                        if result.get("proxy_quota_exceeded"):
                            logger.warning(f"Retiring proxy {proxy.label()} (reached 0.095 GB limit, saving 0.005 GB spare)")
                            self._pool.remove(proxy)
                        elif network_dead:
                            logger.warning(f"Retiring dead/unstable proxy {proxy.label()} from active rotation")
                            if proxy.base:
                                # Distinguish a dead base account (HTTP 402 =
                                # out of quota, 407 = bad auth) from a transient
                                # tunnel error.
                                ok, detail = await self._pool.probe_signup_api(proxy, timeout=8)
                                if "402" in detail or "407" in detail:
                                    logger.warning(
                                        f"Base account behind {proxy.label()} is dead "
                                        f"({detail}) — retiring it permanently"
                                    )
                                    self._pool.retire_base(proxy)
                                else:
                                    self._pool.remove(proxy)
                            else:
                                self._pool.remove(proxy)
                        else:
                            # The exit reached the network; remember the base as
                            # good so future refills stop picking exhausted ones.
                            self._pool.mark_base_live(proxy)
                        if result.get("status") == "failed" and any(
                            marker in (str(result.get("error_code") or "") + " " + err_msg).lower()
                            for marker in (
                                "form_not_committed",
                                "captcha_not_accepted",
                                "signup_api_blocked",
                                "ip_rate_limited",
                                "email_step_missing",
                                "password_step_missing",
                                "page.goto",
                                "403",
                                "429",
                                "cloudflare",
                                "cf-challenge",
                            )
                        ) and not network_dead:
                            ban_secs = int(
                                self._cfg.get("proxy", {}).get("ban_seconds", 1800)
                            )
                            self._pool.ban(
                                proxy,
                                seconds=ban_secs,
                                reason=str(result.get("error_code") or "signup blocked"),
                            )

                    # Save extracted proxies and immediately recycle them into the
                    # active signup pool so following workers do not fall back to DIRECT.
                    auto_replenish = self._cfg.get("proxy", {}).get(
                        "auto_replenish_signup_pool", True
                    )
                    if result.get("extracted_proxies"):
                        added = append_extracted_proxies(
                            self._cfg,
                            result["extracted_proxies"],
                            replenish_pool=auto_replenish,
                        )
                        # Push straight into the live rotation immediately.
                        live_added = self._pool.ingest_lines(result["extracted_proxies"])
                        if added > 0 and auto_replenish:
                            self._pool.reload()
                        if live_added:
                            logger.info(
                                f"[Worker-{worker_id}] +{live_added} fresh exits live"
                            )
                finally:
                    self._active_workers -= 1
                    queue.task_done()

                # Pace requests: DIRECT mode shares one exit IP, so leave a
                # healthy gap between signups. A 429 carries the exact
                # retry-after window; wait it out before touching the API again.
                if not queue.empty():
                    wait_s = cooldown
                    if proxy is None:
                        wait_s = max(wait_s, direct_cooldown)
                    if str(result.get("error_code") or "") == "IP_RATE_LIMITED":
                        try:
                            retry_after = int(float(str(result.get("retry_after") or 0)))
                        except (TypeError, ValueError):
                            retry_after = 0
                        wait_s = max(wait_s, min(retry_after + 15, max_rate_wait))
                        logger.warning(
                            f"[Worker-{worker_id}] IP rate-limited — pausing "
                            f"{wait_s:.0f}s before the next signup"
                        )
                    if wait_s > 0:
                        await asyncio.sleep(wait_s)

        try:
            workers = [asyncio.create_task(_worker(w + 1)) for w in range(num_workers)]
            await asyncio.gather(*workers)
        finally:
            if shared_browser:
                try:
                    await shared_browser.close()
                except Exception:
                    pass
            if pw_instance:
                try:
                    await pw_instance.stop()
                except Exception:
                    pass

        valid_results = [r for r in results if r is not None]
        ok = sum(1 for r in valid_results if r.get("status") == "ok")
        failed = len(valid_results) - ok
        return {
            "total": len(valid_results),
            "ok": ok,
            "failed": failed,
            "results": valid_results,
            "threads_used": num_workers,
        }

    async def health_check(self) -> dict[str, Any]:
        """Probe solver, proxy pool, and account store."""
        solver_health = await asyncio.get_event_loop().run_in_executor(
            None, self._solver.health
        )

        proxy_counts = self._pool.count()
        sample_proxy = self._pool.pick(prefer_resi=True)
        proxy_sample_ok = False
        if sample_proxy:
            proxy_sample_ok = await self._pool.health_check(sample_proxy)

        return {
            "solver": solver_health,
            "proxy_pool": proxy_counts,
            "proxy_sample_ok": proxy_sample_ok,
            "accounts_ok": count_ok(self._cfg),
            "accounts_failed": count_failed(self._cfg),
            "extracted_proxies": count_extracted_proxies(self._cfg),
            "batch_running": self._running,
            "threads": self._threads,
            "active_workers": self._active_workers,
        }
