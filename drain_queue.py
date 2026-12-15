"""
drain_queue.py — one-off job: ingest every pending ULP from the persistent
queue into the combo DB. Runs to completion (no restart churn). Prints stats
to stdout for log inspection.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from tg_downloader import download_dump  # noqa: E402
import db_dump  # noqa: E402

WORKERS = 6
PER_FILE = 6 * 1024 * 1024 * 1024


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


async def main() -> None:
    queue = db_dump.pending_queue(limit=20000)
    log(f"pending queue: {len(queue)} files")
    if not queue:
        log("nothing to do")
        return

    tmp = Path(tempfile.mkdtemp(prefix="drain_"))
    dl_dir = tmp / "dl"
    dl_dir.mkdir(exist_ok=True)

    added = done = used = failed = 0
    q = asyncio.Queue()

    async def ingest_one(row):
        nonlocal added, done, used, failed
        size = int(row.get("size") or 0)
        if size > PER_FILE:
            failed += 1
            log(f"  skip {row.get('name','?')} — {size/1_048_576:.0f} MB over per-file")
            return
        name = os.path.basename(row.get("name") or "dump.txt")
        dest = str(dl_dir / f"{row.get('message_id', 0)}_{name}")
        try:
            info = await download_dump(row, dest, max_bytes=PER_FILE)
        except Exception as exc:
            failed += 1
            log(f"  dl fail {name}: {str(exc)[:100]}")
            return
        if not info or info.get("too_large"):
            failed += 1
            return
        try:
            r = db_dump.insert_files([info["path"]], tag=row.get("name", ""))
            added += r["added"]
        except Exception as exc:
            failed += 1
            log(f"  insert fail {name}: {str(exc)[:100]}")
            return
        try:
            os.remove(info["path"])
        except OSError:
            pass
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
    tasks = [asyncio.create_task(worker()) for _ in range(WORKERS)]
    t0 = time.time()
    log(f"started {len(queue)} files with {WORKERS} workers")
    while not q.empty():
        if done and done % 25 == 0:
            log(f"  {done}/{len(queue)} done · {added:,} combos · {used/1_048_576:.0f} MB · {time.time()-t0:.0f}s")
        await asyncio.sleep(5)
    for t in tasks:
        try:
            await asyncio.wait_for(t, timeout=900)
        except Exception:
            t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    qs = db_dump.queue_stats()
    ts = db_dump.stats()
    log(f"DONE: {done} files · {added:,} new combos · {failed} failed")
    log(f"QUEUE left: {qs.get('queued',0)} · TOTAL in DB: {ts['total']:,}")


if __name__ == "__main__":
    asyncio.run(main())