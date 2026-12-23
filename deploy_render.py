#!/usr/bin/env python3
"""
Render deploy agent — create / update / deploy the ULP bot over Render's API.

Needs one thing: a Render API key (Dashboard → Account Settings → API Keys).

    export RENDER_API_KEY=rnd_xxx
    python deploy_render.py inspect
    python deploy_render.py create --repo https://github.com/you/ulp-bot --branch main
    python deploy_render.py deploy <service_id>
    python deploy_render.py env <service_id>          # show env var keys (values masked)

`create` copies the bot's settings from your current environment (or a .env
file you pass with --env-file) into the Render service, attaches a 1 GB disk
at /data and starts the first deploy. It then waits until the deploy is live.

Only stdlib is used.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = "https://api.render.com/v1"

# env vars that must exist on the service (value copied from local env / .env)
SECRET_KEYS = (
    "TELEGRAM_BOT_TOKEN",
    "OWNER_ID",
    "TELEGRAM_API_ID",
    "TELEGRAM_API_HASH",
    "LTC_ADDRESS",
    "BLOCKCYPHER_TOKEN",
    "DATABASE_URL",
    "FREE_CONCURRENCY",
)

# fixed settings the bot expects on Render
FIXED_ENV = {
    "ULP_DB_PATH": "/data/ulp.db",
    "KEYS_DB_PATH": "/data/ulp.db",
    "ADDR_CONFIG_PATH": "/data/addr_config.json",
    "BOT_STATE_PATH": "/data/bot_state.pkl",
    "SNIPER_CONCURRENCY": "24",
    "SNIPER_DOMAIN_CONCURRENCY": "6",
    "SNIPER_TIMEOUT": "12",
    "SNIPER_CACHE_TTL": "86400",
    "PORT": "8080",
}


def _key() -> str:
    key = (os.environ.get("RENDER_API_KEY") or "").strip()
    if not key:
        sys.exit("RENDER_API_KEY is not set — get one at Render → Account Settings → API Keys")
    return key


def api(method: str, path: str, body: dict | None = None) -> object:
    url = API + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {_key()}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        sys.exit(f"Render API {exc.code} on {method} {path}: {detail[:800]}")


def load_env_file(path: str) -> dict:
    out = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def collect_env(local: dict) -> list[dict]:
    env: list[dict] = []
    for k in SECRET_KEYS:
        v = local.get(k)
        if v:
            env.append({"key": k, "value": v})
    for k, v in FIXED_ENV.items():
        env.append({"key": k, "value": v})
    return env


def find_owner() -> str:
    owners = api("GET", "/owners?limit=50")
    if not owners:
        sys.exit("No Render workspace found on this API key.")
    if len(owners) == 1:
        return owners[0]["owner"]["id"] if "owner" in owners[0] else owners[0]["id"]
    print("Workspaces:")
    for i, o in enumerate(owners):
        oo = o.get("owner", o)
        print(f"  [{i}] {oo.get('name')}  {oo.get('id')}")
    idx = int(input("Pick a workspace number: ").strip())
    oo = owners[idx].get("owner", owners[idx])
    return oo["id"]


def cmd_inspect(_args):
    owners = api("GET", "/owners?limit=50")
    print("workspaces:")
    for o in owners:
        oo = o.get("owner", o)
        print("  ", oo.get("id"), oo.get("name"))
    svcs = api("GET", "/services?limit=50")
    print("services:")
    for s in svcs or []:
        ss = s.get("service", s)
        print("  ", ss.get("id"), ss.get("name"), ss.get("type"),
              ss.get("serviceDetails", {}).get("url") or "")


def cmd_create(args):
    local = {}
    if args.env_file:
        local.update(load_env_file(args.env_file))
    for k in SECRET_KEYS:
        if os.environ.get(k):
            local[k] = os.environ[k]
    if not local.get("TELEGRAM_BOT_TOKEN"):
        sys.exit("TELEGRAM_BOT_TOKEN missing — put it in the environment or --env-file")

    owner = args.owner or find_owner()
    body = {
        "type": "web_service",
        "name": args.name,
        "ownerId": owner,
        "repo": args.repo,
        "branch": args.branch,
        "autoDeploy": "yes",
        "envVars": collect_env(local),
        "serviceDetails": {
            "env": "docker",
            "plan": args.plan,
            "region": args.region,
            "healthCheckPath": "/healthz",
            "envSpecificDetails": {
                "dockerfilePath": "./Dockerfile",
                "dockerContext": "./",
            },
        },
    }
    if args.disk_gb > 0:
        body["serviceDetails"]["disk"] = {
            "name": "ulp-data",
            "mountPath": "/data",
            "sizeGB": args.disk_gb,
        }

    svc = api("POST", "/services", body)
    sid = svc["id"]
    print("service created:", sid)
    deploy = api("POST", f"/services/{sid}/deploys", {"clearCache": "do_not_clear"})
    _wait_deploy(sid, deploy["id"], timeout=args.timeout)
    info = api("GET", f"/services/{sid}") or {}
    url = (info.get("serviceDetails") or {}).get("url") or ""
    print("URL:", url)
    print("health:", url.rstrip("/") + "/healthz")


def _wait_deploy(service_id: str, deploy_id: str, timeout: int = 900):
    t0 = time.time()
    last = ""
    while time.time() - t0 < timeout:
        d = api("GET", f"/services/{service_id}/deploys/{deploy_id}")
        status = (d or {}).get("status", "?")
        if status != last:
            print(f"  deploy {deploy_id}: {status}")
            last = status
        if status in ("live", "build_failed", "update_failed", "canceled", "deactivated"):
            if status != "live":
                sys.exit(f"Deploy ended with {status} — check the Render logs.")
            return
        time.sleep(10)
    sys.exit("Timed out waiting for the deploy — check the Render dashboard.")


def cmd_deploy(args):
    d = api("POST", f"/services/{args.service_id}/deploys", {"clearCache": "do_not_clear"})
    print("deploy started:", d["id"])
    _wait_deploy(args.service_id, d["id"], timeout=args.timeout)


def cmd_env(args):
    svcs = api("GET", f"/services/{args.service_id}/env-vars?limit=100") or []
    for item in svcs:
        ev = item.get("envVar", item)
        val = ev.get("value") or ""
        masked = (val[:4] + "…" + val[-2:]) if len(val) > 8 else "•••"
        print(f"{ev.get('key'):28} {masked if val else '(unset)'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("inspect").set_defaults(fn=cmd_inspect)

    c = sub.add_parser("create")
    c.add_argument("--repo", required=True, help="git repo URL Render can clone")
    c.add_argument("--branch", default="main")
    c.add_argument("--name", default="ulp-bot")
    c.add_argument("--owner", default="")
    c.add_argument("--plan", default="starter", choices=["free", "starter", "standard"])
    c.add_argument("--region", default="oregon")
    c.add_argument("--disk-gb", type=int, default=1)
    c.add_argument("--env-file", default="")
    c.add_argument("--timeout", type=int, default=900)
    c.set_defaults(fn=cmd_create)

    d = sub.add_parser("deploy")
    d.add_argument("service_id")
    d.add_argument("--timeout", type=int, default=900)
    d.set_defaults(fn=cmd_deploy)

    e = sub.add_parser("env")
    e.add_argument("service_id")
    e.set_defaults(fn=cmd_env)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
