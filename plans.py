"""Subscription plan catalogue + payment settings for the ULP bot."""

import json
import os

# code → {label, days, price in USD}
PLANS = {
    "3d":  {"label": "3 Days",  "days": 3,  "price": 1},
    "7d":  {"label": "1 Week",  "days": 7,  "price": 3},
    "14d": {"label": "14 Days", "days": 14, "price": 5},
}

PAY_ASSET = "LTC"

# ── Crypto addresses ──────────────────────────────────────────────────────────
# Default addresses — overridden at runtime via /admin → Change Addresses,
# which persists to ADDR_CONFIG_PATH so changes survive restarts.

ADDR_CONFIG_PATH = os.environ.get(
    "ADDR_CONFIG_PATH",
    os.path.join(os.path.dirname(__file__), "addr_config.json"),
)

_DEFAULT_ADDRS = {
    "LTC":  os.environ.get("LTC_ADDRESS",  "ltc1q03rd3dgu9ejnr723ypwafszg4tnms3jft500lx"),
    "BTC":  os.environ.get("BTC_ADDRESS",  ""),
    "ETH":  os.environ.get("ETH_ADDRESS",  ""),
    "USDT": os.environ.get("USDT_ADDRESS", ""),
    "TRX":  os.environ.get("TRX_ADDRESS",  ""),
    "SOL":  os.environ.get("SOL_ADDRESS",  ""),
    "XMR":  os.environ.get("XMR_ADDRESS",  ""),
}


def _load_addrs() -> dict:
    try:
        if os.path.exists(ADDR_CONFIG_PATH):
            with open(ADDR_CONFIG_PATH) as f:
                saved = json.load(f)
            merged = dict(_DEFAULT_ADDRS)
            merged.update(saved)
            return merged
    except Exception:
        pass
    return dict(_DEFAULT_ADDRS)


def _save_addrs(addrs: dict):
    try:
        with open(ADDR_CONFIG_PATH, "w") as f:
            json.dump(addrs, f, indent=2)
    except Exception:
        pass


def get_address(coin: str) -> str:
    return _load_addrs().get(coin.upper(), "")


def set_address(coin: str, addr: str):
    addrs = _load_addrs()
    addrs[coin.upper()] = addr.strip()
    _save_addrs(addrs)


def all_addresses() -> dict:
    return _load_addrs()


# Primary LTC address (used by ltcpay.py)
def _ltc_address() -> str:
    return get_address("LTC") or _DEFAULT_ADDRS["LTC"]

# Make LTC_ADDRESS a property-like string — evaluated fresh each access
class _LTCProxy(str):
    def __new__(cls):
        return str.__new__(cls, _ltc_address())

LTC_ADDRESS = _ltc_address()  # used at module load; call _ltc_address() at runtime

# Confirmations required before VIP is granted (1 = safe vs. double-spend).
LTC_CONFIRMATIONS = int(os.environ.get("LTC_CONFIRMATIONS", "1"))

# How long a quoted invoice (and its locked LTC price) stays valid.
INVOICE_TTL_SECONDS = int(os.environ.get("INVOICE_TTL_SECONDS", "3600"))

SUPPORTED_COINS = ["LTC", "BTC", "ETH", "USDT", "TRX", "SOL", "XMR"]


def plan(code: str):
    return PLANS.get(code)
