"""ltc_verify.py — on-chain LTC payment verification for shop auto-confirm.

Uses the free, key-less litecoinspace.org API (mempool.space-compatible):
  GET /api/tx/{txid}          → vout list + status{confirmed, block_height,
                                block_time}
  GET /api/blocks/tip/height  → current tip, for counting confirmations

Design rules:
- Explorer/network failures are RETRYABLE (reason "explorer_error"), never a
  negative verdict — a buyer's valid payment must never be rejected because
  a public explorer hiccuped.
- Amount match is EXACT equality against the order's unique satoshi amount —
  not >=. An old or unrelated larger deposit to the shared receive address
  must never satisfy a new order.
- Confirmed txs are time-bound to the order (block_time >= order creation,
  300 s skew allowance) so a historical tx that happens to match the exact
  amount can't be replayed. 0-conf txs have no block_time; the confirmation
  job applies the time check when it re-verifies the confirmed tx.
"""

from __future__ import annotations

import asyncio

import aiohttp

_API = "https://litecoinspace.org/api"
_TO = aiohttp.ClientTimeout(total=12, connect=6)


async def _get_json(sess: aiohttp.ClientSession, url: str):
    """(parsed_json, status) — parsed_json is None on any non-200."""
    async with sess.get(url, timeout=_TO) as r:
        if r.status != 200:
            return None, r.status
        return await r.json(content_type=None), 200


async def verify_tx(txid: str, address: str, expect_sat: int,
                    min_ts: float = 0, max_ts: float = 0) -> dict:
    """Check that `txid` pays EXACTLY `expect_sat` litoshis to `address` and
    (when confirmed) was mined at/after `min_ts` (unix seconds) and, when
    `max_ts` is set, no later than the invoice deadline (stale-quote guard —
    a payment sent after expiry must not auto-settle an outdated price).

    Returns {"ok": bool, "sat": int, "confs": int, "reason": str} where
    reason is one of:
      ok              — exact amount, ≥1 confirmation, time checks passed
      unconfirmed     — exact amount but 0 confirmations (settle at next block)
      not_found       — tx not on the network (yet) — retryable
      amount_mismatch — pays a different amount to our address
      too_old         — confirmed BEFORE the order was created (replay attempt)
      too_late        — confirmed AFTER the invoice deadline (stale quote)
      explorer_error  — explorer/network failure — retryable, never a verdict
    """
    try:
        async with aiohttp.ClientSession() as sess:
            tx, st = await _get_json(sess, f"{_API}/tx/{txid}")
            if tx is None:
                return {"ok": False, "sat": 0, "confs": 0,
                        "reason": "not_found" if st == 404 else "explorer_error"}
            sat = 0
            for vout in tx.get("vout") or []:
                if vout.get("scriptpubkey_address") == address:
                    sat += int(vout.get("value") or 0)
            confs = 0
            block_time = 0
            stat = tx.get("status") or {}
            if stat.get("confirmed") and stat.get("block_height"):
                tip, _ = await _get_json(sess, f"{_API}/blocks/tip/height")
                confs = max(0, tip - int(stat["block_height"]) + 1) \
                    if isinstance(tip, int) else 1
                try:
                    block_time = int(stat.get("block_time") or 0)
                except (TypeError, ValueError):
                    block_time = 0
            if sat != expect_sat:
                return {"ok": False, "sat": sat, "confs": confs,
                        "reason": "amount_mismatch"}
            if confs >= 1 and min_ts and (not block_time
                                          or block_time < min_ts - 300):
                # Confirmed but predates the order (or its timestamp is
                # missing) — historical-tx replay attempt.
                return {"ok": False, "sat": sat, "confs": confs,
                        "reason": "too_old"}
            if confs >= 1 and max_ts and block_time \
                    and block_time > max_ts:
                # Paid AFTER the invoice deadline — quote is stale; manual
                # review only, never auto-settle.
                return {"ok": False, "sat": sat, "confs": confs,
                        "reason": "too_late"}
            if confs < 1:
                return {"ok": False, "sat": sat, "confs": 0,
                        "reason": "unconfirmed"}
            return {"ok": True, "sat": sat, "confs": confs, "reason": "ok"}
    except (asyncio.TimeoutError, aiohttp.ClientError, ValueError,
            KeyError, TypeError):
        return {"ok": False, "sat": 0, "confs": 0, "reason": "explorer_error"}


# ── Address scan (invoice auto-detection) ────────────────────────────────────
# The buyer never has to send a TXID: the watch job polls the deposit
# address's recent outputs and matches them to open invoices by EXACT amount
# + receive-time. BlockCypher is keyless (~200 req/h free, ~75 s poll ≪ cap);
# an optional BLOCKCYPHER_TOKEN env raises the limits. litecoinspace's
# /address endpoints hang from some egress IPs, so they are NOT used here —
# per-tx verification above still uses litecoinspace.

_BC = "https://api.blockcypher.com/v1/ltc/main"


def _iso_to_epoch(s: str) -> float:
    """BlockCypher ISO-8601 (with tz) → unix seconds; 0.0 on parse failure."""
    try:
        from datetime import datetime as _dt, timezone as _tz
        return _dt.fromisoformat(s.replace("Z", "+00:00")) \
                 .astimezone(_tz.utc).timestamp()
    except Exception:
        return 0.0


async def _scan_blockcypher(address: str, min_ts: float, limit: int) -> dict:
    """Recent outputs paying `address`, newest first, both unconfirmed and
    confirmed. Returns {"ok": bool, "txs": [{txid, sat, confs, ts}]} — ok is
    False on ANY explorer/network failure (caller just retries next tick;
    scanning must never produce a negative verdict). `min_ts` (unix seconds,
    300 s skew applied) filters out outputs received before the oldest open
    invoice so historical deposits can't be matched to new orders.
    """
    import os
    url = f"{_BC}/addrs/{address}?limit={int(limit)}"
    tok = os.environ.get("BLOCKCYPHER_TOKEN", "").strip()
    if tok:
        url += f"&token={tok}"
    try:
        async with aiohttp.ClientSession() as sess:
            data, st = await _get_json(sess, url)
            if not isinstance(data, dict):
                return {"ok": False, "txs": []}
            out = []
            for ref in (data.get("unconfirmed_txrefs") or []) + \
                       (data.get("txrefs") or []):
                if ref.get("tx_input_n", -1) >= 0:
                    continue                  # spend FROM the address, skip
                # Confirmed refs carry "confirmed" (block time); unconfirmed
                # carry "received" (mempool first-seen). NO parseable time →
                # excluded when a time floor is set: the anti-replay time
                # gate must fail closed, never silently pass.
                ts = _iso_to_epoch(ref.get("received")
                                   or ref.get("confirmed") or "")
                if min_ts and (not ts or ts < min_ts - 300):
                    continue                  # predates the open invoices
                try:
                    out.append({
                        "txid":  str(ref["tx_hash"]).lower(),
                        "sat":   int(ref["value"]),
                        "confs": int(ref.get("confirmations") or 0),
                        "ts":    ts,
                    })
                except (KeyError, TypeError, ValueError):
                    continue
            return {"ok": True, "txs": out}
    except (asyncio.TimeoutError, aiohttp.ClientError):
        return {"ok": False, "txs": []}


# ── Fallback scan sources (tried in order when the primary fails) ────────────
# 2. litecoinspace /address/txs — mempool.space-style, full tx objects.
#    HANGS from some egress IPs (hence not primary); the shared 12 s timeout
#    bounds the attempt. Unconfirmed txs carry no receive time here →
#    excluded (fail closed) until confirmed (~1 block later).
# 3. SoChain get_tx_received — keyless; float values rounded to litoshis.
_SOCHAIN = "https://sochain.com/api/v2"


async def _scan_litecoinspace(address: str, min_ts: float,
                              limit: int) -> dict:
    try:
        async with aiohttp.ClientSession() as sess:
            txs, st = await _get_json(sess, f"{_API}/address/{address}/txs")
            if not isinstance(txs, list):
                return {"ok": False, "txs": []}
            out = []
            tip = None
            for tx in txs[:int(limit)]:
                stat = tx.get("status") or {}
                if not stat.get("confirmed"):
                    # This API gives unconfirmed txs NO receive time, so we
                    # can neither match them nor safely ignore them: report
                    # the scan INCONCLUSIVE so the dispatcher falls through
                    # to a source with mempool times — or fails closed, in
                    # which case the watch job suppresses expiry this tick.
                    # Never hide a possibly-on-time payment behind an
                    # "ok" scan that silently dropped it.
                    return {"ok": False, "txs": []}
                try:
                    ts = float(stat["block_time"])
                except (KeyError, TypeError, ValueError):
                    continue
                if min_ts and ts < min_ts - 300:
                    continue
                sat = sum(int(v.get("value") or 0)
                          for v in tx.get("vout") or []
                          if v.get("scriptpubkey_address") == address)
                if sat <= 0:
                    continue
                if tip is None:
                    tip, _ = await _get_json(sess,
                                             f"{_API}/blocks/tip/height")
                confs = max(0, tip - int(stat["block_height"]) + 1) \
                    if isinstance(tip, int) and stat.get("block_height") \
                    else 1
                out.append({"txid": str(tx["txid"]).lower(), "sat": sat,
                            "confs": confs, "ts": ts})
            return {"ok": True, "txs": out}
    except (asyncio.TimeoutError, aiohttp.ClientError, KeyError,
            TypeError, ValueError):
        return {"ok": False, "txs": []}


async def _scan_sochain(address: str, min_ts: float, limit: int) -> dict:
    try:
        async with aiohttp.ClientSession() as sess:
            data, st = await _get_json(
                sess, f"{_SOCHAIN}/get_tx_received/LTC/{address}")
            if not isinstance(data, dict) or data.get("status") != "success":
                return {"ok": False, "txs": []}
            out = []
            for t in ((data.get("data") or {}).get("txs") or [])[:int(limit)]:
                try:
                    ts    = float(t["time"])          # unix receive time
                    sat   = int(round(float(t["value"]) * 1e8))
                    txid  = str(t["txid"]).lower()
                    confs = int(t.get("confirmations") or 0)
                except (KeyError, TypeError, ValueError):
                    continue
                if sat <= 0 or (min_ts and ts < min_ts - 300):
                    continue
                out.append({"txid": txid, "sat": sat, "confs": confs,
                            "ts": ts})
            return {"ok": True, "txs": out}
    except (asyncio.TimeoutError, aiohttp.ClientError, KeyError,
            TypeError, ValueError):
        return {"ok": False, "txs": []}


async def scan_address(address: str, min_ts: float, limit: int = 15) -> dict:
    """Recent outputs paying `address`, newest first. Returns
    {"ok": bool, "txs": [{txid, sat, confs, ts}]} from the FIRST source that
    answers (BlockCypher → litecoinspace → SoChain); ok False only when every
    source failed (caller retries next tick — scanning never produces a
    negative verdict). `min_ts` (unix seconds, 300 s skew applied) filters out
    outputs received before the oldest open invoice so historical deposits
    can't be matched to new orders.
    """
    for fn in (_scan_blockcypher, _scan_litecoinspace, _scan_sochain):
        r = await fn(address, min_ts, limit)
        if r["ok"]:
            return r
    return {"ok": False, "txs": []}
