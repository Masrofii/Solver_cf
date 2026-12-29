"""
Optional: run once on your machine/host to generate a bot-wide user session string.

  python3 bot/setup_session.py

Copy the printed SESSION STRING and add it as an env var:
  Key:   TELEGRAM_USER_SESSION
  Value: <the printed string>

After that restart the bot — downloads will use your user account (full speed).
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

    # Save next to the script: tg_downloader.py auto-injects this file when
    # TELEGRAM_USER_SESSION is not set, so committing it is all that's needed.
    session_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "owner_session.txt")
    with open(session_path, "w", encoding="utf-8") as f:
        f.write(session_string)

    print("\n" + "=" * 55)
    print(" SESSION STRING saved to: " + session_path)
    print("=" * 55)
    print("It is also printed below:")
    print(session_string)
    print("\nInject it into the live bot (pick one):")
    print("  1. git add owner_session.txt + commit + push  → auto-deploys,")
    print("     the downloader picks the file up on startup (no env var).")
    print("  2. Render dashboard → Environment → TELEGRAM_USER_SESSION = the string.")
    print("  3. Paste it into the bot:  /connect <string>")


if __name__ == "__main__":
    asyncio.run(main())
