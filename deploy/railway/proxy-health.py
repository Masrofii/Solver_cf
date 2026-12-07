"""Check that freshly mined proxies actually work.

Pulls a random sample from the master's /api/admin/inventory (admin Basic auth),
runs the panel's own CONNECT test, then fetches https://api.ipify.org through the
ones that passed to prove real traffic flows and see the exit country.

    .venv\\Scripts\\python.exe deploy\\railway\\proxy-health.py --count 12
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import random
import re
import sys
import time
from collections import Counter

import httpx

from gologin_farm.panel_service import test_single_proxy


def _creds() -> tuple[str, str, str]:
    text = open("config.yaml", encoding="utf-8").read()
    user = re.search(r"(?m)^\s*admin_user:\s*(.+?)\s*$", text).group(1).strip()
    pwd = re.search(r"(?m)^\s*admin_pass:\s*(.+?)\s*$", text).group(1).strip()
    base = "https://master-production-abfd48e9.up.railway.app"
    return user, pwd, base


async def _fetch_inventory(base: str, user: str, pwd: str) -> list[dict]:
    auth = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.get(
            f"{base}/api/admin/inventory", headers={"Authorization": f"Basic {auth}"}
        )
        r.raise_for_status()
        return r.json()


async def _real_fetch(proxy: dict, timeout: float) -> dict:
    """GET api.ipify.org through the proxy — proves the tunnel carries traffic."""
    url = f"http://{proxy['user']}:{proxy['password']}@{proxy['host']}:{proxy['port']}"
    t0 = time.time()
    try:
        async with httpx.AsyncClient(proxy=url, timeout=timeout) as client:
            r = await client.get("https://api.ipify.org?format=json")
            r.raise_for_status()
            ip = r.json().get("ip")
            return {"ok": True, "ip": ip, "seconds": round(time.time() - t0, 2)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:120]}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=12)
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()

    user, pwd, base = _creds()
    inventory = await _fetch_inventory(base, user, pwd)
    if not inventory:
        print("inventory empty")
        return 2

    rng = random.Random(args.seed)
    sample = rng.sample(inventory, min(args.count, len(inventory)))
    print(f"inventory={len(inventory)} sample={len(sample)}")

    connect = await asyncio.gather(*[test_single_proxy(p) for p in sample])
    ok_connect = [p for p, res in zip(sample, connect) if res.get("ok")]
    for p, res in zip(sample, connect):
        cc = (p.get("country") or "??").upper()
        print(
            f"  connect {cc} {p.get('host')}:{p.get('port')} "
            f"{'OK ' + str(res.get('latency_ms')) + 'ms' if res.get('ok') else 'FAIL ' + str(res.get('error'))[:60]}"
        )

    print(f"\nCONNECT: {len(ok_connect)}/{len(sample)} passed")
    if not ok_connect:
        return 1

    fetch = await asyncio.gather(*[_real_fetch(p, 15) for p in ok_connect])
    good = [(p, f) for p, f in zip(ok_connect, fetch) if f.get("ok")]
    my_ip = httpx.get("https://api.ipify.org?format=json", timeout=15).json().get("ip")
    print(f"\nTRAFFIC through {len(ok_connect)} proxies (this PC egress={my_ip}):")
    for p, f in zip(ok_connect, fetch):
        cc = (p.get("country") or "??").upper()
        if f.get("ok"):
            different = "different-egress" if f["ip"] != my_ip else "SAME-AS-PC"
            print(f"  {cc} -> {f['ip']} in {f['seconds']}s ({different})")
        else:
            print(f"  {cc} -> FAIL {f.get('error')}")

    print(f"\nTRAFFIC: {len(good)}/{len(ok_connect)} proxies returned a public IP")
    countries = Counter((p.get("country") or "??").upper() for p, _ in good)
    if countries:
        print("countries:", dict(countries))
    return 0 if len(good) == len(ok_connect) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
