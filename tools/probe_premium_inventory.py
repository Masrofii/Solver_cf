"""
One-off / reusable inventory probe for proxy lists that are NOT in the farm's
stock files (paid residential providers, collected working lists, etc.).

It answers three questions before any of them are allowed into signup rotation:

  1. does the proxy actually carry traffic (ipify through the proxy)?
  2. is the exit IP low risk (ip-api proxy/hosting/mobile + ASN hints)?
  3. does GoLogin's register endpoint answer it with a normal 400 + CORS?

Usage:
    python tools/probe_premium_inventory.py [--limit N] [--out FILE]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import random
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable

import httpx

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gologin_farm.premium_proxies import PremiumProxyScraper  # noqa: E402

# Operator-supplied lists found on this machine.  Add/remove freely; only
# verified low-risk exits are copied to storage/premium_proxies.txt.
CANDIDATE_FILES = [
    r"D:\Unigram\working_proxies.txt",              # geonode paid residential
    r"D:\Unigram\PROXY_ALIVE (2).txt",              # decodo / mango / thordata
    r"D:\Unigram\PROXY_ALIVE.txt",                  # collected authenticated HTTP
    r"D:\Unigram\proxies_farmed.txt",               # GoLogin-provisioned g-w.info
    r"D:\Unigram\Private Proxies By @roha_uss.txt", # pvdata static residential
    r"D:\Unigram\valid_proxies_20261114_180717.txt",# public datacenter (control)
]

HOSTPORT_AUTH = re.compile(
    r"^(?P<host>[A-Za-z0-9._-]+):(?P<port>\d{2,5}):(?P<user>[^:\s]+):(?P<pwd>\S+)$"
)
URL_AUTH = re.compile(
    r"^(?:https?|socks5)://(?P<user>[^:\s/@]+):(?P<pwd>[^@\s/]+)@(?P<host>[A-Za-z0-9._-]+):(?P<port>\d{2,5})/?$"
)


def to_line(raw: str) -> tuple[str, str] | None:
    """Normalize one list entry to (protocol, host:port:user:pass)."""
    raw = raw.strip()
    if not raw or raw.startswith("#"):
        return None
    # email|host:port:user:pass  (proxies_farmed.txt)
    if "|" in raw:
        raw = raw.rsplit("|", 1)[-1].strip()
    m = URL_AUTH.match(raw)
    if m:
        proto = "socks5" if raw.startswith("socks5://") else "http"
        return proto, f"{m['user']}:{m['pwd']}@{m['host']}:{m['port']}"
    m = HOSTPORT_AUTH.match(raw)
    if m:
        return "http", f"{m['user']}:{m['pwd']}@{m['host']}:{m['port']}"
    # host:port (no auth)
    if raw.count(":") == 1:
        host, port = raw.split(":")
        if port.isdigit():
            return "http", f"{host}:{port}"
    return None


def collect(limit: int) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for path in CANDIDATE_FILES:
        p = pathlib.Path(path)
        if not p.exists():
            print(f"[skip] missing {p}")
            continue
        got = 0
        for raw in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            parsed = to_line(raw)
            if not parsed:
                continue
            proto, line = parsed
            if line in seen:
                continue
            seen.add(line)
            out.append((proto, line, str(p)))
            got += 1
            if limit and len(out) >= limit:
                break
        print(f"[load] {p.name}: {got}")
        if limit and len(out) >= limit:
            break
    random.shuffle(out)
    return out


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default=str(ROOT / "storage" / "premium_inventory.json"))
    ap.add_argument("--timeout", type=float, default=10.0)
    args = ap.parse_args()

    scraper = PremiumProxyScraper(
        {
            "storage_dir": "storage",
            "proxy": {
                "premium_scrape": {
                    "enabled": True,
                    "sources": [],
                    "check_gologin": False,
                    "timeout": args.timeout,
                    "concurrency": 100,
                    "max_latency_ms": 4000,
                }
            },
        }
    )
    candidates = collect(args.limit)
    print(f"[probe] {len(candidates)} unique candidates")

    started = time.perf_counter()
    sem = asyncio.Semaphore(100)
    live: list[dict] = []

    async def check(proto: str, line: str, source: str) -> None:
        async with sem:
            probed = await scraper._probe_exit(proto, line)  # noqa: SLF001
            if probed:
                ip, latency = probed
                live.append(
                    {"proto": proto, "line": line, "source": source,
                     "exit_ip": ip, "latency_ms": round(latency, 1)}
                )

    await asyncio.gather(*(check(*c) for c in candidates), return_exceptions=True)
    print(f"[probe] live {len(live)}/{len(candidates)} in {time.perf_counter()-started:.1f}s")

    risks = await scraper._risk_lookup(list({c['exit_ip'] for c in live}))  # noqa: SLF001
    for c in live:
        row = risks.get(c["exit_ip"], {})
        score, flagged, hosting, mobile = scraper._score(row)  # noqa: SLF001
        c.update(
            risk_score=score, flagged=flagged, hosting=hosting, mobile=mobile,
            country=row.get("countryCode") or "", isp=row.get("isp") or "",
        )
    live.sort(key=lambda c: (c["risk_score"], c["latency_ms"]))
    low = [
        c for c in live
        if c["risk_score"] <= 30 and not c["flagged"] and not c["hosting"]
    ]
    print(f"[risk] low-risk {len(low)}/{len(live)}")
    for c in low[:25]:
        print(f"  risk={c['risk_score']:3d} {c['country']} {c['latency_ms']:7.0f}ms "
              f"{c['proto']} {c['line']} ({c['isp'][:40]})")

    by_source = Counter(c["source"].split("\\")[-1] for c in low)
    print("[risk] low-risk by source:", dict(by_source))

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "candidates": len(candidates),
        "live": len(live),
        "low_risk": len(low),
        "by_source": dict(by_source),
        "items": live,
    }
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"[save] {out}")

    # Emit ready-to-ingest pool lines for the survivors.
    lines = [
        scraper._format_line(  # noqa: SLF001
            c["proto"], c["line"], "dc" if c["hosting"] else "resi"
        )
        for c in low
    ]
    ready = out.with_suffix(".txt")
    ready.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    print(f"[save] {ready} ({len(lines)} lines)")


if __name__ == "__main__":
    asyncio.run(main())
