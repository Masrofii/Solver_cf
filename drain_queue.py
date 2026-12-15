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
SCAN_LIMIT = 3000                    # messages to scan per channel


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


async def scan_channel(channel: str, db) -> int:
    """Scan one channel/chat for .txt ULP files and enqueue them all.
    Metadata dedupe: Telegram file_unique_id decides duplicates."""
    cl = await _get_user_client()
    if not cl:
        log("no user client — cannot scan")
        return 0
    # Resolve the peer first (numeric -100… ids need Telegram to know them)
    try:
        peer = await cl.resolve_peer(channel)
    except Exception as exc:
        log(f"scan {channel} resolve failed: {str(exc)[:120]}")
        # fall back to history without resolving (may still work for joins)
        peer = channel
    rows = []
    seen = 0
    try:
        async for msg in cl.get_chat_history(peer, limit=SCAN_LIMIT):
            seen += 1
            doc = getattr(msg, "document", None)
            if not doc:
                continue
            name = doc.file_name or ""
            low = name.lower()
            caption = (msg.caption or "").lower()
            if not low.endswith(".txt"):
                continue
            if "ulp" not in low and "ulp" not in caption and "combo" not in low:
                continue
            uid = doc.file_unique_id or f"{low}|{doc.file_size}"
            rows.append({
                "unique_id": uid,
                "name": name,
                "size": int(doc.file_size or 0),
                "chat_id": channel,
                "message_id": msg.id,
                "chat": str(channel),
            })
    except Exception as exc:
        log(f"scan {channel} failed: {str(exc)[:120]}")
    fresh = [r for r in rows if not db.is_ingested(r["unique_id"])]
    queued = db.queue_files(fresh) if fresh else 0
    log(f"scan {channel}: {seen} msgs · {len(rows)} ULP txt · "
        f"{len(rows)-len(fresh)} already ingested · {queued} newly queued")
    return queued


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", action="append", default=[],
                    help="channel/chat id to harvest (repeatable)")
    ap.add_argument("--workers", type=int, default=10)
    args = ap.parse_args()

    # ── 1) scan requested channels first ──────────────────────────────────
    for ch in args.channel:
        await scan_channel(ch, db_dump)

    # ── 2) drain the persistent queue ─────────────────────────────────────
    queue = db_dump.pending_queue(limit=20000)
    log(f"pending queue: {len(queue)} files")
    if not queue:
        log("nothing to do")
        return

    tmp = Path(tempfile.mkdtemp(prefix="drain_"))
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
            r = db_dump.insert_files([info["path"]], tag=row.get("name", ""))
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
