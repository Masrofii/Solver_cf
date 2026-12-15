"""
forward_drain.py — Render one-off job using a dedicated receiver bot.

Architecture (all on Render, nothing local):
  user session  --forwards-->  @Hmc_kitty_bot chat
  receiver bot (own fast MTProto client) downloads each forwarded .txt
  -> deduped insert into the combo DB on /data (metadata: file_unique_id).

Usage (job startCommand, FORWARD_BOT_TOKEN in service env):
  python -u forward_drain.py --channel -1004363569216 --find "Red Hub" --workers 4
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

import db_dump  # noqa: E402
import drain_queue as dq  # noqa: E402
from tg_downloader import _get_user_client, _prime_peer, fetch_and_ingest  # noqa: E402

BOT_USERNAME = os.environ.get("FORWARD_BOT_USERNAME", "Hmc_kitty_bot")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", action="append", default=[])
    ap.add_argument("--find", action="append", default=[])
    ap.add_argument("--workers", type=int, default=4,
                    help="concurrent bot downloads (keep small: media-DC auth race)")
    ap.add_argument("--batch", type=int, default=100)
    ap.add_argument("--snipe", action="store_true",
                    help="forward ONE message to the bot, then exit (worker ingests)")
    ap.add_argument("--snipe-chat", default="-1004363569216")
    ap.add_argument("--snipe-msg", type=int, default=5563)
    args = ap.parse_args()

    token = os.environ.get("FORWARD_BOT_TOKEN", "").strip()
    if not token:
        log("FORWARD_BOT_TOKEN not set — aborting")
        return

    # ── probe: which DB does this job see? ────────────────────────────────
    db_path = db_dump.COMBO_DB
    try:
        sz = os.path.getsize(db_path) / (1024 * 1024)
    except OSError:
        sz = -1
    log(f"DBPATH {db_path} size={sz:.1f}MB total={db_dump.count():,} "
        f"queue={db_dump.queue_stats()}")

    # ── 1) scan channels → enqueue ────────────────────────────────────────
    ucl = await _get_user_client()
    if not ucl:
        log("no user client — aborting")
        return
    me = await ucl.get_me()
    owner_uid = me.id

    if args.snipe:
        try:
            await ucl.send_message(BOT_USERNAME, "/start")
        except Exception:
            pass
        await _prime_peer(ucl, int(args.snipe_chat))
        await ucl.forward_messages(
            BOT_USERNAME, int(args.snipe_chat), [int(args.snipe_msg)])
        log(f"SNIPE forwarded msg {args.snipe_msg} -> @{BOT_USERNAME}; "
            "waiting 150s for worker receiver…")
        await asyncio.sleep(150)
        log("SNIPE job done")
        return

    for needle in args.find:
        for chat in await dq.find_channels(ucl, needle):
            await dq.scan_channel(chat.id, db_dump)
    for ch in args.channel:
        await dq.scan_channel(ch, db_dump)

    pending = db_dump.pending_queue(limit=20000)
    log(f"pending to forward: {len(pending)}")
    if not pending:
        log("nothing to forward")
        return

    # ── 2) receiver bot client (fast, own session) ────────────────────────
    from pyrogram import Client, filters

    sem = asyncio.Semaphore(max(1, args.workers))
    state = {"received": 0, "added": 0, "last_at": time.time()}

    bot_cl = Client(
        "fwd_recv",
        api_id=int(os.environ.get("TELEGRAM_API_ID", "2040")),
        api_hash=os.environ.get("TELEGRAM_API_HASH", ""),
        bot_token=token,
        no_updates=False,
        workers=64,
        max_concurrent_transmissions=20,
    )

    @bot_cl.on_message(filters.document)
    async def _on_doc(c, msg):
        try:
            if msg.from_user and msg.from_user.id != owner_uid:
                return
            async with sem:
                n = await fetch_and_ingest(c, msg, tag="forward:kitty")
            state["received"] += 1
            state["added"] += n
            state["last_at"] = time.time()
            if state["received"] % 25 == 0:
                log(f"bot received {state['received']} · +{state['added']:,} combos")
        except Exception as exc:
            log(f"bot handler error: {str(exc)[:140]}")

    await bot_cl.start()
    bot_me = await bot_cl.get_me()
    log(f"receiver bot up: @{bot_me.username} ({bot_me.id})")

    # open the chat so forwards land in an existing conversation
    try:
        await ucl.send_message(BOT_USERNAME, "/start")
    except Exception as exc:
        log(f"/start to bot: {str(exc)[:100]}")

    # ── 3) forward every pending file to the bot, in batches ──────────────
    by_chat: dict[str, list[dict]] = {}
    for row in pending:
        by_chat.setdefault(str(row.get("chat_id")), []).append(row)

    forwarded = 0
    t0 = time.time()
    for chat_id, rows in by_chat.items():
        try:
            from_chat = int(chat_id)
        except Exception:
            from_chat = chat_id
        for i in range(0, len(rows), args.batch):
            chunk = rows[i:i + args.batch]
            ids = [int(r["message_id"]) for r in chunk]
            try:
                await ucl.forward_messages(BOT_USERNAME, from_chat, ids)
                forwarded += len(ids)
                log(f"forwarded {forwarded}/{len(pending)} "
                    f"(+{state['received']} received, {time.time()-t0:.0f}s)")
            except Exception as exc:
                log(f"forward batch @{chat_id} failed: {str(exc)[:140]}")
            await asyncio.sleep(1)

    # ── 4) wait for the bot to finish downloading ─────────────────────────
    log(f"all forwarded ({forwarded}). waiting for bot downloads…")
    while time.time() - state["last_at"] < 180 and state["received"] < forwarded:
        await asyncio.sleep(5)
        if state["received"] % 50 == 0:
            log(f"waiting… received {state['received']}/{forwarded} "
                f"· +{state['added']:,} combos")

    try:
        await bot_cl.stop()
    except Exception:
        pass

    qs = db_dump.queue_stats()
    ts = db_dump.stats()
    log(f"DONE: forwarded={forwarded} received={state['received']} "
        f"added={state['added']:,}")
    log(f"QUEUE left: {qs.get('queued', 0)} · TOTAL in DB: {ts['total']:,}")
    log(f"INGESTED files: {ts['ingested']}")


if __name__ == "__main__":
    asyncio.run(main())
