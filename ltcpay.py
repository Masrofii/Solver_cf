"""ltcpay.py -- invoice -> chain check -> access grant, one place.

Flow:
    /buy  ->  plans.new_invoice(uid, plan, "LTC")
    user pays
    /status INVXXXX  (or an admin re-check)
        -> verify_loop(): poll until confirmed or TTL runs out
        -> plans.settle() -> keys.grant()

Nothing is granted on a screenshot, a text message, or a txid the user typed
without the chain agreeing.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

import ltc_verify
import plans


CHAIN_FOR = {"LTC": "litecoin", "BTC": "bitcoin", "ETH": "ethereum", "USDT": "tron",
             "TRX": "tron", "SOL": "solana", "XMR": "monero"}


def invoice_text(inv: Dict[str, Any]) -> str:
    if not inv:
        return "No such invoice."
    left = max(0, int(inv["expires_at"] - time.time()))
    plan = plans.PLANS.get(inv["plan_id"], {})
    lines = [
        f"Invoice {inv['inv_id']}",
        f"Plan: {plan.get('label', inv['plan_id'])}",
        f"Pay: {inv['amount']} {inv['currency']}",
        f"To: {inv['address']}",
        f"USD: ${inv['usd']}",
        f"Status: {inv['status']}",
        f"Expires in: {left // 60} min",
    ]
    if inv.get("txid"):
        lines.append(f"TX: {inv['txid']}")
    return "\n".join(lines)


def verify_once(inv_id: str, txid: Optional[str] = None,
                timeout: float = 10.0) -> Dict[str, Any]:
    inv = plans.get_invoice(inv_id)
    if not inv:
        return {"ok": False, "status": "unknown-invoice"}
    if inv["status"] == "paid":
        return {"ok": True, "status": "paid", "invoice": inv}
    if inv["status"] == "expired":
        return {"ok": False, "status": "expired", "invoice": inv}
    txid = txid or inv.get("txid")
    if not txid:
        return {"ok": False, "status": "awaiting-txid", "invoice": inv}
    chain = CHAIN_FOR.get(inv["currency"], "litecoin")
    check = ltc_verify.check_payment(txid, inv["address"], float(inv["amount"] or 0),
                                     chain=chain, timeout=timeout)
    if check["status"] == "confirmed":
        settled = plans.settle(inv_id, txid)
        return {"ok": bool(settled.get("ok")), "status": "paid", "chain": check,
                "settled": settled, "invoice": plans.get_invoice(inv_id)}
    if check["status"] in ("pending", "wrong-amount", "wrong-address", "not-found",
                           "unavailable"):
        return {"ok": False, "status": check["status"], "chain": check,
                "invoice": inv}
    return {"ok": False, "status": "unknown", "chain": check, "invoice": inv}


def verify_loop(inv_id: str, txid: Optional[str], attempts: int = 5,
                delay: float = 20.0) -> Dict[str, Any]:
    """Bounded polling -- never an infinite background promise."""
    last: Dict[str, Any] = {"ok": False, "status": "not-started"}
    for i in range(max(1, attempts)):
        last = verify_once(inv_id, txid)
        if last.get("ok") or last.get("status") in ("expired", "wrong-address"):
            return last
        if i + 1 < attempts:
            time.sleep(delay)
    return last


def attach_txid(inv_id: str, txid: str) -> Dict[str, Any]:
    inv = plans.get_invoice(inv_id)
    if not inv:
        return {"ok": False, "reason": "unknown invoice"}
    if inv["status"] != "pending":
        return {"ok": False, "reason": f"invoice is {inv['status']}"}
    db = plans._db()  # same connection the invoice lives on
    db.execute("UPDATE invoices SET txid=? WHERE inv_id=? AND status='pending'",
               ((txid or "").strip()[:128], inv_id))
    return {"ok": True, "invoice": plans.get_invoice(inv_id)}


def status_line(inv_id: str) -> str:
    inv = plans.get_invoice(inv_id)
    if not inv:
        return "No such invoice."
    if inv["status"] == "paid":
        return f"{inv_id}: paid, access granted."
    if inv["status"] == "expired":
        return f"{inv_id}: expired. Send /buy for a new one."
    return f"{inv_id}: {inv['status']}, waiting for {inv['amount']} {inv['currency']}."
