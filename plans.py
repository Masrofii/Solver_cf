"""plans.py -- subscription catalog + crypto invoices (Litecoin first choice).

An invoice lives 3600 s.  Every plan maps to a duration; the price is quoted in
USD and converted at invoice time.  Nothing here trusts an incoming webhook --
settlement only ever happens through ltc_verify against the chain.

Env (placeholders, never hardcoded):
    LTC_ADDRESS, BTC_ADDRESS, ETH_ADDRESS, USDT_TRC20_ADDRESS, TRX_ADDRESS,
    SOL_ADDRESS, XMR_ADDRESS, LTC_CONFIRMATIONS, INVOICE_TTL_SECONDS
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import time
from typing import Any, Dict, List, Optional

import keys

TTL = int(os.environ.get("INVOICE_TTL_SECONDS", "3600"))
CONFIRMATIONS = int(os.environ.get("LTC_CONFIRMATIONS", "1"))

PLANS: Dict[str, Dict[str, Any]] = {
    "vip_7": {"id": "vip_7", "label": "VIP · 7 days", "plan": "vip", "days": 7, "usd": 9},
    "vip_30": {"id": "vip_30", "label": "VIP · 30 days", "plan": "vip", "days": 30, "usd": 25},
    "vip_90": {"id": "vip_90", "label": "VIP · 90 days", "plan": "vip", "days": 90, "usd": 60},
    "pro_30": {"id": "pro_30", "label": "VIP Pro · 30 days", "plan": "vip_pro", "days": 30,
               "usd": 45},
}

# (code, env var, chain, confirmations) -- LTC is first on purpose
CURRENCIES: List[Dict[str, Any]] = [
    {"code": "LTC", "env": "LTC_ADDRESS", "chain": "litecoin", "conf": CONFIRMATIONS},
    {"code": "BTC", "env": "BTC_ADDRESS", "chain": "bitcoin", "conf": 1},
    {"code": "ETH", "env": "ETH_ADDRESS", "chain": "ethereum", "conf": 3},
    {"code": "USDT", "env": "USDT_TRC20_ADDRESS", "chain": "tron", "conf": 3},
    {"code": "TRX", "env": "TRX_ADDRESS", "chain": "tron", "conf": 3},
    {"code": "SOL", "env": "SOL_ADDRESS", "chain": "solana", "conf": 3},
    {"code": "XMR", "env": "XMR_ADDRESS", "chain": "monero", "conf": 2},
]

# usd per 1 coin; env override wins, then a static sanity table, else None
DEFAULT_RATES = {"LTC": 78.0, "BTC": 62000.0, "ETH": 2600.0, "USDT": 1.0, "TRX": 0.12,
                 "SOL": 140.0, "XMR": 150.0}

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    inv_id     TEXT PRIMARY KEY,
    uid        INTEGER NOT NULL,
    plan_id    TEXT    NOT NULL,
    currency   TEXT    NOT NULL,
    address    TEXT    NOT NULL,
    usd        REAL    NOT NULL,
    amount     REAL,
    status     TEXT    NOT NULL DEFAULT 'pending',
    txid       TEXT,
    created_at REAL    NOT NULL,
    expires_at REAL    NOT NULL,
    paid_at    REAL
);
CREATE INDEX IF NOT EXISTS idx_inv_uid ON invoices(uid, status);
"""


def _db() -> sqlite3.Connection:
    c = keys.db()
    c.executescript(SCHEMA)
    return c


def address_for(code: str) -> Optional[str]:
    for row in CURRENCIES:
        if row["code"] == code:
            return os.environ.get(row["env"]) or None
    return None


def available_currencies() -> List[Dict[str, Any]]:
    return [dict(r, address=address_for(r["code"])) for r in CURRENCIES]


def rate(code: str) -> Optional[float]:
    override = os.environ.get(f"{code}_RATE")
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    return DEFAULT_RATES.get(code)


def quote(code: str = "LTC") -> Optional[Dict[str, Any]]:
    r = rate(code)
    if not r:
        return None
    return {"code": code, "usd_per_unit": r,
            "conf": next((c["conf"] for c in CURRENCIES if c["code"] == code), 1)}


def creatable(cur: str = "LTC") -> bool:
    return bool(address_for(cur)) and rate(cur) is not None


def new_invoice(uid: int, plan_id: str = "vip_30", currency: str = "LTC",
                now: Optional[float] = None) -> Dict[str, Any]:
    plan = PLANS.get(plan_id)
    if plan is None:
        raise ValueError("unknown plan")
    addr = address_for(currency)
    if not addr:
        raise ValueError(f"{currency} address not configured")
    r = rate(currency)
    if not r:
        raise ValueError(f"{currency} rate unavailable")
    now = time.time() if now is None else now
    inv_id = "INV" + secrets.token_hex(5).upper()
    amount = round(plan["usd"] / r, 8)
    _db().execute(
        "INSERT INTO invoices(inv_id,uid,plan_id,currency,address,usd,amount,status,"
        "created_at,expires_at) VALUES(?,?,?,?,?,?,?,'pending',?,?)",
        (inv_id, uid, plan_id, currency, addr, plan["usd"], amount, now, now + TTL),
    )
    return get_invoice(inv_id)


def get_invoice(inv_id: str) -> Dict[str, Any]:
    row = _db().execute("SELECT * FROM invoices WHERE inv_id=?", (inv_id,)).fetchone()
    if row is None:
        return {}
    out = dict(row)
    if out["status"] == "pending" and out["expires_at"] < time.time():
        out["status"] = "expired"
    return out


def mark_paid(inv_id: str, txid: str = "") -> bool:
    cur = _db().execute(
        "UPDATE invoices SET status='paid', paid_at=?, txid=? WHERE inv_id=? AND status='pending'",
        (time.time(), txid, inv_id),
    )
    return cur.rowcount > 0


def settle(inv_id: str, txid: str = "") -> Dict[str, Any]:
    """Wallet-confirmed -> grant access.  Idempotent."""
    inv = get_invoice(inv_id)
    if not inv:
        return {"ok": False, "reason": "unknown invoice"}
    if inv["status"] == "paid":
        return {"ok": True, "reason": "already paid", "invoice": inv}
    if inv["status"] == "expired":
        return {"ok": False, "reason": "invoice expired", "invoice": inv}
    if not mark_paid(inv_id, txid):
        return {"ok": False, "reason": "race, not pending", "invoice": inv}
    plan = PLANS[inv["plan_id"]]
    grant = keys.grant(inv["uid"], plan["plan"], plan["days"], actor=None)
    return {"ok": True, "invoice": get_invoice(inv_id), "grant": grant}


def user_invoices(uid: int, limit: int = 10) -> List[Dict[str, Any]]:
    rows = _db().execute(
        "SELECT * FROM invoices WHERE uid=? ORDER BY created_at DESC LIMIT ?", (uid, limit)
    ).fetchall()
    return [dict(r) for r in rows]


def menu_rows() -> List[Dict[str, Any]]:
    return [
        {"id": p["id"], "label": p["label"], "usd": p["usd"], "days": p["days"]}
        for p in PLANS.values()
    ]
