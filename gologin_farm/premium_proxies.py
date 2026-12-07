"""
Low-risk premium proxy scraper.

This module deliberately separates *finding* proxies from *trusting* them:

  1. candidates are pulled from curated HTTP/SOCKS list feeds and from any
     operator-supplied premium API/file (``sources`` / ``seed_files``);
  2. every candidate is tested end-to-end through the proxy (the IP returned by
     ipify must be the proxy's exit IP, not our own);
  3. the *exit IP* is scored against ip-api.com (proxy / hosting / mobile +
     network owner) without going through the proxy;
  4. survivors are probed against GoLogin's register endpoint so a proxy that
     Cloudflare blocks never enters the signup rotation.

Only proxies that pass all checks are written to ``output_file`` in the pool's
native ``type|host|port|user|pass`` format.  The scraper never returns the
unverified candidate list: bad public proxies are the main reason batches burn
through GoLogin's rate limit and get banned.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

import httpx
from loguru import logger


# Feeds that are actively maintained.  geonode has an API with last-checked
# ordering; the raw GitHub lists are text.
DEFAULT_SOURCES: list[str] = [
    "https://proxylist.geonode.com/api/proxy-list?limit=500&page={page}&sort_by=lastChecked&sort_type=desc&protocols=http",
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=10000",
    "https://www.proxy-list.download/api/v1/get?type=http",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
    "https://raw.githubusercontent.com/mmpx12/proxy-list/master/http.txt",
    "https://raw.githubusercontent.com/roosterkid/openproxylist/main/HTTPS_RAW.txt",
    "https://raw.githubusercontent.com/prxchk/proxy-list/main/http.txt",
]

_PROXY_RE = re.compile(r"(?<!\d)(\d{1,3}(?:\.\d{1,3}){3})[:|\s]+(\d{2,5})(?!\d)")
_AUTH_RE = re.compile(
    r"(?:https?://)?([^:\s/@]+):([^@\s/]+)@([A-Za-z0-9][A-Za-z0-9._-]*):(\d{2,5})"
)
# host:port:user:pass and "email|host:port:user:pass" (collected premium lists).
_HOSTPORT_AUTH_RE = re.compile(
    r"(?m)^(?:[^|\s]+\|)?"
    r"([A-Za-z0-9][A-Za-z0-9._-]*):(\d{2,5}):([^:\s]+):(\S+)\s*$"
)
# Networks that are almost always flagged as datacenter / VPN by GoLogin.
_DC_HINTS = (
    "amazon", "aws", "google", "microsoft", "azure", "digitalocean", "ovh",
    "hetzner", "linode", "vultr", "contabo", "oracle", "cloud", "colo",
    "hosting", "server", "vpn", "m247", "datacamp", "leaseweb", "psychz",
)


@dataclass
class PremiumCandidate:
    line: str
    protocol: str = "http"
    source: str = ""
    exit_ip: str = ""
    latency_ms: float = 0.0
    risk_score: int = 100
    country: str = ""
    isp: str = ""
    hosting: bool = False
    flagged: bool = False
    mobile: bool = False
    trusted: bool = False


@dataclass
class PremiumResult:
    proxies: list[str] = field(default_factory=list)
    checked: int = 0
    live: int = 0
    low_risk: int = 0
    ready: int = 0
    rejected: int = 0
    elapsed_s: float = 0.0


class PremiumProxyScraper:
    """Fetch, verify and persist low-risk proxy exits."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        proxy_cfg = cfg.get("proxy", {}) or {}
        pc = proxy_cfg.get("premium_scrape", {}) or {}
        self.cfg = cfg
        self.enabled = bool(pc.get("enabled", False))
        # An explicit empty list means "do not scrape public feeds"; only a
        # missing key falls back to the built-in defaults.
        raw_sources = pc.get("sources")
        if raw_sources is None:
            raw_sources = DEFAULT_SOURCES
        self.sources = [str(s) for s in raw_sources if str(s).strip()]
        self.seed_files = [
            pathlib.Path(str(p))
            for p in (pc.get("seed_files") or [])
            if str(p).strip()
        ]
        # Operator-supplied paid lists are trusted after the live + GoLogin
        # probes, even if ip-api labels the exit "hosting" (ISP/mobile ranges
        # are routinely misclassified).  They are still never skipped past
        # those two hard checks.
        self.trusted_seed_files = {
            pathlib.Path(str(p)).resolve()
            for p in (pc.get("trusted_seed_files") or [])
            if str(p).strip()
        }
        self.trusted_sources = {
            str(s) for s in (pc.get("trusted_sources") or []) if str(s).strip()
        }
        # Skip the public/collected list scan entirely.  Useful once the only
        # verified inventory is the operator's paid seed file.
        self.trusted_only = bool(pc.get("trusted_only", False))
        # When exclusive, the pool must never fall back to A-shape/floppydata
        # stock if premium verification currently yields nothing.
        self.exclusive = bool(pc.get("exclusive", False))
        storage_dir = pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))
        self.output_file = pathlib.Path(
            pc.get("output_file") or storage_dir / "premium_proxies.txt"
        )
        self.meta_file = pathlib.Path(
            pc.get("meta_file") or storage_dir / "premium_proxies.json"
        )
        self.refresh_seconds = max(60, int(pc.get("refresh_seconds", 1800)))
        self.max_candidates = max(1, int(pc.get("max_candidates", 800)))
        self.max_keep = max(1, int(pc.get("max_keep", 250)))
        self.concurrency = max(1, int(pc.get("concurrency", 80)))
        self.timeout = float(pc.get("timeout", 8.0))
        self.max_latency_ms = float(pc.get("max_latency_ms", 3500))
        self.max_risk_score = int(pc.get("max_risk_score", 25))
        self.allow_hosting = bool(pc.get("allow_hosting", False))
        self.check_gologin = bool(pc.get("check_gologin", True))
        # Trusted seed files are operator-verified (a real signup already
        # succeeded through the exit).  Probing GoLogin's register endpoint
        # would spend that exit's small registration quota before the batch.
        self.check_gologin_trusted = bool(
            pc.get("check_gologin_trusted", True)
        )
        self.test_url = str(pc.get("test_url", "https://api.ipify.org?format=json"))
        self.risk_url = str(
            pc.get("risk_url", "http://ip-api.com/batch?fields=status,message,query,proxy,hosting,mobile,countryCode,as,isp")
        )
        self.user_agent = str(
            pc.get("user_agent")
            or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        self._last_refresh = 0.0
        self._last_result: PremiumResult | None = None
        self._lock = asyncio.Lock()

    # ── persistence ──────────────────────────────────────────────────────
    def load_cached(self) -> list[str]:
        if not self.output_file.exists():
            return []
        try:
            return [
                line.strip()
                for line in self.output_file.read_text(
                    encoding="utf-8-sig", errors="ignore"
                ).splitlines()
                if line.strip() and not line.startswith("#")
            ]
        except Exception as exc:
            logger.warning(f"Premium proxy cache unreadable: {exc}")
            return []

    def _cached_result(self) -> PremiumResult | None:
        """Reuse a fresh verified file instead of re-probing every batch."""
        try:
            mtime = self.output_file.stat().st_mtime
        except OSError:
            return None
        age = time.time() - mtime
        if age < 0 or age > self.refresh_seconds:
            return None
        lines = self.load_cached()
        ready = len(lines)
        if ready == 0:
            # An empty cache is a transient failure (e.g. every exit got a
            # short 429), not something to reuse for the whole refresh window.
            return None
        checked = live = ready
        try:
            meta = json.loads(self.meta_file.read_text(encoding="utf-8"))
            if isinstance(meta, list):
                checked = max(checked, len(meta))
                live = max(live, len(meta))
        except Exception:
            pass
        return PremiumResult(
            proxies=lines,
            checked=checked,
            live=live,
            low_risk=ready,
            ready=ready,
            rejected=max(0, checked - ready),
            elapsed_s=0.0,
        )

    def _write_result(self, result: PremiumResult, candidates: list[PremiumCandidate]) -> None:
        self.output_file.parent.mkdir(parents=True, exist_ok=True)
        self.output_file.write_text(
            "\n".join(result.proxies) + ("\n" if result.proxies else ""),
            encoding="utf-8",
        )
        meta = [
            {
                "line": c.line,
                "exit_ip": c.exit_ip,
                "latency_ms": round(c.latency_ms, 1),
                "risk_score": c.risk_score,
                "country": c.country,
                "isp": c.isp,
                "hosting": c.hosting,
                "mobile": c.mobile,
                "source": c.source,
            }
            for c in candidates
        ]
        try:
            self.meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.debug(f"Premium metadata write failed: {exc}")

    # ── fetching ─────────────────────────────────────────────────────────
    @staticmethod
    def _expand_sources(sources: Iterable[str], max_pages: int = 3) -> list[str]:
        out: list[str] = []
        for src in sources:
            if "{page}" in src:
                for page in range(1, max_pages + 1):
                    out.append(src.replace("{page}", str(page)))
            else:
                out.append(src)
        return out

    @staticmethod
    def _parse_payload(text: str, source: str) -> list[tuple[str, str]]:
        """Return (protocol, line) pairs from text or JSON-ish payloads."""
        items: list[tuple[str, str]] = []
        stripped = text.strip()
        if not stripped:
            return items

        # geonode / proxifly style JSON arrays.
        if stripped[:1] in "[{":
            try:
                data = json.loads(stripped)
            except Exception:
                data = None
            if data is not None:
                rows = data.get("data") if isinstance(data, dict) else data
                if isinstance(rows, list):
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        host = str(row.get("ip") or row.get("host") or "").strip()
                        port = str(row.get("port") or "").strip()
                        if not host or not port.isdigit():
                            continue
                        protocols = row.get("protocols") or [row.get("protocol") or "http"]
                        if isinstance(protocols, str):
                            protocols = [protocols]
                        proto = "socks5" if any(
                            str(p).lower() in ("socks5", "socks") for p in protocols
                        ) else "http"
                        user = str(row.get("username") or row.get("user") or "")
                        pwd = str(row.get("password") or row.get("pass") or "")
                        if user and pwd:
                            items.append((proto, f"{user}:{pwd}@{host}:{port}"))
                        else:
                            items.append((proto, f"{host}:{port}"))
                    if items:
                        return items

        for m in _AUTH_RE.finditer(stripped):
            user, pwd, host, port = m.groups()
            if 1 <= int(port) <= 65535:
                items.append(("http", f"{user}:{pwd}@{host}:{port}"))
        for m in _HOSTPORT_AUTH_RE.finditer(stripped):
            host, port, user, pwd = m.groups()
            if 1 <= int(port) <= 65535:
                line = f"{user}:{pwd}@{host}:{port}"
                if not any(line == existing for _, existing in items):
                    items.append(("http", line))
        for m in _PROXY_RE.finditer(stripped):
            host, port = m.group(1), m.group(2)
            if 1 <= int(port) <= 65535:
                line = f"{host}:{port}"
                if not any(line == existing for _, existing in items):
                    items.append(("http", line))

        # A bare host:port regex also matches the tail of an authenticated
        # line (`user:pass@host:port`).  Drop those duplicates, otherwise a
        # 3-line paid seed becomes 6 entries and half lose their credentials.
        auth_hostports = {
            line.rsplit("@", 1)[1]
            for _, line in items
            if "@" in line
        }
        deduped: list[tuple[str, str]] = []
        seen: set[str] = set()
        for proto, line in items:
            if "@" not in line and line in auth_hostports:
                continue
            if line in seen:
                continue
            seen.add(line)
            deduped.append((proto, line))
        return deduped

    def _is_trusted_source(self, source: str) -> bool:
        if source in self.trusted_sources:
            return True
        try:
            return pathlib.Path(source).resolve() in self.trusted_seed_files
        except OSError:
            return False

    def _seed_candidates(self) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        for path in self.seed_files:
            if not path.exists():
                continue
            try:
                text = path.read_text(encoding="utf-8-sig", errors="ignore")
            except Exception:
                continue
            source = str(path.resolve())
            for proto, line in self._parse_payload(text, source):
                out.append((proto, line, source))
        return out

    async def _fetch_source(
        self, client: httpx.AsyncClient, source: str
    ) -> list[tuple[str, str, str]]:
        try:
            resp = await client.get(source, timeout=self.timeout * 2)
            if resp.status_code != 200 or not resp.text:
                logger.debug(f"Premium source {source} -> HTTP {resp.status_code}")
                return []
            parsed = self._parse_payload(resp.text, source)
            proto_hint = "socks5" if "socks5" in source.lower() else ""
            return [
                (proto_hint or proto, line, source)
                for proto, line in parsed
            ]
        except Exception as exc:
            logger.debug(f"Premium source {source} failed: {exc}")
            return []

    async def _collect_candidates(self) -> list[tuple[str, str, str]]:
        candidates = self._seed_candidates()
        urls = self._expand_sources(self.sources)
        random.shuffle(urls)
        headers = {"User-Agent": self.user_agent, "Accept": "text/plain,*/*"}
        async with httpx.AsyncClient(
            timeout=self.timeout * 2, follow_redirects=True, headers=headers
        ) as client:
            batches = await asyncio.gather(
                *[self._fetch_source(client, url) for url in urls],
                return_exceptions=True,
            )
        for batch in batches:
            if isinstance(batch, list):
                candidates.extend(batch)

        seen: set[str] = set()
        unique: list[tuple[str, str, str]] = []
        for proto, line, source in candidates:
            key = f"{proto}|{line}"
            if key in seen:
                continue
            seen.add(key)
            unique.append((proto, line, source))
        if self.trusted_only:
            unique = [
                c for c in unique if self._is_trusted_source(c[2])
            ]
        random.shuffle(unique)
        return unique[: self.max_candidates]

    # ── verification ─────────────────────────────────────────────────────
    async def _probe_exit(
        self, proto: str, line: str
    ) -> tuple[str, float] | None:
        scheme = "socks5" if proto == "socks5" else "http"
        url = f"{scheme}://{line}"
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                proxy=url,
                timeout=httpx.Timeout(self.timeout, connect=self.timeout),
                follow_redirects=False,
            ) as client:
                resp = await client.get(
                    self.test_url, headers={"User-Agent": self.user_agent}
                )
                if resp.status_code != 200:
                    return None
                data = resp.json()
                ip = str(data.get("ip") or "").strip()
                if not ip:
                    return None
                elapsed = (time.perf_counter() - t0) * 1000.0
                if elapsed > self.max_latency_ms:
                    return None
                return ip, elapsed
        except Exception:
            return None

    async def _risk_lookup(self, ips: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        if not ips:
            return out
        # ip-api accepts max 100 addresses per batch and is HTTP-only on free.
        async with httpx.AsyncClient(timeout=max(10.0, self.timeout * 2)) as client:
            for start in range(0, len(ips), 100):
                chunk = ips[start:start + 100]
                try:
                    resp = await client.post(
                        self.risk_url, json=[{"query": ip} for ip in chunk]
                    )
                    if resp.status_code == 200:
                        for row in resp.json():
                            if isinstance(row, dict) and row.get("query"):
                                out[str(row["query"])] = row
                except Exception as exc:
                    logger.warning(f"Risk lookup failed: {exc}")
        return out

    @staticmethod
    def _score(row: dict[str, Any]) -> tuple[int, bool, bool, bool]:
        if str(row.get("status")) != "success":
            return 100, False, False, False
        flagged = bool(row.get("proxy"))
        hosting = bool(row.get("hosting"))
        mobile = bool(row.get("mobile"))
        score = 0
        # Every proxy exit is usually flagged as "proxy" by ip-api, so this is
        # a weak signal, not a rejection.  Datacenter/hosting is the real risk.
        if flagged:
            score += 15
        if hosting:
            score += 40
        if mobile:
            score -= 20
        isp = str(row.get("isp") or "").lower()
        org = str(row.get("as") or "").lower()
        if any(h in isp or h in org for h in _DC_HINTS):
            score += 15
        if not flagged and not hosting:
            score -= 10
        return max(0, min(100, score)), flagged, hosting, mobile

    async def _gologin_ready(self, proto: str, line: str) -> bool:
        if not self.check_gologin:
            return True
        scheme = "socks5" if proto == "socks5" else "http"
        url = f"{scheme}://{line}"
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(proxy=url, timeout=self.timeout) as client:
                    resp = await client.post(
                        "https://api.gologin.com/user?free-plan=true&registerAs=workspaces",
                        headers={
                            "Origin": "https://app.gologin.com",
                            "Content-Type": "application/json",
                        },
                        content=b"{}",
                    )
                    if resp.status_code == 429 and attempt == 0:
                        # GoLogin's IP rate limit is often short-lived; one
                        # retry separates a real block from probe noise.
                        await asyncio.sleep(5)
                        continue
                    if resp.status_code in (401, 403, 429):
                        return False
                    acao = resp.headers.get("access-control-allow-origin")
                    return bool(acao) and 200 <= resp.status_code < 500
            except Exception:
                return False
        return False

    # ── public API ───────────────────────────────────────────────────────
    async def refresh(self, force: bool = False) -> PremiumResult:
        """Scrape + verify; returns the result also written to disk."""
        if not self.enabled:
            return PremiumResult(proxies=self.load_cached())
        async with self._lock:
            if not force:
                if (
                    self._last_result is not None
                    and time.time() - self._last_refresh < self.refresh_seconds
                ):
                    return self._last_result
                cached = self._cached_result()
                if cached is not None:
                    self._last_result = cached
                    self._last_refresh = self.output_file.stat().st_mtime
                    return cached

            started = time.perf_counter()
            candidates = await self._collect_candidates()
            logger.info(
                f"Premium proxy scrape: {len(candidates)} unique candidates "
                f"from {len(self.sources)} source(s)"
            )
            checked: list[PremiumCandidate] = []

            async def _check(
                proto: str, line: str, source: str, sem: asyncio.Semaphore
            ) -> None:
                async with sem:
                    probed = await self._probe_exit(proto, line)
                    if not probed:
                        return
                    exit_ip, latency = probed
                    checked.append(
                        PremiumCandidate(
                            line=line,
                            protocol=proto,
                            source=source,
                            exit_ip=exit_ip,
                            latency_ms=latency,
                            trusted=self._is_trusted_source(source),
                        )
                    )

            # Trusted paid exits are few and fragile: probe them slowly so a
            # burst of 100 parallel CONNECTs does not make the whole shim look
            # dead.  Free-list candidates can take the wide semaphore.
            trusted = [c for c in candidates if self._is_trusted_source(c[2])]
            untrusted = [c for c in candidates if not self._is_trusted_source(c[2])]
            trusted_sem = asyncio.Semaphore(min(2, self.concurrency))
            await asyncio.gather(
                *[_check(p, l, s, trusted_sem) for p, l, s in trusted],
                return_exceptions=True,
            )
            sem = asyncio.Semaphore(self.concurrency)
            await asyncio.gather(
                *[_check(p, l, s, sem) for p, l, s in untrusted],
                return_exceptions=True,
            )
            logger.info(
                f"Premium proxy reachability: {len(checked)}/{len(candidates)} live "
                f"({(time.perf_counter() - started):.1f}s)"
            )

            risks = await self._risk_lookup(
                list(dict.fromkeys(c.exit_ip for c in checked))
            )
            for c in checked:
                row = risks.get(c.exit_ip, {})
                score, flagged, hosting, mobile = self._score(row)
                c.risk_score = score
                c.flagged = flagged
                c.hosting = hosting
                c.mobile = mobile
                c.country = str(row.get("countryCode") or "")
                c.isp = str(row.get("isp") or row.get("as") or "")

            low = [
                c for c in checked
                if c.trusted
                or (
                    c.risk_score <= self.max_risk_score
                    and not c.flagged
                    and (self.allow_hosting or not c.hosting)
                )
            ]
            low.sort(key=lambda c: (c.risk_score, c.latency_ms))
            # Several seed lines can point at the same Hola peer / exit IP.
            # Handing two workers the same IP burns its registration quota
            # twice, so keep only the fastest line per exit.
            unique: dict[str, PremiumCandidate] = {}
            for c in low:
                previous = unique.get(c.exit_ip)
                if previous is None or (c.risk_score, c.latency_ms) < (
                    previous.risk_score,
                    previous.latency_ms,
                ):
                    unique[c.exit_ip] = c
            low = sorted(unique.values(), key=lambda c: (c.risk_score, c.latency_ms))
            low = low[: self.max_keep]

            ready: list[PremiumCandidate] = []
            for c in low:
                if c.trusted and not self.check_gologin_trusted:
                    ready.append(c)
                    continue
                if await self._gologin_ready(c.protocol, c.line):
                    ready.append(c)
            ready.sort(key=lambda c: (c.risk_score, c.latency_ms))

            lines = [
                self._format_line(
                    c.protocol,
                    c.line,
                    "resi" if c.trusted or not c.hosting else "dc",
                )
                for c in ready
            ]
            result = PremiumResult(
                proxies=lines,
                checked=len(candidates),
                live=len(checked),
                low_risk=len(low),
                ready=len(ready),
                rejected=len(candidates) - len(ready),
                elapsed_s=round(time.perf_counter() - started, 1),
            )
            self._last_result = result
            self._last_refresh = time.time()
            self._write_result(result, ready)
            logger.info(
                f"Premium proxy ready: {result.ready} low-risk exits "
                f"(live={result.live}, low_risk={result.low_risk}, "
                f"risk<={self.max_risk_score}, {result.elapsed_s}s) "
                f"-> {self.output_file}"
            )
            return result

    @staticmethod
    def _format_line(proto: str, line: str, ptype: str | None = None) -> str:
        """Convert a candidate to the pool's ``type|host|port|user|pass`` form.

        ``line`` uses ``user:pass@host:port`` (or ``host:port``).  Verified
        non-hosting exits are tagged ``resi`` so the picker prefers them over
        datacenter/A-shape stock.
        """
        ptype = ptype or ("socks5" if proto == "socks5" else "resi")
        if "@" in line:
            auth, hostport = line.split("@", 1)
            if ":" in auth and ":" in hostport:
                user, pwd = auth.split(":", 1)
                host, port = hostport.split(":", 1)
                return f"{ptype}|{host}|{port}|{user}|{pwd}"
        if line.count(":") == 3:
            host, port, user, pwd = line.split(":")
            return f"{ptype}|{host}|{port}|{user}|{pwd}"
        if ":" in line:
            host, port = line.split(":", 1)
            return f"{ptype}|{host}|{port}||"
        return line
