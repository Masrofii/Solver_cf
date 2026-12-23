"""
Tiny HTTP health endpoint.

Render (and most PaaS) expect a Web Service to listen on $PORT and answer a
health check. The bot itself long-polls Telegram and needs no inbound
requests, so this just keeps the platform happy and exposes a live status
blob for uptime checks.

Starts only when PORT is set — `python bot.py` on a bare box stays a pure bot.
"""

from __future__ import annotations

import logging
import os

from aiohttp import web

logger = logging.getLogger(__name__)


async def _health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def _status(request: web.Request) -> web.Response:
    data: dict = {"ok": True, "service": "ulp-bot"}
    try:
        import smartdb
        info = smartdb.info()
        data["db"] = {
            "size": info.get("size"),
            "pragmas": info.get("pragmas"),
            "cache": {k: info.get(k) for k in ("total", "hits", "fails")},
        }
    except Exception as exc:  # pragma: no cover - status must never 500
        data["db_error"] = str(exc)
    try:
        from tg_downloader import using_user_session
        data["user_session"] = using_user_session()
    except Exception:
        pass
    return web.json_response(data)


def build_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", _health)
    app.router.add_get("/health", _health)
    app.router.add_get("/healthz", _health)
    app.router.add_get("/status", _status)
    return app


async def serve() -> None:
    """Start the health server if PORT is configured. Runs forever."""
    port = int(os.environ.get("PORT", "0") or 0)
    if not port:
        return
    app = build_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Health server listening on 0.0.0.0:%d", port)
    while True:
        await __import__("asyncio").sleep(3600)
