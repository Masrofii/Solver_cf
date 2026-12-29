"""
Optional: run on your machine to add a downloader account to the fast ⚡ pool.

  python3 setup_session.py

Login with a phone number, enter the code, and the exported session string is
APPENDED to owner_session.txt (one account per line — run it again for a
second account, and it becomes a multi-account download pool).

Then commit + push owner_session.txt — tg_downloader.py auto-injects the
whole pool on startup; no Render env var needed.
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from pyrogram import Client

API_ID   = int(os.environ.get("TELEGRAM_API_ID",  "2040"))
API_HASH = os.environ.get("TELEGRAM_API_HASH",     "b18441a1ff607e10a989891a5462e627")


async def main():
    print("=" * 55)
    print(" Telegram User Session Setup")
    print("=" * 55)
    print("This creates a session string for fast downloads.")
    print("You will receive a code on your Telegram account.\n")

    async with Client(
        name=":memory:",
        api_id=API_ID,
        api_hash=API_HASH,
        in_memory=True,
    ) as client:
        session_string = await client.export_session_string()

    # Append to the pool file: tg_downloader.py auto-injects owner_session.txt
    # (one session per line) when TELEGRAM_USER_SESSION is not set, so
    # committing it is all that's needed. Re-running for another account
    # just adds a line — the pool round-robins across all of them.
    session_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "owner_session.txt")
    existing: list[str] = []
    if os.path.exists(session_path):
        with open(session_path, "r", encoding="utf-8") as f:
            existing = [ln.strip() for ln in f if ln.strip()]
    if session_string in existing:
        print("\nThis account is already in the pool — nothing to do.")
    else:
        with open(session_path, "a", encoding="utf-8") as f:
            f.write("\n" if existing else "")   # separator when file not empty
            f.write(session_string)
            f.write("\n")
        existing.append(session_string)

    print("\n" + "=" * 55)
    print(" POOL now has %d downloader account(s)" % len(existing))
    print(" SESSION STRING appended to: " + session_path)
    print("=" * 55)
    print("It is also printed below:")
    print(session_string)
    print("\nInject it into the live bot (pick one):")
    print("  1. git add owner_session.txt + commit + push  → auto-deploys,")
    print("     the downloader round-robins the whole pool (no env var).")
    print("  2. Render dashboard → TELEGRAM_EXTRA_SESSIONS = the string")
    print("     (or TELEGRAM_USER_SESSION for the primary account).")
    print("  3. Paste it into the bot:  /connect <string>")


if __name__ == "__main__":
    asyncio.run(main())
