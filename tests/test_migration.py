"""Migration acceptance tests: v0 production DBs must boot under v1 code.

Covers the two crash/data-loss risks that blocked the Render deploy:
  * combo_db.sqlite v0 (combos k/v/src/n/added) -> v1 (line/url/username/password)
  * keys.db v0 (users user_id/plan/expires_at ISO) -> v1 (uid INTEGER, REAL ts)

Every test builds a byte-faithful v0 file, runs the v1 init path, and asserts:
no crash, original data preserved in *_v0, rows copied with correct types,
and idempotence on a second boot (the marker makes the copy one-shot).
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
    id INTEGER PRIMARY KEY, item_path TEXT NOT NULL, status TEXT NOT NULL,
    created_at REAL
);
"""


def build_v0_combo_db(path: str) -> None:
    c = sqlite3.connect(path)
    c.executescript(COMBO_V0_DDL)
    c.executemany(
        "INSERT INTO combos(k, v, src, n, added) VALUES(?,?,?,?,?)",
        [
            ("example.com:alice:secret".lower(), "example.com:alice:secret", "test", 1, 1700000000.0),
            ("plainline", "plainline", "test", 1, 1700000001.0),
        ],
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
                c = db_dump.init_db(path)  # must not raise (was the crash)

                # v0 table kept as a permanent backup
                v0 = c.execute("SELECT k, v FROM combos_v0 ORDER BY k").fetchall()
                self.assertEqual(len(v0), 2, "v0 rows must survive in combos_v0")

                # rows copied into v1 with the original line + source + timestamp
                rows = c.execute(
                    "SELECT line, url, username, password, source, added_at"
                    " FROM combos ORDER BY line"
                ).fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(
                    [r["added_at"] for r in rows], [1700000000.0, 1700000001.0],
                    "v0 added timestamps must be carried over (url still NULL pre-backfill)",
                )

                # the crash itself is gone: the v1 index on url exists and is usable
                c.execute("SELECT COUNT(*) FROM combos WHERE url='example.com'")

                # one-shot marker recorded
                self.assertTrue(db_dump._migration_done(c, "v0_combos"))

                # backfill now runs out-of-band; drive it to completion and assert
                # the enriched fields it produces.
                t = db_dump.start_combo_backfill(path)
                if t is not None:
                    t.join(timeout=30)
                    self.assertEqual(t.is_alive(), False, "backfill thread must finish")
                rows = c.execute(
                    "SELECT line, url, username, password FROM combos ORDER BY line"
                ).fetchall()
                by_line = {r["line"]: dict(r) for r in rows}
                self.assertEqual(by_line["example.com:alice:secret"]["url"], "example.com")
                self.assertEqual(by_line["example.com:alice:secret"]["username"], "alice")
                self.assertEqual(by_line["example.com:alice:secret"]["password"], "secret")
                self.assertEqual(by_line["plainline"]["url"], "")
                self.assertEqual(by_line["plainline"]["username"], "plainline")
            finally:
                db_dump.reset()

    def test_second_boot_is_idempotent(self):
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            build_v0_combo_db(path)
            db_dump.reset()
            try:
                c = db_dump.init_db(path)
                first = db_dump.count_combos(db=c)

                # simulate process restart: fresh connection, same file
                db_dump.reset()
                c = db_dump.init_db(path)
                self.assertEqual(db_dump.count_combos(db=c), first)
                self.assertEqual(len(c.execute("SELECT 1 FROM combos_v0").fetchall()), 2)
                # added_at untouched by the second boot (copy was skipped,
                # not re-run and not re-timestamped)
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
                self.assertEqual(db_dump.count_combos(db=c), 2,
                                 "rows must still be copied from combos_v0")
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
            finally:
                db_dump.reset()


class TestComboBackfill(unittest.TestCase):
    """The backfill is a background, resumable job -- it must never block the
    bot's polling start and must survive kill/restart without re-scanning."""

    def _v1_with_nulls(self, path: str) -> sqlite3.Connection:
        build_v0_combo_db(path)
        db_dump.reset()
        c = db_dump.init_db(path)
        # undo any synchronous enrichment so we start from the real legacy state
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
                    "INSERT INTO migration_progress(name, watermark) VALUES('combo_backfill', ?)",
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
                c = self._v1_with_nulls(path)
                db_dump._backfill_combo_fields(c)
                db_dump._mark_migration(c, "v0_combo_backfill")
                self.assertIsNone(
                    db_dump.start_combo_backfill(path),
                    "completed backfill must not spawn a thread on next boot",
                )
            finally:
                db_dump.reset()

    def test_start_combo_backfill_does_not_block(self):
        """init_db + start_combo_backfill must return immediately even with a
        pending backfill (this is what kept the production worker silent)."""
        with TempDir() as d:
            path = os.path.join(d.dir, "combo_db.sqlite")
            db_dump.reset()
            try:
                c = self._v1_with_nulls(path)
                t0 = time.time()
                t = db_dump.start_combo_backfill(path)
                self.assertLess(time.time() - t0, 5.0, "must not block startup")
                self.assertIsNotNone(t, "pending NULLs must start the job")
                t.join(timeout=30)
                self.assertEqual(t.is_alive(), False)
            finally:
                db_dump.reset()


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
