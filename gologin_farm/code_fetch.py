"""
OTP poller supporting multi-provider temp mail (temp-mail.io, tempmail.lol, guerrillamail, mail.tm, commandor).
Extracts 4-8 digit codes. Non-blocking async execution.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx
from loguru import logger

from gologin_farm.temp_mail import TempMailManager

# Matches: "Your code is 123456", "OTP: 7890", "PIN 4567", "Verification: 12345678"
_OTP_PATTERN = re.compile(
    r"(?:code|otp|pin|verification)[^\d]{0,10}(\d{4,8})",
    re.IGNORECASE,
)
_FALLBACK_PATTERN = re.compile(r"\b(\d{6})\b")


def _extract_otp(text: str) -> str | None:
    """Extract OTP from email body text."""
    m = _OTP_PATTERN.search(text)
    if m:
        return m.group(1)
    m = _FALLBACK_PATTERN.search(text)
    if m:
        return m.group(1)
    return None


class CodeFetcher:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg
        self._manager = TempMailManager(cfg)

        email_cfg = cfg.get("email", {})
        self._base = email_cfg.get("api_base", "").rstrip("/")
        self._key = email_cfg.get("api_key", "")
        self._timeout = email_cfg.get("otp_wait_timeout", 180)
        self._interval = email_cfg.get("otp_poll_interval", 5)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"}

    def _fetch_emails(self) -> list[dict]:
        """Legacy / direct commandor.my.id fetcher."""
        if not self._base or not self._key:
            return []
        try:
            resp = httpx.get(
                f"{self._base}/api/emails",
                params={"page": 1, "limit": 30},
                headers=self._headers(),
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else data.get("data", [])
        except Exception as exc:
            logger.warning(f"Email poll error: {exc}")
            return []

    def _get_email_bodies(self, address: str) -> list[str]:
        """Fetch email bodies from the provider assigned to this address, with commandor fallback."""
        # 1. Check TempMailManager registry
        bodies = self._manager.fetch_emails(address)
        if bodies:
            return bodies

        # 2. Check legacy / commandor poll
        commandor_mails = self._fetch_emails()
        for mail in commandor_mails:
            to_field = str(mail.get("to", ""))
            if address.lower() in to_field.lower():
                b = mail.get("body", "") or mail.get("text", "") or mail.get("html", "")
                bodies.append(str(b))
        return bodies

    async def wait_for_otp(self, address: str, timeout: int | None = None) -> str:
        """Poll until OTP arrives for address or timeout elapses. Returns OTP string."""
        deadline = timeout or self._timeout
        elapsed = 0
        while elapsed < deadline:
            bodies = await asyncio.to_thread(self._get_email_bodies, address)
            for body in bodies:
                code = _extract_otp(body)
                if code:
                    logger.info(f"OTP {code} found for {address}")
                    return code
            await asyncio.sleep(self._interval)
            elapsed += self._interval
        raise TimeoutError(f"OTP not received for {address} within {deadline}s")
