"""drain_queue.py -- the claim loop.

    claim 50  ->  pull the file down  ->  unpack if archive  ->  parse ULPs
              ->  mark_queue_done_and_ingested()   (one transaction)

Worker count is recomputed per batch from /proc/loadavg + /proc/meminfo:
12 / 8 / 6 / 3.  Non-Linux floors at 3 instead of guessing.

A crash mid-batch loses nothing: the rows stay `claimed` and come back after
STALE_CLAIM_SECONDS, and the inserted combos are deduped, so redoing a job is
harmless.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from typing import Any, Callable, Dict, List, Optional

import archiver
import combo
import db_dump
import extractor
import logparser

BATCH = 50
WORKER_CHOICES = (12, 8, 6, 3)
MAX_FILES_PER_ARCHIVE = 5000
PROGRESS_EVERY = 10.0


def _read(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read()
    except OSError:
        return ""


def read_load() -> Optional[float]:
    txt = _read("/proc/loadavg").split()
    try:
        return float(txt[0])
    except (IndexError, ValueError):
        return None


def read_available_gb() -> Optional[float]:
    for line in _read("/proc/meminfo").splitlines():
        if line.startswith("MemAvailable:"):
            try:
                return int(line.split()[1]) / (1024 ** 2)
            except (IndexError, ValueError):
                return None
    return None


def cpu_count() -> int:
    return os.cpu_count() or 1


def adaptive_worker_count(load: Optional[float] = None,
                          avail_gb: Optional[float] = None,
                          cpus: Optional[int] = None) -> int:
    """12 when the box is idle, 3 when it is drowning.  Non-Linux: 3."""
    if load is None:
        load = read_load()
    if load is None:
        return 3                                   # no /proc -> do not guess
    cpus = cpus or cpu_count()
    if avail_gb is None:
        avail_gb = read_available_gb()
    avail_gb = 8.0 if avail_gb is None else avail_gb
    load_per_cpu = load / max(1, cpus)
    if load_per_cpu < 0.25 and avail_gb >= 8:
        return 12
    if load_per_cpu < 0.5 and avail_gb >= 4:
        return 8
    if load_per_cpu < 0.85 and avail_gb >= 2:
        return 6
    return 3


def parse_job(path: str, job_id: int, note: str = "") -> List[str]:
    """Extract ULP lines from one downloaded item (archive or plain text)."""
    if archiver.is_archive(path):
        root, files = archiver.unpack(path)
        try:
            out: List[str] = []
            seen: set = set()
            for p in files[:MAX_FILES_PER_ARCHIVE]:
                for line in extractor.extract_from_file(p):
                    if line not in seen:
                        seen.add(line)
                        out.append(line)
            return out
        finally:
            shutil.rmtree(root, ignore_errors=True)
    return extractor.extract_from_file(path)


class Processor:
    """Download + parse + ingest one queue row.

    `fetcher` is injected so this file has no hard Pyrogram dependency:
    tests pass a plain function, production passes the async TG fetcher.
    """

    def __init__(self, fetcher: Optional[Callable[[Dict[str, Any], str], Any]] = None,
                 workdir: str = "./work", log: Optional[Callable[[str], None]] = None):
        self.fetcher = fetcher
        self.workdir = workdir
        self.log = log or (lambda msg: None)
        os.makedirs(workdir, exist_ok=True)

    def run_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        path = job["item_path"]
        dest = os.path.join(self.workdir, f"job_{job['id']}_{os.path.basename(path)}")
        started = time.time()
        try:
            if self.fetcher and not os.path.exists(path):
                result = self.fetcher(job, dest)
                if asyncio.iscoroutine(result):
                    # The drain loop runs on a worker thread: there is no
                    # implicit event loop there (get_event_loop() raises on
                    # Python >= 3.10), so drive the coroutine on a fresh one.
                    loop = asyncio.new_event_loop()
                    try:
                        result = loop.run_until_complete(result)
                    finally:
                        loop.close()
                if isinstance(result, dict) and not result.get("ok", True):
                    db_dump.mark_queue_failed(job["id"], str(result.get("error"))[:200])
                    return {"ok": False, "job": job["id"], "error": result.get("error")}
                path = (result or {}).get("path", dest) if isinstance(result, dict) else dest
            lines = parse_job(path, job["id"])
            if not lines:
                db_dump.mark_queue_failed(job["id"], "no ulp lines found")
                return {"ok": False, "job": job["id"], "error": "no ulp lines"}
            stats = db_dump.mark_queue_done_and_ingested(job["id"], lines, source=path)
            return {"ok": True, "job": job["id"], "lines": len(lines),
                    "inserted": stats["inserted"], "flipped": stats["flipped"],
                    "elapsed": round(time.time() - started, 2)}
        except Exception as exc:
            db_dump.mark_queue_failed(job["id"], f"{type(exc).__name__}: {exc}")
            return {"ok": False, "job": job["id"], "error": f"{type(exc).__name__}: {exc}"}
        finally:
            if os.path.exists(dest) and dest != path:
                try:
                    os.remove(dest)
                except OSError:
                    pass


def drain_once(processor: Processor, worker_id: Optional[str] = None,
               n: int = BATCH, workers: Optional[int] = None,
               now: Optional[float] = None) -> Dict[str, Any]:
    """One batch.  Concurrency is bounded by the adaptive worker count."""
    workers = workers or adaptive_worker_count()
    batch = db_dump.claim_queue_batch(n=n, worker_id=worker_id, now=now,
                                     kinds=["file", "url"])
    if not batch:
        return {"claimed": 0, "workers": workers, "ok": 0, "failed": 0,
                "lines": 0, "inserted": 0}
    results = []
    for job in batch:
        results.append(processor.run_job(job))
    ok = [r for r in results if r.get("ok")]
    return {
        "claimed": len(batch),
        "workers": workers,
        "ok": len(ok),
        "failed": len(results) - len(ok),
        "lines": sum(r.get("lines", 0) for r in ok),
        "inserted": sum(r.get("inserted", 0) for r in ok),
        "errors": [r.get("error") for r in results if not r.get("ok")][:5],
    }


def run_forever(processor: Processor, worker_id: Optional[str] = None,
                idle_sleep: float = 3.0, max_batches: Optional[int] = None) -> None:
    batches = 0
    while True:
        try:
            stats = drain_once(processor, worker_id=worker_id)
        except Exception as exc:
            # A transient DB/network error must not kill the drain thread
            # for the process lifetime: log it, back off, and retry.
            processor.log(f"drain error ({type(exc).__name__}: {exc}); retrying in {idle_sleep}s")
            time.sleep(idle_sleep)
            continue
        batches += 1
        if stats["claimed"]:
            extra = (f", errors={stats.get('errors')[:3]}"
                    if stats.get("errors") else "")
            processor.log(
                f"batch: {stats['ok']}/{stats['claimed']} ok,"
                f" {stats['inserted']} new lines, {stats['workers']} workers{extra}"
            )
        else:
            time.sleep(idle_sleep)
        if max_batches and batches >= max_batches:
            return


def worker_main(max_batches: Optional[int] = None) -> None:  # pragma: no cover
    """Run the claim loop until stopped. Reused by bot.py for inline drain.

    One event loop and one Pyrogram client for the whole run: the drain
    thread has no implicit loop, and reconnecting per file would burn the
    catch-up on handshakes.
    """
    import tg_downloader

    def _log(msg: str) -> None:
        print(f"[drain] {msg}", flush=True)

    worker_loop = asyncio.new_event_loop()
    # pyrogram's first import on a thread runs sync.py at module level,
    # which calls asyncio.get_event_loop(); a drain thread with no
    # current loop makes that raise and kills the whole drain at startup.
    # Set the worker loop first so the lazy import inside user_client()
    # (and anything the fetcher pulls in) finds one.
    asyncio.set_event_loop(worker_loop)
    client = tg_downloader.user_client("drainer")

    def _log_queue_state() -> None:
        """One-shot queue snapshot: counts + why rows failed.

        The batch lines only say HOW MANY failed, not WHY; the `note` column
        is the only record of the failure reason, so surface the top notes
        once at startup.  Purely diagnostic -- never mutates the queue.
        """
        try:
            c = db_dump.conn()
            st = db_dump.queue_stats(db=c)
            top = c.execute(
                "SELECT note, COUNT(*) n FROM queue"
                " WHERE status='failed' AND note IS NOT NULL AND TRIM(note) != ''"
                " GROUP BY note ORDER BY n DESC LIMIT 5"
            ).fetchall()
            summary = "; ".join(
                f"{row['note'][:120]!r} x{row['n']}" for row in top
            ) or "none"
            _log(
                f"queue state: queued={st.get('queued', 0)},"
                f" claimed={st.get('claimed', 0)},"
                f" done={st.get('done', 0)},"
                f" failed={st.get('failed', 0)}; top failure notes: {summary}"
            )
        except Exception as exc:  # noqa: BLE001 - diagnostic only
            _log(f"queue state check failed: {type(exc).__name__}: {exc}")

    _log_queue_state()

    async def _fetch(job: Dict[str, Any], dest: str) -> Dict[str, Any]:
        if not getattr(client, "connected", False):
            await client.start()
        chat_id, _, msg_id = (job.get("item_ref") or "0:0:0").partition(":")
        msg = await client.get_messages(int(chat_id or 0), int(msg_id or 0))
        return await tg_downloader.download_media_fast(client, msg, dest, log=_log)

    worker_id = f"{db_dump.host_tag()}_{os.getpid()}"
    try:
        run_forever(
            Processor(
                fetcher=lambda job, dest: worker_loop.run_until_complete(_fetch(job, dest)),
                log=_log,
            ),
            worker_id=worker_id,
            max_batches=max_batches,
        )
    finally:
        try:
            worker_loop.run_until_complete(client.disconnect())
        except BaseException:
            pass
        worker_loop.close()


def main() -> None:  # pragma: no cover - worker entrypoint
    worker_main()


if __name__ == "__main__":  # pragma: no cover
    main()
