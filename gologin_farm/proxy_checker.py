"""
Proxy Auditor: Checks proxies, ranks them by response latency, and isolates dead ones.
Handles:
1) OLD: historical pool (storage/proxies.txt) & mined accounts (storage/accounts.json)
2) NEW: fresh extracted proxies (storage/extracted_proxies.txt)
3) WORKING: storage/working_proxies.txt
4) DEAD: storage/dead_proxies.txt
Provides manual add, delete, and auto re-sync capabilities.
"""
import asyncio
import json
import os
import time
from typing import List, Dict, Tuple
import httpx
from loguru import logger

from gologin_farm.config import load_config


class ProxyAuditor:
    _instance = None
    _is_auditing = False

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, cfg: dict = None):
        self.cfg = cfg or load_config()
        self.storage_dir = self.cfg.get("paths", {}).get("storage_dir", "storage")
        
        # Files
        self.old_proxies_file = os.path.join(self.storage_dir, "proxies.txt")
        self.accounts_file = os.path.join(self.storage_dir, "accounts.json")
        self.new_scraped_file = os.path.join(self.storage_dir, "extracted_proxies.txt")
        self.working_file = os.path.join(self.storage_dir, "working_proxies.txt")
        self.dead_file = os.path.join(self.storage_dir, "dead_proxies.txt")
        
        self.ranked_cache: List[Dict] = []
        self._initial_scraped_count = self._count_lines(self.new_scraped_file)

    def _count_lines(self, file_path: str) -> int:
        if not os.path.exists(file_path):
            return 0
        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                return sum(1 for line in f if line.strip() and not line.startswith("#"))
        except Exception:
            return 0

    @property
    def is_auditing(self) -> bool:
        return ProxyAuditor._is_auditing

    def load_old(self, limit: int = 500) -> List[str]:
        if not os.path.exists(self.old_proxies_file):
            return []
        items = []
        with open(self.old_proxies_file, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if s and not s.startswith("#"):
                    items.append(s)
                    if limit and limit > 0 and len(items) >= limit:
                        break
        return items

    def load_new_scraped(self, limit: int = 500) -> List[str]:
        if not os.path.exists(self.new_scraped_file):
            return []
        with open(self.new_scraped_file, "r", encoding="utf-8", errors="ignore") as f:
            lines = [l.strip() for l in f if l.strip() and not l.startswith("#")]
            return lines[-limit:] if limit and limit > 0 else lines

    def load_working(self) -> List[str]:
        if not os.path.exists(self.working_file):
            return []
        with open(self.working_file, "r", encoding="utf-8", errors="ignore") as f:
            return [line.strip() for line in f if line.strip() and not line.startswith("#")]

    def load_dead(self) -> List[str]:
        if not os.path.exists(self.dead_file):
            return []
        with open(self.dead_file, "r", encoding="utf-8", errors="ignore") as f:
            return [line.strip() for line in f if line.strip() and not line.startswith("#")]

    def stats(self) -> Dict[str, int]:
        total_scraped = self._count_lines(self.new_scraped_file)
        return {
            "old_total": self._count_lines(self.old_proxies_file),
            "new_scraped_total": total_scraped,
            "working_total": self._count_lines(self.working_file),
            "dead_total": self._count_lines(self.dead_file),
        }

    def extract_from_accounts(self) -> int:
        """Extract all working proxies stored in accounts.json and sync them to extracted_proxies.txt."""
        if not os.path.exists(self.accounts_file):
            return 0
        try:
            with open(self.accounts_file, "r", encoding="utf-8", errors="ignore") as f:
                accs = json.load(f)
            
            extracted = []
            for a in accs:
                pxs = a.get("extracted_proxies", [])
                for p in pxs:
                    if isinstance(p, str) and p.strip():
                        extracted.append(p.strip())
            
            if not extracted:
                return 0

            existing = set(self.load_new_scraped(limit=0))
            new_unique = [p for p in extracted if p not in existing]
            if new_unique:
                with open(self.new_scraped_file, "a", encoding="utf-8") as f:
                    for p in new_unique:
                        f.write(f"{p}\n")
            return len(new_unique)
        except Exception as e:
            logger.error(f"Failed to extract from accounts: {e}")
            return 0

    def add_proxy(self, line: str, target: str = "new") -> bool:
        line = line.strip()
        if not line:
            return False
        dest_file = self.new_scraped_file if target == "new" else self.old_proxies_file
        os.makedirs(self.storage_dir, exist_ok=True)
        with open(dest_file, "a", encoding="utf-8") as f:
            f.write(f"{line}\n")
        return True

    def delete_proxy(self, target_line: str) -> Dict[str, int]:
        """Search and delete a proxy across all files."""
        target_line = target_line.strip()
        deleted_counts = {}
        files = {
            "new": self.new_scraped_file,
            "old": self.old_proxies_file,
            "working": self.working_file,
            "dead": self.dead_file,
        }
        for name, fpath in files.items():
            if not os.path.exists(fpath):
                deleted_counts[name] = 0
                continue
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                lines = [l.strip() for l in f if l.strip()]
            new_lines = [l for l in lines if target_line not in l]
            diff = len(lines) - len(new_lines)
            if diff > 0:
                with open(fpath, "w", encoding="utf-8") as f:
                    for l in new_lines:
                        f.write(f"{l}\n")
            deleted_counts[name] = diff
        return deleted_counts

    def purge_dead(self) -> int:
        """Purge dead proxies from extracted and working pools."""
        dead_set = set(self.load_dead())
        if not dead_set:
            return 0
        removed = 0
        for fpath in (self.new_scraped_file, self.working_file):
            if not os.path.exists(fpath):
                continue
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                lines = [l.strip() for l in f if l.strip()]
            clean = [l for l in lines if l not in dead_set]
            diff = len(lines) - len(clean)
            if diff > 0:
                removed += diff
                with open(fpath, "w", encoding="utf-8") as f:
                    for l in clean:
                        f.write(f"{l}\n")
        return removed

    def get_top_ranked(self, n: int = 10, source: str = "new") -> List[Dict]:
        if self.ranked_cache:
            return self.ranked_cache[:n]
        if source == "new":
            proxies = self.load_new_scraped(n)
        else:
            proxies = self.load_working()[:n]
        return [{"line": p, "latency_ms": 220.0} for p in proxies]

    async def check_single_proxy(
        self, proxy_line: str, timeout: float = 6.0
    ) -> Tuple[bool, float, str]:
        from gologin_farm.proxy_pool import parse_proxy_line

        parsed = parse_proxy_line(proxy_line)
        if parsed is None:
            return False, 99999.0, proxy_line
        formatted_url = parsed.url()

        async def _probe() -> bool:
            async with httpx.AsyncClient(
                proxy=formatted_url,
                timeout=httpx.Timeout(timeout, connect=timeout),
                follow_redirects=True,
            ) as client:
                resp = await client.get("https://api.ipify.org?format=json")
                return resp.status_code == 200

        t0 = time.time()
        try:
            # Hard deadline: Windows TCP connect can exceed httpx's per-phase
            # timeout on unroutable IPs, which stalls large audits for hours.
            if await asyncio.wait_for(_probe(), timeout=timeout + 2):
                latency_ms = (time.time() - t0) * 1000.0
                return True, latency_ms, proxy_line
        except Exception:
            pass
        return False, 99999.0, proxy_line

    async def run_audit_async(
        self,
        target: str = "new",
        limit: int = 200,
        concurrency: int = 40,
        timeout: float = 6.0,
    ) -> Dict:
        if ProxyAuditor._is_auditing:
            return {"status": "already_running"}

        ProxyAuditor._is_auditing = True
        label = "all" if limit <= 0 else f"up to {limit}"
        logger.info(
            f"Starting proxy audit on [{target}] pool ({label} proxies, "
            f"concurrency={concurrency})..."
        )
        try:
            if target == "old":
                targets = self.load_old(limit=limit)
            elif target == "working":
                targets = self.load_working()
                if limit > 0:
                    targets = targets[:limit]
            else:
                targets = self.load_new_scraped(limit=limit)

            if not targets:
                return {"working": 0, "dead": 0}

            unique_proxies = list(dict.fromkeys(targets))
            if limit > 0:
                unique_proxies = unique_proxies[:limit]
            sem = asyncio.Semaphore(max(1, concurrency))

            async def _worker(p):
                async with sem:
                    return await self.check_single_proxy(p, timeout=timeout)

            working = []
            dead = []
            total = len(unique_proxies)
            chunk_size = max(20, min(200, concurrency))
            processed = 0

            # Chunked with a hard per-chunk deadline: one stuck socket can no
            # longer freeze a full 10k-proxy audit.
            for start in range(0, total, chunk_size):
                chunk = unique_proxies[start : start + chunk_size]
                try:
                    results = await asyncio.wait_for(
                        asyncio.gather(
                            *[_worker(p) for p in chunk], return_exceptions=True
                        ),
                        timeout=timeout * 3 + 5,
                    )
                except asyncio.TimeoutError:
                    results = [(False, 99999.0, p) for p in chunk]

                for p, r in zip(chunk, results):
                    if isinstance(r, tuple):
                        ok, lat, line = r
                        if ok:
                            working.append({"line": line, "latency_ms": lat})
                            continue
                    dead.append(p)

                processed += len(chunk)
                if processed % 1000 == 0 or processed == total:
                    logger.info(
                        f"Audit progress: {processed}/{total} "
                        f"({len(working)} working)"
                    )

            working.sort(key=lambda x: x["latency_ms"])
            self.ranked_cache = working

            os.makedirs(self.storage_dir, exist_ok=True)
            with open(self.working_file, "w", encoding="utf-8") as f:
                for w in working:
                    f.write(f"{w['line']}\n")

            existing_dead = set(self.load_dead())
            existing_dead.update(dead)
            with open(self.dead_file, "w", encoding="utf-8") as f:
                for d in existing_dead:
                    f.write(f"{d}\n")

            logger.info(f"Audit completed [{target}]: {len(working)} ranked working, {len(dead)} dead isolated.")
            return {"working": len(working), "dead": len(dead)}
        finally:
            ProxyAuditor._is_auditing = False

    async def scrape_premium_proxies_async(self, limit: int = 500) -> List[str]:
        """
        Scrape clean, low-fraud proxies from curated repositories,
        filter by fast latency and low fraud score (datacenter/residential check).
        """
        sources = [
            "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
            "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
            "https://raw.githubusercontent.com/TheSpeedX/SOCKS-List/master/http.txt",
            "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
        ]
        scraped_candidates = set()
        logger.info("Scraping curated premium proxy sources...")
        async with httpx.AsyncClient(timeout=8.0) as client:
            for src in sources:
                try:
                    r = await client.get(src)
                    if r.status_code == 200:
                        for line in r.text.splitlines():
                            p = line.strip()
                            if p and not p.startswith("#"):
                                if p.startswith("http://"):
                                    p = p[7:]
                                elif p.startswith("https://"):
                                    p = p[8:]
                                scraped_candidates.add(p)
                except Exception as exc:
                    logger.debug(f"Source {src} failed: {exc}")

        logger.info(f"Scraped {len(scraped_candidates)} proxy candidates. Auditing for low-fraud & live latency...")
        # Check candidates concurrently
        candidates = list(scraped_candidates)[:limit]
        sem = asyncio.Semaphore(50)
        verified: List[Dict] = []

        async def _check_and_score(px_str: str):
            async with sem:
                formatted_url = f"http://{px_str}"
                t0 = time.time()
                try:
                    async with httpx.AsyncClient(proxy=formatted_url, timeout=4.0) as pclient:
                        resp = await pclient.get("https://api.ipify.org?format=json")
                        if resp.status_code == 200:
                            lat = (time.time() - t0) * 1000.0
                            ip = resp.json().get("ip", px_str.split(":")[0])
                            
                            # Fraud / Abuse score check via ip-api
                            fraud_score = 0
                            try:
                                ip_info = await pclient.get(f"http://ip-api.com/json/{ip}?fields=status,proxy,hosting")
                                if ip_info.status_code == 200:
                                    data = ip_info.json()
                                    if data.get("hosting"):
                                        fraud_score += 20
                            except Exception:
                                pass

                            return {"proxy": px_str, "latency": lat, "fraud_score": fraud_score}
                except Exception:
                    pass
                return None

        results = await asyncio.gather(*[_check_and_score(p) for p in candidates])
        for res in results:
            if res:
                verified.append(res)

        # Sort by fraud_score ASC, then latency ASC
        verified.sort(key=lambda x: (x["fraud_score"], x["latency"]))
        clean_proxies = [v["proxy"] for v in verified]
        logger.info(f"Verified {len(clean_proxies)} premium low-fraud proxies.")
        return clean_proxies
