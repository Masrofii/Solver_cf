"""
Turnstile solver client with automatic multi-tier fallback.
Tries primary solver (e.g. local 127.0.0.1:6768). If unreachable or times out,
automatically and seamlessly falls back to remote master solver (turnstile.commandor.my.id).
"""
from __future__ import annotations

import asyncio
import threading
import time
from urllib.parse import urlparse
import httpx
from loguru import logger


class TurnstileSolver:
    def __init__(self, cfg: dict) -> None:
        ts_cfg = cfg.get("turnstile", {})
        primary_base = ts_cfg.get("solver_base", "https://turnstile.commandor.my.id").rstrip("/")
        self._timeout = ts_cfg.get("solve_timeout", 60)
        self._pass_origin = ts_cfg.get("pass_origin", True)
        # Shared secret for solvers running with SOLVER_API_KEY (Railway).
        # Sent as x-api-key; solvers without a key configured ignore it.
        api_key = str(ts_cfg.get("solver_api_key") or "").strip()
        self._headers = {"x-api-key": api_key} if api_key else {}
        self._used_tokens: dict[str, float] = {}
        self._used_lock = threading.Lock()

        # Build fallback list
        self._endpoints = [primary_base]
        self._primary_retries = int(ts_cfg.get("primary_retries", 3))
        fallback_endpoints = ts_cfg.get("fallback_endpoints")
        if fallback_endpoints is None:
            # Legacy behaviour: remote solver tiers.
            fallback_endpoints = [
                "https://turnstile.commandor.my.id",
                "http://74.248.38.38:6767",
            ]
        for endpoint in fallback_endpoints:
            endpoint = str(endpoint).rstrip("/")
            if endpoint and endpoint not in self._endpoints:
                self._endpoints.append(endpoint)

    def _derive_origin(self, url: str) -> str:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}"

    def _claim_token(self, token: str) -> bool:
        """Reject tokens already handed to another worker (single-use only)."""
        now = time.time()
        with self._used_lock:
            # Keep the set small; Turnstile tokens expire after ~5 minutes.
            if len(self._used_tokens) > 2048:
                self._used_tokens = {
                    t: ts for t, ts in self._used_tokens.items() if now - ts < 600
                }
            if token in self._used_tokens:
                return False
            self._used_tokens[token] = now
            return True

    def _token_from_response(self, data: dict) -> str | None:
        if not data.get("success"):
            return None
        token = data.get("token") or data.get("solution")
        if not token:
            return None
        if not self._claim_token(str(token)):
            logger.warning("Solver returned a token already used in this process — requesting a fresh one")
            return None
        return str(token)

    def solve(self, url: str, sitekey: str, proxy: str | None = None) -> str:
        params: dict = {
            "url": url,
            "sitekey": sitekey,
            "timeout": self._timeout,
        }
        if self._pass_origin:
            params["origin"] = self._derive_origin(url)
        if proxy:
            # Mint the token from the same exit IP the signup will submit from;
            # GoLogin validates Turnstile with remoteip.
            params["proxy"] = proxy

        errors: list[str] = []
        for endpoint in self._endpoints:
            attempts = self._primary_retries if endpoint == self._endpoints[0] else 1
            last_error: Exception | None = None
            for attempt in range(1, attempts + 1):
                try:
                    logger.debug(f"Requesting turnstile solve from {endpoint} (attempt {attempt}/{attempts})...")
                    timeout_val = 30 if "127.0.0.1" in endpoint else (self._timeout + 15)
                    resp = httpx.get(
                        f"{endpoint}/solve",
                        params=params,
                        headers=self._headers,
                        timeout=timeout_val,
                    )
                    try:
                        resp.raise_for_status()
                    except httpx.HTTPStatusError as exc:
                        raise RuntimeError(f"HTTP error from solver: {exc}") from exc
                    data = resp.json()
                    token = self._token_from_response(data)
                    if token:
                        logger.info(f"Turnstile token acquired successfully from {endpoint}")
                        return token
                    raise RuntimeError(
                        f"solver failure: {data.get('error') or data.get('message') or data}"
                    )
                except Exception as exc:
                    last_error = exc
                    if attempt < attempts:
                        time.sleep(2)
            errors.append(f"{endpoint}: {last_error}")
            logger.warning(
                f"Solver endpoint {endpoint} failed: {last_error} — attempting fallback..."
            )

        raise RuntimeError("All solver endpoints failed: " + " | ".join(errors))

    async def solve_async(
        self, url: str, sitekey: str, proxy: str | None = None
    ) -> str:
        params: dict = {
            "url": url,
            "sitekey": sitekey,
            "timeout": self._timeout,
        }
        if self._pass_origin:
            params["origin"] = self._derive_origin(url)
        if proxy:
            # Mint the token from the same exit IP the signup will submit from;
            # GoLogin validates Turnstile with remoteip.
            params["proxy"] = proxy

        errors: list[str] = []
        for endpoint in self._endpoints:
            attempts = self._primary_retries if endpoint == self._endpoints[0] else 1
            last_error: Exception | None = None
            for attempt in range(1, attempts + 1):
                try:
                    logger.debug(f"Requesting async turnstile solve from {endpoint} (attempt {attempt}/{attempts})...")
                    timeout_val = 30 if "127.0.0.1" in endpoint else (self._timeout + 15)
                    async with httpx.AsyncClient(timeout=timeout_val) as client:
                        resp = await client.get(
                            f"{endpoint}/solve", params=params, headers=self._headers
                        )
                        try:
                            resp.raise_for_status()
                        except httpx.HTTPStatusError as exc:
                            raise RuntimeError(f"HTTP error from solver: {exc}") from exc
                        data = resp.json()
                        token = self._token_from_response(data)
                        if token:
                            logger.info(f"Turnstile token acquired successfully from {endpoint}")
                            return token
                        raise RuntimeError(
                            f"solver failure: {data.get('error') or data.get('message') or data}"
                        )
                except Exception as exc:
                    last_error = exc
                    if attempt < attempts:
                        await asyncio.sleep(2)
            errors.append(f"{endpoint}: {last_error}")
            logger.warning(
                f"Solver endpoint {endpoint} failed: {last_error} — attempting fallback..."
            )

        raise RuntimeError("All solver endpoints failed: " + " | ".join(errors))

    def health(self) -> dict:
        for endpoint in self._endpoints:
            try:
                resp = httpx.get(
                    f"{endpoint}/health", headers=self._headers, timeout=5
                )
                if resp.status_code == 200:
                    res = resp.json()
                    res["endpoint"] = endpoint
                    return res
            except Exception:
                pass
        return {"ok": False, "error": "No solver endpoints responding"}
