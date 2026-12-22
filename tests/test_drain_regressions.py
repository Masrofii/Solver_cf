"""Pre-deploy hardening regressions for the drain worker (critic findings).

* run_job must drive an async fetcher on a fresh event loop: the drain loop
  runs on a worker thread, and get_event_loop() raises RuntimeError there on
  Python >= 3.10 (confirmed empirically on 3.14.5).
* run_forever must survive a transient DB error instead of killing the drain
  thread for the whole process lifetime.
* worker_main must open exactly one Pyrogram client for the whole run
  (per-file reconnect would burn the catch-up on handshakes).
* tg_downloader env parsing must not crash on a non-numeric API_ID, and
  session_configured() must require the full credential triple.

pyrogram is never imported here: tg_downloader keeps it behind lazy imports,
so tests stub user_client / download_media_fast on the module.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

import db_dump
import drain_queue
import tg_downloader


def _fresh_db():
    db_dump.reset()
    d = tempfile.mkdtemp(prefix="drain_test_")
    path = os.path.join(d, "combo_db.sqlite")
    db_dump.DB_PATH = path       # default conn() target for the worker threads
    c = db_dump.init_db(path)
    return d, c


def _restore_db_path():
    db_dump.DB_PATH = os.environ.get("COMBO_DB_PATH", "./combo_db.sqlite")


class TestAsyncFetcherOffMainThread(unittest.TestCase):
    """The fetcher returns a coroutine; run_job must complete it even when
    called from a non-main thread (the real drain path)."""

    def test_run_job_async_fetcher_from_worker_thread(self):
        d, c = _fresh_db()
        try:
            async def fetch(job, dest):
                with open(dest, "w", encoding="utf-8") as fh:
                    fh.write("example.com:alice:secret\n")
                return {"ok": True, "path": dest}

            proc = drain_queue.Processor(fetcher=fetch, workdir=os.path.join(d, "work"))
            job = {"id": 1, "item_path": os.path.join(d, "missing.txt"),
                   "item_ref": "1:2"}
            results = []
            t = threading.Thread(target=lambda: results.append(proc.run_job(job)))
            t.start()
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
            self.assertEqual(len(results), 1)
            self.assertTrue(
                results[0].get("ok"),
                f"an async fetcher must work off the main thread: {results[0].get('error')}",
            )
            self.assertEqual(results[0]["inserted"], 1)
            self.assertEqual(db_dump.count_combos(db=c), 1)
        finally:
            db_dump.reset()
            _restore_db_path()
            shutil.rmtree(d, ignore_errors=True)


class TestRunForeverResilience(unittest.TestCase):
    """A transient DB error must be retried, not fatal to the drain thread."""

    def test_transient_db_error_does_not_kill_loop(self):
        d, c = _fresh_db()
        try:
            calls = {"n": 0}

            def flaky(n=50, worker_id=None, now=None, kinds=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise sqlite3.OperationalError("database is locked")
                return []

            proc = drain_queue.Processor(workdir=os.path.join(d, "work"))
            with mock.patch.object(db_dump, "claim_queue_batch", flaky):
                drain_queue.run_forever(proc, max_batches=1, idle_sleep=0.05)
            self.assertEqual(
                calls["n"], 2,
                "the failed claim must be retried instead of killing the loop",
            )
        finally:
            db_dump.reset()
            _restore_db_path()
            shutil.rmtree(d, ignore_errors=True)


class TestWorkerClientReuse(unittest.TestCase):
    """One Pyrogram client for the whole run, closed on exit."""

    def test_single_client_across_jobs(self):
        d, c = _fresh_db()
        try:
            c.execute("INSERT INTO queue(item_path, item_kind, item_ref, status, created_at)"
                      " VALUES('/nonexistent/f1.txt','file','1:2','queued',0)")
            c.execute("INSERT INTO queue(item_path, item_kind, item_ref, status, created_at)"
                      " VALUES('/nonexistent/f2.txt','file','1:2','queued',0)")

            created = {"n": 0}

            class StubClient:
                connected = True

                def __init__(self):
                    self.disconnected = False

                async def start(self):
                    pass

                async def get_messages(self, chat, msg):
                    return ("fake", chat, msg)

                async def disconnect(self):
                    self.disconnected = True

            def fake_user_client(name="ulp_worker"):
                created["n"] += 1
                created["last"] = StubClient()
                return created["last"]

            async def fake_download(client, msg, dest, log=None):
                with open(dest, "w", encoding="utf-8") as fh:
                    fh.write(f"example.com:{os.path.basename(dest)}:secret\n")
                return {"ok": True, "path": dest}

            with mock.patch.object(tg_downloader, "user_client", fake_user_client), \
                    mock.patch.object(tg_downloader, "download_media_fast", fake_download):
                drain_queue.worker_main(max_batches=1)

            self.assertEqual(
                created["n"], 1,
                "the worker must open exactly one TG client for the whole run, not one per file",
            )
            self.assertTrue(
                created["last"].disconnected,
                "the client must be closed when the worker exits",
            )
            self.assertEqual(db_dump.count_combos(db=c), 2)
            self.assertEqual(
                c.execute("SELECT COUNT(*) FROM queue WHERE status='done'").fetchone()[0], 2,
            )
        finally:
            db_dump.reset()
            _restore_db_path()
            shutil.rmtree(d, ignore_errors=True)

    def test_worker_main_on_loopless_thread(self):
        """Live regression 6af6280: pyrogram's first import on a thread runs
        sync.py at module level, and that calls asyncio.get_event_loop().
        bot.py runs worker_main on the dedicated 'inline-drain' thread, which
        has no current loop, so the import raised RuntimeError and killed the
        drain at startup.  worker_main must establish the loop before the
        client (and its pyrogram import) happens."""
        d, c = _fresh_db()
        try:
            c.execute("INSERT INTO queue(item_path, item_kind, item_ref, status, created_at)"
                      " VALUES('/nonexistent/f1.txt','file','1:2','queued',0)")
            c.commit()

            observed = {}

            class StubClient:
                connected = True

                def __init__(self):
                    self.disconnected = False

                async def start(self):
                    pass

                async def get_messages(self, chat, msg):
                    return ("fake", chat, msg)

                async def disconnect(self):
                    self.disconnected = True

            def fake_user_client(name="ulp_worker"):
                # mimic pyrogram/sync.py import-time behaviour on this thread:
                observed["loop"] = asyncio.get_event_loop()
                observed["client"] = StubClient()
                return observed["client"]

            async def fake_download(client, msg, dest, log=None):
                with open(dest, "w", encoding="utf-8") as fh:
                    fh.write("example.com:alice:secret\n")
                return {"ok": True, "path": dest}

            crashes = []

            def runner():
                asyncio.set_event_loop(None)  # loopless thread, like 'inline-drain'
                try:
                    with mock.patch.object(tg_downloader, "user_client", fake_user_client), \
                            mock.patch.object(tg_downloader, "download_media_fast", fake_download):
                        drain_queue.worker_main(max_batches=1)
                except BaseException as e:  # noqa: BLE001 - captured, asserted below
                    crashes.append(e)

            t = threading.Thread(target=runner)
            t.start()
            t.join(timeout=60)
            self.assertFalse(t.is_alive(), "worker_main must finish in bounded time")
            self.assertEqual(
                crashes, [],
                f"worker_main crashed on a loopless thread: {crashes!r}",
            )
            self.assertIsNotNone(
                observed.get("client"),
                "the client must be created even when the thread starts without a loop",
            )
            self.assertIsInstance(
                observed["loop"], asyncio.AbstractEventLoop,
                "get_event_loop() must return the worker's loop, not raise",
            )
            self.assertTrue(observed["client"].disconnected,
                            "the client must be closed when the worker exits")
            self.assertEqual(db_dump.count_combos(db=c), 1)
            self.assertEqual(
                c.execute("SELECT COUNT(*) FROM queue WHERE status='done'").fetchone()[0], 1,
            )
        finally:
            db_dump.reset()
            _restore_db_path()
            shutil.rmtree(d, ignore_errors=True)


class TestTgDownloaderEnvHardening(unittest.TestCase):
    """A non-numeric API_ID must not crash import-time env parsing, and
    session_configured() must demand the full credential triple."""

    def test_bad_api_id_is_coerced_to_zero(self):
        with mock.patch.dict(os.environ, {
                "API_ID": "not-a-number", "API_HASH": "abc", "USER_SESSION": "sess"},
                clear=False):
            session, api_id, api_hash = tg_downloader._env_session_and_creds()
            self.assertEqual((session, api_id, api_hash), ("sess", 0, "abc"))

    def test_session_configured_needs_full_triple(self):
        with mock.patch.dict(os.environ, {
                "USER_SESSION": "s", "API_ID": "123", "API_HASH": "h",
                "TELEGRAM_USER_SESSION": "", "TELEGRAM_API_ID": "",
                "TELEGRAM_API_HASH": ""}, clear=False):
            self.assertTrue(tg_downloader.session_configured())
        with mock.patch.dict(os.environ, {
                "USER_SESSION": "s", "API_ID": "123", "API_HASH": "",
                "TELEGRAM_USER_SESSION": "", "TELEGRAM_API_ID": "",
                "TELEGRAM_API_HASH": ""}, clear=False):
            self.assertFalse(
                tg_downloader.session_configured(),
                "a session without an api hash must not count as configured",
            )
        with mock.patch.dict(os.environ, {
                "USER_SESSION": "", "API_ID": "", "API_HASH": ""}, clear=False):
            self.assertFalse(tg_downloader.session_configured())


class TestDrainFailureVisibility(unittest.TestCase):
    """The logs must say WHY a job failed, not just how many.

    Live finding (3de6dec): batches logged '0/50 ok' for the whole legacy
    catch-up with no trace of the reason.  The batch line now carries the
    first error texts, and worker_main prints a one-shot queue snapshot
    (counts + top failure notes from the `note` column) at startup.
    """

    def test_failure_notes_reach_the_log(self):
        d, c = _fresh_db()
        try:
            c.execute("INSERT INTO queue(item_path, item_kind, item_ref,"
                      " status, created_at, note)"
                      " VALUES('/old/f.txt','file','9:9','failed',0,"
                      "'legacy failure reason')")
            c.execute("INSERT INTO queue(item_path, item_kind, item_ref,"
                      " status, created_at)"
                      " VALUES('/missing/f.txt','file','1:2','queued',0)")
            c.commit()

            class StubClient:
                connected = True

                def __init__(self):
                    self.disconnected = False

                async def start(self):
                    pass

                async def get_messages(self, chat, msg):
                    raise RuntimeError("boom")

                async def disconnect(self):
                    self.disconnected = True

            async def fake_download(client, msg, dest, log=None):
                return {"ok": False, "error": "no media"}

            buf = io.StringIO()
            with mock.patch.object(tg_downloader, "user_client",
                                   lambda name="ulp_worker": StubClient()), \
                    mock.patch.object(tg_downloader, "download_media_fast",
                                       fake_download):
                with contextlib.redirect_stdout(buf):
                    drain_queue.worker_main(max_batches=1)
            out = buf.getvalue()

            self.assertIn("[drain] queue state:", out,
                          "the one-shot queue snapshot must be logged at startup")
            self.assertIn("queued=1", out)
            self.assertIn("failed=1", out)
            self.assertIn("legacy failure reason", out,
                          "top failure notes must be surfaced")
            self.assertIn("[drain] batch: 0/1 ok", out)
            self.assertIn("boom", out,
                         "the batch line must carry the per-job error text")
        finally:
            db_dump.reset()
            _restore_db_path()
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
