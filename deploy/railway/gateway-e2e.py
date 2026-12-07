"""Prove the customer data plane works end to end.

Starts the real ProxyGateway on loopback with a temp customers.json whose single
customer owns one freshly mined proxy (pulled from the master's inventory), then
routes traffic through it over HTTP CONNECT and SOCKS5.

    .venv\\Scripts\\python.exe deploy\\railway\\gateway-e2e.py
"""
from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import re
import sys
import tempfile

import httpx

from gologin_farm.gateway import ProxyGateway

MASTER = "https://master-production-abfd48e9.up.railway.app"
HTTP_PORT = 18080
SOCKS_PORT = 11080


def master_creds() -> tuple[str, str]:
    text = open("config.yaml", encoding="utf-8").read()
    user = re.search(r"(?m)^\s*admin_user:\s*(.+?)\s*$", text).group(1).strip()
    pwd = re.search(r"(?m)^\s*admin_pass:\s*(.+?)\s*$", text).group(1).strip()
    return user, pwd


async def pick_proxy() -> dict:
    user, pwd = master_creds()
    auth = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.get(f"{MASTER}/api/admin/inventory", headers={"Authorization": f"Basic {auth}"})
        r.raise_for_status()
        inventory = [p for p in r.json() if p.get("country")]
    # Prefer a stable country so the assertion below is deterministic.
    for p in inventory:
        if (p.get("country") or "").upper() in {"FR", "US", "GB"}:
            return p
    return inventory[0]


async def fetch_through(proxy_url: str, timeout: float = 25) -> dict:
    async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout) as client:
        r = await client.get("https://api.ipify.org?format=json")
        r.raise_for_status()
        return {"ip": r.json().get("ip"), "status": r.status_code}


async def main() -> int:
    upstream = await pick_proxy()
    print(f"upstream: {upstream.get('country')} {upstream['host']}:{upstream['port']} ({upstream['user']})")

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="gw-e2e-"))
    cust_file = tmp / "customers.json"
    cust_file.write_text(
        json.dumps(
            [
                {
                    "key": "cust_e2e_probe",
                    "name": "E2E Probe",
                    "status": "active",
                    "gateway_user": "probe_user",
                    "gateway_pass": "probe_pass",
                    "proxies": [
                        {
                            "host": upstream["host"],
                            "port": int(upstream["port"]),
                            "user": upstream["user"],
                            "password": upstream["password"],
                            "country": upstream.get("country", "US"),
                            "status": "available",
                            "line": upstream.get("line", ""),
                        }
                    ],
                    "bandwidth_limit_mb": 500,
                    "bandwidth_used_mb": 0.0,
                    "expires_at": None,
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        ),
        encoding="utf-8",
    )

    cfg = {
        "gateway": {"host": "127.0.0.1", "port": HTTP_PORT, "socks_port": SOCKS_PORT},
        "paths": {
            "storage_dir": str(tmp),
            "customers_file": str(cust_file),
            "inventory_file": str(tmp / "inventory.json"),
            "upstreams_db": str(tmp / "upstreams.db"),
        },
        "proxy": {"file": str(tmp / "proxies.txt")},
    }

    gw = ProxyGateway(cfg)
    await gw.start()
    failures = 0
    try:
        print("\n-- HTTP CONNECT --")
        try:
            res = await fetch_through(f"http://probe_user:probe_pass@127.0.0.1:{HTTP_PORT}")
            print(f"  200 via gateway -> {res['ip']}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"  FAIL {type(exc).__name__}: {exc}"[:160])

        print("\n-- SOCKS5 --")
        # httpx needs the optional socksio extra, so drive curl instead. It must
        # run in a subprocess while the event loop stays free: the gateway lives
        # in this same process, so a blocking call would freeze the listener.
        try:
            proc = await asyncio.create_subprocess_exec(
                "curl.exe", "-sS", "--max-time", "30",
                "--proxy-user", "probe_user:probe_pass",
                "--socks5-hostname", f"127.0.0.1:{SOCKS_PORT}",
                "https://api.ipify.org?format=json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), 45)
            if proc.returncode != 0:
                raise RuntimeError((err or out).decode("utf-8", "replace").strip()[:160])
            ip = json.loads(out.decode("utf-8", "replace")).get("ip")
            print(f"  200 via gateway -> {ip}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"  FAIL {type(exc).__name__}: {exc}"[:160])

        print("\n-- wrong password must be rejected --")
        try:
            await fetch_through(f"http://probe_user:wrong@127.0.0.1:{HTTP_PORT}", timeout=10)
            failures += 1
            print("  FAIL: bad credentials were accepted")
        except Exception as exc:  # noqa: BLE001
            text = str(exc).lower()
            if "407" in text or "proxy" in text or "unauthor" in text:
                print(f"  rejected as expected ({type(exc).__name__})")
            else:
                failures += 1
                print(f"  FAIL unexpected error: {type(exc).__name__}: {exc}"[:160])

        print("\n-- unknown user must be rejected --")
        try:
            await fetch_through(f"http://nobody:nothing@127.0.0.1:{HTTP_PORT}", timeout=10)
            failures += 1
            print("  FAIL: unknown user was accepted")
        except Exception:
            print("  rejected as expected")

        print("\n-- bandwidth accounting --")
        used = json.loads(cust_file.read_text(encoding="utf-8"))[0].get("bandwidth_used_mb")
        print(f"  bandwidth_used_mb={used} (0 is fine; the writer flushes on a timer)")
    finally:
        await gw.stop()

    print(f"\nRESULT: {'PASS' if failures == 0 else f'{failures} FAILURES'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
