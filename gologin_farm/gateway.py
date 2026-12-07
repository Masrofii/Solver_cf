"""
Unified Beast Proxy Gateway Service (Gologin Farm + NexaProxy v3 Engine)
------------------------------------------------------------------------
Combines the full enterprise capabilities of:
1. Gologin Farm:
   - Dynamic customer quota & duration tracking (storage/customers.json).
   - Auto-replacement warranty on upstream failure.
   - Branded HTTP & HTTPS CONNECT tunneling.
   - Dynamic inventory failover & borrow pool.
   - Multi-node indexing (e.g. user-1, user-2).

2. NexaProxy v3:
   - Dual-protocol client listeners: HTTP Proxy & SOCKS5 Server.
   - Multi-protocol upstream connectors: Direct, HTTP(S) CONNECT, and SOCKS5.
   - Full username grammar parsing: user[-country-CC][-session-ID][-ttl-MIN][-mode-sticky|rotating].
   - SQLite inventory (upstreams.db) sync and GeoIP tagging.
   - Health engine: continuous background probing, latency tracking, 3-strikes quarantine & auto-recovery.
   - Live event ring-buffer for dashboard & real-time monitoring.
   - Mid-stream hard quota cut-off.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pathlib
import random
import re
import socket
import struct
import time
from datetime import datetime, timezone
from typing import Any, Optional, Tuple
from loguru import logger

from gologin_farm.panel_service import (
    load_customers,
    save_customers,
    load_inventory,
    save_inventory,
    _PANEL_LOCK,
)
from gologin_farm.nexa_core import (
    Upstream,
    Route,
    parse_username,
    get_db_path,
    db_init,
    import_upstreams_from_inventory,
    load_db_upstreams,
    connect_via,
    probe_upstream,
    BUF,
    GB,
    QUARANTINE_AFTER,
    QUARANTINE_RECHECK,
)


_DNS_CACHE: dict[str, tuple[str, float]] = {}


async def _resolve_host(host: str) -> str:
    """Pre-resolve and cache DNS with fast TTL to eliminate lookup overhead."""
    if host.replace(".", "").isdigit():
        return host
    now = time.time()
    cached = _DNS_CACHE.get(host)
    if cached and (now - cached[1]) < 900.0:
        return cached[0]
    try:
        loop = asyncio.get_running_loop()
        info = await asyncio.wait_for(
            loop.getaddrinfo(host, None, family=socket.AF_INET),
            timeout=1.5,
        )
        ip = info[0][4][0]
        _DNS_CACHE[host] = (ip, now)
        return ip
    except Exception:
        return cached[0] if cached else host


def _apply_tcp_tuning(writer: asyncio.StreamWriter) -> None:
    """Apply TCP_NODELAY and socket buffer tuning for maximum proxy throughput."""
    try:
        sock = writer.get_extra_info("socket")
        if sock:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
            except Exception:
                pass
    except Exception:
        pass


class ProxyGateway:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        gw_cfg = cfg.get("gateway", {})
        self.host = gw_cfg.get("host", "0.0.0.0")
        self.port = int(gw_cfg.get("port", 10000))
        self.socks_port = int(gw_cfg.get("socks_port", os.environ.get("NEXAPROXY_SOCKS_PORT", 1080)))
        self.domain = gw_cfg.get("domain", "proxy.commandor.my.id")
        self.server_http: Optional[asyncio.Server] = None
        self.server_socks: Optional[asyncio.Server] = None
        self._running = False

        # Bandwidth accumulation
        self._usage_accumulator: dict[str, int] = {}
        self._flush_lock = asyncio.Lock()

        # Caches
        self._cust_cache: list[dict[str, Any]] = []
        self._cust_cache_mtime: float = 0.0
        self._rotation_counters: dict[str, int] = {}

        # Nexa sticky sessions: (customer_key, session_token, country) -> (proxy_ident, expires_at)
        self._sticky_sessions: dict[Tuple[str, str, str], Tuple[str, float]] = {}

        # Nexa health engine & live inventory
        self.db_path = get_db_path(cfg)
        db_init(self.db_path)
        self.db_upstreams: list[Upstream] = []
        self.health: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.event_seq = 0
        self.started = time.time()
        self.health_running = False
        self._last_replacement_time: dict[str, float] = {}

        self.reload_inventory()

    def log_event(self, kind: str, msg: str) -> None:
        """Record live event to ring buffer for dashboard and diagnostics."""
        self.event_seq += 1
        ev = {
            "ts": int(time.time()),
            "kind": kind,
            "msg": str(msg)[:300],
            "seq": self.event_seq,
        }
        self.events.append(ev)
        if len(self.events) > 500:
            del self.events[: len(self.events) - 500]
        if kind in ("failover", "quarantine", "quota", "recovery"):
            logger.info(f"[{kind.upper()}] {msg}")
        else:
            logger.debug(f"[{kind.upper()}] {msg}")

    def _fresh_health(self) -> dict[str, Any]:
        return {
            "alive": True,
            "exit_ip": None,
            "last_check": 0,
            "fails": 0,
            "strikes": 0,
            "checks": 0,
            "ok": 0,
            "success_rate": None,
            "latency_ms": None,
            "status": "active",
            "last_error": "",
        }

    def reload_inventory(self) -> None:
        """Reload DB upstreams and synchronize health tracking dict."""
        self.db_upstreams = load_db_upstreams(self.db_path)
        for u in self.db_upstreams:
            if u.name not in self.health:
                self.health[u.name] = self._fresh_health()

    # ---------------------------------------------------------------- Authentication
    def get_customer_by_credentials(self, user: str, secret: str) -> Optional[dict[str, Any]]:
        """
        Authenticate user and password with support for Nexa username grammar and farm customer records.
        """
        base_user, route = parse_username(user)

        # 1. Check Gologin Farm Customers (storage/customers.json)
        cust_file = self.cfg.get("paths", {}).get("customers_file") or "storage/customers.json"
        try:
            mtime = os.path.getmtime(cust_file)
        except OSError:
            mtime = time.time()

        if not self._cust_cache or mtime != self._cust_cache_mtime:
            with _PANEL_LOCK:
                self._cust_cache = load_customers(self.cfg)
                self._cust_cache_mtime = mtime
        customers = self._cust_cache

        for c in customers:
            gw_user = c.get("gateway_user") or c.get("key")
            gw_pass = c.get("gateway_pass") or c.get("key")

            if (gw_user == user or gw_user == base_user) and gw_pass == secret:
                # Expiration check
                exp_str = c.get("expires_at")
                if exp_str:
                    try:
                        exp = datetime.fromisoformat(exp_str)
                        if datetime.now(timezone.utc) > exp:
                            c["status"] = "expired"
                            return None
                    except Exception:
                        pass

                if c.get("status") != "active":
                    return None

                # Bandwidth limit check
                limit_mb = float(c.get("bandwidth_limit_mb", 0.0))
                used_mb = float(c.get("bandwidth_used_mb", 0.0))
                if limit_mb > 0 and used_mb >= limit_mb:
                    return None

                cust_copy = dict(c)
                cust_copy["_route"] = route
                return cust_copy

        # 2. Check Nexa users.json (if present for fleet/standalone nexa users)
        nexa_users_path = "/home/azureuser/nexaproxy/users.json"
        if os.path.exists(nexa_users_path):
            try:
                with open(nexa_users_path) as f:
                    nx_users = json.load(f).get("users", {})
                rec = nx_users.get(base_user)
                if rec:
                    pw = rec if isinstance(rec, str) else rec.get("pass")
                    if pw == secret:
                        # Metered or unlimited nexa user
                        if isinstance(rec, dict):
                            exp = rec.get("expires")
                            if exp and time.time() > float(exp):
                                return None
                            qgb = rec.get("quota_gb")
                            limit_mb = float(qgb) * 1000.0 if qgb else 0.0
                        else:
                            limit_mb = 0.0

                        # Map to virtual customer dictionary
                        return {
                            "key": f"nexa_{base_user}",
                            "name": base_user,
                            "gateway_user": base_user,
                            "gateway_pass": pw,
                            "status": "active",
                            "bandwidth_limit_mb": limit_mb,
                            "bandwidth_used_mb": 0.0,
                            "proxies": [],
                            "_is_nexa_fleet": True,
                            "_route": route,
                        }
            except Exception as e:
                logger.debug(f"Nexa users auth check error: {e}")

        return None

    def is_over_quota(self, customer_key: str) -> bool:
        """Check if customer exceeded quota mid-stream."""
        if not self._cust_cache:
            return False
        for c in self._cust_cache:
            if c.get("key") == customer_key:
                limit_mb = float(c.get("bandwidth_limit_mb", 0.0))
                used_mb = float(c.get("bandwidth_used_mb", 0.0))
                acc_mb = self._usage_accumulator.get(customer_key, 0) / (1024 * 1024)
                if limit_mb > 0 and (used_mb + acc_mb) >= limit_mb:
                    return True
                return False
        return False

    def record_bandwidth(self, customer_key: str, byte_count: int) -> None:
        """Accumulate bytes transferred and flush periodically to disk."""
        if byte_count <= 0 or not customer_key:
            return
        current = self._usage_accumulator.get(customer_key, 0)
        self._usage_accumulator[customer_key] = current + byte_count

    async def flush_bandwidth_loop(self) -> None:
        """Background worker to write accumulated bandwidth to customers.json."""
        while self._running:
            await asyncio.sleep(5)
            await self._flush_bandwidth()

    async def _flush_bandwidth(self) -> None:
        async with self._flush_lock:
            if not self._usage_accumulator:
                return
            items_to_flush = dict(self._usage_accumulator)
            self._usage_accumulator.clear()

        with _PANEL_LOCK:
            customers = load_customers(self.cfg)
            updated = False
            for c in customers:
                k = c.get("key")
                if k in items_to_flush:
                    mb_added = items_to_flush[k] / (1024 * 1024)
                    c["bandwidth_used_mb"] = round(c.get("bandwidth_used_mb", 0.0) + mb_added, 4)
                    limit_mb = float(c.get("bandwidth_limit_mb", 0.0))
                    if limit_mb > 0 and c["bandwidth_used_mb"] >= limit_mb:
                        c["status"] = "quota_exceeded"
                        self.log_event("quota", f"Customer {k} exceeded bandwidth quota ({c['bandwidth_used_mb']} MB / {limit_mb} MB)")
                    updated = True
            if updated:
                save_customers(self.cfg, customers)
                self._cust_cache = customers
                self._cust_cache_mtime = time.time()

    # ---------------------------------------------------------------- Candidate Resolution
    def get_upstream_candidates(self, customer: dict[str, Any], route: Route) -> list[Upstream]:
        """
        Build an ordered list of upstream candidates for this request.
        Combines customer allocated proxies, country filtering, sticky session pin, and DB upstreams.
        """
        cust_key = customer["key"]
        raw_proxies = list(customer.get("proxies", []))

        # Convert customer allocated proxies to Upstream objects
        upstreams: list[Upstream] = []
        for idx, p in enumerate(raw_proxies):
            u_name = f"{cust_key}_px{idx+1}"
            upstreams.append(
                Upstream(
                    name=u_name,
                    scheme="http",
                    host=p.get("host"),
                    port=int(p.get("port", 80)),
                    user=p.get("user"),
                    password=p.get("password"),
                    country=p.get("country", "US"),
                )
            )

        # Merge with available DB upstreams if customer has none, or is a nexa fleet user
        if not upstreams or customer.get("_is_nexa_fleet"):
            self.reload_inventory()
            upstreams.extend(self.db_upstreams)

        # Retail customers only hold a handful of allocated proxies. When those
        # go stale the endpoint has nothing left to rotate, which reads as
        # "rotating is broken" (and ends in 502 once they are quarantined).
        # Keep their allocation first, then append a live sample of the
        # inventory so requests rotate across the wider pool and fail over.
        extra_pool = int((self.cfg.get("gateway") or {}).get("rotation_extra_pool", 100))
        if extra_pool > 0 and upstreams and not customer.get("_is_nexa_fleet") and self.db_upstreams:
            owned = {u.name for u in upstreams}
            candidates = [u for u in self.db_upstreams if u.name not in owned]
            if candidates:
                upstreams.extend(random.sample(candidates, min(extra_pool, len(candidates))))

        # Country filter
        if route.country:
            country_matched = [u for u in upstreams if (u.country or "").upper() == route.country]
            if country_matched:
                other_ups = [u for u in upstreams if (u.country or "").upper() != route.country]
                upstreams = country_matched + other_ups
            else:
                # Dynamic borrow from available inventory pool
                try:
                    with _PANEL_LOCK:
                        inv = load_inventory(self.cfg)
                        inv_country = [
                            p for p in inv
                            if p.get("status") == "available" and (p.get("country", "").upper() == route.country)
                        ]
                        for idx, p in enumerate(inv_country[:5]):
                            upstreams.insert(
                                0,
                                Upstream(
                                    name=f"borrow_{route.country}_{idx}",
                                    scheme="http",
                                    host=p.get("host"),
                                    port=int(p.get("port", 80)),
                                    user=p.get("user"),
                                    password=p.get("password"),
                                    country=p.get("country", "US"),
                                ),
                            )
                except Exception:
                    pass

        if not upstreams:
            return []

        # Filter out quarantined upstreams unless all are quarantined
        alive_pool = [u for u in upstreams if self.health.get(u.name, {}).get("alive", True)]
        pool = alive_pool or upstreams

        # Node targeting: user-1, user-2
        if route.node_idx is not None and 0 <= route.node_idx < len(pool):
            targeted = pool[route.node_idx]
            others = [u for i, u in enumerate(pool) if i != route.node_idx]
            return [targeted] + others

        # Sticky session targeting
        sticky_key = route.sticky_key
        if sticky_key:
            now = time.time()
            skey = (cust_key, sticky_key, route.country or "")
            cached = self._sticky_sessions.get(skey)
            if cached and cached[1] > now:
                hit_name = cached[0]
                for u in pool:
                    if u.name == hit_name:
                        self._sticky_sessions[skey] = (hit_name, now + route.pin_ttl())
                        others = [x for x in pool if x.name != hit_name]
                        return [u] + others

            # Pick next and pin
            count = self._rotation_counters.get(cust_key, 0)
            self._rotation_counters[cust_key] = count + 1
            chosen = pool[count % len(pool)]
            self._sticky_sessions[skey] = (chosen.name, now + route.pin_ttl())
            others = [x for x in pool if x.name != chosen.name]
            return [chosen] + others

        # Rotating round-robin
        count = self._rotation_counters.get(cust_key, 0)
        self._rotation_counters[cust_key] = count + 1
        idx = count % len(pool)
        if idx != 0:
            return pool[idx:] + pool[:idx]
        return pool

    # ---------------------------------------------------------------- Bidirectional Tunneling
    async def _pipe_bidirectional(
        self,
        c_reader: asyncio.StreamReader,
        c_writer: asyncio.StreamWriter,
        u_reader: asyncio.StreamReader,
        u_writer: asyncio.StreamWriter,
        customer_key: str,
    ) -> Tuple[int, int]:
        """Pipe traffic bidirectionally with hard mid-stream quota cut-off."""
        bytes_up = 0
        bytes_down = 0

        async def _c_to_u() -> int:
            nonlocal bytes_up
            try:
                while True:
                    data = await c_reader.read(BUF)
                    if not data:
                        break
                    u_writer.write(data)
                    bytes_up += len(data)
                    self.record_bandwidth(customer_key, len(data))
                    if self.is_over_quota(customer_key):
                        self.log_event("quota", f"{customer_key} cap reached mid-stream — cutting connection")
                        c_writer.close()
                        u_writer.close()
                        return bytes_up
                    if u_writer.transport and u_writer.transport.get_write_buffer_size() > BUF:
                        await u_writer.drain()
            except Exception:
                pass
            try:
                await u_writer.drain()
                if not u_writer.is_closing():
                    u_writer.write_eof()
            except Exception:
                pass
            return bytes_up

        async def _u_to_c() -> int:
            nonlocal bytes_down
            try:
                while True:
                    data = await u_reader.read(BUF)
                    if not data:
                        break
                    c_writer.write(data)
                    bytes_down += len(data)
                    self.record_bandwidth(customer_key, len(data))
                    if self.is_over_quota(customer_key):
                        self.log_event("quota", f"{customer_key} cap reached mid-stream — cutting connection")
                        c_writer.close()
                        u_writer.close()
                        return bytes_down
                    if c_writer.transport and c_writer.transport.get_write_buffer_size() > BUF:
                        await c_writer.drain()
            except Exception:
                pass
            try:
                await c_writer.drain()
                if not c_writer.is_closing():
                    c_writer.write_eof()
            except Exception:
                pass
            return bytes_down

        await asyncio.gather(_c_to_u(), _u_to_c(), return_exceptions=True)
        return bytes_up, bytes_down

    # ---------------------------------------------------------------- HTTP Proxy Handler
    async def handle_http_client(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        """Handle incoming HTTP or HTTPS (CONNECT) proxy requests."""
        _apply_tcp_tuning(client_writer)
        try:
            try:
                raw_block = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                client_writer.close()
                return

            lines = raw_block.split(b"\r\n")
            if not lines or not lines[0]:
                client_writer.close()
                return

            req_line = lines[0].decode("latin1", errors="replace").strip()
            parts = req_line.split(" ")
            if len(parts) < 3:
                client_writer.close()
                return

            method, target, version = parts[0].upper(), parts[1], parts[2]

            # Parse headers
            headers: dict[str, str] = {}
            raw_headers = [lines[0] + b"\r\n"]
            for h in lines[1:]:
                if not h:
                    continue
                raw_headers.append(h + b"\r\n")
                decoded_h = h.decode("latin1", errors="replace").strip()
                if ":" in decoded_h:
                    hk, hv = decoded_h.split(":", 1)
                    headers[hk.lower().strip()] = hv.strip()

            # Proxy Authentication
            proxy_auth = headers.get("proxy-authorization")
            customer = None
            route = Route()
            if proxy_auth and proxy_auth.lower().startswith("basic "):
                try:
                    b64_creds = proxy_auth.split(" ", 1)[1].strip()
                    user_pass = base64.b64decode(b64_creds).decode("utf-8", errors="replace")
                    if ":" in user_pass:
                        u, p = user_pass.split(":", 1)
                        customer = self.get_customer_by_credentials(u, p)
                        if customer:
                            route = customer.get("_route") or route
                except Exception as e:
                    logger.debug(f"Auth parse error: {e}")

            if not customer:
                err_resp = (
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b"Proxy-Authenticate: Basic realm=\"ProxyGateway\"\r\n"
                    b"Content-Length: 32\r\n"
                    b"Connection: close\r\n\r\n"
                    b"Proxy Authentication Required.\n"
                )
                client_writer.write(err_resp)
                await client_writer.drain()
                client_writer.close()
                return

            # Target host & port
            if method == "CONNECT":
                if ":" in target:
                    dst_host, dst_port_str = target.split(":", 1)
                    dst_port = int(dst_port_str)
                else:
                    dst_host = target
                    dst_port = 443
            else:
                match = re.match(r"^https?://([^/:]+)(?::(\d+))?", target, re.IGNORECASE)
                if match:
                    dst_host = match.group(1)
                    dst_port = int(match.group(2)) if match.group(2) else 80
                else:
                    host_h = headers.get("host", "")
                    if ":" in host_h:
                        dst_host, dst_port_str = host_h.split(":", 1)
                        dst_port = int(dst_port_str)
                    else:
                        dst_host = host_h or "127.0.0.1"
                        dst_port = 80

            # Forward connection via auto-failover
            await self._forward_http_with_failover(
                customer=customer,
                route=route,
                method=method,
                target=target,
                dst_host=dst_host,
                dst_port=dst_port,
                raw_headers=raw_headers,
                client_reader=client_reader,
                client_writer=client_writer,
            )

        except (asyncio.TimeoutError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            logger.debug(f"Gateway client error: {exc}")
        finally:
            try:
                client_writer.close()
                await client_writer.wait_closed()
            except Exception:
                pass

    async def _forward_http_with_failover(
        self,
        customer: dict[str, Any],
        route: Route,
        method: str,
        target: str,
        dst_host: str,
        dst_port: int,
        raw_headers: list[bytes],
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        candidates = self.get_upstream_candidates(customer, route)
        if not candidates:
            client_writer.write(b"HTTP/1.1 502 Bad Gateway (No proxies in pool)\r\n\r\n")
            await client_writer.drain()
            return

        cust_key = customer["key"]
        connected = False
        up_reader = None
        up_writer = None
        used_up = None

        for idx, up in enumerate(candidates):
            try:
                resolved_host = await _resolve_host(up.host)
                if method == "CONNECT":
                    if up.scheme in ("http", "https"):
                        up_reader, up_writer = await asyncio.wait_for(
                            asyncio.open_connection(resolved_host, up.port), timeout=3.0
                        )
                        _apply_tcp_tuning(up_writer)

                        lines = [f"CONNECT {dst_host}:{dst_port} HTTP/1.1", f"Host: {dst_host}:{dst_port}"]
                        if up.auth:
                            cred = base64.b64encode(f"{up.auth[0]}:{up.auth[1]}".encode()).decode()
                            lines.append(f"Proxy-Authorization: Basic {cred}")
                        up_writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
                        await up_writer.drain()

                        resp_line = await asyncio.wait_for(up_reader.readline(), timeout=3.5)
                        if not resp_line or not (b"200" in resp_line):
                            up_writer.close()
                            continue

                        # Read remainder of header block quickly until empty line
                        if resp_line not in (b"\r\n", b"\n"):
                            while True:
                                rh = await asyncio.wait_for(up_reader.readline(), timeout=1.0)
                                if not rh or rh in (b"\r\n", b"\n"):
                                    break

                    elif up.scheme in ("socks5", "socks5h"):
                        up_reader, up_writer = await connect_via(up, dst_host, dst_port)
                    elif up.scheme == "direct":
                        up_reader, up_writer = await connect_direct(dst_host, dst_port)
                    else:
                        continue

                    client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    await client_writer.drain()

                else:
                    # Plain HTTP forwarding
                    if up.scheme in ("http", "https"):
                        up_reader, up_writer = await asyncio.wait_for(
                            asyncio.open_connection(resolved_host, up.port), timeout=3.0
                        )
                        _apply_tcp_tuning(up_writer)

                        rewritten = []
                        for h in raw_headers:
                            hl = h.lower()
                            if hl.startswith(b"proxy-authorization:") or hl.startswith(b"proxy-connection:"):
                                continue
                            rewritten.append(h)

                        if up.auth:
                            auth_str = base64.b64encode(f"{up.auth[0]}:{up.auth[1]}".encode()).decode()
                            rewritten.append(f"Proxy-Authorization: Basic {auth_str}\r\n".encode())

                        rewritten.append(b"\r\n")
                        up_writer.write(b"".join(rewritten))
                        await up_writer.drain()
                    else:
                        up_reader, up_writer = await connect_via(up, dst_host, dst_port)
                        fwd = [f"{method} {target} HTTP/1.1"]
                        for ln in raw_headers[1:]:
                            dec = ln.decode("latin1", "replace").strip()
                            if dec and not dec.lower().startswith(("proxy-authorization:", "proxy-connection:")):
                                fwd.append(dec)
                        up_writer.write(("\r\n".join(fwd) + "\r\n\r\n").encode())
                        await up_writer.drain()

                connected = True
                used_up = up
                if idx > 0:
                    self.log_event("swap", f"{cust_key} failover to {up.name} after {candidates[0].name} failed")
                break

            except Exception as exc:
                self.log_event("failover", f"{up.name} -> {dst_host}:{dst_port}: {exc}")
                if up_writer:
                    try:
                        up_writer.close()
                    except Exception:
                        pass

        if not connected or not up_reader or not up_writer:
            client_writer.write(b"HTTP/1.1 504 Gateway Timeout (All upstream nodes unreachable)\r\n\r\n")
            await client_writer.drain()
            asyncio.create_task(self._trigger_auto_replacement(cust_key))
            return

        await self._pipe_bidirectional(client_reader, client_writer, up_reader, up_writer, cust_key)

    # ---------------------------------------------------------------- SOCKS5 Proxy Handler
    async def handle_socks_client(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        """Handle incoming SOCKS5 proxy client connections with username/password authentication."""
        _apply_tcp_tuning(client_writer)
        user = "?"
        try:
            ver, nmethods = await asyncio.wait_for(client_reader.readexactly(2), 20)
            if ver != 5:
                client_writer.close()
                return
            await client_reader.readexactly(nmethods)
            client_writer.write(b"\x05\x02")  # username/password auth required
            await client_writer.drain()

            aver = (await client_reader.readexactly(1))[0]
            ulen = (await client_reader.readexactly(1))[0]
            username = (await client_reader.readexactly(ulen)).decode("utf-8", "replace")
            plen = (await client_reader.readexactly(1))[0]
            password = (await client_reader.readexactly(plen)).decode("utf-8", "replace")

            customer = self.get_customer_by_credentials(username, password)
            if customer:
                route = customer.get("_route") or route
            if not customer:
                client_writer.write(b"\x01\x01")  # Auth failed
                await client_writer.drain()
                client_writer.close()
                return

            client_writer.write(b"\x01\x00")  # Auth success
            await client_writer.drain()

            _, cmd, _, atyp = await client_reader.readexactly(4)
            if atyp == 1:
                host = socket.inet_ntoa(await client_reader.readexactly(4))
            elif atyp == 3:
                n = (await client_reader.readexactly(1))[0]
                host = (await client_reader.readexactly(n)).decode("latin1")
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, await client_reader.readexactly(16))
            else:
                client_writer.close()
                return

            port = struct.unpack("!H", await client_reader.readexactly(2))[0]
            if cmd != 1:  # CONNECT only
                client_writer.write(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                await client_writer.drain()
                client_writer.close()
                return

            candidates = self.get_upstream_candidates(customer, route)
            if not candidates:
                client_writer.write(b"\x05\x04\x00\x01\x00\x00\x00\x00\x00\x00")  # Host unreachable
                await client_writer.drain()
                client_writer.close()
                return

            cust_key = customer["key"]
            ur = uw = None
            for idx, up in enumerate(candidates):
                try:
                    ur, uw = await connect_via(up, host, port)
                    if idx > 0:
                        self.log_event("swap", f"[socks] {cust_key} failover to {up.name} after {candidates[0].name} failed")
                    break
                except Exception as e:
                    self.log_event("failover", f"[socks] {up.name} -> {host}:{port}: {e}")

            if not ur or not uw:
                client_writer.write(b"\x05\x04\x00\x01\x00\x00\x00\x00\x00\x00")
                await client_writer.drain()
                client_writer.close()
                asyncio.create_task(self._trigger_auto_replacement(cust_key))
                return

            client_writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await client_writer.drain()

            await self._pipe_bidirectional(client_reader, client_writer, ur, uw, cust_key)

        except Exception as e:
            logger.debug(f"[socks] {user}: {e}")
        finally:
            try:
                client_writer.close()
            except Exception:
                pass

    # ---------------------------------------------------------------- Auto-Replacement & Health Engine
    async def _trigger_auto_replacement(self, customer_key: str) -> None:
        """Call panel_service refresh when failure is detected, debounced per customer."""
        now = time.time()
        last = self._last_replacement_time.get(customer_key, 0.0)
        # Cooldown of 5 minutes (300 seconds) to avoid freezing event loop on massive inventory
        if now - last < 300:
            return
        self._last_replacement_time[customer_key] = now

        try:
            from gologin_farm.panel_service import refresh_customer_proxies
            await refresh_customer_proxies(self.cfg, customer_key)
        except Exception as e:
            logger.warning(f"Failed to auto-replace proxies for {customer_key}: {e}")

    async def health_cycle(self) -> None:
        """Background health check cycle across all database upstreams."""
        if self.health_running:
            return
        self.health_running = True
        try:
            self.reload_inventory()
            now = time.time()
            for up in self.db_upstreams:
                rec = self.health.setdefault(up.name, self._fresh_health())
                # Cooldown check for quarantined exits
                if rec.get("status") == "quarantined" and (now - rec.get("last_check", 0)) < QUARANTINE_RECHECK:
                    continue

                rec["checks"] += 1
                rec["last_check"] = int(now)
                try:
                    exit_ip, latency = await asyncio.wait_for(probe_upstream(up), timeout=10.0)
                    rec["ok"] += 1
                    rec["fails"] = 0
                    rec["exit_ip"] = exit_ip
                    rec["latency_ms"] = latency
                    rec["last_error"] = ""
                    if rec["strikes"] > 0:
                        self.log_event("recovery", f"{up.name} recovered (exit {exit_ip}, {latency}ms)")
                    rec["strikes"] = 0
                    rec["status"] = "active"
                    rec["alive"] = True
                except Exception as exc:
                    rec["fails"] += 1
                    rec["strikes"] += 1
                    rec["last_error"] = str(exc)[:120]
                    rec["latency_ms"] = None
                    if rec["strikes"] >= QUARANTINE_AFTER and rec["status"] != "quarantined":
                        rec["status"] = "quarantined"
                        rec["alive"] = False
                        self.log_event("quarantine", f"{up.name} quarantined after {rec['strikes']} consecutive probe failures ({rec['last_error']})")
                    elif rec["strikes"] >= QUARANTINE_AFTER:
                        rec["alive"] = False
                    else:
                        rec["status"] = "degraded"

                if rec["checks"]:
                    rec["success_rate"] = round(100.0 * rec["ok"] / rec["checks"], 1)

        except Exception as e:
            logger.warning(f"Health cycle error: {e}")
        finally:
            self.health_running = False

    async def health_loop(self) -> None:
        """Periodic background health engine worker."""
        while self._running:
            await asyncio.sleep(60)
            try:
                await self.health_cycle()
            except Exception:
                pass

    def sync_inventory_pool(self) -> int:
        """Mirror available mined inventory into the gateway's SQLite pool.

        Runs on a worker thread (see ``inventory_sync_loop``) because parsing
        the 20 MB inventory and touching SQLite can take seconds. The file
        signature short-circuits the pass when nothing was mined since the
        last sync.
        """
        try:
            inv_path = pathlib.Path(
                (self.cfg.get("paths") or {}).get("inventory_file", "storage/inventory.json")
            )
            try:
                st = inv_path.stat()
                signature: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
            except OSError:
                signature = None
            if signature is not None and signature == getattr(self, "_inv_signature", None):
                return len(self.db_upstreams)
            inv = load_inventory(self.cfg)
            res = import_upstreams_from_inventory(self.db_path, inv)
            self._inv_signature = signature
            self.reload_inventory()
            logger.info(
                f"Gateway pool synced from inventory: {res['added']} added, "
                f"{res['updated']} updated ({len(self.db_upstreams)} upstreams)"
            )
            return len(self.db_upstreams)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Gateway inventory sync failed: {exc}")
            return 0

    async def inventory_sync_loop(self) -> None:
        interval = int((self.cfg.get("gateway") or {}).get("inventory_sync_seconds", 300))
        while self._running:
            try:
                await asyncio.to_thread(self.sync_inventory_pool)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Inventory sync loop error: {exc}")
            await asyncio.sleep(max(30, interval))

    # ---------------------------------------------------------------- Server Lifecycle
    async def start(self) -> None:
        """Start listening on both HTTP and SOCKS5 gateway ports."""
        self._running = True

        # Make sure the SQLite pool is populated before the first request.
        if not self.db_upstreams:
            self.sync_inventory_pool()

        # HTTP / HTTPS Proxy listener
        self.server_http = await asyncio.start_server(
            self.handle_http_client,
            self.host,
            self.port,
            backlog=1024,
        )
        logger.info(f"Unified Beast HTTP Gateway listening on {self.host}:{self.port} (Domain: {self.domain})")

        # SOCKS5 Proxy listener
        try:
            self.server_socks = await asyncio.start_server(
                self.handle_socks_client,
                self.host,
                self.socks_port,
                backlog=1024,
            )
            logger.info(f"Unified Beast SOCKS5 Gateway listening on {self.host}:{self.socks_port}")
        except Exception as e:
            logger.warning(f"Failed to bind SOCKS5 listener on {self.host}:{self.socks_port} (Port may be in use): {e}")

        # Background loops
        asyncio.create_task(self.flush_bandwidth_loop())
        asyncio.create_task(self.health_loop())
        asyncio.create_task(self.inventory_sync_loop())
        # Initial probe
        asyncio.create_task(self.health_cycle())

    async def stop(self) -> None:
        """Stop gateway servers."""
        self._running = False
        if self.server_http:
            self.server_http.close()
            await self.server_http.wait_closed()
        if self.server_socks:
            self.server_socks.close()
            await self.server_socks.wait_closed()
        await self._flush_bandwidth()
        logger.info("Proxy Gateway stopped.")
