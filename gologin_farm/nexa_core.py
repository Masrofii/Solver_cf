"""
Nexa Core Engine for Gologin Farm Enterprise Proxy Gateway
-----------------------------------------------------------
Integrates NexaProxy v3 logic:
- Upstream DB SQLite inventory (upstreams.db) & best-effort GeoIP tagging.
- Full username grammar parsing: user[-country-CC][-session-ID][-ttl-MIN][-mode-sticky|rotating]
- Multi-protocol upstream connectors: Direct, HTTP(S) CONNECT, and SOCKS5 upstream proxies.
- SOCKS5 inbound listener protocol handler.
- Advanced health engine: continuous background probing, latency & success-rate metrics, 3-strikes quarantine & cooldown re-check.
- Live ring buffer events for diagnostics & SSE.
"""

import asyncio
import base64
import hmac
import json
import os
import re
import socket
import sqlite3
import struct
import sys
import time
import urllib.parse
import urllib.request
from typing import Any, Optional, Tuple
from loguru import logger

BUF = 131072
GB = 1_000_000_000
QUARANTINE_AFTER = 3
QUARANTINE_RECHECK = 240


def _is_private_ip(ip: str) -> bool:
    try:
        parts = [int(x) for x in ip.split(".")]
    except Exception:
        return True
    if len(parts) != 4:
        return True
    a, b = parts[0], parts[1]
    return (
        a in (10, 127)
        or (a == 172 and 16 <= b <= 31)
        or (a == 192 and b == 168)
        or a == 0
        or a >= 224
        or (a == 100 and 64 <= b <= 127)
        or (a == 169 and b == 254)
    )


def geo_lookup(host: str) -> Tuple[str, str, str, str]:
    """Best-effort (country, city, region, asn) for a public host via ip-api."""
    try:
        ip = socket.gethostbyname(host)
    except Exception:
        return ("", "", "", "")
    if _is_private_ip(ip):
        return ("", "", "", "")
    try:
        url = f"http://ip-api.com/json/{ip}?fields=status,countryCode,city,regionName,as"
        req = urllib.request.Request(url, headers={"User-Agent": "NexaProxy/3.0"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode())
        if data.get("status") == "success":
            return (
                data.get("countryCode") or "",
                data.get("city") or "",
                data.get("regionName") or "",
                data.get("as") or "",
            )
    except Exception:
        pass
    return ("", "", "", "")


class Upstream:
    def __init__(
        self,
        name: str,
        scheme: str,
        host: str,
        port: int,
        user: Optional[str] = None,
        password: Optional[str] = None,
        country: Optional[str] = None,
        city: Optional[str] = None,
        region: Optional[str] = None,
        asn: Optional[str] = None,
    ):
        self.name = name
        self.scheme = scheme.lower()
        self.host = host
        self.port = int(port)
        self.auth = (user, password) if user else None
        self.country = (country or "").upper()
        self.city = city or ""
        self.region = region or ""
        self.asn = asn or ""

    @classmethod
    def from_row(cls, row):
        return cls(
            name=row[0],
            scheme=row[1],
            host=row[2],
            port=row[3],
            user=row[4],
            password=row[5],
            country=row[6],
            city=row[7],
            region=row[8],
            asn=row[9],
        )

    @property
    def key(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"


class Route:
    def __init__(
        self,
        country: Optional[str] = None,
        session: Optional[str] = None,
        ttl: Optional[int] = None,
        mode: Optional[str] = None,
        node_idx: Optional[int] = None,
    ):
        self.country = country.upper() if country else None
        self.session = session
        self.ttl = int(ttl) if ttl else None
        self.mode = mode or ("sticky" if session else "rotating")
        self.node_idx = node_idx

    def pin_ttl(self) -> int:
        return self.ttl if self.ttl else 1800

    @property
    def sticky_key(self) -> Optional[str]:
        if self.mode == "sticky":
            return self.session or "1"
        return None


_SUFFIX_TOKENS = [
    (re.compile(r"-country-(ANY|[A-Za-z]{2})$", re.I), "country"),
    (re.compile(r"-session-([A-Za-z0-9_]+)$"), "session"),
    (re.compile(r"[-_]sticky[-_]([A-Za-z0-9_]+)$", re.I), "legacy"),
    (re.compile(r"-ttl-(\d+)$"), "ttl"),
    (re.compile(r"-mode-(sticky|rotating|rotate)$", re.I), "mode"),
    (re.compile(r"[-_](?:node)?(\d+)$", re.I), "node_idx"),
    (re.compile(r"[-_](us|fr|gb|ca|au|de|nl|es|it|jp|br|in|ru|sg)$", re.I), "cc_suffix"),
]


def parse_username(raw: str) -> Tuple[str, Route]:
    """Parse Nexa grammar and farm suffixes cleanly right-to-left."""
    s = raw or ""
    found = {}
    node_idx = None

    while s:
        hit = None
        for rx, kind in _SUFFIX_TOKENS:
            m = rx.search(s)
            if m:
                hit = (m, kind)
                break
        if not hit:
            break
        m, kind = hit
        if kind == "country" and "country" not in found:
            c = m.group(1).upper()
            found["country"] = None if c == "ANY" else c
        elif kind == "session" and "session" not in found:
            found["session"] = m.group(1)
        elif kind == "legacy":
            if "session" not in found:
                found["session"] = m.group(1)
            found.setdefault("legacy", True)
        elif kind == "ttl" and "ttl" not in found:
            found["ttl"] = int(m.group(1)) * 60
        elif kind == "mode" and "mode" not in found:
            found["mode"] = ("sticky" if m.group(1).lower() == "sticky" else "rotating")
        elif kind == "node_idx" and node_idx is None:
            try:
                node_idx = int(m.group(1)) - 1
            except Exception:
                pass
        elif kind == "cc_suffix" and "country" not in found:
            found["country"] = m.group(1).upper()

        s = s[:m.start()]

    mode = found.get("mode")
    if mode is None and (found.get("legacy") or found.get("session")):
        mode = "sticky"

    return s, Route(
        country=found.get("country"),
        session=found.get("session"),
        ttl=found.get("ttl"),
        mode=mode,
        node_idx=node_idx,
    )

# ---------------------------------------------------------------- Database / Upstreams
def get_db_path(cfg: dict) -> str:
    db_file = cfg.get("paths", {}).get("upstreams_db")
    if db_file:
        return db_file
    nexaproxy_db = "/home/azureuser/nexaproxy/upstreams.db"
    if os.path.exists(nexaproxy_db):
        return nexaproxy_db
    storage_dir = cfg.get("paths", {}).get("storage_dir", "storage")
    os.makedirs(storage_dir, exist_ok=True)
    return os.path.join(storage_dir, "upstreams.db")


def db_init(db_path: str):
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS upstreams (
            name TEXT PRIMARY KEY,
            scheme TEXT NOT NULL,
            host TEXT NOT NULL,
            port INTEGER NOT NULL,
            user TEXT,
            password TEXT,
            country TEXT,
            city TEXT,
            region TEXT,
            asn TEXT,
            source TEXT DEFAULT 'manual',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """
    )
    con.commit()
    con.close()


def load_db_upstreams(db_path: str) -> list[Upstream]:
    if not os.path.exists(db_path):
        return []
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    try:
        cur.execute(
            """
            SELECT name, scheme, host, port, user, password,
                   country, city, region, asn
            FROM upstreams ORDER BY name
        """
        )
        rows = cur.fetchall()
        return [Upstream.from_row(r) for r in rows]
    except Exception as e:
        logger.warning(f"Error loading upstreams from {db_path}: {e}")
        return []
    finally:
        con.close()


def parse_import_line(line: str) -> Optional[dict]:
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    explicit_cc = ""
    if "|" in s:
        s, meta = s.split("|", 1)
        s = s.strip()
        for piece in meta.split():
            if piece.lower().startswith("country="):
                explicit_cc = piece.split("=", 1)[1].strip().upper()

    name = ""
    if "=" in s and not s.startswith("http://") and not s.startswith("socks5://"):
        name, s = s.split("=", 1)
        name, s = name.strip(), s.strip()

    if s.lower() == "direct":
        return {
            "name": name or "direct",
            "scheme": "direct",
            "host": "0.0.0.0",
            "port": 0,
            "user": "",
            "pass": "",
            "country": explicit_cc,
        }

    # URL form
    if "://" in s:
        u = urllib.parse.urlsplit(s)
        return {
            "name": name or f"{u.hostname}_{u.port}",
            "scheme": u.scheme or "http",
            "host": u.hostname or "",
            "port": u.port or (1080 if u.scheme == "socks5" else 80),
            "user": urllib.parse.unquote(u.username or ""),
            "pass": urllib.parse.unquote(u.password or ""),
            "country": explicit_cc,
        }

    # host:port[:user:pass]
    parts = s.split(":")
    if len(parts) == 2:
        return {
            "name": name or f"{parts[0]}_{parts[1]}",
            "scheme": "http",
            "host": parts[0],
            "port": int(parts[1]),
            "user": "",
            "pass": "",
            "country": explicit_cc,
        }
    if len(parts) == 4:
        return {
            "name": name or f"{parts[0]}_{parts[1]}",
            "scheme": "http",
            "host": parts[0],
            "port": int(parts[1]),
            "user": parts[2],
            "pass": parts[3],
            "country": explicit_cc,
        }
    return None


def import_upstreams_text(db_path: str, text: str) -> dict[str, int]:
    db_init(db_path)
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    now = time.time()
    added = updated = skipped = 0
    for raw in text.splitlines():
        p = parse_import_line(raw)
        if not p or not p.get("host"):
            skipped += 1
            continue
        cc, city, region, asn = (
            (p["country"], "", "", "")
            if p["country"]
            else geo_lookup(p["host"])
        )
        cur.execute(
            """
            INSERT INTO upstreams (name, scheme, host, port, user, password,
                                  country, city, region, asn, source,
                                  created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'import', ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                scheme=excluded.scheme, host=excluded.host, port=excluded.port,
                user=excluded.user, password=excluded.password,
                country=CASE WHEN excluded.country != '' THEN excluded.country
                             ELSE upstreams.country END,
                city=CASE WHEN excluded.city != '' THEN excluded.city
                          ELSE upstreams.city END,
                region=CASE WHEN excluded.region != '' THEN excluded.region
                            ELSE upstreams.region END,
                asn=CASE WHEN excluded.asn != '' THEN excluded.asn
                         ELSE upstreams.asn END,
                updated_at=excluded.updated_at
        """,
            (
                p["name"],
                p["scheme"],
                p["host"],
                p["port"],
                p["user"],
                p["pass"],
                cc,
                city,
                region,
                asn,
                now,
                now,
            ),
        )
        if cur.rowcount == 1:
            added += 1
        else:
            updated += 1
    con.commit()
    con.close()
    return {"added": added, "updated": updated, "skipped": skipped}


def import_upstreams_from_inventory(db_path: str, inventory: list[dict]) -> dict[str, int]:
    """Upsert mined inventory rows into the gateway SQLite pool.

    ``import_upstreams_text`` geolocates every line over the network, which is
    unusable for a 15k-proxy inventory. The farm already knows each proxy's
    country, so this path keeps it and does a single transaction.

    Names already in the pool are skipped: re-upserting every row made each
    sync a multi-minute, single-threaded job that starved the panel. New
    inventory rows are the only thing that actually needs writing.
    """
    db_init(db_path)
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    now = time.time()
    added = updated = skipped = 0
    existing_names = {row[0] for row in cur.execute("SELECT name FROM upstreams")}
    rows: list[tuple] = []
    for p in inventory:
        if str(p.get("status", "available")) != "available":
            skipped += 1
            continue
        host = (p.get("host") or "").strip()
        if not host:
            skipped += 1
            continue
        try:
            port = int(p.get("port") or 80)
        except (TypeError, ValueError):
            skipped += 1
            continue
        user = p.get("user") or ""
        password = p.get("password") or p.get("pass") or ""
        name = f"{host}:{port}:{user}" if user else f"{host}:{port}"
        if name in existing_names:
            skipped += 1
            continue
        existing_names.add(name)
        rows.append(
            (
                name,
                host,
                port,
                user,
                password,
                (p.get("country") or "").upper(),
                now,
                now,
            )
        )

    if rows:
        cur.executemany(
            """
            INSERT INTO upstreams (name, scheme, host, port, user, password,
                                   country, city, region, asn, source,
                                   created_at, updated_at)
            VALUES (?, 'http', ?, ?, ?, ?, ?, '', '', '', 'inventory', ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                host=excluded.host, port=excluded.port,
                user=excluded.user, password=excluded.password,
                country=CASE WHEN excluded.country != '' THEN excluded.country
                             ELSE upstreams.country END,
                updated_at=excluded.updated_at
            """,
            rows,
        )
        added = len(rows)
    con.commit()
    con.close()
    return {"added": added, "updated": updated, "skipped": skipped}


# ---------------------------------------------------------------- Upstream Connection Logic
async def connect_direct(host: str, port: int):
    return await asyncio.wait_for(asyncio.open_connection(host, port), 6.0)


async def connect_via_http(up: Upstream, host: str, port: int):
    r, w = await asyncio.wait_for(asyncio.open_connection(up.host, up.port), 5.0)
    lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
    if up.auth:
        cred = base64.b64encode(f"{up.auth[0]}:{up.auth[1]}".encode()).decode()
        lines.append(f"Proxy-Authorization: Basic {cred}")
    w.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    await w.drain()
    resp = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 5.0)
    status = resp.split(b"\r\n", 1)[0].decode("latin1", "replace")
    if " 200 " not in status:
        w.close()
        raise ConnectionError(f"upstream CONNECT refused: {status}")
    return r, w


async def connect_via_socks5(up: Upstream, host: str, port: int):
    r, w = await asyncio.wait_for(asyncio.open_connection(up.host, up.port), 5.0)
    if up.auth:
        w.write(b"\x05\x01\x02")
    else:
        w.write(b"\x05\x01\x00")
    await w.drain()
    resp = await asyncio.wait_for(r.readexactly(2), 5.0)
    if resp[0] != 5:
        w.close()
        raise ConnectionError("not a socks5 proxy")
    if resp[1] == 2:
        u, p = up.auth or ("", "")
        w.write(
            b"\x01"
            + bytes([len(u)])
            + u.encode()
            + bytes([len(p)])
            + p.encode()
        )
        await w.drain()
        auth_resp = await asyncio.wait_for(r.readexactly(2), 5.0)
        if auth_resp[1] != 0:
            w.close()
            raise ConnectionError("upstream socks5 auth rejected")
    elif resp[1] != 0:
        w.close()
        raise ConnectionError(f"socks5 auth method rejected: {resp[1]}")

    req = bytearray([5, 1, 0, 3, len(host)]) + host.encode() + struct.pack("!H", port)
    w.write(req)
    await w.drain()
    rep = await asyncio.wait_for(r.readexactly(4), 5.0)
    if rep[1] != 0:
        w.close()
        raise ConnectionError(f"socks5 connect failed: code {rep[1]}")
    atyp = rep[3]
    if atyp == 1:
        await r.readexactly(4 + 2)
    elif atyp == 3:
        n = (await r.readexactly(1))[0]
        await r.readexactly(n + 2)
    elif atyp == 4:
        await r.readexactly(16 + 2)
    return r, w


async def connect_via(up: Upstream, host: str, port: int):
    if up.scheme == "direct":
        return await connect_direct(host, port)
    if up.scheme in ("http", "https"):
        return await connect_via_http(up, host, port)
    if up.scheme in ("socks5", "socks5h"):
        return await connect_via_socks5(up, host, port)
    raise ValueError(f"unknown upstream scheme: {up.scheme}")


async def probe_upstream(up: Upstream) -> Tuple[Optional[str], Optional[int]]:
    """Plain-HTTP GET to api.ipify.org through the exit. Returns (exit_ip, latency_ms)."""
    t0 = time.time()
    r, w = await connect_via(up, "api.ipify.org", 80)
    w.write(
        b"GET http://api.ipify.org/ HTTP/1.0\r\nHost: api.ipify.org\r\n\r\n"
        if up.scheme == "http"
        else b"GET / HTTP/1.0\r\nHost: api.ipify.org\r\n\r\n"
    )
    await w.drain()
    chunks = []
    total = 0
    body = ""
    while True:
        try:
            chunk = await asyncio.wait_for(r.read(4096), 5)
        except Exception:
            break
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > 65536:
            break
        txt = b"".join(chunks).decode("latin1", "replace")
        if "\r\n\r\n" in txt:
            cand = txt.split("\r\n\r\n", 1)[1].strip()
            if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", cand):
                body = cand
                break
    try:
        w.close()
    except Exception:
        pass
    if not body and chunks:
        txt = b"".join(chunks).decode("latin1", "replace")
        body = txt.split("\r\n\r\n", 1)[-1].strip()
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", body):
        latency = int((time.time() - t0) * 1000)
        return body, latency
    raise ValueError(f"non-IP body from probe: {body[:60]!r}")
