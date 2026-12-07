"""
Panel Service: Inventory management, proxy splitting, customer allocation, and usage tracking.
Ensures split proxies are permanently marked as allocated and never shown in the available pool again.
Thread-safe with atomic JSON persistence.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import random
import re
import secrets
import time
import socket
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from loguru import logger

from gologin_farm.countries import is_valid_country, normalize_country
from gologin_farm.proxy_pool import (
    DEFAULT_COUNTRIES,
    a_shape_line,
    parse_proxy_line,
    read_base_accounts,
)
from gologin_farm.storage import load_extracted_proxies

_PANEL_LOCK = threading.RLock()

_HEALTH_CACHE: dict[str, Any] = {}
_HEALTH_CACHE_TIME: float = 0.0
_LAST_SYNC_TIME: float = 0.0
_SYNC_SIGNATURES: dict[str, tuple[float, int, float]] = {}



def _inv_path(cfg: dict) -> pathlib.Path:
    p = cfg.get("paths", {}).get("inventory_file")
    if p:
        return pathlib.Path(p)
    s_dir = pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))
    return s_dir / "inventory.json"


def _cust_path(cfg: dict) -> pathlib.Path:
    p = cfg.get("paths", {}).get("customers_file")
    if p:
        return pathlib.Path(p)
    s_dir = pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))
    return s_dir / "customers.json"


def _atomic_save(path: pathlib.Path, data: Any) -> None:
    import json
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def load_inventory(cfg: dict) -> list[dict[str, Any]]:
    import json
    with _PANEL_LOCK:
        p = _inv_path(cfg)
        if not p.exists():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception as exc:
            logger.warning(f"Error loading inventory.json: {exc}")
            return []


def save_inventory(cfg: dict, inv: list[dict[str, Any]]) -> None:
    with _PANEL_LOCK:
        _atomic_save(_inv_path(cfg), inv)


def load_customers(cfg: dict) -> list[dict[str, Any]]:
    import json
    with _PANEL_LOCK:
        p = _cust_path(cfg)
        if not p.exists():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception as exc:
            logger.warning(f"Error loading customers.json: {exc}")
            return []


def save_customers(cfg: dict, cust: list[dict[str, Any]]) -> None:
    with _PANEL_LOCK:
        _atomic_save(_cust_path(cfg), cust)


def gateway_endpoints(cfg: dict) -> tuple[str, int, str, int]:
    """Public address customers should dial for the proxy gateway.

    Returns ``(http_host, http_port, socks_host, socks_port)``. Behind a PaaS
    the public port differs from the bind port, and Railway publishes each TCP
    proxy on its own edge host, so the SOCKS host can differ from the HTTP one;
    ``gateway.public_socks_host`` covers that.
    """
    gw = cfg.get("gateway", {}) or {}
    host = str(gw.get("public_host") or gw.get("domain") or "proxy.commandor.my.id")
    port = int(gw.get("public_port") or gw.get("port", 10000))
    socks_host = str(gw.get("public_socks_host") or host)
    socks_port = int(gw.get("public_socks_port") or gw.get("socks_port", 1080))
    return host, port, socks_host, socks_port


def sync_inventory_from_extracted(cfg: dict) -> int:
    """
    Sync newly extracted proxies from storage/extracted_proxies.txt into inventory.
    Throttled to run at most once every 60 seconds to keep the web panel instant.
    """
    global _LAST_SYNC_TIME
    now_ts = time.time()

    # Throttle only while the extracted file is unchanged. Appending new
    # proxies (or a different storage dir in tests) must sync immediately.
    extracted_path = pathlib.Path(
        cfg.get("paths", {}).get("extracted_proxies_file", "storage/extracted_proxies.txt")
    )
    try:
        stat = extracted_path.stat()
        signature = (stat.st_mtime, stat.st_size)
    except OSError:
        signature = (0.0, 0)
    sync_key = str(extracted_path.resolve())
    previous = _SYNC_SIGNATURES.get(sync_key)
    if previous and previous[:2] == signature:
        # Nothing was appended since the last sync: the inventory already
        # contains every line. Re-parsing 20 MB of JSON every 60 s behind an
        # unchanged file was starving the event loop.
        return 0
    _SYNC_SIGNATURES[sync_key] = (signature[0], signature[1], now_ts)
    _LAST_SYNC_TIME = now_ts

    with _PANEL_LOCK:
        inv = load_inventory(cfg)
        existing_lines = {item["line"] for item in inv if "line" in item}
        extracted_lines = load_extracted_proxies(cfg)

        # Lookup country from accounts.json details if available
        user_country_map: dict[str, str] = {}
        try:
            from gologin_farm.storage import load_accounts
            accounts = load_accounts(cfg)
            for acc in accounts:
                for d in acc.get("extracted_proxies_details", []):
                    u = d.get("user")
                    c = d.get("country")
                    if u and c:
                        user_country_map[u] = c.upper()
        except Exception:
            pass

        new_count = 0
        now = datetime.now(timezone.utc).isoformat()
        for raw in extracted_lines:
            raw = raw.strip()
            if not raw or raw in existing_lines:
                continue
            parsed = parse_proxy_line(raw)
            if not parsed:
                continue

            detected_country = user_country_map.get(parsed.user) or getattr(parsed, "country", None) or "US"

            inv.append({
                "id": f"px_{secrets.token_hex(6)}",
                "line": parsed.formatted(),
                "pipe_line": f"{parsed.type}|{parsed.host}|{parsed.port}|{parsed.user}|{parsed.password}",
                "type": parsed.type,
                "host": parsed.host,
                "port": parsed.port,
                "user": parsed.user,
                "password": parsed.password,
                "country": detected_country,
                "status": "available",  # 'available' or 'allocated'
                "allocated_to": None,
                "allocated_at": None,
                "first_seen": now,
            })
            existing_lines.add(parsed.formatted())
            new_count += 1

        if new_count > 0:
            save_inventory(cfg, inv)
            logger.info(f"Inventory synced with {new_count} new available proxies")

        return new_count


def purge_invalid_inventory(cfg: dict) -> int:
    """Drop minted inventory rows whose country is not a real ISO code.

    Older builds accepted free-form tokens (``/extractgb 20 DU`` minted 1,440
    rows for a country that does not exist). Those rows can never verify, so
    they are removed once at startup instead of being re-tested forever.
    """
    with _PANEL_LOCK:
        inv = load_inventory(cfg)
        if not inv:
            return 0
        keep: list[dict[str, Any]] = []
        removed = 0
        for item in inv:
            cc = str(item.get("country") or "").strip().upper()
            junk = (
                item.get("minted")
                and item.get("status") in ("available", "dead")
                and cc
                and not is_valid_country(cc)
            )
            if junk:
                removed += 1
                continue
            keep.append(item)
        if removed:
            save_inventory(cfg, keep)
            logger.warning(
                f"Purged {removed} inventory rows minted for invalid country codes"
            )
        return removed


def mark_base_accounts_live(cfg: dict, pairs: set[tuple[str, str]]) -> int:
    """Cache bases that just produced a working exit, skipping retired ones."""
    pairs = {(b.strip(), p.strip()) for b, p in pairs if b and p}
    if not pairs:
        return 0
    dead_path = _a_shape_store(cfg, "dead_store_file", "dead_bases.txt")
    live_path = _a_shape_store(cfg, "live_store_file", "live_bases.txt")
    with _PANEL_LOCK:
        dead_bases = {b for b, _ in _read_base_file(dead_path)}
        existing = {b for b, _ in _read_base_file(live_path)}
        new = sorted(
            pair for pair in pairs
            if pair[0] not in dead_bases and pair[0] not in existing
        )
        if not new:
            return 0
        try:
            live_path.parent.mkdir(parents=True, exist_ok=True)
            with live_path.open("a", encoding="utf-8") as fh:
                for base, password in new:
                    fh.write(f"{base}:{password}\n")
        except Exception as exc:
            logger.warning(f"Live-base store append failed: {exc}")
            return 0
    logger.info(f"Cached {len(new)} working base accounts for future mints")
    return len(new)


def retire_base_accounts(
    cfg: dict, pairs: set[tuple[str, str]]
) -> int:
    """Permanently retire base accounts that answered 402/407.

    Extraction used to mark only the inventory row dead, leaving the exhausted
    base in ``live_bases.txt``. Every later mint then preferred it again, so a
    200-proxy extraction could burn six full rounds on the same dead accounts.
    """
    pairs = {(b.strip(), p.strip()) for b, p in pairs if b and p}
    if not pairs:
        return 0
    bases = {b for b, _ in pairs}
    dead_path = _a_shape_store(cfg, "dead_store_file", "dead_bases.txt")
    live_path = _a_shape_store(cfg, "live_store_file", "live_bases.txt")
    with _PANEL_LOCK:
        # Drop them from the preferred-live cache.
        if live_path.exists():
            try:
                lines = live_path.read_text(encoding="utf-8").splitlines()
                keep = [
                    ln for ln in lines
                    if ln.split(":", 1)[0].strip() not in bases
                ]
                if len(keep) != len(lines):
                    live_path.write_text(
                        "\n".join(keep) + ("\n" if keep else ""),
                        encoding="utf-8",
                    )
            except Exception as exc:
                logger.warning(f"Live-base store update failed: {exc}")
        # Add them to the dead store (base:password, the canonical format).
        existing = {b for b, _ in _read_base_file(dead_path)}
        new = sorted(pair for pair in pairs if pair[0] not in existing)
        if new:
            try:
                dead_path.parent.mkdir(parents=True, exist_ok=True)
                with dead_path.open("a", encoding="utf-8") as fh:
                    for base, password in new:
                        fh.write(f"{base}:{password}\n")
            except Exception as exc:
                logger.warning(f"Dead-base store append failed: {exc}")
                return 0
    if new:
        logger.warning(
            f"Retired {len(new)} exhausted base accounts (HTTP 402/407) — "
            f"future mints will draw fresh ones"
        )
    return len(new)


def _a_shape_store(cfg: dict, key: str, default_name: str) -> pathlib.Path:
    """Resolve one of the A-shape state files (dead / live base stores)."""
    a_cfg = (cfg.get("proxy", {}) or {}).get("a_shape") or {}
    storage_dir = pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))
    return pathlib.Path(a_cfg.get(key) or storage_dir / default_name)


def _read_base_file(path: pathlib.Path) -> list[tuple[str, str]]:
    return read_base_accounts([path]) if path and path.exists() else []


def _base_store_paths(cfg: dict) -> list[pathlib.Path]:
    """All sources that can yield A-shape base accounts."""
    proxy_cfg = cfg.get("proxy", {}) or {}
    a_cfg = proxy_cfg.get("a_shape") or {}
    storage_dir = pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))
    paths: list[pathlib.Path] = []
    store = pathlib.Path(a_cfg.get("store_file") or storage_dir / "base_accounts.txt")
    paths.append(store)
    for raw in a_cfg.get("sources") or []:
        p = pathlib.Path(raw)
        if p not in paths:
            paths.append(p)
    extracted = cfg.get("paths", {}).get("extracted_proxies_file")
    if extracted:
        p = pathlib.Path(extracted)
        if p not in paths:
            paths.append(p)
    legacy = proxy_cfg.get("file")
    if legacy:
        p = pathlib.Path(legacy)
        if p not in paths:
            paths.append(p)
    return paths


def mint_inventory_proxies(
    cfg: dict,
    count: int,
    country: str | None = None,
    status: str = "available",
) -> list[dict[str, Any]]:
    """
    Mint `count` fresh country-locked A-shape proxies into inventory.

    country=None / "random" -> each line gets a random country from
    proxy.a_shape.countries. Every line uses a new session id, so the same base
    account can supply unlimited distinct sticky exits.
    """
    count = int(count)
    if count <= 0:
        return []

    proxy_cfg = cfg.get("proxy", {}) or {}
    a_cfg = proxy_cfg.get("a_shape") or {}
    if a_cfg.get("enabled") is False:
        raise ValueError(
            "A-shape minting is disabled (proxy.a_shape.enabled=false)"
        )

    bases = read_base_accounts(_base_store_paths(cfg))
    dead_path = _a_shape_store(cfg, "dead_store_file", "dead_bases.txt")
    live_path = _a_shape_store(cfg, "live_store_file", "live_bases.txt")
    dead_bases = {base for base, _ in _read_base_file(dead_path)}
    if dead_bases:
        bases = [(b, p) for b, p in bases if b not in dead_bases]
    if not bases:
        raise ValueError(
            "base store is empty (or every account is retired) — "
            "run `python run.py bases` to convert old proxies"
        )

    # Prefer accounts that already answered recently. The stock is mostly
    # exhausted (provider returns 402), and minting from random bases made
    # ~2/3 of every extraction batch dead before it was even tested. Once a
    # live cache exists, mint only from it: every line uses a fresh session id,
    # so a handful of live bases can still supply hundreds of distinct exits.
    live_pairs = [
        (b, p) for b, p in _read_base_file(live_path) if b not in dead_bases
    ]
    if live_pairs:
        bases = live_pairs

    host = str(a_cfg.get("host", "geo.floppydata.com"))
    port = str(a_cfg.get("port", "10080"))
    countries = [
        str(c).strip().upper() for c in (a_cfg.get("countries") or [])
    ] or list(DEFAULT_COUNTRIES)
    target = normalize_country(country)

    now = datetime.now(timezone.utc).isoformat()
    minted: list[dict[str, Any]] = []

    with _PANEL_LOCK:
        inv = load_inventory(cfg)
        existing = {item.get("line") for item in inv if item.get("line")}
        cursor = random.randrange(len(bases)) if len(bases) > 1 else 0
        attempts = 0
        max_attempts = count * 3 + 5

        while len(minted) < count and attempts < max_attempts:
            base, password = bases[cursor % len(bases)]
            cursor += 1
            attempts += 1
            cc = target or random.choice(countries)
            parsed = parse_proxy_line(
                a_shape_line(base, password, cc, host=host, port=port)
            )
            if not parsed:
                continue
            line = parsed.formatted()
            if line in existing:
                continue
            item = {
                "id": f"px_{secrets.token_hex(6)}",
                "line": line,
                "pipe_line": (
                    f"{parsed.type}|{parsed.host}|{parsed.port}|"
                    f"{parsed.user}|{parsed.password}"
                ),
                "type": parsed.type,
                "host": parsed.host,
                "port": parsed.port,
                "user": parsed.user,
                "password": parsed.password,
                "country": cc,
                "status": status,
                "minted": True,
                "base": base,
                "allocated_to": None,
                "allocated_at": None,
                "first_seen": now,
            }
            inv.append(item)
            existing.add(line)
            minted.append(item)

        if minted:
            save_inventory(cfg, inv)

    logger.info(
        f"Minted {len(minted)} proxies into inventory "
        f"(country={target or 'random'}, bases={len(bases)})"
    )
    return minted


def get_available_proxies(cfg: dict) -> list[dict[str, Any]]:
    """Returns only proxies that have NOT been allocated/sold."""
    with _PANEL_LOCK:
        sync_inventory_from_extracted(cfg)
        inv = load_inventory(cfg)
        return [p for p in inv if p.get("status") == "available"]


def get_allocated_proxies(cfg: dict) -> list[dict[str, Any]]:
    """Returns proxies that have been split/allocated."""
    with _PANEL_LOCK:
        inv = load_inventory(cfg)
        return [p for p in inv if p.get("status") == "allocated"]


# ── Proxy extraction (plain / formatted export) ──────────────────────────────
#
# Floppydata-style session usernames look like
#   user-XXXX-type-residential-session-YYY-country-CC
# Dropping the -country-CC tail yields a "plain" session that lets the provider
# choose a random exit, and dropping -session-YYY makes the exit rotate on
# every request. Both rewrites are opt-in so the tested credentials stay intact
# unless the caller asks for them.

_COUNTRY_SEGMENT = re.compile(r"-country-[A-Za-z]{2}$", re.IGNORECASE)
_SESSION_SEGMENT = re.compile(
    r"-session-[A-Za-z0-9_.]+(?=-country-|-ttl-|-mode-|$)", re.IGNORECASE
)


def plain_username(
    user: str,
    *,
    strip_country: bool = False,
    strip_session: bool = False,
    session_id: str | None = None,
) -> str:
    """Rewrite a residential session username for plain / rotating exports."""
    if not user:
        return user
    if strip_country:
        user = _COUNTRY_SEGMENT.sub("", user)
    if strip_session:
        user = _SESSION_SEGMENT.sub("", user, count=1)
    if session_id:
        clean = re.sub(r"[^A-Za-z0-9_.]", "", str(session_id))[:48]
        if clean:
            user = _SESSION_SEGMENT.sub("", user, count=1) + f"-session-{clean}"
    return user


def format_proxy_line(
    item: dict[str, Any],
    *,
    output_format: str = "standard",
    plain: bool = False,
    strip_session: bool = False,
    session_id: str | None = None,
    scheme: str = "http",
) -> str:
    """Render one inventory record in the requested export format."""
    host = item.get("host")
    port = item.get("port")
    user = item.get("user") or ""
    password = item.get("password") or ""

    if not (host and port and user and password):
        # Legacy records only carry the raw line (user:pass@host:port).
        line = str(item.get("line") or "")
        if "@" in line and ":" in line:
            userinfo, hostpart = line.split("@", 1)
            user, _, password = userinfo.partition(":")
            if ":" in hostpart:
                host, port = hostpart.rsplit(":", 1)
        elif item.get("pipe_line"):
            parts = str(item["pipe_line"]).split("|")
            if len(parts) >= 5:
                host, port, user, password = parts[1], parts[2], parts[3], parts[4]

    user = plain_username(
        str(user),
        strip_country=plain,
        strip_session=strip_session,
        session_id=session_id,
    )

    host = str(host)
    port = str(port)
    fmt = (output_format or "standard").strip().lower()
    if fmt in ("url", "uri", "scheme"):
        return f"{scheme}://{user}:{password}@{host}:{port}"
    if fmt in ("userpass", "user:pass", "at"):
        return f"{user}:{password}@{host}:{port}"
    return f"{host}:{port}:{user}:{password}"


def extract_proxies(
    cfg: dict,
    count: int,
    *,
    country: str | None = None,
    plain: bool = False,
    session_mode: str = "rotating",
    session_id: str | None = None,
    output_format: str = "standard",
    scheme: str = "http",
) -> dict[str, Any]:
    """Instantly build a proxy list from available (already live) inventory.

    This is a read-only export: nothing is allocated or consumed, so it can be
    used as often as needed. Use :func:`extract_gb_proxies` when stock must be
    checked out for a sale.
    """
    count = max(0, int(count))
    if count <= 0:
        raise ValueError("Proxy count must be greater than 0.")

    target_country = normalize_country(country)

    with _PANEL_LOCK:
        sync_inventory_from_extracted(cfg)
        inv = load_inventory(cfg)

    pool = [
        p
        for p in inv
        if p.get("status") == "available" and not p.get("allocated_to")
    ]
    if target_country:
        pool = [p for p in pool if (p.get("country") or "").upper() == target_country]
    else:
        # Mix countries instead of clustering on the countries mined most.
        random.shuffle(pool)

    # Random exports are "plain" by default: no stale country lock, so the
    # provider balances the exit across its whole pool.
    if target_country is None:
        plain = True

    mode = (session_mode or "rotating").strip().lower()
    strip_session = mode not in ("sticky", "session", "fixed")

    selected = pool[:count]
    lines = [
        format_proxy_line(
            p,
            output_format=output_format,
            plain=plain,
            strip_session=strip_session,
            session_id=session_id,
            scheme=scheme,
        )
        for p in selected
    ]

    by_country: dict[str, int] = {}
    for p in selected:
        cc = (p.get("country") or "??").upper()
        by_country[cc] = by_country.get(cc, 0) + 1

    return {
        "ok": True,
        "requested": count,
        "proxy_count": len(lines),
        "shortfall": max(0, count - len(lines)),
        "country": target_country or "RANDOM",
        "plain": plain,
        "session_mode": mode,
        "output_format": (output_format or "standard").strip().lower(),
        "countries": dict(sorted(by_country.items())),
        "available": len(pool),
        "proxies": lines,
    }



def split_proxies(
    cfg: dict,
    count: int,
    customer_name: str,
    bandwidth_limit_mb: float | None = None,
    duration_days: int | None = None,
    notes: str = "",
    country: str | None = None,
) -> dict[str, Any]:
    """
    Splits `count` available proxies from inventory and allocates them to a new customer.
    The selected proxies are marked as 'allocated' and will NEVER show in the available pool again.
    Supports flexible package durations (7, 14, 30, 60, 90 days, or 0/None for Unlimited).
    Supports country targeting (e.g. country='US', 'FR', 'GB', 'CA', 'AU').
    Returns the newly created customer package.
    """
    with _PANEL_LOCK:
        sync_inventory_from_extracted(cfg)
        inv = load_inventory(cfg)

        target_country = normalize_country(country)

        def _select(items: list[dict[str, Any]]) -> list[int]:
            if target_country:
                return [
                    i for i, p in enumerate(items)
                    if p.get("status") == "available"
                    and (p.get("country") or "").upper() == target_country
                ]
            return [
                i for i, p in enumerate(items) if p.get("status") == "available"
            ]

        available_indices = _select(inv)

        # Mint fresh country-locked lines when inventory is short.
        if len(available_indices) < count:
            try:
                mint_inventory_proxies(
                    cfg, count - len(available_indices), target_country
                )
                inv = load_inventory(cfg)
                available_indices = _select(inv)
            except Exception as exc:
                logger.warning(f"Inventory mint on split failed: {exc}")

        if len(available_indices) < count:
            country_label = f" for country '{target_country}'" if target_country else ""
            raise ValueError(
                f"Not enough available proxies{country_label}! Requested: {count}, Available: {len(available_indices)}"
            )

        selected_indices = available_indices[:count]
        customer_key = f"cust_{secrets.token_urlsafe(12)}"
        now = datetime.now(timezone.utc)

        panel_cfg = cfg.get("panel", {})
        if duration_days is None:
            duration_days = int(panel_cfg.get("default_duration_days", 30))
        if bandwidth_limit_mb is None:
            mb_per_proxy = float(panel_cfg.get("mb_per_proxy", 100.0))
            bandwidth_limit_mb = float(count) * mb_per_proxy

        if duration_days > 0:
            expires_at = (now + timedelta(days=duration_days)).isoformat()
        else:
            expires_at = None

        allocated_proxies = []
        for idx in selected_indices:
            inv[idx]["status"] = "allocated"
            inv[idx]["allocated_to"] = customer_key
            inv[idx]["allocated_at"] = now.isoformat()
            allocated_proxies.append({
                "id": inv[idx]["id"],
                "line": inv[idx]["line"],
                "host": inv[idx]["host"],
                "port": inv[idx]["port"],
                "user": inv[idx]["user"],
                "password": inv[idx]["password"],
                "type": inv[idx].get("type", "resi"),
                "country": inv[idx].get("country", "US"),
            })

        save_inventory(cfg, inv)

        # Create customer record with dedicated gateway credentials
        gw_user = f"user_{customer_key.replace('cust_', '')[:8]}"
        gw_pass = secrets.token_hex(6)

        customers = load_customers(cfg)
        customer_record = {
            "key": customer_key,
            "name": customer_name.strip() or f"Customer-{customer_key[:8]}",
            "notes": notes,
            "gateway_user": gw_user,
            "gateway_pass": gw_pass,
            "created_at": now.isoformat(),
            "duration_days": duration_days if duration_days > 0 else 0,
            "expires_at": expires_at,
            "status": "active",
            "bandwidth_limit_mb": float(bandwidth_limit_mb),
            "bandwidth_used_mb": 0.0,
            "proxy_count": len(allocated_proxies),
            "proxies": allocated_proxies,
            "replacements_count": 0,
            "replacement_history": [],
        }
        customers.append(customer_record)
        save_customers(cfg, customers)

        logger.info(
            f"Split {count} proxies for customer '{customer_record['name']}' (Key: {customer_key}, Duration: {duration_days}d)"
        )
        return customer_record


def get_customer(cfg: dict, customer_key: str) -> dict[str, Any] | None:
    """Get customer package by access key."""
    with _PANEL_LOCK:
        customers = load_customers(cfg)
        for c in customers:
            if c.get("key") == customer_key:
                # Check expiry only if an expiration timestamp is defined
                exp_str = c.get("expires_at")
                if exp_str:
                    try:
                        exp = datetime.fromisoformat(exp_str)
                        if datetime.now(timezone.utc) > exp and c.get("status") == "active":
                            c["status"] = "expired"
                    except Exception:
                        pass
                return c
        return None


def format_expiry(expires_at: str | None) -> str:
    """Format an expiration ISO timestamp into a human-readable string."""
    if not expires_at:
        return "Unlimited"
    try:
        exp = datetime.fromisoformat(expires_at)
        now = datetime.now(timezone.utc)
        diff = exp - now
        date_str = exp.strftime("%Y-%m-%d")
        if diff.total_seconds() <= 0:
            return f"{date_str} (Expired)"
        if diff.days > 0:
            return f"{date_str} ({diff.days}d left)"
        hours = max(1, int(diff.total_seconds() // 3600))
        return f"{date_str} ({hours}h left)"
    except Exception:
        return str(expires_at)[:10]


def get_inventory_health_summary(cfg: dict) -> dict[str, Any]:
    """
    Returns inventory longevity and health statistics (cached for 60 seconds).
    """
    global _HEALTH_CACHE, _HEALTH_CACHE_TIME
    now_ts = time.time()
    if _HEALTH_CACHE and (now_ts - _HEALTH_CACHE_TIME) < 60.0:
        return dict(_HEALTH_CACHE)

    with _PANEL_LOCK:
        sync_inventory_from_extracted(cfg)
        inv = load_inventory(cfg)
        now = datetime.now(timezone.utc)

        older_than_7_days = 0
        older_than_14_days = 0
        older_than_30_days = 0
        oldest_days = 0
        made_last_1h = 0
        made_last_24h = 0

        t_1h = now - timedelta(hours=1)
        t_24h = now - timedelta(hours=24)

        for p in inv:
            seen_str = p.get("first_seen")
            if not seen_str:
                continue
            try:
                seen_dt = datetime.fromisoformat(seen_str)
                age_days = (now - seen_dt).days
                if age_days > oldest_days:
                    oldest_days = age_days
                if age_days >= 7:
                    older_than_7_days += 1
                if age_days >= 14:
                    older_than_14_days += 1
                if age_days >= 30:
                    older_than_30_days += 1
                if seen_dt >= t_1h:
                    made_last_1h += 1
                if seen_dt >= t_24h:
                    made_last_24h += 1
            except Exception:
                pass

        available = [p for p in inv if p.get("status") == "available"]
        allocated = [p for p in inv if p.get("status") == "allocated"]

        speed_per_hour = made_last_1h
        estimated_24h = made_last_1h * 24

        res = {
            "total_mined": len(inv),
            "available_stock": len(available),
            "allocated_sold": len(allocated),
            "total_mined_gb": round(len(inv) / 10.0, 1),
            "available_stock_gb": round(len(available) / 10.0, 1),
            "allocated_sold_gb": round(len(allocated) / 10.0, 1),
            "oldest_proxy_days": oldest_days,
            "proxies_ge_7_days": older_than_7_days,
            "proxies_ge_14_days": older_than_14_days,
            "proxies_ge_30_days": older_than_30_days,
            "made_last_1h": made_last_1h,
            "made_last_24h": made_last_24h,
            "speed_per_hour": speed_per_hour,
            "speed_per_min": round(made_last_1h / 60.0, 1),
            "estimated_24h": estimated_24h,
            "speed_gb_per_hour": round(speed_per_hour / 10.0, 1),
            "speed_gb_per_min": round((made_last_1h / 10.0) / 60.0, 2),
            "estimated_24h_gb": round(estimated_24h / 10.0, 1),
            "made_last_1h_gb": round(made_last_1h / 10.0, 1),
            "made_last_24h_gb": round(made_last_24h / 10.0, 1),
        }
        _HEALTH_CACHE = res
        _HEALTH_CACHE_TIME = now_ts
        return res


def revoke_customer(cfg: dict, customer_key: str, release_proxies: bool = False) -> bool:
    """Revoke customer access. If release_proxies is True, frees proxies back to available pool."""
    with _PANEL_LOCK:
        customers = load_customers(cfg)
        found = False
        for c in customers:
            if c.get("key") == customer_key:
                c["status"] = "revoked"
                found = True
                break

        if not found:
            return False

        save_customers(cfg, customers)

        if release_proxies:
            inv = load_inventory(cfg)
            for p in inv:
                if p.get("allocated_to") == customer_key:
                    p["status"] = "available"
                    p["allocated_to"] = None
                    p["allocated_at"] = None
            save_inventory(cfg, inv)

        return True


async def test_single_proxy(proxy_dict: dict[str, Any], timeout: float = 4.0) -> dict[str, Any]:
    """
    Test proxy connectivity with minimal latency.
    Directly measures round-trip socket connect and tunnel handshake (RTT)
    without heavy Cloudflare API TLS overhead.
    """
    import time
    import base64
    host = proxy_dict.get("host")
    port = int(proxy_dict.get("port", 80))
    user = proxy_dict.get("user")
    pwd = proxy_dict.get("password")

    t0 = time.time()
    try:
        auth = base64.b64encode(f"{user}:{pwd}".encode()).decode()
        r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        try:
            sock = w.get_extra_info("socket")
            if sock:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

        req = f"CONNECT 1.1.1.1:443 HTTP/1.1\r\nHost: 1.1.1.1:443\r\nProxy-Authorization: Basic {auth}\r\n\r\n"
        w.write(req.encode())
        await w.drain()
        line = await asyncio.wait_for(r.readline(), timeout=timeout)
        latency = round((time.time() - t0) * 1000, 1)
        w.close()
        await w.wait_closed()
        if b"200" in line:
            return {"ok": True, "latency_ms": latency}
        return {"ok": False, "error": line.decode(errors="ignore").strip(), "latency_ms": latency}
    except Exception as exc:
        latency = round((time.time() - t0) * 1000, 1)
        return {"ok": False, "error": str(exc)[:50], "latency_ms": latency}


async def refresh_customer_proxies(
    cfg: dict,
    customer_key: str,
    test_fn: Any | None = None,
    min_remaining_mb: float = 10.0,
) -> dict[str, Any]:
    """
    Auto-Refresh Warranty:
    Tests each allocated proxy for the customer.
    If a proxy dies AND the customer has active remaining bandwidth (e.g. >= min_remaining_mb),
    the dead proxy is automatically retired and replaced with a fresh available proxy from the inventory pool.
    """
    import asyncio
    sync_inventory_from_extracted(cfg)

    with _PANEL_LOCK:
        cust = get_customer(cfg, customer_key)
        if not cust:
            return {"ok": False, "error": f"Customer '{customer_key}' not found"}

        if cust.get("status") in ("revoked", "expired"):
            return {
                "ok": False,
                "error": f"Customer package is {cust.get('status')}; auto-refresh unavailable",
            }

        limit_mb = float(cust.get("bandwidth_limit_mb", 1000.0))
        used_mb = float(cust.get("bandwidth_used_mb", 0.0))
        remaining_mb = max(0.0, round(limit_mb - used_mb, 2))

        if remaining_mb < min_remaining_mb:
            return {
                "ok": False,
                "error": f"Bandwidth depleted ({remaining_mb:.1f} MB remaining). Auto-refresh requires active quota.",
                "remaining_mb": remaining_mb,
            }

        proxies = list(cust.get("proxies", []))
        if not proxies:
            return {
                "ok": True,
                "customer_key": customer_key,
                "customer_name": cust.get("name"),
                "total_proxies": 0,
                "tested_ok": 0,
                "tested_dead": 0,
                "replaced": 0,
                "remaining_mb": remaining_mb,
                "proxies": [],
                "replacements": [],
            }

    # Test all allocated proxies concurrently
    tester = test_fn or test_single_proxy
    test_tasks = [tester(p) for p in proxies]
    test_results = await asyncio.gather(*test_tasks, return_exceptions=True)

    with _PANEL_LOCK:
        customers = load_customers(cfg)
        target_cust = None
        for c in customers:
            if c.get("key") == customer_key:
                target_cust = c
                break

        if not target_cust:
            return {"ok": False, "error": "Customer record lost during refresh"}

        inv = load_inventory(cfg)
        now = datetime.now(timezone.utc)
        replaced_items = []
        tested_ok = 0
        tested_dead = 0
        stock_exhausted = False

        # Find current available proxy indices in inventory
        available_indices = [
            i for i, p in enumerate(inv) if p.get("status") == "available"
        ]

        updated_proxies = []
        for idx, p in enumerate(target_cust.get("proxies", [])):
            tr = test_results[idx]
            if isinstance(tr, Exception):
                tr = {"ok": False, "error": str(tr)[:50]}

            if tr.get("ok"):
                tested_ok += 1
                updated_proxies.append(p)
            else:
                tested_dead += 1
                err_msg = tr.get("error", "offline")
                # Need replacement
                if available_indices:
                    repl_idx = available_indices.pop(0)
                    new_inv_px = inv[repl_idx]

                    # Mark dead proxy in inventory using fast lookup
                    inv_by_line = {inv_p.get("line"): inv_p for inv_p in inv if inv_p.get("line")}
                    dead_match = inv_by_line.get(p.get("line"))
                    if dead_match:
                        dead_match["status"] = "dead"
                        dead_match["dead_at"] = now.isoformat()
                        dead_match["dead_reason"] = err_msg

                    # Allocate new proxy in inventory
                    new_inv_px["status"] = "allocated"
                    new_inv_px["allocated_to"] = customer_key
                    new_inv_px["allocated_at"] = now.isoformat()

                    new_px_entry = {
                        "id": new_inv_px["id"],
                        "line": new_inv_px["line"],
                        "host": new_inv_px["host"],
                        "port": new_inv_px["port"],
                        "user": new_inv_px["user"],
                        "password": new_inv_px["password"],
                        "type": new_inv_px.get("type", "resi"),
                        "country": new_inv_px.get("country", "US"),
                    }
                    updated_proxies.append(new_px_entry)

                    replacement_record = {
                        "timestamp": now.isoformat(),
                        "old_proxy": p.get("line"),
                        "new_proxy": new_inv_px["line"],
                        "reason": err_msg,
                    }
                    replaced_items.append(replacement_record)
                else:
                    stock_exhausted = True
                    updated_proxies.append(p)

        target_cust["proxies"] = updated_proxies
        target_cust["proxy_count"] = len(updated_proxies)
        if replaced_items:
            target_cust["replacements_count"] = (
                target_cust.get("replacements_count", 0) + len(replaced_items)
            )
            history = target_cust.setdefault("replacement_history", [])
            history.extend(replaced_items)
            # Cap replacement_history to last 100 entries so customers.json doesn't blow up
            if len(history) > 100:
                del history[: len(history) - 100]

            save_inventory(cfg, inv)
            save_customers(cfg, customers)
            logger.info(
                f"Auto-refreshed {len(replaced_items)} proxy(ies) for customer '{target_cust['name']}' ({customer_key})"
            )

        return {
            "ok": True,
            "customer_key": customer_key,
            "customer_name": target_cust.get("name"),
            "remaining_mb": remaining_mb,
            "bandwidth_used_mb": float(target_cust.get("bandwidth_used_mb", 0.0)),
            "bandwidth_limit_mb": float(target_cust.get("bandwidth_limit_mb", 1000.0)),
            "total_proxies": len(updated_proxies),
            "tested_ok": tested_ok,
            "tested_dead": tested_dead,
            "replaced": len(replaced_items),
            "stock_exhausted": stock_exhausted,
            "replacements": replaced_items,
            "proxies": updated_proxies,
        }


async def auto_refresh_all_active_customers(
    cfg: dict,
    test_fn: Any | None = None,
    min_remaining_mb: float = 10.0,
) -> list[dict[str, Any]]:
    """Scan all active customers and automatically replace dead proxies for any buyer with remaining bandwidth."""
    with _PANEL_LOCK:
        customers = load_customers(cfg)
        active_keys = [
            c["key"] for c in customers if c.get("status") == "active" and c.get("key")
        ]

    results = []
    for key in active_keys:
        try:
            res = await refresh_customer_proxies(
                cfg=cfg,
                customer_key=key,
                test_fn=test_fn,
                min_remaining_mb=min_remaining_mb,
            )
            results.append(res)
        except Exception as exc:
            logger.warning(f"Error auto-refreshing customer {key}: {exc}")
            results.append({"ok": False, "customer_key": key, "error": str(exc)})
    return results


async def extract_gb_proxies(
    cfg: dict,
    gb_count: int,
    concurrency: int = 40,
    timeout: float = 4.0,
    country: str | None = None,
) -> dict[str, Any]:
    """
    Extracts working proxies for gb_count (each 1 GB = 10 working proxies).
    Optionally filters by country (e.g. 'US', 'GB', 'FR', 'CA', 'AU') or 'random'/None.
    Live-tests candidates to ensure connectivity (HTTP 200).
    Marks selected proxies as 'allocated' so they are removed from shop/available pool.
    Returns dict with proxies list, line texts, and counts.
    """
    import random

    proxies_needed = gb_count * 10
    if proxies_needed <= 0:
        raise ValueError("GB count must be greater than 0.")

    target_country = normalize_country(country)

    with _PANEL_LOCK:
        sync_inventory_from_extracted(cfg)

    sem = asyncio.Semaphore(concurrency)
    tested_ids: set[str] = set()
    working_proxies: list[dict[str, Any]] = []
    dead_ids: set[str] = set()
    dead_bases: set[tuple[str, str]] = set()
    live_bases: set[tuple[str, str]] = set()

    def _available_batch(limit: int) -> list[dict[str, Any]]:
        with _PANEL_LOCK:
            inv = load_inventory(cfg)
            pool = [
                p for p in inv
                if p.get("status") == "available"
                and not p.get("allocated_to")
                and p.get("id") not in tested_ids
            ]
        if target_country:
            pool = [
                p for p in pool
                if (p.get("country") or "").upper() == target_country
            ]
        else:
            random.shuffle(pool)
        return pool[:limit]

    def _mint(extra: int) -> int:
        try:
            return len(mint_inventory_proxies(cfg, extra, target_country))
        except Exception as exc:
            logger.warning(f"Inventory mint on extract failed: {exc}")
            return 0

    def _persist_dead() -> None:
        if not dead_ids:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        with _PANEL_LOCK:
            inv2 = load_inventory(cfg)
            changed = False
            for item in inv2:
                if item.get("id") in dead_ids and item.get("status") == "available":
                    item["status"] = "dead"
                    item["dead_at"] = now_iso
                    changed = True
            if changed:
                save_inventory(cfg, inv2)

    def _base_pair(item: dict[str, Any]) -> tuple[str, str] | None:
        base = str(item.get("base") or "").strip()
        password = str(item.get("password") or "").strip()
        return (base, password) if base and password else None

    def _persist_base_state() -> None:
        """Retire 402/407 bases and cache bases that actually answered."""
        if live_bases:
            mark_base_accounts_live(cfg, live_bases)
            live_bases.clear()
        if dead_bases:
            retire_base_accounts(cfg, dead_bases)
            dead_bases.clear()

    async def check_proxy(p):
        async with sem:
            res = await test_single_proxy(p, timeout=timeout)
            return p, res

    # Keep headroom: on a batch of 200 fresh exits a few are always dead, and
    # the order still needs exactly `proxies_needed` verified proxies.
    headroom = max(10, proxies_needed // 5)
    available_now = _available_batch(proxies_needed + headroom)
    if len(available_now) < proxies_needed + headroom:
        _mint(proxies_needed + headroom - len(available_now))

    mint_rounds = 0
    # Each round retires the exhausted bases it hit, so later rounds draw from
    # the remaining stock. The old cap of 6 gave up while live bases were still
    # available (a 200-proxy DE extraction verified only 10 before bailing).
    max_mint_rounds = 12
    while len(working_proxies) < proxies_needed:
        need = proxies_needed - len(working_proxies)
        batch = _available_batch(max(need * 2, min(concurrency, 10)))
        if not batch:
            if mint_rounds >= max_mint_rounds:
                break
            mint_rounds += 1
            if not _mint(need + max(10, need // 5)):
                break
            continue

        for p in batch:
            if p.get("id"):
                tested_ids.add(p["id"])

        results = await asyncio.gather(*(check_proxy(p) for p in batch))
        for p, res in results:
            pair = _base_pair(p)
            if res.get("ok"):
                if pair:
                    live_bases.add(pair)
                if len(working_proxies) < proxies_needed:
                    working_proxies.append(p)
            else:
                dead_ids.add(p.get("id"))
                error = str(res.get("error") or "")
                # 402/407 means the base account itself is out of bandwidth,
                # not that this particular exit is unlucky. Retire the account
                # so the next mint round draws fresh stock instead of burning
                # six rounds on the same exhausted bases.
                if pair and ("402" in error or "407" in error):
                    dead_bases.add(pair)
        _persist_base_state()

    _persist_base_state()

    if len(working_proxies) < proxies_needed:
        _persist_dead()
        c_label = f" for country '{target_country}'" if target_country else ""
        raise ValueError(
            f"Could only verify {len(working_proxies)} working proxies out of "
            f"{proxies_needed} needed{c_label}. Dead candidates were marked and "
            f"replaced — retry the extraction."
        )

    working_ids = set(p.get("id") for p in working_proxies)
    now_iso = datetime.now(timezone.utc).isoformat()

    with _PANEL_LOCK:
        inv = load_inventory(cfg)
        for item in inv:
            pid = item.get("id")
            if pid in working_ids:
                item["status"] = "allocated"
                item["allocated_to"] = f"extracted_{gb_count}gb"
                item["allocated_at"] = now_iso
            elif pid in dead_ids and item.get("status") == "available":
                item["status"] = "dead"
                item["dead_at"] = now_iso
        save_inventory(cfg, inv)

    formatted_lines = [
        format_proxy_line(p, plain=(target_country is None))
        for p in working_proxies
    ]

    return {
        "ok": True,
        "gb_count": gb_count,
        "country": target_country or "RANDOM",
        "proxy_count": len(working_proxies),
        "proxies": formatted_lines,
    }

