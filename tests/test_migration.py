"""Migration acceptance tests: v0 production DBs must boot under v1 code.

Covers the two crash/data-loss risks that blocked the Render deploy:
  * combo_db.sqlite v0 (combos k/v/src/n/added) -> v1 (line/url/username/password)
  * keys.db v0 (users user_id/plan/expires_at ISO) -> v1 (uid INTEGER, REAL ts)

Every test builds a byte-faithful v0 file, runs the v1 init path, and asserts:
no crash, original data preserved in *_v0, rows carried over with correct
types, and idempotence on a second boot.  The combo row copy and field
backfill are deferred to the resumable background pipeline
(start_combo_backfill), so these tests also encode that contract: init_db
never blocks on row counts, pending v0 dump_queue rows migrate into the v1
queue, and a killed/restarted boot resumes from the watermarks instead of
re-scanning.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone

import db_dump
import keys

# --------------------------------------------------------------------------- #
# fixtures: byte-faithful v0 schemas (from git history 8ebb757 / 892a8b1)
# --------------------------------------------------------------------------- #

COMBO_V0_DDL = """
CREATE TABLE combos (
    k     TEXT PRIMARY KEY,          -- item.lower()  (dedupe key)
    v     TEXT,                      -- original line
    src   TEXT,
    n     INTEGER,
    added REAL
);
CREATE INDEX idx_combos_v     ON combos(v);
CREATE INDEX idx_combos_src   ON combos(src);
CREATE INDEX idx_combos_added ON combos(added);
CREATE TABLE ingested (path TEXT PRIMARY KEY, ingested_at REAL);
CREATE TABLE dump_queue (
    unique_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    size        INTEGER NOT NULL,
    chat_id     TEXT,
    message_id  INTEGER,
    chat_label  TEXT,
    state       TEXT NOT NULL DEFAULT 'queued',
    queued_at   REAL NOT NULL
);
"""

DEFAULT_COMBOS = [
    ("example.com:alice:secret".lower(), "example.com:alice:secret", "test", 1, 1700000000.0),
    ("plainline", "plainline", "test", 1, 1700000001.0),
]

# pending v0 dump_queue rows: a name collision (u1/u2), an empty name (u3),
# and a 'done' row (u4) that must never be copied.
QUEUE_ROWS = [
    ("u1", "a.txt", 100, "111", 5, "Saved", "queued", 1700000000.0),
    ("u2", "a.txt", 200, "222", 6, "Saved", "queued", 1700000001.0),
    ("u3", "",    300, "333", 7, "Saved", "queued", 1700000002.0),
    ("u4", "b.txt", 400, "444", 8, "Saved", "done",   1700000003.0),
]


def build_v0_combo_db(path: str, combos=None, queue_rows=None) -> None:
    c = sqlite3.connect(path)
    c.executescript(COMBO_V0_DDL)
    c.executemany(
        "INSERT INTO combos(k, v, src, n, added) VALUES(?,?,?,?,?)",
        DEFAULT_COMBOS if combos is None else combos,
    )
    if queue_rows:
        c.executemany(
            "INSERT INTO dump_queue(unique_id, name, size, chat_id, message_id,"
            " chat_label, state, queued_at) VALUES(?,?,?,?,?,?,?,?)",
            queue_rows,
        )
    c.commit()
    c.close()


KEYS_V0_DDL = """
CREATE TABLE keys (key TEXT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0,
                   used_by BIGINT, created_at TEXT);
CREATE TABLE users (user_id TEXT PRIMARY KEY, plan TEXT, expires_at TEXT,
                    authorised_at TEXT);
CREATE TABLE free_usage (user_id TEXT NOT NULL, day TEXT NOT NULL,
                         count INTEGER NOT NULL DEFAULT 0,
                         PRIMARY KEY (user_id, day));
CREATE TABLE payments (invoice_id BIGINT PRIMARY KEY, user_id TEXT NOT NULL,
                       plan TEXT, days INTEGER, status TEXT NOT NULL DEFAULT 'pending',
                       created_at TEXT, paid_at TEXT);
CREATE TABLE orders (order_id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                     plan TEXT NOT NULL, days INTEGER NOT NULL DEFAULT 0);
CREATE TABLE banned (user_id TEXT PRIMARY KEY, banned_at TEXT);
"""


def build_v0_keys_db(path: str) -> None:
    c = sqlite3.connect(path)
    c.executescript(KEYS_V0_DDL)
    c.executemany(
        "INSERT INTO users(user_id, plan, expires_at, authorised_at) VALUES(?,?,?,?)",
        [
            ("123456", "vip", "2030-01-01T00:00:00", "2024-01-01T00:00:00"),
            ("789012", "free", None, "2024-06-01T12:00:00"),
            ("notanumber", "free", None, "2024-06-01T12:00:00"),  # must not crash
        ],
    )
    c.execute("INSERT INTO banned(user_id, banned_at) VALUES('123456','2025-01-01T00:00:00')")
    c.execute("INSERT INTO keys(key, used, used_by, created_at) VALUES('ABC', 0, NULL, '2024-01-01')")
    c.execute(
        "INSERT INTO free_usage(user_id, day, count) VALUES('789012', '2024-06-01', 3)"
    )
    c.execute(
        "INSERT INTO payments(invoice_id, user_id, plan, days, status, created_at, paid_at)"
        " VALUES(1, '123456', 'vip', 30, 'paid', '2024-01-01', '2024-01-01')"
    )
    c.execute("INSERT INTO orders(order_id, user_id, plan, days) VALUES('ord1','123456','vip',30)")
    c.commit()
    c.close()


class TempDir:
    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="ulp-mig-")
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.dir, ignore_errors=True)
        return False


# --------------------------------------------------------------------------- #
# combo_db v0 -> v1
# --------------------------------------------------------------------------- #


class TestComboMigration(unittest.TestCase):
    def test_v0_db_boots_and_preserves_data(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path)
            db_dump.reset()
            try:
                c = db_dump.init_db(path)  # O(1): must not block on row counts

                # v0 table kept as a permanent backup
                v0 = c.execute("SELECT k, v FROM combos_v0 ORDER BY k").fetchall()
                self.assertEqual(len(v0), 2, "v0 rows must survive in combos_v0")

                # deferred copy: v1 is empty until the background pipeline runs
                self.assertEqual(
                    c.execute("SELECT COUNT(*) FROM combos").fetchone()[0], 0,
                    "init_db must not copy rows (the sync 20M-row copy stalled boot)",
                )
                self.assertFalse(db_dump._migration_done(c, "v0_combos"))

                # drive the pipeline to completion, then assert the rows and
                # the enriched fields it produces
                t = db_dump.start_combo_backfill(path)
                self.assertIsNotNone(t, "an incomplete migration must start the pipeline")
                t.join(timeout=30)
                self.assertEqual(t.is_alive(), False, "pipeline thread must finish")

                rows = c.execute(
                    "SELECT line, url, username, password, source, added_at"
                    " FROM combos ORDER BY line"
                ).fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(
                    [r["added_at"] for r in rows], [1700000000.0, 1700000001.0],
                    "v0 added timestamps must be carried over",
                )
                by_line = {r["line"]: dict(r) for r in rows}
                self.assertEqual(by_line["example.com:alice:secret"]["url"], "example.com")
                self.assertEqual(by_line["example.com:alice:secret"]["username"], "alice")
                self.assertEqual(by_line["example.com:alice:secret"]["password"], "secret")
                self.assertEqual(by_line["plainline"]["url"], "")
                self.assertEqual(by_line["plainline"]["username"], "plainline")

                # the crash itself is gone: the v1 index on url exists and is usable
                c.execute("SELECT COUNT(*) FROM combos WHERE url='example.com'")
                self.assertTrue(db_dump._migration_done(c, "v0_combos"))
            finally:
                db_dump.reset()

    def test_second_boot_is_idempotent(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path)
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                t = db_dump.start_combo_backfill(path)
                t.join(timeout=30)
                self.assertEqual(t.is_alive(), False)
                first = db_dump.count_combos(db=c)
                self.assertEqual(first, 2)

                # simulate process restart: fresh connection, same file
                db_dump.reset()
                c = db_dump.init_db(path)
                self.assertIsNone(
                    db_dump.start_combo_backfill(path),
                    "a completed pipeline must not restart on the next boot",
                )
                self.assertEqual(db_dump.count_combos(db=c), first)
                self.assertEqual(len(c.execute("SELECT 1 FROM combos_v0").fetchall()), 2)
                # added_at untouched by the second boot (copy was skipped by
                # the marker, not re-run and not re-timestamped)
                ts = c.execute(
                    "SELECT added_at FROM combos WHERE line='plainline'"
                ).fetchone()[0]
                self.assertEqual(ts, 1700000001.0)
            finally:
                db_dump.reset()

    def test_crash_between_rename_and_copy_is_recoverable(self):
        """Simulate a boot that renamed combos->combos_v0 but died before copying."""
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path)
            c = sqlite3.connect(path)
            c.execute("ALTER TABLE combos RENAME TO combos_v0")
            c.commit()
            c.close()  # partial state on disk, no marker, v1 tables absent

            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                t = db_dump.start_combo_backfill(path)
                t.join(timeout=30)
                self.assertEqual(
                    db_dump.count_combos(db=c), 2,
                    "rows must still be copied from combos_v0 after a mid-migration death",
                )
            finally:
                db_dump.reset()

    def test_fresh_db_gets_marker_without_legacy_table(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                self.assertTrue(db_dump._migration_done(c, "v0_combos"))
                self.assertEqual(db_dump.count_combos(db=c), 0)
                # no legacy data at all: the pipeline is a cheap no-op that
                # still records the backfill marker
                t = db_dump.start_combo_backfill(path)
                if t is not None:
                    t.join(timeout=30)
                    self.assertEqual(t.is_alive(), False)
                self.assertTrue(db_dump._migration_done(c, "v0_combo_backfill"))
            finally:
                db_dump.reset()


class TestComboBackfill(unittest.TestCase):
    """The backfill is a background, resumable job -- it must never block the
    bot's polling start and must survive kill/restart without re-scanning."""

    def _v1_with_nulls(self, path: str) -> sqlite3.Connection:
        """v1 db where the rows are copied but the enriched fields are NULL:
        the real legacy state the backfill exists to fix."""
        build_v0_combo_db(path)
        db_dump.reset()
        c = db_dump.init_db(path)
        t = db_dump.start_combo_backfill(path)  # copy + backfill + both markers
        if t is not None:
            t.join(timeout=30)
            self.assertEqual(t.is_alive(), False)
        c.execute("UPDATE combos SET url=NULL, username=NULL, password=NULL")
        return c

    def test_backfill_fills_nulls_and_persists_watermark(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            db_dump.reset()
            try:
                c = self._v1_with_nulls(path)
                ids = [r[0] for r in c.execute("SELECT id FROM combos ORDER BY id")]
                # simulate "boot N already backfilled the first row, then died"
                c.execute(
                    "UPDATE combos SET url=?, username=?, password=? WHERE id=?",
                    ("example.com", "alice", "secret", ids[0]),
                )
                n = db_dump._backfill_combo_fields(c)
                self.assertEqual(n, 1, "only the still-NULL row must be processed")
                wm = db_dump._backfill_watermark(c)
                self.assertEqual(wm, ids[-1], "watermark must reach the last row")
                self.assertEqual(
                    c.execute("SELECT COUNT(*) FROM combos WHERE url IS NULL").fetchone()[0],
                    0,
                )
            finally:
                db_dump.reset()

    def test_backfill_resumes_from_watermark(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            db_dump.reset()
            try:
                c = self._v1_with_nulls(path)
                ids = [r[0] for r in c.execute("SELECT id FROM combos ORDER BY id")]
                # first "boot" processed only row 0, watermark persisted
                c.execute(
                    "UPDATE combos SET url=?, username=?, password=? WHERE id=?",
                    ("example.com", "alice", "secret", ids[0]),
                )
                c.execute(
                    "INSERT INTO migration_progress(name, watermark)"
                    " VALUES('combo_backfill', ?)"
                    " ON CONFLICT(name) DO UPDATE SET watermark=excluded.watermark",
                    (ids[0],),
                )
                n = db_dump._backfill_combo_fields(c, watermark=db_dump._backfill_watermark(c))
                self.assertEqual(n, 1, "resume must skip already-done ids")
                self.assertEqual(
                    c.execute("SELECT COUNT(*) FROM combos WHERE url IS NULL").fetchone()[0],
                    0,
                )
            finally:
                db_dump.reset()

    def test_start_combo_backfill_noop_once_done(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            db_dump.reset()
            try:
                c = self._v1_with_nulls(path)   # both markers set, no pending v0 queue
                db_dump._backfill_combo_fields(c)
                db_dump._mark_migration(c, "v0_combo_backfill")
                self.assertIsNone(
                    db_dump.start_combo_backfill(path),
                    "a completed pipeline must not spawn a thread on next boot",
                )
            finally:
                db_dump.reset()

    def test_start_combo_backfill_does_not_block(self):
        """init_db + start_combo_backfill must return immediately even with an
        uncopied legacy table (this is what kept the production worker silent)."""
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path)
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                t0 = time.time()
                t = db_dump.start_combo_backfill(path)
                self.assertLess(time.time() - t0, 5.0, "must not block startup")
                self.assertIsNotNone(t, "an uncopied legacy table must start the job")
                t.join(timeout=30)
                self.assertEqual(t.is_alive(), False)
                self.assertEqual(db_dump.count_combos(db=c), 2,
                                 "the pipeline must have copied the rows")
            finally:
                db_dump.reset()


class TestComboCopyResume(unittest.TestCase):
    """The chunked combos_v0 -> combos copy must be kill-resumable: a restart
    picks up at the persisted rowid watermark, never re-scans committed work."""

    @staticmethod
    def _seven_rows():
        return [(f"line{i}", f"line{i}", "test", 1, 1700000000.0 + i) for i in range(1, 8)]

    def test_chunked_copy_completes_and_marks(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path, combos=self._seven_rows())
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                n = db_dump._copy_legacy_combos_chunked(c, batch=3)
                self.assertEqual(n, 7)
                self.assertEqual(db_dump.count_combos(db=c), 7)
                self.assertEqual(db_dump._combo_copy_watermark(c), 7,
                                 "watermark must reach the last rowid")
                self.assertTrue(db_dump._migration_done(c, "v0_combos"))
            finally:
                db_dump.reset()

    def test_chunked_copy_resumes_from_watermark(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path, combos=self._seven_rows())
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                # simulate boot N: chunk 1-3 committed, then killed
                for i in range(1, 4):
                    c.execute("INSERT INTO combos(line, source, added_at) VALUES(?,?,?)",
                              (f"line{i}", "test", 1700000000.0 + i))
                db_dump._save_combo_copy_watermark(c, 3)
                n = db_dump._copy_legacy_combos_chunked(c, batch=3)
                self.assertEqual(n, 4, "resume must copy only rows past the watermark")
                self.assertEqual(db_dump.count_combos(db=c), 7)
                self.assertTrue(db_dump._migration_done(c, "v0_combos"))
            finally:
                db_dump.reset()

    def test_chunked_copy_without_v0_table_marks_and_noops(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            db_dump.reset()
            try:
                c = db_dump.init_db(path)   # fresh: init_db already marked v0_combos
                self.assertEqual(db_dump._copy_legacy_combos_chunked(c), 0)
                self.assertTrue(db_dump._migration_done(c, "v0_combos"))
                self.assertEqual(db_dump.count_combos(db=c), 0)
            finally:
                db_dump.reset()


class TestQueueMigration(unittest.TestCase):
    """Pending v0 dump_queue rows must land in the v1 queue, mapped so the v1
    fetcher can re-download them from Telegram (item_ref = chat_id:message_id).
    dump_queue itself is left untouched so a rollback keeps draining it."""

    def _v1_with_queue(self, path: str) -> sqlite3.Connection:
        build_v0_combo_db(path, queue_rows=QUEUE_ROWS)
        db_dump.reset()
        return db_dump.init_db(path)

    def test_pending_rows_map_to_v1_queue(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            db_dump.reset()
            try:
                c = self._v1_with_queue(path)
                n = db_dump._copy_legacy_queue(c)
                self.assertEqual(n, 3, "the three pending rows must be copied")
                rows = c.execute(
                    "SELECT item_path, item_kind, item_ref, status, attempts, created_at"
                    " FROM queue ORDER BY id"
                ).fetchall()
                self.assertEqual(
                    [r["item_path"] for r in rows],
                    ["a.txt#u1", "a.txt#u2", "u3"],
                    "colliding names get a unique_id suffix; empty names use unique_id",
                )
                self.assertTrue(all(r["item_kind"] == "file" for r in rows))
                self.assertTrue(all(r["status"] == "queued" and r["attempts"] == 0
                                     for r in rows))
                by_path = {r["item_path"]: r for r in rows}
                self.assertEqual(by_path["a.txt#u1"]["item_ref"], "111:5")
                self.assertEqual(by_path["a.txt#u2"]["item_ref"], "222:6")
                self.assertEqual(by_path["u3"]["item_ref"], "333:7",
                                 "item_ref must be the chat:message the v1 fetcher parses")
                self.assertEqual(
                    [r["created_at"] for r in rows],
                    [1700000000.0, 1700000001.0, 1700000002.0],
                    "v0 queued_at must carry over",
                )
            finally:
                db_dump.reset()

    def test_done_rows_skipped_and_dump_queue_untouched(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            db_dump.reset()
            try:
                c = self._v1_with_queue(path)
                db_dump._copy_legacy_queue(c)
                paths = [r[0] for r in c.execute("SELECT item_path FROM queue").fetchall()]
                self.assertNotIn("b.txt", paths, "'done' rows were already ingested by v0")
                self.assertEqual(
                    c.execute("SELECT COUNT(*) FROM dump_queue").fetchone()[0], 4,
                    "dump_queue must stay intact for a rollback to the stable build",
                )
                self.assertEqual(
                    c.execute("SELECT state FROM dump_queue WHERE unique_id='u4'").fetchone()[0],
                    "done",
                )
            finally:
                db_dump.reset()

    def test_queue_copy_is_idempotent(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            db_dump.reset()
            try:
                c = self._v1_with_queue(path)
                self.assertEqual(db_dump._copy_legacy_queue(c), 3)
                self.assertEqual(db_dump._copy_legacy_queue(c), 0,
                                 "re-runs (every boot) must add nothing")
                self.assertEqual(c.execute("SELECT COUNT(*) FROM queue").fetchone()[0], 3)
            finally:
                db_dump.reset()

    def test_pipeline_copies_queue_when_markers_missing(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path, queue_rows=QUEUE_ROWS)
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                t = db_dump.start_combo_backfill(path)
                self.assertIsNotNone(t)
                t.join(timeout=30)
                self.assertEqual(t.is_alive(), False)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM queue").fetchone()[0], 3)
                self.assertEqual(db_dump.count_combos(db=c), 2,
                                 "the same pipeline also copies the legacy combos")
            finally:
                db_dump.reset()


class TestPipelineEdgeCases(unittest.TestCase):
    def test_poisoned_backfill_marker_recovers(self):
        """A failed deploy can leave 'v0_combo_backfill' marked while the combo
        copy never committed (combos empty, 'v0_combos' missing).  The pipeline
        must re-run the copy and, because the fresh copy reinserts NULLs,
        re-run the backfill too."""
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path)
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                c.execute(
                    "INSERT INTO migrations(name, done_at) VALUES('v0_combo_backfill', ?)",
                    (time.time(),),
                )
                t = db_dump.start_combo_backfill(path)
                self.assertIsNotNone(t, "a poisoned marker must not no-op the pipeline")
                t.join(timeout=30)
                self.assertEqual(t.is_alive(), False)
                self.assertEqual(db_dump.count_combos(db=c), 2,
                                 "the missing copy must be (re)run")
                self.assertEqual(
                    c.execute("SELECT url FROM combos WHERE line='example.com:alice:secret'"
                              ).fetchone()[0],
                    "example.com",
                    "the fresh copy's NULLs must force the backfill to run again",
                )
            finally:
                db_dump.reset()

    def test_new_pending_rows_resume_pipeline_after_full_markers(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path)
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                t = db_dump.start_combo_backfill(path)
                t.join(timeout=30)
                # both markers set and no pending v0 rows -> a plain no-op boot
                self.assertIsNone(db_dump.start_combo_backfill(path))
                # the stable build enqueued a file mid-rollout: catch it up
                c.execute(
                    "INSERT INTO dump_queue(unique_id, name, size, chat_id, message_id,"
                    " chat_label, state, queued_at)"
                    " VALUES('u9','late.txt',50,'999',9,'Saved','queued',1700000010.0)"
                )
                t2 = db_dump.start_combo_backfill(path)
                self.assertIsNotNone(t2, "new pending v0 rows must restart the catch-up")
                t2.join(timeout=30)
                ref = c.execute("SELECT item_ref FROM queue WHERE item_path='late.txt'").fetchone()
                self.assertEqual(ref[0], "999:9")
            finally:
                db_dump.reset()


class TestQueueCollisionSurvival(unittest.TestCase):
    """Critic finding: INSERT OR IGNORE on queue.item_path UNIQUE silently
    dropped pending v0 rows whose names collided with pre-existing v1 queue
    rows.  A colliding v0 row must survive under a unique-suffixed path;
    only a row the v1 queue already holds (same path, same ref) is skipped."""

    def _v1_with_queue_row(self, path: str, chat_id, message_id,
                           unique_id: str = "u1", name: str = "a.txt") -> sqlite3.Connection:
        build_v0_combo_db(path, queue_rows=[
            (unique_id, name, 100, chat_id, message_id, "Saved", "queued", 1700000000.0),
        ])
        db_dump.reset()
        return db_dump.init_db(path)

    def test_v1_collision_gets_unique_suffix(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            c = self._v1_with_queue_row(path, "111", 5)
            try:
                c.execute(
                    "INSERT INTO queue(item_path, item_ref, status, created_at)"
                    " VALUES('a.txt','9:9','done',0)")
                n = db_dump._copy_legacy_queue(c)
                rows = {(r[0], r[1]) for r in c.execute(
                    "SELECT item_path, item_ref FROM queue")}
                self.assertIn(("a.txt", "9:9"), rows, "the pre-existing v1 row must survive")
                self.assertIn(
                    ("a.txt#u1", "111:5"), rows,
                    "the colliding v0 row must move to a unique path, not be dropped",
                )
                self.assertEqual(n, 1)
                # next boot: the migrated row is now visible in the v1 queue,
                # so the copy must add nothing
                self.assertEqual(db_dump._copy_legacy_queue(c), 0)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM queue").fetchone()[0], 2)
            finally:
                db_dump.reset()

    def test_matching_ref_is_not_duplicated(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            c = self._v1_with_queue_row(path, "111", 5)
            try:
                c.execute(
                    "INSERT INTO queue(item_path, item_ref, status, created_at)"
                    " VALUES('a.txt','111:5','queued',0)")
                self.assertEqual(db_dump._copy_legacy_queue(c), 0,
                                 "same path AND same ref means already migrated")
                self.assertEqual(
                    [r[0] for r in c.execute("SELECT item_path FROM queue")], ["a.txt"],
                    "no '#u1' duplicate for an already-migrated row",
                )
            finally:
                db_dump.reset()

    def test_null_refs_map_to_colon_zero(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            c = self._v1_with_queue_row(path, None, None, unique_id="u9", name="x.txt")
            try:
                self.assertEqual(db_dump._copy_legacy_queue(c), 1)
                ref = c.execute(
                    "SELECT item_ref FROM queue WHERE item_path='x.txt'").fetchone()
                self.assertEqual(ref[0], ":0",
                                 "NULL chat/message must still be a parseable item_ref")
            finally:
                db_dump.reset()


class TestComboCopyNullSafety(unittest.TestCase):
    """combos.line is NOT NULL: a legacy row with a NULL value must be
    filtered out of the chunked copy, not crash it with an IntegrityError."""

    def test_null_v_rows_filtered_from_copy(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path, combos=[
                ("bad", None, "test", 1, 1700000000.0),
                ("example.com:alice:secret", "example.com:alice:secret", "test", 1,
                 1700000001.0),
            ])
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                n = db_dump._copy_legacy_combos_chunked(c)
                self.assertEqual(n, 1, "the NULL-valued row must be skipped, not fatal")
                self.assertEqual(db_dump.count_combos(db=c), 1)
                self.assertTrue(
                    db_dump._migration_done(c, "v0_combos"),
                    "the chunk must complete so the marker is set",
                )
            finally:
                db_dump.reset()

    def test_parse_ulp_never_raises_on_blank(self):
        self.assertEqual(db_dump.parse_ulp(""), ("", "", ""))
        self.assertEqual(db_dump.parse_ulp(None), ("", "", ""))
        self.assertEqual(db_dump.parse_ulp("example.com:alice:secret"),
                         ("example.com", "alice", "secret"))


# --------------------------------------------------------------------------- #
# keys.db v0 -> v1
# --------------------------------------------------------------------------- #

_EXPECTED_VIP_EXP = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
_EXPECTED_CREATED = datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()


class TestKeysMigration(unittest.TestCase):
    def test_v0_db_boots_and_converts_users(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "keys.db")
            build_v0_keys_db(path)
            keys.KEYS_DB_PATH = path
            keys.reset()
            try:
                c = keys.connect(path)  # must not raise

                v0 = c.execute("SELECT user_id FROM users_v0 ORDER BY user_id").fetchall()
                self.assertEqual(len(v0), 3, "v0 rows must survive in users_v0")

                vip = c.execute("SELECT * FROM users WHERE uid=123456").fetchone()
                self.assertIsNotNone(vip, "numeric user_id must convert to uid")
                self.assertEqual(vip["plan"], "vip")
                self.assertAlmostEqual(vip["expires_at"], _EXPECTED_VIP_EXP,
                                       delta=1.0,
                                       msg="ISO expiry must become REAL unix ts")
                self.assertAlmostEqual(vip["created_at"], _EXPECTED_CREATED,
                                       delta=1.0,
                                       msg="authorised_at must become created_at")
                self.assertEqual(vip["banned"], 1,
                                 "ban from v0 banned table must carry over")

                free = c.execute("SELECT * FROM users WHERE uid=789012").fetchone()
                self.assertEqual(free["plan"], "free")
                self.assertIsNone(free["expires_at"],
                                   "free users without expiry stay NULL")
                self.assertEqual(free["banned"], 0)

                # non-numeric user_id is skipped, not fatal
                self.assertIsNone(c.execute(
                    "SELECT 1 FROM users WHERE uid=0 OR 1=0").fetchone())

                # runtime path works on the migrated db
                u = keys.get_user(123456)
                self.assertEqual(u["plan"], "vip")
                self.assertIsInstance(u["expires_at"], float)

                self.assertTrue(keys._migration_done(c, "v0_users"))
            finally:
                keys.reset()

    def test_second_boot_is_idempotent(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "keys.db")
            build_v0_keys_db(path)
            keys.KEYS_DB_PATH = path
            keys.reset()
            try:
                keys.connect(path)
                c = keys.connect(path)
                first = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]

                keys.reset()
                c = keys.connect(path)
                self.assertEqual(
                    c.execute("SELECT COUNT(*) FROM users").fetchone()[0], first,
                    "restart must not duplicate migrated users",
                )
                self.assertEqual(
                    c.execute("SELECT COUNT(*) FROM users_v0").fetchone()[0], 3,
                    "users_v0 backup must remain intact",
                )
            finally:
                keys.reset()

    def test_fresh_db_no_migration_markers_left_behind_in_users(self):
        """A brand-new keys.db boots clean and records the marker (no legacy table)."""
        with TempDir() as d:
            path = os.path.join(d.dir, "keys.db")
            keys.KEYS_DB_PATH = path
            keys.reset()
            try:
                c = keys.connect(path)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)
                self.assertTrue(keys._migration_done(c, "v0_users"))
            finally:
                keys.reset()


if __name__ == "__main__":
    unittest.main()
