"""
Proxy pool: load, sort, pick, health-check, and continuously rotate from a
large stock file so a burnt exit never stalls the farm.

File formats accepted per line (see parse_proxy_line):
  type|host|port|user|pass
  user:pass@host:port
  host:port:user:pass
  host:port

Pool composition:
  1. proxy.file                 (curated live pool)
  2. proxy.fallback_files       (validated working pool)
  3. paths.extracted_proxies    (if include_extracted_in_pool)
  4. proxy.stock_files          (large stock; streamed + refilled on demand)
  5. proxy.warp.url             (optional last-resort SOCKS5 exit)

When the number of *available* (non-banned) proxies falls below
`proxy.min_pool_size`, banned exits are evicted and fresh exits are streamed
from the stock file up to `proxy.max_pool_size`. The farm keeps cutting.
"""
from __future__ import annotations

import asyncio
import pathlib
import random
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx
from loguru import logger

from gologin_farm.countries import normalize_country
from gologin_farm.premium_proxies import PremiumProxyScraper


@dataclass
class Proxy:
    type: str   # resi | dc | warp
    host: str
    port: str
    user: str
    password: str
    country: str = ""   # ISO code when the line was country-targeted
    base: str = ""      # A-shape base account this session was minted from

    @property
    def scheme(self) -> str:
        """Transport scheme Playwright/httpx should use for this exit."""
        return "socks5" if self.type in ("warp", "socks5") else "http"

    def url(self) -> str:
        if self.user and self.password:
            return f"{self.scheme}://{self.user}:{self.password}@{self.host}:{self.port}"
        return f"{self.scheme}://{self.host}:{self.port}"

    def label(self) -> str:
        if self.user:
            return f"{self.type}|{self.user}@{self.host}:{self.port}"
        return f"{self.type}|{self.host}:{self.port}"

    def formatted(self) -> str:
        if self.user and self.password:
            return f"{self.user}:{self.password}@{self.host}:{self.port}"
        return f"{self.host}:{self.port}"

    def playwright_dict(self) -> dict[str, str]:
        """Proxy object for Browser.new_context(proxy=...)."""
        cfg: dict[str, str] = {"server": f"{self.scheme}://{self.host}:{self.port}"}
        if self.user:
            cfg["username"] = self.user
        if self.password:
            cfg["password"] = self.password
        return cfg


_PREF_ORDER = {"resi": 0, "warp": 1, "dc": 2, "socks5": 2}

# floppydata A-shape username grammar:
#   <base>-type-residential-session-<sid>-country-<CC>
_A_SHAPE_RE = re.compile(r"^(?P<base>.*?)-type-residential", re.IGNORECASE)
_DEFAULT_COUNTRIES = [
    "US", "GB", "DE", "FR", "CA", "AU", "NL", "ES", "IT", "SE",
    "PL", "JP", "BR", "IN", "MX", "TR", "VN", "SG", "ZA", "IE",
    "AE", "SA", "QA", "KW", "BH", "OM",
]
# Public alias for other modules (panel, bot).
DEFAULT_COUNTRIES = _DEFAULT_COUNTRIES


def a_shape_base(user: str) -> str | None:
    """Return the raw floppydata account behind an A-shape username, or None."""
    m = _A_SHAPE_RE.match(user or "")
    if not m:
        return None
    base = m.group("base").strip()
    return base or None


_BASE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def valid_base_pair(base: str, password: str) -> bool:
    """Guard against junk lines (pipe proxy formats, comments) becoming bases."""
    if not base or not password:
        return False
    if len(base) < 4 or not _BASE_TOKEN_RE.match(base):
        return False
    if any(ch in password for ch in ":|@") or any(ch.isspace() for ch in password):
        return False
    return True


def read_base_accounts(paths: list[pathlib.Path]) -> list[tuple[str, str]]:
    """
    Read (base, password) pairs from base-store files (`base:password`) or from
    old full A-shape proxy lines. Deduplicated, order preserved.
    """
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for path in paths:
        if not path:
            continue
        p = pathlib.Path(path)
        if not p.exists():
            continue
        try:
            lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            continue
        for raw in lines:
            raw = raw.strip()
            if not raw or raw.startswith("#"):
                continue
            base = password = None
            if "@" in raw or raw.count(":") >= 3:
                proxy = parse_proxy_line(raw)
                if proxy and proxy.password:
                    base = a_shape_base(proxy.user)
                    if base is None and "floppydata" in proxy.host:
                        # Plain provider account line: user:pass@geo.floppydata.com
                        if valid_base_pair(proxy.user, proxy.password):
                            base = proxy.user
                    password = proxy.password
            else:
                sep = "|" if "|" in raw else ":"
                if sep in raw:
                    parts = raw.split(sep)
                    if len(parts) == 2:
                        base, password = parts[0].strip(), parts[1].strip()
            if base and password and valid_base_pair(base, password) and base not in seen:
                seen.add(base)
                out.append((base, password))
    return out


def a_shape_line(
    base: str,
    password: str,
    country: str,
    host: str = "geo.floppydata.com",
    port: str = "10080",
    session: str | None = None,
) -> str:
    """Mint a fresh country-locked sticky A-shape credential line."""
    sid = session or secrets.token_hex(6)
    user = f"{base}-type-residential-session-{sid}-country-{country.upper()}"
    return f"{host}:{port}:{user}:{password}"



def parse_proxy_line(raw: str) -> Proxy | None:
    """
    Parse a proxy line supporting formats:
    - type|host|port|user|pass
    - user:pass@host:port (and http://user:pass@host:port)
    - host:port:user:pass
    - host:port (unauthenticated)
    """
    # Strip a UTF-8 BOM as well as whitespace.  PowerShell's
    # `Set-Content -Encoding utf8` prepends one on Windows, and a BOM on the
    # first line used to turn ``resi|...`` into an unknown proxy type.
    raw = raw.strip().lstrip("\ufeff").strip()
    if not raw or raw.startswith("#"):
        return None

    # Format 1: type|host|port|user|pass
    if "|" in raw:
        parts = raw.split("|")
        if len(parts) == 5:
            ptype, host, port, user, pwd = parts
            return Proxy(
                type=ptype.strip().lower(),
                host=host.strip(),
                port=port.strip(),
                user=user.strip(),
                password=pwd.strip(),
            )

    cleaned = raw
    for scheme in ("http://", "https://", "socks5://", "socks4://"):
        if cleaned.startswith(scheme):
            cleaned = cleaned[len(scheme):]

    # Format 2: user:pass@host:port
    if "@" in cleaned:
        try:
            auth_part, host_part = cleaned.split("@", 1)
            user, pwd = auth_part.split(":", 1)
            host, port = host_part.split(":", 1)
            return Proxy(
                type="resi",
                host=host.strip(),
                port=port.strip(),
                user=user.strip(),
                password=pwd.strip(),
            )
        except Exception:
            return None

    # Format 3: host:port:user:pass
    if cleaned.count(":") == 3:
        try:
            host, port, user, pwd = cleaned.split(":")
            return Proxy(
                type="resi",
                host=host.strip(),
                port=port.strip(),
                user=user.strip(),
                password=pwd.strip(),
            )
        except Exception:
            return None

    # Format 4: host:port (unauthenticated / scraped)
    if cleaned.count(":") == 1:
        try:
            host, port = cleaned.split(":")
            if port.isdigit():
                return Proxy(
                    type="dc",
                    host=host.strip(),
                    port=port.strip(),
                    user="",
                    password="",
                )
        except Exception:
            return None

    return None


class ProxyPool:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg
        self._proxies: list[Proxy] = []
        self._bans: dict[str, float] = {}
        self._lock = threading.RLock()
        self._rr: dict[str, int] = {}

        proxy_cfg = cfg.get("proxy", {})
        self._min_pool = max(1, int(proxy_cfg.get("min_pool_size", 50)))
        self._max_pool = max(self._min_pool, int(proxy_cfg.get("max_pool_size", 2000)))

        # Country targeting via A-shape minting (floppydata session creds).
        a_cfg = proxy_cfg.get("a_shape") or {}
        raw_target = proxy_cfg.get("target_country")
        try:
            self._target_country = normalize_country(raw_target) or ""
        except ValueError:
            logger.warning(
                f"Invalid proxy.target_country={raw_target!r} — using random countries"
            )
            self._target_country = ""
        a_enabled_cfg = a_cfg.get("enabled")
        # Enabled by default when a country is requested or the flag is absent;
        # explicit `enabled: false` disables it entirely.
        self._a_enabled = (
            bool(a_enabled_cfg) if a_enabled_cfg is not None
            else bool(self._target_country)
        )
        self._a_host = str(a_cfg.get("host", "geo.floppydata.com"))
        self._a_port = str(a_cfg.get("port", "10080"))
        self._a_fallback_stock = bool(a_cfg.get("fallback_to_stock", False))
        self._a_countries = [
            str(c).strip().upper() for c in (a_cfg.get("countries") or [])
        ] or _DEFAULT_COUNTRIES
        self._a_bases: list[tuple[str, str]] = []
        self._a_cursor = 0
        self._a_minted = 0
        self._a_failures: dict[str, int] = {}
        self._a_dead: set[str] = set()
        storage_dir = cfg.get("paths", {}).get("storage_dir", "storage")
        self._a_store = pathlib.Path(
            a_cfg.get("store_file") or pathlib.Path(storage_dir) / "base_accounts.txt"
        )
        self._a_dead_store = pathlib.Path(
            a_cfg.get("dead_store_file") or pathlib.Path(storage_dir) / "dead_bases.txt"
        )
        self._a_live_store = pathlib.Path(
            a_cfg.get("live_store_file") or pathlib.Path(storage_dir) / "live_bases.txt"
        )
        self._a_live: set[str] = set()
        # A-shape line sources (files containing base accounts to mint from).
        self._a_sources: list[pathlib.Path] = []
        for raw in (a_cfg.get("sources") or []):
            self._a_sources.append(pathlib.Path(raw))
        if not self._a_sources:
            extracted = cfg.get("paths", {}).get("extracted_proxies_file")
            if extracted:
                self._a_sources.append(pathlib.Path(extracted))
            else:
                self._a_sources.append(pathlib.Path("storage/extracted_proxies.txt"))

        # Stock stream state (lazy).
        self._stock_paths: list[pathlib.Path] = [
            pathlib.Path(p) for p in (proxy_cfg.get("stock_files") or [])
        ]
        self._stock_lines: list[str] | None = None
        self._stock_cursor = 0
        self._seen: set[str] = set()

        # Verified low-risk exits (paid/collected provider lists).  This is the
        # preferred rotation; A-shape minting only tops the pool up when the
        # premium cache is empty or thin.
        self._premium = PremiumProxyScraper(cfg)
        self._premium_file = pathlib.Path(self._premium.output_file)
        self._premium_mtime = 0.0
        self._premium_loaded = 0
        self._premium_keys: set[str] = set()

        self._load()

    # ── loading ───────────────────────────────────────────────────────────
    def reload(self) -> None:
        """Thread-safe reload of proxies from configured files."""
        if self._a_enabled:
            with self._lock:
                # Keep the live rotation, just refresh the base-account list
                # and top up if the pool ran thin.
                self._load_a_bases_locked()
                self._refill_locked()
            return
        self._load()

    @staticmethod
    def _key(proxy: Proxy) -> str:
        return f"{proxy.type}|{proxy.host}|{proxy.port}|{proxy.user}|{proxy.password}"

    @staticmethod
    def _parse_file(fpath: pathlib.Path) -> list[Proxy]:
        entries: list[Proxy] = []
        for raw in fpath.read_text(encoding="utf-8").splitlines():
            proxy = parse_proxy_line(raw)
            if proxy is None:
                if raw.strip() and not raw.strip().startswith("#"):
                    logger.warning(f"Skipping malformed proxy line: {raw!r}")
                continue
            entries.append(proxy)
        return entries

    def _configured_warp(self) -> Proxy | None:
        warp = self._cfg.get("proxy", {}).get("warp") or {}
        if not warp.get("enabled"):
            return None
        url = str(warp.get("url", "")).strip()
        if not url:
            return None
        parsed = parse_proxy_line(url)
        if parsed is None:
            return None
        parsed.type = "warp"
        return parsed

    def _add_locked(self, proxy: Proxy) -> bool:
        key = self._key(proxy)
        if key in self._seen:
            return False
        self._seen.add(key)
        self._proxies.append(proxy)
        return True

    def _load_premium_locked(self, force: bool = False) -> int:
        """Stream verified low-risk premium exits into rotation."""
        if not self._premium.enabled or not self._premium_file.exists():
            return 0
        try:
            mtime = self._premium_file.stat().st_mtime
        except OSError:
            return 0
        if not force and mtime == self._premium_mtime:
            return 0
        try:
            lines = [
                raw.strip()
                for raw in self._premium_file.read_text(
                    encoding="utf-8-sig", errors="ignore"
                ).splitlines()
                if raw.strip() and not raw.startswith("#")
            ]
        except Exception as exc:
            logger.warning(f"Premium proxy file unreadable: {exc}")
            return 0
        added = 0
        keys: set[str] = set()
        for raw in lines:
            proxy = parse_proxy_line(raw)
            if proxy is None:
                continue
            # Verified non-hosting exits were tagged `resi` by the scraper;
            # tolerate plain `http|...` lines from manual drops.
            if proxy.type in ("http", "https"):
                proxy.type = "resi"
            keys.add(self._key(proxy))
            if self._add_locked(proxy):
                added += 1
        self._premium_mtime = mtime
        self._premium_loaded = len(lines)
        # Drop exits that vanished from the verified file (shut-down shims,
        # retired sessions) so a long-running pool stops handing them out.
        stale = self._premium_keys - keys
        if stale:
            before = len(self._proxies)
            self._proxies = [
                p for p in self._proxies if self._key(p) not in stale
            ]
            logger.info(
                f"Premium exits: removed {before - len(self._proxies)} stale entries"
            )
        self._premium_keys = keys
        if added:
            self._sort_locked()
            logger.info(
                f"Premium exits: +{added} loaded from {self._premium_file} "
                f"(available={len(self._available_locked())})"
            )
        return added

    def _load(self) -> None:
        with self._lock:
            if self._a_enabled:
                self._proxies = []
                self._bans.clear()
                self._seen.clear()
                premium_added = self._load_premium_locked(force=True)
                bases = self._load_a_bases_locked()
                if self._premium_available_locked() > 0 or self._premium.exclusive:
                    logger.info(
                        f"Premium pool active: {premium_added} verified exits "
                        f"(bases={len(bases)}) — A-shape minting paused"
                    )
                    return
                if not bases and premium_added == 0:
                    logger.error(
                        "A-shape base pool is empty "
                        f"(store {self._a_store}, sources "
                        f"{', '.join(str(s) for s in self._a_sources)}) — "
                        "falling back to the stock pool"
                    )
                    self._a_enabled = False
                else:
                    need = max(0, self._min_pool - len(self._proxies))
                    minted = self._mint_locked(need) if need else 0
                    logger.info(
                        f"A-shape pool: {len(self._proxies)} exits "
                        f"({minted} minted, {premium_added} premium) "
                        f"country={self._country_label()} "
                        f"from {len(self._a_bases)} base accounts "
                        f"(store {self._a_store})"
                    )
                    return

            proxy_cfg = self._cfg.get("proxy", {})
            primary = pathlib.Path(proxy_cfg.get("file", "storage/proxies.txt"))
            candidates: list[pathlib.Path] = [primary]

            for raw in proxy_cfg.get("fallback_files", []) or []:
                p = pathlib.Path(raw)
                if p not in candidates:
                    candidates.append(p)
            extracted = self._cfg.get("paths", {}).get("extracted_proxies_file")
            if extracted and proxy_cfg.get("include_extracted_in_pool", False):
                p = pathlib.Path(extracted)
                if p not in candidates:
                    candidates.append(p)
            if self._premium.enabled and self._premium_file.exists():
                if self._premium_file not in candidates:
                    candidates.append(self._premium_file)

            self._proxies = []
            self._bans.clear()
            self._seen.clear()
            sources: list[str] = []

            for fpath in candidates:
                if not fpath.exists():
                    continue
                parsed = self._parse_file(fpath)
                if not parsed:
                    logger.warning(f"Proxy file is empty: {fpath}")
                    continue
                added = 0
                for proxy in parsed:
                    if self._add_locked(proxy):
                        added += 1
                if added:
                    sources.append(f"{fpath}({added})")

            warp = self._configured_warp()
            if warp and self._add_locked(warp):
                sources.append(f"warp({warp.label()})")

            # Top up from the stock file so we never start thin.
            added_stock = self._refill_locked()

            if not self._proxies:
                logger.error(
                    "Loaded 0 proxies — no usable proxy file found "
                    f"(tried: {', '.join(str(c) for c in candidates)})"
                )
                return

            self._sort_locked()
            resi = sum(1 for p in self._proxies if p.type == "resi")
            dc = sum(1 for p in self._proxies if p.type == "dc")
            warp_n = sum(1 for p in self._proxies if p.type == "warp")
            logger.info(
                f"Loaded {len(self._proxies)} proxies "
                f"({resi} resi, {dc} dc, {warp_n} warp) "
                f"from {', '.join(sources)}"
                + (f" + stock({added_stock})" if added_stock else "")
            )

    def _ensure_stock_loaded(self) -> None:
        if self._stock_lines is not None:
            return
        lines: list[str] = []
        for path in self._stock_paths:
            if not path.exists():
                logger.warning(f"Stock file missing: {path}")
                continue
            try:
                with path.open("r", encoding="utf-8", errors="ignore") as fh:
                    lines.extend(fh.read().splitlines())
                logger.info(f"Loaded stock file {path} ({len(lines)} lines)")
            except Exception as exc:
                logger.warning(f"Stock file {path} unreadable: {exc}")
        self._stock_lines = lines

    # ── A-shape country minting ───────────────────────────────────────────
    @staticmethod
    def _bases_from_lines(lines: list[str]) -> list[tuple[str, str]]:
        """Collect (base, password) pairs from any A-shape credentials."""
        out: list[tuple[str, str]] = []
        for raw in lines:
            proxy = parse_proxy_line(raw)
            if proxy is None or not proxy.password:
                continue
            base = a_shape_base(proxy.user)
            if base is None and "floppydata" in proxy.host:
                # Plain provider account line (not an already-minted session).
                if valid_base_pair(proxy.user, proxy.password):
                    base = proxy.user
            if base is None:
                continue
            out.append((base, proxy.password))
        return out

    @staticmethod
    def _bases_from_store(lines: list[str]) -> list[tuple[str, str]]:
        """Read canonical base store lines: `base:password` or `base|password`."""
        out: list[tuple[str, str]] = []
        for raw in lines:
            raw = raw.strip()
            if not raw or raw.startswith("#"):
                continue
            if "@" in raw or raw.count(":") >= 3:
                # Tolerate full proxy lines written by older versions.
                out.extend(ProxyPool._bases_from_lines([raw]))
                continue
            sep = "|" if "|" in raw else ":"
            parts = raw.split(sep) if sep in raw else []
            if len(parts) != 2:
                continue
            base, password = parts[0].strip(), parts[1].strip()
            if valid_base_pair(base, password):
                out.append((base, password))
        return out

    def _load_dead_bases_locked(self) -> None:
        self._a_dead = set()
        if not self._a_dead_store.exists():
            return
        try:
            lines = self._a_dead_store.read_text(encoding="utf-8").splitlines()
        except Exception as exc:
            logger.warning(f"Dead-base store unreadable: {exc}")
            return
        for base, _ in self._bases_from_store(lines):
            self._a_dead.add(base)
        if self._a_dead:
            logger.info(f"Dead bases excluded: {len(self._a_dead)}")

    def _load_live_bases_locked(self) -> None:
        """Load the cache of base accounts that answered recently."""
        self._a_live = set()
        if not self._a_live_store.exists():
            return
        try:
            lines = self._a_live_store.read_text(encoding="utf-8").splitlines()
        except Exception as exc:
            logger.warning(f"Live-base store unreadable: {exc}")
            return
        for base, _ in self._bases_from_store(lines):
            if base not in self._a_dead:
                self._a_live.add(base)
        if self._a_live:
            logger.info(f"Live bases cached: {len(self._a_live)}")

    def mark_base_live(self, proxy: Proxy | None) -> None:
        """Record that this base account actually produced a working exit."""
        base = getattr(proxy, "base", "") if proxy else ""
        if not base:
            return
        with self._lock:
            if base in self._a_dead or base in self._a_live:
                return
            self._a_live.add(base)
            try:
                self._a_live_store.parent.mkdir(parents=True, exist_ok=True)
                with self._a_live_store.open("a", encoding="utf-8") as fh:
                    fh.write(f"{base}:{proxy.password}\n")
            except Exception as exc:
                logger.debug(f"Could not persist live base {base}: {exc}")

    async def warm_live_bases(
        self, target: int | None = None, concurrency: int = 30
    ) -> int:
        """Probe unclassified bases and cache the live ones before a batch.

        Most of the mined base stock is exhausted (the provider answers 402),
        so minting blindly wastes a signup attempt on every dead account. This
        runs bounded, parallel probes and makes refills draw from known-good
        accounts first.
        """
        if not self._a_enabled or not self._a_bases:
            return 0
        target = max(int(target or self._min_pool), 20)
        with self._lock:
            if len(self._a_live) >= target:
                return 0
            known = set(self._a_live) | self._a_dead
            candidates = [bp for bp in self._a_bases if bp[0] not in known]
        if not candidates:
            return 0
        random.shuffle(candidates)
        sample = candidates[: max(10, min(target - len(self._a_live), 120))]
        sem = asyncio.Semaphore(max(1, concurrency))

        async def _probe(pair: tuple[str, str]) -> Proxy | None:
            base, password = pair
            async with sem:
                country = self._next_country_locked()
                proxy = parse_proxy_line(
                    a_shape_line(
                        base, password, country,
                        host=self._a_host, port=self._a_port,
                    )
                )
                if proxy is None:
                    return None
                proxy.country = country
                proxy.base = base
                ok, detail = await self.probe_signup_api(proxy, timeout=8.0)
                if ok:
                    return proxy
                if "402" in detail:
                    with self._lock:
                        self._retire_base_locked(base)
                return None

        results = await asyncio.gather(
            *(_probe(p) for p in sample), return_exceptions=True
        )
        added = 0
        for res in results:
            if isinstance(res, Proxy):
                self.mark_base_live(res)
                added += 1
        logger.info(
            f"Base warm-up: {added}/{len(sample)} live "
            f"(cache={len(self._a_live)}, bases={len(self._a_bases)})"
        )
        return added

    async def refresh_premium(self, force: bool = False) -> dict[str, Any]:
        """Verify operator-supplied premium lists and fold survivors in.

        The scraper only returns exits that carried traffic, scored low risk,
        and (unless disabled) answered GoLogin's register endpoint.  Cached
        results are reused for `refresh_seconds`, so normal batches pay only
        for the first check.
        """
        if not self._premium.enabled:
            return {"enabled": False, "ready": 0, "added": 0}
        result = await self._premium.refresh(force=force)
        with self._lock:
            added = self._load_premium_locked(force=True)
            dropped = 0
            if self._premium_available_locked() > 0 or self._premium.exclusive:
                # Verified premium exits are authoritative: drop any A-shape
                # sessions minted during startup so they cannot be picked first.
                dropped = self._drop_a_shape_locked()
            if len(self._available_locked()) < self._min_pool:
                self._refill_locked()
        logger.info(
            f"Premium refresh: {result.ready} ready "
            f"(live={result.live}, low_risk={result.low_risk}, "
            f"checked={result.checked}), +{added} into rotation"
            + (f", dropped {dropped} A-shape" if dropped else "")
        )
        return {
            "enabled": True,
            "ready": result.ready,
            "live": result.live,
            "low_risk": result.low_risk,
            "checked": result.checked,
            "added": added,
        }

    def _persist_bases_locked(self, bases: list[tuple[str, str]]) -> int:
        """Append new bases to the canonical store (base:password per line)."""
        if not bases:
            return 0
        self._a_store.parent.mkdir(parents=True, exist_ok=True)
        with self._a_store.open("a", encoding="utf-8") as fh:
            for base, password in bases:
                fh.write(f"{base}:{password}\n")
        logger.info(f"Base store: +{len(bases)} accounts -> {self._a_store}")
        return len(bases)

    def _persist_dead_bases_locked(self, bases: list[tuple[str, str]]) -> None:
        if not bases:
            return
        self._a_dead_store.parent.mkdir(parents=True, exist_ok=True)
        with self._a_dead_store.open("a", encoding="utf-8") as fh:
            for base, password in bases:
                fh.write(f"{base}:{password}\n")

    def _load_a_bases_locked(self) -> list[tuple[str, str]]:
        """Load the base store, migrate old A-shape lines into it, dedupe."""
        self._load_dead_bases_locked()
        self._load_live_bases_locked()
        seen: set[str] = set()
        bases: list[tuple[str, str]] = []

        def add(batch: list[tuple[str, str]]) -> int:
            added = 0
            for base, password in batch:
                if not base or not password or base in seen or base in self._a_dead:
                    continue
                seen.add(base)
                bases.append((base, password))
                added += 1
            return added

        # 1) Canonical store first.
        if self._a_store.exists():
            try:
                stored = self._bases_from_store(
                    self._a_store.read_text(encoding="utf-8", errors="ignore").splitlines()
                )
                added = add(stored)
                logger.info(
                    f"A-shape bases: {added} loaded from store {self._a_store}"
                )
            except Exception as exc:
                logger.warning(f"Base store {self._a_store} unreadable: {exc}")

        # 2) Legacy/old A-shape lines get converted into the store.
        conversion_sources: list[pathlib.Path] = list(self._a_sources)
        legacy_file = self._cfg.get("proxy", {}).get("file")
        if legacy_file:
            p = pathlib.Path(legacy_file)
            if p not in conversion_sources:
                conversion_sources.append(p)
        for path in conversion_sources:
            if not path.exists():
                logger.warning(f"A-shape source missing: {path}")
                continue
            try:
                lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
            except Exception as exc:
                logger.warning(f"A-shape source {path} unreadable: {exc}")
                continue
            batch = self._bases_from_lines(lines)
            added = add(batch)
            if added:
                logger.info(f"A-shape bases: +{added} converted from {path}")

        # 3) Persist only bases that were not already stored.
        stored_set = {
            b for b, _ in self._bases_from_store(
                self._a_store.read_text(encoding="utf-8", errors="ignore").splitlines()
            )
        } if self._a_store.exists() else set()
        new_to_store = [(b, p) for b, p in bases if b not in stored_set]
        if new_to_store:
            self._persist_bases_locked(new_to_store)

        self._a_bases = bases
        # Keep the cursor across reloads; resetting it re-minted the same head
        # accounts every refill and burned their quota.
        self._a_cursor = self._a_cursor % max(1, len(bases)) if bases else 0
        return bases

    def _ingest_bases_locked(self, lines: list[str]) -> int:
        """Add new A-shape base accounts discovered from extracted proxies."""
        known = {base for base, _ in self._a_bases}
        added: list[tuple[str, str]] = []
        for base, password in self._bases_from_lines(lines):
            if base in known or base in self._a_dead:
                continue
            known.add(base)
            self._a_bases.append((base, password))
            added.append((base, password))
        if added:
            self._persist_bases_locked(added)
        return len(added)

    def _country_label(self) -> str:
        if self._target_country in ("", "RANDOM", "ANY", "ROTATE"):
            return "random"
        return self._target_country

    def _next_country_locked(self) -> str:
        if self._target_country in ("", "RANDOM", "ANY", "ROTATE"):
            return random.choice(self._a_countries)
        return self._target_country

    def _retire_base_locked(self, base: str) -> None:
        """Drop a repeatedly failing base account so it is never re-minted."""
        if base in self._a_dead:
            return
        self._a_dead.add(base)
        retired = [(b, p) for b, p in self._a_bases if b == base]
        self._a_bases = [(b, p) for b, p in self._a_bases if b != base]
        self._persist_dead_bases_locked(retired)
        logger.warning(f"Retired dead A-shape base {base} (remaining bases: {len(self._a_bases)})")

    def _note_base_failure_locked(self, base: str) -> None:
        if not base:
            return
        count = self._a_failures.get(base, 0) + 1
        self._a_failures[base] = count
        if count >= 3:
            self._retire_base_locked(base)

    def _mint_locked(self, n: int) -> int:
        """Mint up to n fresh country-locked exits from the base accounts."""
        if not self._a_bases or n <= 0:
            return 0
        added = 0
        attempts = 0
        # Draw from base accounts that already proved they answer. Falls back to
        # the full store while the live cache is still warming up.
        live_pairs = [bp for bp in self._a_bases if bp[0] in self._a_live]
        source = live_pairs or self._a_bases
        total = len(source)
        # Start at a random account every mint. Refills happen often, and a
        # fixed cursor reset on reload would keep hammering the same handful of
        # accounts until their quota runs out (HTTP 402).
        idx = random.randrange(total)
        max_attempts = max(n * 2, total * 2)
        while added < n and attempts < max_attempts:
            base, password = source[idx % total]
            idx += 1
            self._a_cursor = idx % total
            attempts += 1
            country = self._next_country_locked()
            line = a_shape_line(
                base, password, country,
                host=self._a_host, port=self._a_port,
            )
            proxy = parse_proxy_line(line)
            if proxy is None:
                continue
            proxy.country = country
            proxy.base = base
            if self._add_locked(proxy):
                added += 1
        if added:
            self._a_minted += added
            self._sort_locked()
        return added

    def _drop_a_shape_locked(self) -> int:
        """Remove minted A-shape sessions once a verified premium pool exists."""
        before = len(self._proxies)
        self._proxies = [p for p in self._proxies if not p.base]
        dropped = before - len(self._proxies)
        if dropped:
            logger.info(f"Dropped {dropped} A-shape exits in favour of premium pool")
        return dropped

    def _sort_locked(self) -> None:
        self._proxies.sort(key=lambda p: _PREF_ORDER.get(p.type, 3))

    def _refill_locked(self) -> int:
        """Evict cooling exits and stream/mint fresh ones."""
        # Evict banned exits so the active set stays healthy.
        if self._bans:
            before = len(self._proxies)
            # Premium exits are scarce and verified; keep them parked until
            # their cooldown expires instead of discarding them for the run.
            self._proxies = [
                p for p in self._proxies
                if self._key(p) not in self._bans
                or self._key(p) in self._premium_keys
            ]
            if before != len(self._proxies):
                logger.debug(
                    f"Evicted {before - len(self._proxies)} cooling proxies before refill"
                )

        if len(self._available_locked()) >= self._min_pool:
            return 0

        target = max(0, self._max_pool - len(self._proxies))
        if target == 0:
            return 0

        # Verified low-risk exits come first; A-shape/session stock is only a
        # top-up.  This keeps a burnt floppydata base from poisoning signups.
        premium_added = 0
        if self._premium.enabled:
            premium_added = self._load_premium_locked()
            target = max(0, self._max_pool - len(self._proxies))
            if target == 0:
                return premium_added
            # As long as verified premium exits are usable, never dilute the
            # rotation with expired floppydata/A-shape stock.
            if self._premium_available_locked() > 0:
                return premium_added
            # A non-empty verified premium file means the operator wants
            # premium-only rotation.  If every exit is cooling down, stop
            # rather than fall back to known-402 stock.
            if self._premium_loaded > 0 or self._premium.exclusive:
                logger.warning(
                    "Premium inventory is exhausted (all exits cooling down); "
                    "refusing A-shape fallback"
                )
                return 0

        if self._a_enabled:
            added = self._mint_locked(target)
            if added:
                logger.info(
                    f"A-shape refill: +{added} exits "
                    f"(premium+{premium_added}, active={len(self._proxies)}, "
                    f"available={len(self._available_locked())}, "
                    f"country={self._country_label()}, minted_total={self._a_minted})"
                )
                return added + premium_added
            if premium_added:
                return premium_added
            if not self._a_fallback_stock:
                logger.warning(
                    "A-shape refill produced nothing and fallback_to_stock is "
                    "false — pool stays thin"
                )
                return 0

        self._ensure_stock_loaded()
        if not self._stock_lines:
            return 0

        n = len(self._stock_lines)
        added = 0
        scanned = 0
        while added < target and scanned < n:
            raw = self._stock_lines[self._stock_cursor % n].strip()
            self._stock_cursor += 1
            scanned += 1
            if not raw or raw.startswith("#"):
                continue
            proxy = parse_proxy_line(raw)
            if proxy is None:
                continue
            if self._add_locked(proxy):
                added += 1

        if added:
            self._sort_locked()
            logger.info(
                f"Stock refill: +{added} exits "
                f"(active={len(self._proxies)}, available={len(self._available_locked())}, "
                f"cursor={self._stock_cursor}/{n})"
            )
        elif scanned >= n:
            logger.warning("Stock file exhausted — no fresh exits left to stream")
        return added

    # ── selection ─────────────────────────────────────────────────────────
    def _prune_bans_locked(self) -> None:
        now = time.time()
        if self._bans:
            self._bans = {k: until for k, until in self._bans.items() if until > now}

    def _available_locked(self) -> list[Proxy]:
        now = time.time()
        return [p for p in self._proxies if self._bans.get(self._key(p), 0) <= now]

    def _premium_available_locked(self) -> int:
        """Count verified premium exits that are not cooling down."""
        if not self._premium_keys:
            return 0
        now = time.time()
        return sum(
            1
            for p in self._proxies
            if self._key(p) in self._premium_keys
            and self._bans.get(self._key(p), 0) <= now
        )

    def pick(self, prefer_resi: bool = True) -> Proxy | None:
        """Round-robin picker; refills the pool whenever it runs thin."""
        with self._lock:
            self._prune_bans_locked()
            if len(self._available_locked()) < self._min_pool:
                self._refill_locked()
                self._prune_bans_locked()

            available = self._available_locked()
            if not available:
                logger.warning(
                    f"Proxy pool exhausted — {len(self._proxies)} proxies all cooling down"
                )
                return None

            if prefer_resi:
                order = ("resi", "warp", "dc", "socks5")
            else:
                order = ("resi", "warp", "dc", "socks5")

            for gtype in order:
                group = [p for p in available if p.type == gtype]
                if not group:
                    continue
                # Start at a random exit per process.  Otherwise every new
                # ``run.py batch`` process restarts at index 0 and burns the
                # same few premium IPs while the rest of the pool sits idle.
                idx = self._rr.get(gtype)
                if idx is None:
                    idx = random.randrange(len(group))
                idx %= len(group)
                self._rr[gtype] = (idx + 1) % len(group)
                return group[idx]

            # Unknown types — treat as direct/dc.
            idx = self._rr.get("other", 0) % len(available)
            self._rr["other"] = (idx + 1) % len(available)
            return available[idx]

    def retire_base(self, proxy: Proxy) -> None:
        """Permanently drop the A-shape account behind a proxy (e.g. HTTP 402)."""
        with self._lock:
            if proxy.base:
                self._retire_base_locked(proxy.base)
            self._proxies = [
                p for p in self._proxies
                if not (p.host == proxy.host and p.port == proxy.port and p.user == proxy.user and p.password == proxy.password)
            ]
            self._bans.pop(self._key(proxy), None)
            if len(self._available_locked()) < self._min_pool:
                self._refill_locked()

    def ban(self, proxy: Proxy, seconds: int = 1800, reason: str = "") -> None:
        """Temporarily remove a proxy from rotation (default 30 min)."""
        until = time.time() + max(1, int(seconds))
        with self._lock:
            self._bans[self._key(proxy)] = until
            logger.warning(
                f"Proxy {proxy.label()} cooling down for {seconds}s"
                + (f" ({reason})" if reason else "")
            )
            if proxy.base and any(
                marker in reason.lower()
                for marker in ("preflight", "auth", "407", "proxy")
            ):
                self._note_base_failure_locked(proxy.base)
            if proxy.base and "402" in reason:
                # Payment required = this account is out of quota for new
                # sessions. Retiring it immediately stops it from poisoning
                # every refill.
                self._retire_base_locked(proxy.base)
            # Immediately try to backfill so the next worker gets a fresh exit.
            if len(self._available_locked()) < self._min_pool:
                self._refill_locked()

    def remove(self, proxy: Proxy) -> None:
        """Remove a dead/exhausted proxy from memory so it won't be picked again."""
        with self._lock:
            self._proxies = [
                p for p in self._proxies
                if not (p.host == proxy.host and p.port == proxy.port and p.user == proxy.user and p.password == proxy.password)
            ]
            self._bans.pop(self._key(proxy), None)
            logger.info(f"Retired dead proxy {proxy.label()} (remaining: {len(self._proxies)})")
            # A minted session dying repeatedly points at the base account.
            if proxy.base:
                self._note_base_failure_locked(proxy.base)

    def ingest_lines(self, lines: list[str]) -> int:
        """Add freshly extracted proxies to the live rotation (A-shape aware)."""
        with self._lock:
            # A successful signup returns the account's floppydata trial
            # proxies.  Those bases are already exhausted (HTTP 402), and
            # minting them would put dead exits back in front of the verified
            # premium rotation.
            if self._premium.enabled and (
                self._premium_loaded > 0 or self._premium.exclusive
            ):
                logger.info(
                    "Skipping A-shape ingest: verified premium rotation is active"
                )
                return 0
            if self._a_enabled:
                new_bases = self._ingest_bases_locked(lines)
                added = self._mint_locked(max(len(lines), 1))
                if new_bases or added:
                    logger.info(
                        f"A-shape ingest: +{new_bases} base accounts, "
                        f"+{added} exits country={self._country_label()} "
                        f"(bases={len(self._a_bases)})"
                    )
                return added

            added = 0
            for raw in lines:
                proxy = parse_proxy_line(raw)
                if proxy and self._add_locked(proxy):
                    added += 1
            if added:
                self._sort_locked()
                logger.info(f"Ingested {added} extracted proxies into live rotation")
            return added

    def count(self) -> dict[str, int]:
        with self._lock:
            now = time.time()
            available = sum(
                1 for p in self._proxies
                if self._bans.get(self._key(p), 0) <= now
            )
            counts: dict[str, int] = {
                "resi": sum(1 for p in self._proxies if p.type == "resi"),
                "dc": sum(1 for p in self._proxies if p.type == "dc"),
                "warp": sum(1 for p in self._proxies if p.type == "warp"),
                "total": len(self._proxies),
                "available": available,
                "stock_cursor": self._stock_cursor,
                "stock_total": len(self._stock_lines or []),
                "a_shape_bases": len(self._a_bases),
                "a_shape_dead": len(self._a_dead),
                "a_shape_minted": self._a_minted,
                "premium_enabled": self._premium.enabled,
                "premium_loaded": self._premium_loaded,
                "premium_available": self._premium_available_locked(),
            }
            return counts

    def all_proxies(self) -> list[str]:
        with self._lock:
            return [p.label() for p in self._proxies]

    # ── base store introspection ──────────────────────────────────────────
    @property
    def base_store_path(self) -> str:
        return str(self._a_store)

    @property
    def country_target(self) -> str:
        return self._country_label() if self._a_enabled else "off"

    def base_stats(self) -> dict[str, Any]:
        with self._lock:
            countries = sorted({p.country for p in self._proxies if p.country})
            return {
                "store": str(self._a_store),
                "dead_store": str(self._a_dead_store),
                "bases": len(self._a_bases),
                "dead_bases": len(self._a_dead),
                "country_target": self.country_target,
                "countries_in_pool": countries,
                "minted": self._a_minted,
            }

    def proxies_snapshot(self) -> list[Proxy]:
        with self._lock:
            return list(self._proxies)

    def next_available_in(self) -> float:
        with self._lock:
            if not self._proxies:
                return 0.0
            now = time.time()
            ready = any(
                self._bans.get(self._key(p), 0) <= now for p in self._proxies
            )
            if ready or not self._bans:
                return 0.0
            return max(0.0, min(self._bans.values()) - now)

    def requeue_all_bans(self) -> None:
        with self._lock:
            self._bans.clear()

    # ── probes ────────────────────────────────────────────────────────────
    async def probe_signup_api(self, proxy: Proxy, timeout: float = 10.0) -> tuple[bool, str]:
        """
        Cheap readiness probe: POST an invalid (empty) payload to GoLogin's
        register endpoint. A 400 with CORS headers means the exit IP is usable;
        429/403/connection failures mean the proxy will fail signup.
        """
        url = "https://api.gologin.com/user?free-plan=true&registerAs=workspaces"
        headers = {
            "Origin": "https://app.gologin.com",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(proxy=proxy.url(), timeout=timeout) as client:
                resp = await client.post(url, headers=headers, content=b"{}")
                acao = resp.headers.get("access-control-allow-origin")
                if resp.status_code == 429:
                    return False, "HTTP 429 rate-limited"
                if resp.status_code == 403:
                    return False, "HTTP 403 blocked"
                if resp.status_code == 400 and acao:
                    self.mark_base_live(proxy)
                    return True, "ready"
                if resp.status_code < 500 and acao:
                    self.mark_base_live(proxy)
                    return True, f"HTTP {resp.status_code}"
                return False, f"HTTP {resp.status_code} (acao={bool(acao)})"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {str(exc)[:120]}"

    async def health_check(self, proxy: Proxy) -> bool:
        proxy_cfg = self._cfg.get("proxy", {})
        timeout = float(proxy_cfg.get("health_check_timeout", 10))
        url = proxy_cfg.get("health_check_url", "https://api.ipify.org?format=json")
        try:
            async with httpx.AsyncClient(proxy=proxy.url(), timeout=timeout) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                return True
        except Exception as exc:
            logger.debug(f"Health check failed for {proxy.label()}: {exc}")
            return False
