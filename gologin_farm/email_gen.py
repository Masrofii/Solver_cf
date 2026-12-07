"""
Email alias generator supporting multiple providers with fallback and rotation:
- auto / rotation: round-robin across temp-mail.io, tempmail.lol, guerrillamail, mail.tm
- commandor: private commandor.my.id alias API
Thread-safe for multi-worker concurrency.
"""
from __future__ import annotations

from typing import Any

import httpx
from loguru import logger

from gologin_farm.temp_mail import TempMailManager


class EmailGen:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg
        self._manager = TempMailManager(cfg)

        email_cfg = cfg.get("email", {})
        self._base = email_cfg.get("api_base", "").rstrip("/")
        self._key = email_cfg.get("api_key", "")
        self._domain = email_cfg.get("domain", "")
        self._alias_type = email_cfg.get("alias_type", "random")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}

    def _create_commandor(self, label: str = "farm") -> str:
        payload = {
            "domain": self._domain,
            "type": self._alias_type,
            "label": label,
        }
        resp = httpx.post(
            f"{self._base}/api/aliases",
            json=payload,
            headers=self._headers(),
            timeout=6,
        )
        resp.raise_for_status()
        data = resp.json()
        address = (
            data.get("address")
            or data.get("email")
            or (data.get("data") or {}).get("email")
        )
        if not address:
            raise ValueError(f"No address in response: {data}")
        logger.info(f"[commandor] Created alias: {address}")
        return address

    def create_alias(self, label: str = "farm") -> str:
        """
        Create and return a new burner email address.
        Uses fast rotation/auto by default, or commandor with automatic failover.
        """
        provider_mode = self._cfg.get("email", {}).get("provider", "auto").strip().lower()

        # Private commandor aliases are the default whenever an API base is
        # configured (auto/commandor). Other modes explicitly select the
        # rotating public temp-mail pool.
        if provider_mode in ("auto", "commandor") and self._base:
            try:
                return self._create_commandor(label)
            except Exception as exc:
                if provider_mode == "commandor":
                    raise
                logger.warning(
                    f"Primary commandor alias failed ({exc}) — falling back to fast temp mail pool..."
                )
                return self._manager.create_address(label)

        return self._manager.create_address(label)

    def mark_domain_rejected(self, address: str) -> None:
        """Propagate a GoLogin EMAIL_REJECTED verdict to the provider manager."""
        try:
            self._manager.mark_domain_rejected(address)
        except Exception as exc:
            logger.warning(f"Could not record rejected email domain: {exc}")

    def list_aliases(self) -> list[dict]:
        """Return all aliases for auditing."""
        try:
            resp = httpx.get(
                f"{self._base}/api/aliases",
                headers=self._headers(),
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else data.get("data", [])
        except Exception as exc:
            logger.error(f"list_aliases failed: {exc}")
            return []
