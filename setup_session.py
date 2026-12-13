"""
Run this ONCE in the Replit Shell to generate a Telegram user session string.

  python3 bot/setup_session.py

Copy the printed SESSION STRING and add it as a secret:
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

    print("\n" + "=" * 55)
    print(" SESSION STRING (copy everything between the lines):")
    print("=" * 55)
    print(session_string)
    print("=" * 55)
    print("\nAdd this as a Replit secret:")
    print("  Key:   TELEGRAM_USER_SESSION")
    print("  Value: <the string above>")
    print("\nThen restart the Telegram Bot workflow.")


if __name__ == "__main__":
    asyncio.run(main())
