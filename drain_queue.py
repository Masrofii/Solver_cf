"""
drain_queue.py — one-off Render job: harvest ULP files from a channel (and any
pending queue rows), then ingest everything into the combo DB with heavy
parallelism. Runs to completion — no restart churn. All on Render.

Usage (job startCommand):
  python -u drain_queue.py                       # drain persistent queue only
  python -u drain_queue.py --channel -1004363569216   # scan channel + queue, then drain
  python -u drain_queue.py --channel -1004363569216 --workers 10
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from tg_downloader import download_dump, _get_user_client  # noqa: E402
import db_dump  # noqa: E402

PER_FILE = 10 * 1024 * 1024 * 1024   # up to 10 GB per file
SCAN_LIMIT = 12000                   # messages to scan per channel (history)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


async def ensure_joined(cl, target: str):
    """Join a chat by invite link / username, or find it in dialogs.
    Returns a usable chat id (int) or the original target."""
    t = (target or "").strip()
    # invite link: https://t.me/+HASH
    if "t.me/+" in t:
        h = t.split("t.me/+", 1)[1].split("/")[0].split("?")[0]
        try:
            from pyrogram import raw
            r = await cl.invoke(raw.functions.messages.ImportChatInvite(hash=h))
            chats = getattr(r, "chats", []) or []
            for c in chats:
                log(f"joined invite -> chat {c.id} title={getattr(c, 'title', '')}")
                return c.id
        except Exception as exc:
            s = str(exc)
            if "USER_ALREADY_PARTICIPANT" in s or "already" in s.lower():
                log("invite: already participant")
            else:
                log(f"invite join: {s[:140]}")
    # username / @handle / numeric id via get_chat
    try:
        chat = await cl.get_chat(t)
        log(f"resolved {t} -> {chat.id} title={getattr(chat, 'title', '') or getattr(chat, 'first_name', '')}")
        return chat.id
    except Exception:
        pass
    # numeric id or title fragment: scan dialogs (also primes the peer cache)
    try:
        async for d in cl.get_dialogs(limit=0):
            c = d.chat
            title = getattr(c, "title", None) or getattr(c, "first_name", "") or ""
            uname = getattr(c, "username", "") or ""
            if str(c.id) == t or t.lower() in title.lower() or t.lower() == uname.lower():
                log(f"dialog match: {c.id} title={title} @{uname}")
                return c.id
    except Exception as exc:
        log(f"dialog scan: {str(exc)[:120]}")
    return t


async def find_channels(cl, needle: str):
    """Find chats in dialogs whose title contains `needle`."""
    out = []
    try:
        async for d in cl.get_dialogs(limit=0):
            c = d.chat
            title = getattr(c, "title", None) or getattr(c, "first_name", "") or ""
            if needle.lower() in title.lower():
                log(f"find: {c.id} title={title} @{getattr(c, 'username', '') or ''}")
                out.append(c)
    except Exception as exc:
        log(f"find {needle}: {str(exc)[:120]}")
    return out


async def scan_channel(channel, db) -> int:
    """Scan one channel/chat for .txt ULP files and enqueue them all.
    Metadata dedupe: Telegram file_unique_id decides duplicates."""
    cl = await _get_user_client()
    if not cl:
        log("no user client — cannot scan")
        return 0
    peer = await ensure_joined(cl, str(channel))
    # NOTE: pass the plain int/str id to search/history — passing an
    # InputPeer object triggers "type 'InputPeerChannel' is not supported".
    peer_obj = peer
    rows: dict[str, dict] = {}
    seen = 0

    def consider(msg):
        doc = getattr(msg, "document", None)
        if not doc:
            return
        name = doc.file_name or ""
        low = name.lower()
        caption = (msg.caption or "").lower()
        if not low.endswith(".txt"):
            return
        if "ulp" not in low and "ulp" not in caption and "combo" not in low:
            return
        uid = doc.file_unique_id or f"{low}|{doc.file_size}"
        if uid in rows:
            return
        rows[uid] = {
            "unique_id": uid,
            "name": name,
            "size": int(doc.file_size or 0),
            "chat_id": str(peer),
            "message_id": msg.id,
            "chat": str(peer),
        }

    # 1) server-side document search across the whole chat (fast, complete)
    try:
        from pyrogram import enums
        for q in ("ulp", "combo"):
            async for msg in cl.search_messages(
                    peer_obj, query=q,
                    filter=enums.MessagesFilter.DOCUMENT, limit=2000):
                seen += 1
                consider(msg)
    except Exception as exc:
        log(f"search {channel}: {str(exc)[:120]}")

    # 2) newest-history sweep as a safety net
    try:
        async for msg in cl.get_chat_history(peer_obj, limit=SCAN_LIMIT):
            seen += 1
            consider(msg)
    except Exception as exc:
        log(f"history {channel} failed: {str(exc)[:120]}")

    all_rows = list(rows.values())
    try:
        db.record_channel(str(peer), str(peer), "", len(all_rows))
    except Exception:
        pass
    fresh = [r for r in all_rows if not db.is_ingested(r["unique_id"])]
    queued = db.queue_files(fresh) if fresh else 0
    log(f"scan {channel} (peer={peer}): {seen} msgs seen · {len(all_rows)} ULP txt · "
        f"{len(all_rows)-len(fresh)} already ingested · {queued} newly queued")
    return queued


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", action="append", default=[],
                    help="channel/chat id, @username or t.me/+invite to harvest (repeatable)")
    ap.add_argument("--join", action="append", default=[],
                    help="invite link/username to join before scanning (repeatable)")
    ap.add_argument("--find", action="append", default=[],
                    help="substring of channel title to find in dialogs and harvest (repeatable)")
    ap.add_argument("--workers", type=int, default=16)
    args = ap.parse_args()

    # ── 1) join + find + scan requested channels first ────────────────────
    cl = await _get_user_client()
    for inv in args.join:
        if cl:
            await ensure_joined(cl, inv)
    for needle in args.find:
        if cl:
            for chat in await find_channels(cl, needle):
                await scan_channel(chat.id, db_dump)
    for ch in args.channel:
        await scan_channel(ch, db_dump)

    # ── 2) drain the persistent queue ─────────────────────────────────────
    queue = db_dump.pending_queue(limit=20000)
    log(f"pending queue: {len(queue)} files")
    if not queue:
        log("nothing to do")
        return

    base = "/data" if Path("/data").is_dir() else None
    tmp = Path(tempfile.mkdtemp(prefix="drain_", dir=base))
    dl_dir = tmp / "dl"
    dl_dir.mkdir(exist_ok=True)

    workers = max(1, min(args.workers, 32))
    added = done = used = failed = 0
    q: asyncio.Queue = asyncio.Queue()

    async def ingest_one(row):
        nonlocal added, done, used, failed
        size = int(row.get("size") or 0)
        if size > PER_FILE:
            failed += 1
            log(f"  skip {row.get('name','?')[:50]} — {size/1_048_576:.0f} MB over cap")
            return
        name = os.path.basename(row.get("name") or "dump.txt")
        dest = str(dl_dir / f"{row.get('message_id', 0)}_{name}")
        try:
            info = await download_dump(row, dest, max_bytes=PER_FILE)
        except Exception as exc:
            failed += 1
            log(f"  dl fail {name[:40]}: {str(exc)[:100]}")
            return
        if not info or info.get("too_large"):
            failed += 1
            return
        try:
            r = await asyncio.to_thread(
                db_dump.insert_files, [info["path"]], tag=row.get("name", ""))
            added += r["added"]
        except Exception as exc:
            failed += 1
            log(f"  insert fail {name[:40]}: {str(exc)[:100]}")
            return
        try:
            os.remove(info["path"])
        except OSError:
            pass
        # metadata dedupe: never re-pull this Telegram file again
        db_dump.mark_ingested(row.get("unique_id") or "", row.get("name") or "", size)
        db_dump.mark_queue_done(row.get("unique_id") or "")
        done += 1
        used += size

    async def worker():
        while True:
            try:
                row = await q.get()
            except Exception:
                return
            try:
                await ingest_one(row)
            finally:
                q.task_done()

    for row in queue:
        q.put_nowait(row)
    tasks = [asyncio.create_task(worker()) for _ in range(workers)]
    t0 = time.time()
    log(f"started {len(queue)} files with {workers} workers")
    last_log = 0
    while not q.empty():
        if done and done - last_log >= 10:
            last_log = done
            log(f"  {done}/{len(queue)} done · {added:,} combos · "
                f"{used/1_048_576:.0f} MB · {time.time()-t0:.0f}s")
        await asyncio.sleep(5)
    for t in tasks:
        try:
            await asyncio.wait_for(t, timeout=1800)
        except Exception:
            t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    qs = db_dump.queue_stats()
    ts = db_dump.stats()
    log(f"DONE: {done} files · {added:,} new combos · {failed} failed · "
        f"{time.time()-t0:.0f}s")
    log(f"QUEUE left: {qs.get('queued',0)} · TOTAL in DB: {ts['total']:,}")


if __name__ == "__main__":
    asyncio.run(main())
