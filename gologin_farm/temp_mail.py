"""
Multi-provider temp mail engine with failover and round-robin rotation.
Supported & benchmarked providers:
- temp-mail.io      (Tested: ~700ms, rotating domains)
- tempmail.lol      (Tested: ~550ms, ultra-fast)
- guerrillamail     (Tested: ~640ms, highly reliable)
- mail.tm           (Tested: ~1100ms, full Hydra REST API)
- commandor.my.id   (Tested: private domain alias API)
"""
from __future__ import annotations

import json
import pathlib
import random
import secrets
import string
import threading
import time
from typing import Any

import httpx
from loguru import logger

_REGISTRY_LOCK = threading.RLock()
# Maps address.lower() -> (provider_name, session_dict)
_EMAIL_SESSIONS: dict[str, tuple[str, dict[str, Any]]] = {}


def register_email_session(
    address: str, provider_name: str, session: dict[str, Any]
) -> None:
    with _REGISTRY_LOCK:
        _EMAIL_SESSIONS[address.lower()] = (provider_name, session)


def get_email_session(address: str) -> tuple[str, dict[str, Any]] | None:
    with _REGISTRY_LOCK:
        return _EMAIL_SESSIONS.get(address.lower())


# ── Providers ─────────────────────────────────────────────────────────────────


class TempMailIoProvider:
    name = "temp-mail.io"

    def __init__(self) -> None:
        self._domains = [
            "tanpony.com",
            "ooynib.com",
            "lnovic.com",
            "olipii.com",
            "gmeenramy.com",
            "ruutukf.com",
        ]
        self._domain_idx = 0
        self._d_lock = threading.Lock()

    def create(self, label: str = "farm") -> tuple[str, dict[str, Any]]:
        with self._d_lock:
            chosen_domain = self._domains[self._domain_idx % len(self._domains)]
            self._domain_idx += 1

        payload: dict[str, Any] = {
            "min_name_length": 8,
            "max_name_length": 12,
            "domain": chosen_domain,
        }
        resp = httpx.post(
            "https://api.internal.temp-mail.io/api/v3/email/new",
            json=payload,
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        email = data["email"]
        return email, {"token": data.get("token")}

    def fetch_emails(self, address: str, session: dict[str, Any]) -> list[str]:
        resp = httpx.get(
            f"https://api.internal.temp-mail.io/api/v3/email/{address}/messages",
            timeout=10,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        bodies: list[str] = []
        if isinstance(data, list):
            for m in data:
                b = m.get("body_text") or m.get("body_html") or m.get("subject") or ""
                bodies.append(str(b))
        return bodies

    def probe(self) -> dict[str, Any]:
        t0 = time.time()
        try:
            addr, _ = self.create("probe")
            dur = time.time() - t0
            return {"name": self.name, "ok": True, "latency_ms": round(dur * 1000, 1), "sample": addr}
        except Exception as exc:
            return {"name": self.name, "ok": False, "error": str(exc)}


class TempMailLolProvider:
    name = "tempmail.lol"

    def create(self, label: str = "farm") -> tuple[str, dict[str, Any]]:
        resp = httpx.get("https://api.tempmail.lol/v2/inbox/create", timeout=10)
        resp.raise_for_status()
        data = resp.json()
        email = data["address"]
        token = data["token"]
        return email, {"token": token}

    def fetch_emails(self, address: str, session: dict[str, Any]) -> list[str]:
        token = session.get("token")
        if not token:
            return []
        resp = httpx.get(f"https://api.tempmail.lol/v2/inbox?token={token}", timeout=10)
        if resp.status_code != 200:
            return []
        data = resp.json()
        bodies: list[str] = []
        for m in data.get("emails", []):
            b = m.get("body") or m.get("html") or m.get("subject") or ""
            bodies.append(str(b))
        return bodies

    def probe(self) -> dict[str, Any]:
        t0 = time.time()
        try:
            addr, _ = self.create("probe")
            dur = time.time() - t0
            return {"name": self.name, "ok": True, "latency_ms": round(dur * 1000, 1), "sample": addr}
        except Exception as exc:
            return {"name": self.name, "ok": False, "error": str(exc)}


class GuerrillaMailProvider:
    name = "guerrillamail"

    def create(self, label: str = "farm") -> tuple[str, dict[str, Any]]:
        resp = httpx.get(
            "https://api.guerrillamail.com/ajax.php?f=get_email_address", timeout=10
        )
        resp.raise_for_status()
        data = resp.json()
        email = data["email_addr"]
        sid = data["sid_token"]
        return email, {"sid_token": sid}

    def fetch_emails(self, address: str, session: dict[str, Any]) -> list[str]:
        sid = session.get("sid_token")
        if not sid:
            return []
        resp = httpx.get(
            f"https://api.guerrillamail.com/ajax.php?f=check_email&seq=0&sid_token={sid}",
            timeout=10,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        bodies: list[str] = []
        for m in data.get("list", []):
            mail_id = m.get("mail_id")
            if mail_id:
                try:
                    f_resp = httpx.get(
                        f"https://api.guerrillamail.com/ajax.php?f=fetch_email&email_id={mail_id}&sid_token={sid}",
                        timeout=5,
                    )
                    if f_resp.status_code == 200:
                        fdata = f_resp.json()
                        bodies.append(str(fdata.get("mail_body", "")))
                        continue
                except Exception:
                    pass
            excerpt = m.get("mail_excerpt") or m.get("mail_subject") or ""
            bodies.append(str(excerpt))
        return bodies

    def probe(self) -> dict[str, Any]:
        t0 = time.time()
        try:
            addr, _ = self.create("probe")
            dur = time.time() - t0
            return {"name": self.name, "ok": True, "latency_ms": round(dur * 1000, 1), "sample": addr}
        except Exception as exc:
            return {"name": self.name, "ok": False, "error": str(exc)}


class MailTmProvider:
    name = "mail.tm"

    def create(self, label: str = "farm") -> tuple[str, dict[str, Any]]:
        d_resp = httpx.get("https://api.mail.tm/domains", timeout=10)
        d_resp.raise_for_status()
        domains = d_resp.json().get("hydra:member", [])
        if not domains:
            raise RuntimeError("No domains returned by mail.tm")
        domain = domains[0]["domain"]
        user = "farm" + "".join(random.choices(string.ascii_lowercase, k=8))
        email = f"{user}@{domain}"
        pwd = "FarmPassword123!"
        acc_resp = httpx.post(
            "https://api.mail.tm/accounts",
            json={"address": email, "password": pwd},
            timeout=10,
        )
        acc_resp.raise_for_status()
        tok_resp = httpx.post(
            "https://api.mail.tm/token",
            json={"address": email, "password": pwd},
            timeout=10,
        )
        tok_resp.raise_for_status()
        tok = tok_resp.json()["token"]
        return email, {"token": tok}

    def fetch_emails(self, address: str, session: dict[str, Any]) -> list[str]:
        token = session.get("token")
        if not token:
            return []
        headers = {"Authorization": f"Bearer {token}"}
        resp = httpx.get("https://api.mail.tm/messages", headers=headers, timeout=10)
        if resp.status_code != 200:
            return []
        data = resp.json()
        bodies: list[str] = []
        for m in data.get("hydra:member", []):
            mid = m.get("id")
            if mid:
                try:
                    f_resp = httpx.get(
                        f"https://api.mail.tm/messages/{mid}",
                        headers=headers,
                        timeout=5,
                    )
                    if f_resp.status_code == 200:
                        fdata = f_resp.json()
                        text = fdata.get("text") or fdata.get("intro") or ""
                        bodies.append(str(text))
                        continue
                except Exception:
                    pass
            bodies.append(str(m.get("intro") or m.get("subject") or ""))
        return bodies

    def probe(self) -> dict[str, Any]:
        t0 = time.time()
        try:
            addr, _ = self.create("probe")
            dur = time.time() - t0
            return {"name": self.name, "ok": True, "latency_ms": round(dur * 1000, 1), "sample": addr}
        except Exception as exc:
            return {"name": self.name, "ok": False, "error": str(exc)}


class ThrowawayMailProvider:
    name = "throwawaymail"

    def create(self, label: str = "farm") -> tuple[str, dict[str, Any]]:
        resp = httpx.post("https://throwawaymail.app/api/mailboxes", timeout=10)
        resp.raise_for_status()
        data = resp.json()
        address = data["address"]
        mb_id = data["mailbox_id"]
        return address, {"mailbox_id": mb_id}

    def fetch_emails(self, address: str, session: dict[str, Any]) -> list[str]:
        mb_id = session.get("mailbox_id")
        if not mb_id:
            return []
        resp = httpx.get(
            f"https://throwawaymail.app/api/mailboxes/{mb_id}/messages", timeout=10
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        bodies: list[str] = []
        if isinstance(data, list):
            for m in data:
                b = m.get("body_text") or m.get("body_html") or m.get("snippet") or m.get("subject") or ""
                bodies.append(str(b))
        return bodies

    def probe(self) -> dict[str, Any]:
        t0 = time.time()
        try:
            addr, _ = self.create("probe")
            dur = time.time() - t0
            return {"name": self.name, "ok": True, "latency_ms": round(dur * 1000, 1), "sample": addr}
        except Exception as exc:
            return {"name": self.name, "ok": False, "error": str(exc)}


class CommandorProvider:
    name = "commandor"

    def __init__(self, cfg: dict) -> None:
        email_cfg = cfg.get("email", {})
        self._base = email_cfg.get("api_base", "").rstrip("/")
        self._key = email_cfg.get("api_key", "")
        self._domain = email_cfg.get("domain", "")
        self._alias_type = email_cfg.get("alias_type", "random")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}

    def create(self, label: str = "farm") -> tuple[str, dict[str, Any]]:
        payload = {
            "domain": self._domain,
            "type": self._alias_type,
            "label": label,
        }
        resp = httpx.post(
            f"{self._base}/api/aliases",
            json=payload,
            headers=self._headers(),
            timeout=4,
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
        return address, {}

    def fetch_emails(self, address: str, session: dict[str, Any]) -> list[str]:
        try:
            resp = httpx.get(
                f"{self._base}/api/emails",
                params={"page": 1, "limit": 30},
                headers=self._headers(),
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            items = data if isinstance(data, list) else data.get("data", [])
            bodies: list[str] = []
            for mail in items:
                to_field = str(mail.get("to", ""))
                if address.lower() in to_field.lower():
                    b = mail.get("body", "") or mail.get("text", "") or mail.get("html", "")
                    bodies.append(str(b))
            return bodies
        except Exception as exc:
            logger.warning(f"Commandor email poll error: {exc}")
            return []

    def probe(self) -> dict[str, Any]:
        t0 = time.time()
        try:
            addr, _ = self.create("probe")
            dur = time.time() - t0
            return {"name": self.name, "ok": True, "latency_ms": round(dur * 1000, 1), "sample": addr}
        except Exception as exc:
            return {"name": self.name, "ok": False, "error": str(exc)}


class CommandorForwardProvider:
    """Real-domain aliases on commandor.my.id, delivered to a readable inbox.

    Cloudflare Email Routing sends ``*@commandor.my.id`` to a verified mail.tm
    mailbox (see ``email.forward``). GoLogin accepts the real domain, while the
    OTP is polled from the mailbox. The original recipient is recovered from
    the forwarded message headers so concurrent signups never steal each
    other's codes.
    """

    name = "commandor_forward"

    _FIRST = (
        "james", "mary", "robert", "patricia", "john", "jennifer", "michael",
        "linda", "david", "elizabeth", "william", "barbara", "richard",
        "susan", "joseph", "jessica", "thomas", "sarah", "charles", "karen",
    )
    _LAST = (
        "smith", "johnson", "williams", "brown", "jones", "garcia", "miller",
        "davis", "rodriguez", "martinez", "hernandez", "lopez", "wilson",
        "anderson", "thomas", "taylor", "moore", "jackson", "martin", "lee",
    )

    def __init__(self, cfg: dict[str, Any]) -> None:
        email_cfg = cfg.get("email", {}) or {}
        fwd = email_cfg.get("forward") or {}
        self._domain = str(fwd.get("domain") or "commandor.my.id")
        self._api = str(fwd.get("api_base") or "https://api.mail.tm").rstrip("/")
        self._inbox = str(fwd.get("inbox") or "")
        self._password = str(fwd.get("password") or "")
        self._jwt = ""
        self._raw_cache: dict[str, str] = {}
        self._lock = threading.RLock()

    def create(self, label: str = "farm") -> tuple[str, dict[str, Any]]:
        # A short random suffix keeps concurrent workers from issuing the same
        # alias. name.lastNN alone has only ~36k combinations, and a collision
        # reaches GoLogin as EMAIL_REJECTED (the address is already registered).
        local = (
            f"{random.choice(self._FIRST)}.{random.choice(self._LAST)}"
            f"{secrets.token_hex(4)}"
        )
        return f"{local}@{self._domain}", {}

    def _token_locked(self) -> str:
        if self._jwt:
            return self._jwt
        if not (self._inbox and self._password):
            raise ValueError("email.forward inbox/password not configured")
        resp = httpx.post(
            f"{self._api}/token",
            json={"address": self._inbox, "password": self._password},
            timeout=15,
        )
        resp.raise_for_status()
        self._jwt = resp.json()["token"]
        return self._jwt

    def _headers(self) -> dict[str, str]:
        with self._lock:
            return {"Authorization": f"Bearer {self._token_locked()}"}

    def _raw_message(self, message_id: str, headers: dict[str, str]) -> str:
        with self._lock:
            cached = self._raw_cache.get(message_id)
            if cached is not None:
                return cached
        resp = httpx.get(
            f"{self._api}/messages/{message_id}/download",
            headers=headers,
            timeout=20,
        )
        if resp.status_code == 401:
            with self._lock:
                self._jwt = ""
            raise PermissionError("mail.tm token expired")
        resp.raise_for_status()
        raw = resp.text
        with self._lock:
            if len(self._raw_cache) > 500:
                self._raw_cache.clear()
            self._raw_cache[message_id] = raw
        return raw

    def fetch_emails(self, address: str, session: dict[str, Any]) -> list[str]:
        target = str(address or "").strip().lower()
        if not target:
            return []
        headers = self._headers()
        try:
            resp = httpx.get(
                f"{self._api}/messages",
                params={"page": 1},
                headers=headers,
                timeout=15,
            )
            if resp.status_code == 401:
                with self._lock:
                    self._jwt = ""
                headers = self._headers()
                resp = httpx.get(
                    f"{self._api}/messages",
                    params={"page": 1},
                    headers=headers,
                    timeout=15,
                )
            resp.raise_for_status()
        except Exception as exc:
            logger.warning(f"[commandor_forward] inbox poll failed: {exc}")
            return []

        items = resp.json().get("hydra:member") or []
        bodies: list[str] = []
        for mail in items:
            mid = mail.get("id")
            if not mid:
                continue
            try:
                raw = self._raw_message(mid, headers)
            except Exception:
                continue
            head, _, payload = raw.partition("\n\n")
            # Forwarders keep the original recipient in To/Delivered-To/
            # X-Original-To (or a Received header). Also accept a body mention
            # so a rewritten To header cannot hide the message.
            if target not in head.lower() and target not in payload[:2000].lower():
                continue
            body = mail.get("text") or mail.get("intro") or ""
            bodies.append(str(body or payload))
        return bodies

    def probe(self) -> dict[str, Any]:
        t0 = time.time()
        try:
            addr, _ = self.create("probe")
            if not self._inbox:
                raise ValueError("email.forward inbox not configured")
            dur = time.time() - t0
            return {"name": self.name, "ok": True, "latency_ms": round(dur * 1000, 1), "sample": addr}
        except Exception as exc:
            return {"name": self.name, "ok": False, "error": str(exc)}


# ── Multi-Provider Manager ────────────────────────────────────────────────────


class TempMailManager:
    """
    Orchestrates email providers with round-robin rotation and automatic failover.
    Thread-safe for multi-worker concurrency.
    """

    # Providers that returned 429 / rate-limit are skipped for this long.
    _COOLDOWN_SECONDS = 600

    def __init__(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg
        self._lock = threading.RLock()
        self._rotation_idx = 0
        self._cooldown_until: dict[str, float] = {}
        self._rejected_domains: set[str] = set()

        email_cfg = cfg.get("email", {}) or {}
        storage_dir = pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))
        self._rejected_file = pathlib.Path(
            email_cfg.get("rejected_domains_file")
            or storage_dir / "rejected_email_domains.txt"
        )
        self._load_rejected_domains()

        # Real domains we control (catch-all aliases). A single rejected alias
        # on one of these is usually a duplicate/typo address, not a domain
        # block, so they are never added to the permanent hard-block store.
        forward_cfg = email_cfg.get("forward") or {}
        owned = {str(forward_cfg.get("domain") or "").strip().lower()}
        owned.discard("")
        self._owned_domains: set[str] = owned
        self._owned_rejections: dict[str, list[float]] = {}
        self._accounts_file = pathlib.Path(
            cfg.get("paths", {}).get("accounts_file")
            or storage_dir / "accounts.json"
        )

        # Build available provider registry
        self._providers: dict[str, Any] = {
            "commandor_forward": CommandorForwardProvider(cfg),
            "temp-mail.io": TempMailIoProvider(),
            "tempmail.lol": TempMailLolProvider(),
            "throwawaymail": ThrowawayMailProvider(),
            "guerrillamail": GuerrillaMailProvider(),
            "mail.tm": MailTmProvider(),
            "commandor": CommandorProvider(cfg),
        }

        # GoLogin now rejects every public disposable domain (throwawaymail,
        # guerrillamail, mail.tm/euploading, temp-mail.io and tempmail.lol are
        # all in storage/rejected_email_domains.txt). Real-domain aliases on
        # commandor.my.id are delivered through Cloudflare Email Routing to the
        # readable mailbox configured in email.forward, so that provider goes
        # first. The public providers stay as last-resort fallbacks.
        self._trusted_rotation = ["commandor_forward"]
        self._fast_rotation = self._trusted_rotation + [
            "throwawaymail",
            "guerrillamail",
            "mail.tm",
            "temp-mail.io",
            "tempmail.lol",
        ]

    def _load_rejected_domains(self) -> None:
        self._rejected_mtime = 0.0
        try:
            if not self._rejected_file.exists():
                return
            self._rejected_mtime = self._rejected_file.stat().st_mtime
            for line in self._rejected_file.read_text(encoding="utf-8").splitlines():
                domain = line.strip().lower()
                if domain and not domain.startswith("#"):
                    self._rejected_domains.add(domain)
            if self._rejected_domains:
                logger.info(
                    f"Email domains blocked by GoLogin: {len(self._rejected_domains)}"
                )
        except Exception as exc:
            logger.warning(f"Rejected-email-domain store unreadable: {exc}")

    def _refresh_rejected_domains_locked(self) -> None:
        """Pick up domains other processes (worker/master) blocked meanwhile."""
        try:
            mtime = self._rejected_file.stat().st_mtime
        except OSError:
            return
        if mtime <= self._rejected_mtime:
            return
        try:
            lines = self._rejected_file.read_text(encoding="utf-8").splitlines()
        except Exception:
            return
        self._rejected_mtime = mtime
        for line in lines:
            domain = line.strip().lower()
            if domain and not domain.startswith("#"):
                self._rejected_domains.add(domain)

    def _is_owned_domain(self, domain: str) -> bool:
        return any(
            domain == owned or domain.endswith("." + owned)
            for owned in self._owned_domains
        )

    def _address_already_registered(self, address: str) -> bool:
        """True when the farm already created an account with this address.

        GoLogin answers a repeated registration with the same EMAIL_REJECTED
        code as a disposable domain, so the address must be checked against the
        accounts store before blaming (and blacklisting) the domain.
        """
        try:
            if not self._accounts_file.exists():
                return False
            raw = json.loads(self._accounts_file.read_text(encoding="utf-8"))
        except Exception:
            return False
        rows = raw if isinstance(raw, list) else raw.get("accounts", [])
        target = address.strip().lower()
        return any(
            str(row.get("email") or "").strip().lower() == target
            for row in rows
            if isinstance(row, dict)
        )

    def mark_domain_rejected(self, address: str) -> None:
        """Learn from GoLogin refusing an address without over-blocking domains."""
        address = str(address or "").strip().lower()
        domain = address.rsplit("@", 1)[-1]
        if not domain:
            return

        if self._is_owned_domain(domain):
            # A domain we control cannot be swapped like a public burner. Treat
            # a single refusal as an address problem (duplicate, typo, or a
            # transient check) and only pause the provider if several fresh
            # aliases are refused in a row.
            if self._address_already_registered(address):
                logger.warning(
                    f"Address {address} is already registered — a duplicate, "
                    f"not a domain block; keeping {domain} usable"
                )
                return
            now = time.time()
            with self._lock:
                recent = [
                    ts for ts in self._owned_rejections.get(domain, [])
                    if now - ts < 900
                ]
                recent.append(now)
                self._owned_rejections[domain] = recent
            logger.warning(
                f"GoLogin rejected owned-domain alias {address} "
                f"({len(recent)}/3 in 15m) — keeping {domain} usable"
            )
            if len(recent) >= 3:
                entry = get_email_session(address)
                provider_name = entry[0] if entry else "commandor_forward"
                with self._lock:
                    self._owned_rejections[domain] = []
                self._cool(
                    provider_name,
                    f"{len(recent)} fresh aliases on {domain} were rejected",
                    seconds=900,
                )
            return

        # Public disposable domain: a single refusal has consistently meant the
        # whole domain is burnt, so keep the permanent block.
        with self._lock:
            if domain in self._rejected_domains:
                return
            self._rejected_domains.add(domain)
            try:
                self._rejected_file.parent.mkdir(parents=True, exist_ok=True)
                with self._rejected_file.open("a", encoding="utf-8") as fh:
                    fh.write(domain + "\n")
                self._rejected_mtime = self._rejected_file.stat().st_mtime
            except Exception as exc:
                logger.debug(f"Could not persist rejected domain {domain}: {exc}")
        logger.warning(
            f"GoLogin rejected email domain {domain} — it will be skipped from now on"
        )

    def _domain_blocked(self, address: str) -> bool:
        domain = str(address or "").rsplit("@", 1)[-1].strip().lower()
        with self._lock:
            self._refresh_rejected_domains_locked()
            if domain in self._rejected_domains:
                return True
        return False

    def _get_provider_mode(self) -> str:
        p = self._cfg.get("email", {}).get("provider", "auto").strip().lower()
        return p if p else "auto"

    def _is_cooling(self, name: str) -> bool:
        with self._lock:
            until = self._cooldown_until.get(name, 0.0)
            if until <= time.time():
                self._cooldown_until.pop(name, None)
                return False
            return True

    def _cool(self, name: str, reason: str, seconds: int | None = None) -> None:
        cooldown = self._COOLDOWN_SECONDS if seconds is None else seconds
        with self._lock:
            self._cooldown_until[name] = time.time() + cooldown
        logger.warning(
            f"Email provider [{name}] cooling down for {cooldown}s: {reason}"
        )

    @staticmethod
    def _is_rate_limit(exc: Exception) -> bool:
        text = str(exc)
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return status == 429 or "429" in text or "Too Many Requests" in text

    def create_address(self, label: str = "farm") -> str:
        """
        Create a new burner address.
        If mode is 'auto' or 'rotation', rotates across fast providers with automatic failover.
        If a specific provider is named, uses that provider with failover.
        """
        mode = self._get_provider_mode()

        if mode in ("auto", "rotation", "fast", "multi"):
            with self._lock:
                idx = self._rotation_idx
                self._rotation_idx = (self._rotation_idx + 1) % len(self._trusted_rotation)

            # Rotate between the domains GoLogin accepts. Everything else is a
            # fallback only used when the trusted providers are cooling down.
            trusted = self._trusted_rotation
            trusted_ready = [p for p in trusted if not self._is_cooling(p)]
            trusted_cooling = [p for p in trusted if self._is_cooling(p)]
            if trusted_ready:
                rotated = trusted_ready[idx % len(trusted_ready):] + trusted_ready[: idx % len(trusted_ready)]
                candidates = rotated + [
                    p for p in self._fast_rotation if p not in trusted
                ]
            else:
                candidates = trusted_cooling + [
                    p for p in self._fast_rotation if p not in trusted
                ]
        elif mode in self._providers:
            # Primary requested provider first, followed by fast backups
            candidates = [mode] + [p for p in self._fast_rotation if p != mode]
        else:
            candidates = self._fast_rotation[:]

        # Never waste an attempt on a provider that is cooling down.
        ready = [p for p in candidates if not self._is_cooling(p)]
        cooling = [p for p in candidates if self._is_cooling(p)]
        if cooling:
            logger.info(f"Skipping cooling email providers: {', '.join(cooling)}")
        if not ready:
            raise RuntimeError(
                f"All email providers are cooling down: {', '.join(cooling)}"
            )

        last_exc: Exception | None = None
        for p_name in ready:
            provider = self._providers.get(p_name)
            if not provider:
                continue
            try:
                # A provider can hand out several domains. If GoLogin already
                # refused one, ask again instead of burning a signup attempt.
                addr = ""
                session: dict[str, Any] = {}
                for _ in range(3):
                    addr, session = provider.create(label)
                    if not self._domain_blocked(addr):
                        break
                    logger.info(
                        f"[{p_name}] Skipping domain GoLogin rejected: {addr}"
                    )
                else:
                    logger.warning(
                        f"[{p_name}] only returned rejected domains — cooling it down"
                    )
                    self._cool(p_name, "all generated domains are rejected by GoLogin")
                    continue
                register_email_session(addr, p_name, session)
                logger.info(f"[{p_name}] Generated burner email: {addr}")
                return addr
            except Exception as exc:
                last_exc = exc
                if self._is_rate_limit(exc):
                    self._cool(p_name, str(exc)[:160])
                else:
                    logger.warning(f"Email provider [{p_name}] failed: {exc} — trying next...")

        raise RuntimeError(f"All email providers failed! Last error: {last_exc}")

    def fetch_emails(self, address: str) -> list[str]:
        """
        Fetch incoming emails for the address by looking up its creating provider.
        Thread-safe.
        """
        lookup = get_email_session(address)
        if lookup:
            p_name, session = lookup
            provider = self._providers.get(p_name)
            if provider:
                try:
                    return provider.fetch_emails(address, session)
                except Exception as exc:
                    logger.warning(f"Error fetching emails from [{p_name}] for {address}: {exc}")

        # Fallback probe if session wasn't found or failed
        for p_name in ["commandor_forward", "temp-mail.io", "commandor"]:
            provider = self._providers.get(p_name)
            if provider:
                try:
                    res = provider.fetch_emails(address, {})
                    if res:
                        return res
                except Exception:
                    pass
        return []

    def probe_all(self) -> list[dict[str, Any]]:
        """Probe all email providers and return their latency/status."""
        results = []
        for name, provider in self._providers.items():
            try:
                results.append(provider.probe())
            except Exception as exc:
                results.append({"name": name, "ok": False, "error": str(exc)})
        return results
