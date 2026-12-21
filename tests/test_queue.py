"""Claim-queue acceptance: crash-safe, no duplicate work, stale reclaim at 900 s."""

from __future__ import annotations

import os
import threading
import time
import unittest

from _util import TempDB
import db_dump


class TestClaimQueue(unittest.TestCase):
    def test_batch_claim_and_stats(self):
        with TempDB():
            for i in range(120):
                db_dump.enqueue(f"/tmp/file_{i}.txt", kind="file")
            stats = db_dump.queue_stats()
            self.assertEqual(stats["queued"], 120)

            batch = db_dump.claim_queue_batch(n=50, worker_id="w1")
            self.assertEqual(len(batch), 50)
            self.assertTrue(all(j["worker_id"] == "w1" for j in batch))
            stats = db_dump.queue_stats()
            self.assertEqual((stats["queued"], stats["claimed"]), (70, 50))

            second = db_dump.claim_queue_batch(n=50, worker_id="w2")
            self.assertEqual(len(second), 50)
            self.assertFalse({j["id"] for j in batch} & {j["id"] for j in second})

    def test_default_worker_id_is_hostname_pid(self):
        with TempDB():
            db_dump.enqueue("/tmp/a.txt")
            job = db_dump.claim_queue_batch(n=1)[0]
            self.assertEqual(job["worker_id"], f"{db_dump.host_tag()}_{os.getpid()}")

    def test_crash_mid_batch_no_duplicate_then_stale_reclaim(self):
        with TempDB():
            for i in range(10):
                db_dump.enqueue(f"/tmp/c_{i}.txt")
            now = time.time()
            first = db_dump.claim_queue_batch(n=10, worker_id="w1", now=now)
            self.assertEqual(len(first), 10)

            # worker "crashes": nothing is marked done
            again = db_dump.claim_queue_batch(n=10, worker_id="w2", now=now + 1)
            self.assertEqual(again, [], "a live claim must not be handed out twice")
            self.assertEqual(db_dump.queue_stats()["queued"], 0)

            # still inside the window
            self.assertEqual(db_dump.claim_queue_batch(n=10, worker_id="w2",
                                                       now=now + 899), [])

            # window passed -> reclaimed, by a new worker
            reclaimed = db_dump.claim_queue_batch(n=10, worker_id="w3", now=now + 901)
            self.assertEqual(len(reclaimed), 10)
            self.assertEqual({j["id"] for j in reclaimed}, {j["id"] for j in first})
            self.assertTrue(all(j["worker_id"] == "w3" for j in reclaimed))
            self.assertTrue(all(j["attempts"] == 2 for j in reclaimed))

    def test_mark_done_and_ingest_is_one_transaction(self):
        with TempDB():
            db_dump.enqueue("/tmp/batch_1.txt")
            job = db_dump.claim_queue_batch(n=1, worker_id="w1")[0]
            lines = [
                "https://a.example:alice:secret1",
                "https://b.example:bob:secret2",
                "https://a.example:alice:secret1",   # duplicate
                "",                                  # noise
            ]
            stats = db_dump.mark_queue_done_and_ingested(job["id"], lines, source="t")
            self.assertEqual(stats["inserted"], 2)
            self.assertEqual(stats["flipped"], 1)
            self.assertEqual(db_dump.count_combos(), 2)
            self.assertEqual(db_dump.queue_stats()["done"], 1)

            # replaying the same job inserts nothing new and flips nothing
            replay = db_dump.mark_queue_done_and_ingested(job["id"], lines)
            self.assertEqual(replay["inserted"], 0)
            self.assertEqual(replay["flipped"], 0)

    def test_rollback_leaves_nothing_half_done(self):
        with TempDB() as path:
            db_dump.enqueue("/tmp/x.txt")
            job = db_dump.claim_queue_batch(n=1, worker_id="w1")[0]

            class Exploding(list):
                def __iter__(self):
                    yield "https://ok.example:a:b"
                    raise RuntimeError("disk on fire")

            with self.assertRaises(Exception):
                db_dump.mark_queue_done_and_ingested(job["id"], Exploding())
            self.assertEqual(db_dump.count_combos(), 0)
            self.assertEqual(db_dump.queue_stats()["claimed"], 1)

    def test_failed_job_is_visible(self):
        with TempDB():
            db_dump.enqueue("/tmp/bad.txt")
            job = db_dump.claim_queue_batch(n=1)[0]
            db_dump.mark_queue_failed(job["id"], "no ulp lines found")
            stats = db_dump.queue_stats()
            self.assertEqual(stats["failed"], 1)
            row = db_dump.conn().execute("SELECT note FROM queue WHERE id=?",
                                         (job["id"],)).fetchone()
            self.assertIn("no ulp", row["note"])

    def test_concurrent_claimers_never_overlap(self):
        with TempDB():
            total = 300
            for i in range(total):
                db_dump.enqueue(f"/tmp/conc_{i}.txt")
            grabbed = []
            lock = threading.Lock()

            def worker(n):
                seen = []
                while True:
                    batch = db_dump.claim_queue_batch(n=25, worker_id=f"w{n}")
                    if not batch:
                        break
                    seen.extend(j["id"] for j in batch)
                with lock:
                    grabbed.extend(seen)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(len(grabbed), total)
            self.assertEqual(len(set(grabbed)), total, "a row was claimed twice")

    def test_large_batch_is_exactly_50(self):
        with TempDB():
            for i in range(75):
                db_dump.enqueue(f"/tmp/big_{i}.txt")
            self.assertEqual(len(db_dump.claim_queue_batch(n=50)), 50)
            self.assertEqual(len(db_dump.claim_queue_batch(n=50)), 25)
            self.assertEqual(len(db_dump.claim_queue_batch(n=50)), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
