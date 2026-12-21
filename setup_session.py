"""setup_session.py -- one-off: create or verify the owner's Pyrogram session.

    python setup_session.py            # interactive (phone + code + 2FA)
    python setup_session.py --check    # verify USER_SESSION still logs in

Prints the session string once.  Put it in USER_SESSION and delete your shell
history; it is a full account credential.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any, Dict


def _creds() -> Dict[str, Any]:
    api_id = os.environ.get("API_ID")
    api_hash = os.environ.get("API_HASH")
    if not api_id or not api_hash:
        sys.exit("API_ID / API_HASH not set")
    return {"api_id": int(api_id), "api_hash": api_hash}


async def create(api_id: int, api_hash: str, name: str = "ulp_owner") -> str:
    from pyrogram import Client

    async with Client(name, api_id=api_id, api_hash=api_hash) as app:
        me = await app.get_me()
        print(f"signed in as {me.id} @{getattr(me, 'username', '')}", flush=True)
        return await app.export_session_string()


async def check(session: str, api_id: int, api_hash: str) -> bool:
    from pyrogram import Client

    async with Client("ulp_check", session_string=session, api_id=api_id,
                      api_hash=api_hash) as app:
        me = await app.get_me()
        print(f"OK: {me.id} @{getattr(me, 'username', '')} ({me.first_name})")
        return True


def main() -> None:  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--name", default="ulp_owner")
    args = ap.parse_args()
    creds = _creds()
    if args.check:
        session = os.environ.get("USER_SESSION")
        if not session:
            sys.exit("USER_SESSION not set")
        asyncio.run(check(session, creds["api_id"], creds["api_hash"]))
        return
    session = asyncio.run(create(creds["api_id"], creds["api_hash"], args.name))
    print("\nUSER_SESSION=" + session)
    print("\n(store it in the env, never in the repo)")


if __name__ == "__main__":  # pragma: no cover
    main()
