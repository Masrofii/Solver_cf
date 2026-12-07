"""
Retail Store & Customer Telegram Bot Engine (Neel Proxy Model)
--------------------------------------------------------------
Provides full retail customer functionality:
- 💰 Wallet (USD) & Balance tracking.
- 📊 Proxy Data (GB) balance & usage.
- 🎁 Daily Bonus (+10 MB data every 24h).
- 👥 Referral Program (Link, progress counter, rewards).
- 🌐 Create Proxy Generator (Rotating & Sticky, Country selector, SuperProxy/PC output).
- 🛒 Premium Proxy Data Store (Packs, Sunday discounts, loyalty bonus).
- 👤 Profile & usage history.
"""

from __future__ import annotations

import json
import os
import pathlib
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Optional

from loguru import logger
from gologin_farm.panel_service import (
    split_proxies,
    load_customers,
    save_customers,
    gateway_endpoints,
    _PANEL_LOCK,
)


def _retail_db_path(cfg: dict) -> pathlib.Path:
    s_dir = pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))
    s_dir.mkdir(parents=True, exist_ok=True)
    return s_dir / "retail_users.json"


def load_retail_users(cfg: dict) -> dict[str, Any]:
    path = _retail_db_path(cfg)
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"Error loading retail users: {e}")
        return {}


def save_retail_users(cfg: dict, users: dict[str, Any]) -> None:
    path = _retail_db_path(cfg)
    tmp_path = path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(users, f, indent=2, ensure_ascii=False)
    tmp_path.replace(path)


class RetailStoreService:
    def __init__(self, cfg: dict):
        self.cfg = cfg

    def get_or_create_user(
        self,
        telegram_id: int,
        username: str = "",
        first_name: str = "",
        referrer_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Fetch user or initialize fresh retail customer record."""
        users = load_retail_users(self.cfg)
        uid_str = str(telegram_id)
        now = datetime.now(timezone.utc).isoformat()

        if uid_str not in users:
            # Generate customer gateway package with starter 0.05 GB data
            gw_user = f"pgw_{secrets.token_hex(4)}"
            gw_pass = secrets.token_hex(6)
            cust_key = f"cust_tg_{telegram_id}_{secrets.token_hex(3)}"

            users[uid_str] = {
                "telegram_id": telegram_id,
                "username": username or f"user_{telegram_id}",
                "first_name": first_name or "Customer",
                "joined_at": now,
                "wallet_usd": 0.0,
                "total_data_gb": 0.05,  # 50 MB free trial starter
                "data_used_gb": 0.0,
                "customer_key": cust_key,
                "gateway_user": gw_user,
                "gateway_pass": gw_pass,
                "last_daily_bonus": 0,
                "referrals_count": 0,
                "referred_by": referrer_id if referrer_id and str(referrer_id) != uid_str else None,
                "referral_gb_earned": 0.0,
                "purchases": [
                    {
                        "plan": "Starter Trial",
                        "data_gb": 0.05,
                        "date": datetime.now(timezone.utc).strftime("%d %b %Y, %I:%M %p"),
                        "expires": "30 Days",
                    }
                ],
                "created_proxies": [],
            }

            # Credit referrer if valid
            if referrer_id and str(referrer_id) in users:
                ref_user = users[str(referrer_id)]
                ref_user["referrals_count"] = ref_user.get("referrals_count", 0) + 1
                # Every 5 referrals = +$0.155 wallet credit
                if ref_user["referrals_count"] % 5 == 0:
                    ref_user["wallet_usd"] = round(ref_user.get("wallet_usd", 0.0) + 0.155, 3)

            save_retail_users(self.cfg, users)

            # Ensure customer is registered in farm gateway customers.json
            self._sync_gateway_customer(users[uid_str])

        return users[uid_str]

    def _sync_gateway_customer(self, u: dict[str, Any]) -> None:
        """Register or update customer record in storage/customers.json so the Beast Gateway recognizes them."""
        with _PANEL_LOCK:
            customers = load_customers(self.cfg)
            cust_key = u["customer_key"]
            found = False
            data_mb = round(u.get("total_data_gb", 0.05) * 1024, 2)
            used_mb = round(u.get("data_used_gb", 0.0) * 1024, 2)

            for c in customers:
                if c.get("key") == cust_key:
                    c["bandwidth_limit_mb"] = data_mb
                    c["bandwidth_used_mb"] = used_mb
                    c["gateway_user"] = u["gateway_user"]
                    c["gateway_pass"] = u["gateway_pass"]
                    found = True
                    break

            if not found:
                customers.append({
                    "key": cust_key,
                    "name": f"TG-{u.get('username') or u['telegram_id']}",
                    "gateway_user": u["gateway_user"],
                    "gateway_pass": u["gateway_pass"],
                    "status": "active",
                    "bandwidth_limit_mb": data_mb,
                    "bandwidth_used_mb": used_mb,
                    "proxy_count": 5,
                    "proxies": [],  # dynamically backed by available pool & upstreams.db
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "expires_at": None,
                })
            save_customers(self.cfg, customers)

    def claim_daily_bonus(self, telegram_id: int) -> Tuple[bool, str, float]:
        """Claim daily bonus +10 MB (0.01 GB) once every 24 hours."""
        users = load_retail_users(self.cfg)
        uid_str = str(telegram_id)
        if uid_str not in users:
            return False, "User not found. Send /start first.", 0.0

        u = users[uid_str]
        now_ts = time.time()
        last_claimed = u.get("last_daily_bonus", 0)

        # 24h = 86400s
        if now_ts - last_claimed < 86400:
            remaining_sec = int(86400 - (now_ts - last_claimed))
            hours = remaining_sec // 3600
            mins = (remaining_sec % 3600) // 60
            return False, f"⏳ You have already claimed today's bonus!\nNext claim available in <b>{hours}h {mins}m</b>.", 0.0

        bonus_gb = 0.01
        u["total_data_gb"] = round(u.get("total_data_gb", 0.0) + bonus_gb, 3)
        u["last_daily_bonus"] = int(now_ts)
        u.setdefault("purchases", []).append({
            "plan": "Daily Bonus",
            "data_gb": bonus_gb,
            "date": datetime.now(timezone.utc).strftime("%d %b %Y, %I:%M %p"),
            "expires": "28 Days",
        })

        save_retail_users(self.cfg, users)
        self._sync_gateway_customer(u)

        return True, f"🎉 <b>Daily Bonus Claimed!</b>\n\n+10 MB has been added to your account.\nTotal data credited: <b>{u['total_data_gb']:.2f} GB</b>", bonus_gb

    def build_proxy_endpoint(
        self,
        telegram_id: int,
        proxy_type: str = "rotating",
        country: str = "ANY",
        session_id: str = "1",
        ttl_minutes: int = 30,
    ) -> dict[str, Any]:
        """Generate ready-to-use proxy configurations for the customer."""
        users = load_retail_users(self.cfg)
        uid_str = str(telegram_id)
        if uid_str not in users:
            return {}

        u = users[uid_str]
        gw_domain, http_port, socks_host, socks_port = gateway_endpoints(self.cfg)

        gw_user = u["gateway_user"]
        gw_pass = u["gateway_pass"]

        # Build Nexa username token suffix chain
        token_parts = [gw_user]
        if country and country.upper() != "ANY":
            token_parts.append(f"country-{country.upper()}")

        if proxy_type.lower() == "sticky":
            token_parts.append(f"session-{session_id or '1'}")
            token_parts.append(f"ttl-{ttl_minutes or 30}")
        else:
            token_parts.append("mode-rotating")

        final_user = "-".join(token_parts)

        return {
            "host": gw_domain,
            "socks_host": socks_host,
            "http_port": http_port,
            "socks_port": socks_port,
            "username": final_user,
            "password": gw_pass,
            "formatted_line": f"{gw_domain}:{http_port}:{final_user}:{gw_pass}",
            "http_url": f"http://{final_user}:{gw_pass}@{gw_domain}:{http_port}",
            "socks5_url": f"socks5://{final_user}:{gw_pass}@{socks_host}:{socks_port}",
            "curl_cmd": f"curl -x http://{final_user}:{gw_pass}@{gw_domain}:{http_port} https://api.ipify.org",
        }
