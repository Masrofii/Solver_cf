"""ltc_verify.py -- Litecoin (and friends) on-chain verification.

Two halves:

  * address decoding   -- pure hashlib, no network, no deps
  * transaction lookup -- one read-only GET to BlockCypher when
    BLOCKCYPHER_TOKEN is set; without a token we say "cannot verify" instead of
    pretending.  Never trust a client-supplied "I paid".

This module never moves funds.  It only reads.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

TOKEN = os.environ.get("BLOCKCYPHER_TOKEN", "")
CONFIRMATIONS = int(os.environ.get("LTC_CONFIRMATIONS", "1"))
LTC_DUST = 0.00000546

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B58_INDEX = {c: i for i, c in enumerate(B58)}

# version byte -> (chain, kind)
VERSIONS = {
    0x30: ("litecoin", "p2pkh"),   # L...
    0x32: ("litecoin", "p2sh"),    # M...
    0x00: ("bitcoin", "p2pkh"),    # 1...
    0x05: ("bitcoin", "p2sh"),     # 3...
}


def _sha256(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        if ch not in B58_INDEX:
            raise ValueError("bad base58 character")
        n = n * 58 + B58_INDEX[ch]
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + raw


def decode_address(addr: str) -> Dict[str, Any]:
    """-> {ok, chain, kind, version, payload, reason}"""
    addr = (addr or "").strip()
    if not 26 <= len(addr) <= 36:
        return {"ok": False, "reason": "bad length"}
    try:
        raw = b58decode(addr)
    except ValueError as exc:
        return {"ok": False, "reason": str(exc)}
    if len(raw) != 25:
        return {"ok": False, "reason": "bad payload length"}
    body, checksum = raw[:-4], raw[-4:]
    if _sha256(_sha256(body))[:4] != checksum:
        return {"ok": False, "reason": "bad checksum"}
    version = body[0]
    chain, kind = VERSIONS.get(version, (None, None))
    if chain is None:
        if version == 0x05:
            chain, kind = "bitcoin", "p2sh"
        else:
            return {"ok": False, "reason": f"unsupported version 0x{version:02x}"}
    return {"ok": True, "chain": chain, "kind": kind, "version": version,
            "payload": body[1:].hex()}


def address_ok(addr: str, chain: str = "litecoin") -> bool:
    info = decode_address(addr)
    return bool(info.get("ok")) and info.get("chain") == chain


# --------------------------------------------------------------------------- #
# chain lookup
# --------------------------------------------------------------------------- #

CHAINS = {
    "litecoin": ("LTC", "https://api.blockcypher.com/v1/ltc/main"),
    "bitcoin": ("BTC", "https://api.blockcypher.com/v1/btc/main"),
    "ethereum": ("ETH", "https://api.blockcypher.com/v1/eth/main"),
    "dash": ("DASH", "https://api.blockcypher.com/v1/dash/main"),
    "doge": ("DOGE", "https://api.blockcypher.com/v1/doge/main"),
}


class VerifyUnavailable(RuntimeError):
    pass


def _get(url: str, timeout: float = 10.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "ulp-bot/1.0"}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read(200000).decode("utf-8", "ignore") or "{}")


def tx_url(chain: str, txid: str) -> str:
    if chain not in CHAINS:
        raise VerifyUnavailable(f"unsupported chain {chain}")
    base = CHAINS[chain][1]
    url = f"{base}/txs/{txid}"
    if TOKEN:
        url += f"?token={TOKEN}"
    return url


def fetch_tx(chain: str, txid: str, timeout: float = 10.0) -> Dict[str, Any]:
    if not TOKEN:
        raise VerifyUnavailable("BLOCKCYPHER_TOKEN not set")
    if not txid or len(txid) < 32:
        raise ValueError("bad txid")
    return _get(tx_url(chain, txid), timeout=timeout)


def check_payment(
    txid: str,
    address: str,
    amount: float,
    chain: str = "litecoin",
    required_conf: Optional[int] = None,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    """Does `txid` pay at least `amount` to `address` with enough confs?

    Returns {ok, status, confirmations, received, reason}.  status is one of
    confirmed / pending / wrong-amount / wrong-address / not-found / unavailable.
    """
    required_conf = CONFIRMATIONS if required_conf is None else required_conf
    try:
        tx = fetch_tx(chain, txid, timeout=timeout)
    except VerifyUnavailable as exc:
        return {"ok": False, "status": "unavailable", "confirmations": 0,
                "received": 0.0, "reason": str(exc)}
    except Exception as exc:
        return {"ok": False, "status": "not-found", "confirmations": 0,
                "received": 0.0, "reason": str(exc)[:120]}

    conf = int(tx.get("confirmations") or 0)
    total = 0.0
    matched = False
    for out in tx.get("outputs") or []:
        addrs = out.get("addresses") or []
        if address in addrs:
            matched = True
            total += int(out.get("value") or 0) / 1e8
    if not matched:
        return {"ok": False, "status": "wrong-address", "confirmations": conf,
                "received": 0.0, "reason": "tx does not pay this invoice address"}
    if total + 1e-12 < float(amount):
        return {"ok": False, "status": "wrong-amount", "confirmations": conf,
                "received": round(total, 8), "reason": f"needs {amount}"}
    if conf < required_conf:
        return {"ok": False, "status": "pending", "confirmations": conf,
                "received": round(total, 8),
                "reason": f"{conf}/{required_conf} confirmations"}
    return {"ok": True, "status": "confirmed", "confirmations": conf,
            "received": round(total, 8), "reason": f"{conf}/{required_conf} confirmations"}


def chain_health(chain: str = "litecoin", timeout: float = 8.0) -> Dict[str, Any]:
    base = CHAINS.get(chain, (None, None))[1]
    if not base:
        return {"ok": False, "reason": "unknown chain"}
    if not TOKEN:
        return {"ok": False, "reason": "verification disabled (no token)"}
    try:
        data = _get(base, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120]}
    return {"ok": True, "height": data.get("height"), "time": data.get("time")}
