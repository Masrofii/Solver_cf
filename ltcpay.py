"""
Direct LTC payments: live USD→LTC quote, unique per-order amount, QR code,
and a watcher that settles orders automatically from on-chain data.

Anti-fraud rules (on top of ltc_verify.py):
  • Every open order on the address has a UNIQUE litoshi amount, so a deposit
    maps to exactly one buyer (exact-equality match, never >=).
  • Deposits received before the order was created are ignored (no replay of
    old txs); a txid can settle at most one order.
  • VIP is granted only after LTC_CONFIRMATIONS on-chain confirmations, and
    only after re-verifying the tx itself via ltc_verify.verify_tx.
  • Explorer failures are never a verdict: nothing expires on a failed scan.
"""

from __future__ import annotations

import asyncio
import io
import logging
import secrets
import time
from datetime import datetime

import aiohttp

import keys
import plans
from ltc_verify import scan_address, verify_tx

log = logging.getLogger(__name__)

_H = {"User-Agent": "Mozilla/5.0 ulpbot/2.0", "Accept": "application/json"}
_TO = aiohttp.ClientTimeout(total=8)
_PRICE_TTL = 180  # cache live price for 3 minutes — fewer API hits, faster invoices
_price_cache = {"usd": 0.0, "ts": 0.0}


async def _fetch_price(session: aiohttp.ClientSession, url: str, pick) -> float:
    """Fetch one price source; raises on any failure."""
    async with session.get(url, timeout=_TO) as r:
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status}")
        p = pick(await r.json(content_type=None))
        if p <= 0:
            raise RuntimeError("bad price")
        return float(p)


async def ltc_usd_price() -> float:
    """Live LTC/USD — both sources raced concurrently, cached for 3 min."""
    if _price_cache["usd"] and time.time() - _price_cache["ts"] < _PRICE_TTL:
        return _price_cache["usd"]
    sources = (
        ("https://api.coingecko.com/api/v3/simple/price?ids=litecoin&vs_currencies=usd",
         lambda d: float(d["litecoin"]["usd"])),
        ("https://api.kraken.com/0/public/Ticker?pair=LTCUSD",
         lambda d: float(next(iter(d["result"].values()))["c"][0])),
    )
    async with aiohttp.ClientSession(headers=_H) as s:
        # Race both sources: first success wins, slow ones get cancelled.
        tasks = [
            asyncio.ensure_future(_fetch_price(s, url, pick))
            for url, pick in sources
        ]
        try:
            for fut in asyncio.as_completed(tasks):
                try:
                    p = await fut
                except Exception as exc:
                    log.warning("price source failed: %s", exc)
                    continue
                _price_cache.update(usd=p, ts=time.time())
                return p
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
    if _price_cache["usd"]:
        return _price_cache["usd"]          # stale but better than nothing
    raise RuntimeError("LTC price unavailable — try again in a minute")


def fmt_ltc(sat: int) -> str:
    return f"{sat / 1e8:.8f}"


def payment_uri(address: str, sat: int) -> str:
    return f"litecoin:{address}?amount={fmt_ltc(sat)}"


def make_qr(address: str, sat: int) -> io.BytesIO:
    import qrcode
    qr = qrcode.QRCode(box_size=10, border=3,
                       error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(payment_uri(address, sat))
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    buf.name = "ltc_qr.png"
    return buf


async def new_order(user_id: int, plan_code: str) -> dict:
    pl = plans.plan(plan_code)
    if not pl:
        raise ValueError("unknown plan")
    price = await ltc_usd_price()
    base = int(round(pl["price"] / price * 1e8))
    address = plans.ltc_address()
    taken = keys.used_amounts(address)
    # Unique tail of 1..9999 litoshi (< $0.01) so each deposit is unambiguous.
    for _ in range(200):
        sat = base + secrets.randbelow(9999) + 1
        if sat not in taken:
            break
    else:
        raise RuntimeError("too many open orders — try again shortly")
    order_id = secrets.token_hex(4).upper()
    keys.create_order(order_id, user_id, plan_code, pl["days"], pl["price"],
                      address, sat, plans.INVOICE_TTL_SECONDS)
    return keys.get_order(order_id) | {"rate": price}


def _ts(iso: str | None) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else 0.0
    except Exception:
        return 0.0


async def check_orders(on_detected, on_paid, on_late=None) -> None:
    """One watcher tick. Callbacks are awaited with the order dict (+ txid)."""
    orders = keys.open_orders()
    if not orders:
        return
    by_addr: dict[str, list[dict]] = {}
    for o in orders:
        by_addr.setdefault(o["address"], []).append(o)

    for address, olist in by_addr.items():
        min_ts = min(_ts(o["created_at"]) for o in olist)
        scan = await scan_address(address, min_ts, limit=50)
        index = {o["amount_sat"]: o for o in olist}
        now = time.time()

        if scan["ok"]:
            for tx in scan["txs"]:
                o = index.get(tx["sat"])
                if not o:
                    continue
                created, deadline = _ts(o["created_at"]), _ts(o["expires_at"])
                if tx["ts"] and tx["ts"] < created - 300:
                    continue                                   # predates order
                if keys.txid_used(tx["txid"], o["order_id"]):
                    continue                                   # txid already spent
                if o["status"] == "pending" and tx["ts"] and deadline and tx["ts"] > deadline + 300:
                    if on_late:
                        await on_late(o, tx["txid"])
                    keys.expire_order(o["order_id"])
                    continue
                if o["status"] == "pending" and keys.mark_order_detected(o["order_id"], tx["txid"]):
                    o["status"], o["txid"] = "detected", tx["txid"]
                    await on_detected(o, tx["txid"])

        # Settle detected orders by verifying the tx itself.
        for o in keys.open_orders():
            if o["address"] != address or o["status"] != "detected" or not o["txid"]:
                continue
            r = await verify_tx(o["txid"], address, o["amount_sat"],
                                min_ts=_ts(o["created_at"]),
                                max_ts=_ts(o["expires_at"]) + 3600)
            if r["ok"] and r["confs"] >= plans.LTC_CONFIRMATIONS:
                if keys.mark_order_paid(o["order_id"], o["txid"]):
                    await on_paid(o, o["txid"])
            elif r["reason"] in ("amount_mismatch", "too_old", "too_late"):
                log.warning("order %s tx %s rejected: %s", o["order_id"], o["txid"], r["reason"])
                if on_late:
                    await on_late(o, o["txid"])
                keys.expire_order(o["order_id"])

        # Expire unpaid orders only when the scan succeeded (fail closed).
        if scan["ok"]:
            for o in olist:
                if o["status"] == "pending" and _ts(o["expires_at"]) + 300 < now:
                    keys.expire_order(o["order_id"])


async def check_one(order_id: str, on_detected, on_paid, on_late=None) -> dict | None:
    """Manual 'check now' — run a tick, then return the fresh order state."""
    await check_orders(on_detected, on_paid, on_late)
    return keys.get_order(order_id)
