"""Verify every session line in owner_session.txt against Telegram.
Connects in-memory (does NOT touch the session file). Prints one line per
pool account. Exits 0 if at least one account is valid, 1 if none are."""
import asyncio, os, sys
for _s in (sys.stdout, sys.stderr):          # Windows console is cp1252; our names can be Arabic
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")
asyncio.set_event_loop(asyncio.new_event_loop())          # py3.14 + pyrogram workaround
from pyrogram import Client                                 # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
API_ID   = int(os.environ.get("TELEGRAM_API_ID",   "2040"))
API_HASH = os.environ.get("TELEGRAM_API_HASH", "b18441a1ff607e10a989891a5462e627")

async def main():
    with open(os.path.join(HERE, "owner_session.txt")) as f:
        lines = [ln.strip() for ln in f if ln.strip()]
    print(f"SESSION_LINES={len(lines)}", flush=True)
    ok = 0
    for i, s in enumerate(lines, 1):
        try:
            c = Client(name=f"verify{i}", api_id=API_ID, api_hash=API_HASH,
                       in_memory=True, session_string=s)
            await c.connect()
            try:
                me = await c.get_me()
                print(f"LINE {i}: VERIFY_OK user_id={me.id} first_name={me.first_name} "
                      f"username={me.username}", flush=True)
                ok += 1
            finally:
                await c.disconnect()
        except Exception as e:
            print(f"LINE {i}: VERIFY_FAILED {type(e).__name__}: {e}", flush=True)
    print(f"POOL_VALID={ok}/{len(lines)}", flush=True)
    return ok > 0

if __name__ == "__main__":
    try:
        good = asyncio.get_event_loop().run_until_complete(main())
        print("EXIT_OK" if good else "EXIT_FAILED", flush=True)
        sys.exit(0 if good else 1)
    except SystemExit:
        raise
    except Exception as e:
        print(f"VERIFY_FAILED {type(e).__name__}: {e}", flush=True)
        sys.exit(1)
