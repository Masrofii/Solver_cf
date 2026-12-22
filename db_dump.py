"""db_dump.py -- SQLite single source of truth + the 36-type key extractor.

Three tables, one file, WAL:

    combos         deduped ULP lines ("line" is UNIQUE -- that *is* the dedupe key)
    queue          claim-based work queue, one consumer per row
    check_results  24h probe cache, keyed by sha256(type:value), values hashed

Nothing in here touches the network.  Nothing in here prints secrets.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

log = logging.getLogger("db_dump")


def host_tag() -> str:
    """Portable host identifier for worker ids (os.uname is Linux/macOS only)."""
    try:
        return os.uname().nodename
    except AttributeError:  # Windows
        import socket
        return socket.gethostname()


DB_PATH = os.environ.get("COMBO_DB_PATH", "./combo_db.sqlite")

STALE_CLAIM_SECONDS = 900          # a claim older than this is reclaimable
CHECK_CACHE_TTL = 86400            # 24h
MAX_EXTRACT_BYTES = int(os.environ.get("MAX_EXTRACT_BYTES", str(8 * 1024 ** 3)))

PRAGMAS: Tuple[Tuple[str, Any], ...] = (
    ("journal_mode", "WAL"),
    ("synchronous", "NORMAL"),
    ("busy_timeout", 60000),
    ("mmap_size", 4 * 1024 ** 3),
    ("cache_size", -524288),
    ("temp_store", "MEMORY"),
    ("foreign_keys", "ON"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS combos (
    id        INTEGER PRIMARY KEY,
    line      TEXT    NOT NULL UNIQUE,
    url       TEXT,
    username  TEXT,
    password  TEXT,
    source    TEXT,
    added_at  REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_combos_added ON combos(added_at);
CREATE INDEX IF NOT EXISTS idx_combos_domain ON combos(url);

CREATE TABLE IF NOT EXISTS queue (
    id         INTEGER PRIMARY KEY,
    item_path  TEXT    NOT NULL UNIQUE,
    item_kind  TEXT    NOT NULL DEFAULT 'file',   -- file | url | forward
    item_ref   TEXT,                              -- chat_id:message_id / original url
    status     TEXT    NOT NULL DEFAULT 'queued', -- queued | claimed | done | failed
    worker_id  TEXT,
    claimed_at REAL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    done_at    REAL,
    note       TEXT,
    created_at REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status, id);
CREATE INDEX IF NOT EXISTS idx_queue_claim ON queue(status, claimed_at);

CREATE TABLE IF NOT EXISTS check_results (
    key        TEXT PRIMARY KEY,   -- sha256(type:value)
    type       TEXT NOT NULL,
    value_hash TEXT NOT NULL,      -- sha256(value) -- never the cleartext
    status     TEXT NOT NULL,      -- valid | invalid | unknown
    detail     TEXT,
    checked_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_check_type ON check_results(type);

CREATE TABLE IF NOT EXISTS migrations (
    name    TEXT PRIMARY KEY,
    done_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS migration_progress (
    name      TEXT PRIMARY KEY,
    watermark INTEGER NOT NULL DEFAULT 0    -- last processed combos.id (resume point)
);
"""

_local = threading.local()
_all_conns: Dict[sqlite3.Connection, Tuple[int, str]] = {}   # conn -> (owner tid, abspath)
_conns_lock = threading.Lock()
_epoch = 0                       # bumped by reset(); stale handles are reopened


# --------------------------------------------------------------------------- #
# connection
# --------------------------------------------------------------------------- #

def connect(path: Optional[str] = None) -> sqlite3.Connection:
    """Open a fully-pragma'd connection."""
    conn = sqlite3.connect(
        path or DB_PATH, timeout=60.0, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    for pragma, value in PRAGMAS:
        try:
            conn.execute(f"PRAGMA {pragma}={value}")
        except sqlite3.DatabaseError:
            pass
    return conn


def _sweep_dead_conns() -> None:
    """Close handles whose owning thread has exited (keeps long-lived workers tidy)."""
    with _conns_lock:
        if len(_all_conns) <= 16:
            return
        live = {t.ident for t in threading.enumerate()}
        dead = [c for c, (tid, _p) in _all_conns.items() if tid not in live]
        for c in dead:
            _all_conns.pop(c, None)
    for c in dead:
        try:
            c.close()
        except Exception:
            pass


def conn(path: Optional[str] = None) -> sqlite3.Connection:
    """One connection per (thread, db path).

    SQLite transactions belong to a connection, so handing one connection to
    every thread lets two workers stomp each other's BEGIN/COMMIT ("cannot
    commit - no transaction is active" and silently lost batches).  Each thread
    gets its own handle instead; WAL + busy_timeout=60000 + BEGIN IMMEDIATE
    serialise writers across threads, which is what SQLite is designed for.
    """
    p = os.path.abspath(path or DB_PATH)
    cache = getattr(_local, "conns", None)
    if cache is None:
        cache = _local.conns = {}
    hit = cache.get(p)
    if hit is not None and hit[0] == _epoch:
        return hit[1]
    if hit is not None:
        try:
            hit[1].close()
        except Exception:
            pass
    c = connect(p)
    cache[p] = (_epoch, c)
    with _conns_lock:
        _all_conns[c] = (threading.get_ident(), p)
    _sweep_dead_conns()
    return c


def reset(path: Optional[str] = None) -> None:
    """Close cached connections (tests, or after DB_PATH changes)."""
    global _epoch
    target = os.path.abspath(path) if path else None
    with _conns_lock:
        _epoch += 1
        doomed = [c for c, (_tid, p) in _all_conns.items()
                  if target is None or p == target]
        for c in doomed:
            _all_conns.pop(c, None)
    cache = getattr(_local, "conns", None) or {}
    for p in list(cache):
        if target is None or p == target:
            cache.pop(p, None)
    for c in doomed:
        try:
            c.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# legacy (v0) schema migration -- no data loss
#
# v0:  combos(k, v, src, n, added) + ingested + dump_queue
# v1:  combos(id, line UNIQUE, url, username, password, source, added_at)
#
# A production DB created by v0 must boot under v1.  Each step in init_db is
# idempotent and fires only when the legacy shape is actually present:
#   1. _migrate_legacy        rename the v0 combos table -> combos_v0 (kept as
#                            a permanent backup, never dropped -> no data loss)
#   2. _ensure_combo_cols     add any missing v1 columns in place, so SCHEMA's
#                            CREATE INDEX ... ON combos(url) can never fail
#   3. executescript(SCHEMA)  build the v1 tables + indexes (fresh combos table)
#   4. start_combo_backfill   background pipeline (resumable watermarks in
#                             migration_progress), so a multi-million-row
#                             catch-up never blocks boot/polling:
#                             a) _copy_legacy_queue        pending v0 dump_queue
#                                rows -> v1 queue (idempotent, every boot)
#                             b) _copy_legacy_combos_chunked  combos_v0 -> combos
#                                in kill-resumable chunks (rowid watermark
#                                'combo_v0_copy', marker 'v0_combos')
#                             c) _backfill_combo_fields    parse url/username/
#                                password out of each legacy line
#                                (watermark 'combo_backfill', marker
#                                'v0_combo_backfill')
# --------------------------------------------------------------------------- #

def _table_cols(c: sqlite3.Connection, table: str) -> set:
    try:
        return {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.DatabaseError:
        return set()


def _migrate_legacy(c: sqlite3.Connection) -> None:
    """Rename a v0-shaped combos table out of the way (v0 data stays in combos_v0)."""
    cols = _table_cols(c, "combos")
    if cols and "line" not in cols and ("k" in cols or "v" in cols):
        # v0 owned an index of this name on combos(added); free it so SCHEMA
        # can build the v1 index on combos(added_at).  v0 keeps idx_combos_v/_src.
        c.execute("DROP INDEX IF EXISTS idx_combos_added")
        c.execute("ALTER TABLE combos RENAME TO combos_v0")


def _migration_done(c: sqlite3.Connection, name: str) -> bool:
    """True once a named migration has run (recorded in the migrations table)."""
    if not _table_cols(c, "migrations"):          # table absent -> not done yet
        return False
    return c.execute(
        "SELECT 1 FROM migrations WHERE name=?", (name,)
    ).fetchone() is not None


def _mark_migration(c: sqlite3.Connection, name: str) -> None:
    c.execute(
        "INSERT OR REPLACE INTO migrations(name, done_at) VALUES(?, ?)",
        (name, time.time()),
    )
    try:
        c.execute("COMMIT")
    except sqlite3.OperationalError:
        pass          # autocommit connection: the INSERT already committed


def _ensure_combo_cols(c: sqlite3.Connection) -> None:
    """Add any v1 combo columns a pre-existing table lacks, in place.

    Guarantees SCHEMA's CREATE INDEX ... ON combos(url) can never fail with
    "no such column" for ANY legacy shape.  No-ops when the table is absent
    (SCHEMA creates it whole) or already fully v1 (every column present).
    """
    cols = _table_cols(c, "combos")
    if not cols:
        return
    for col in ("line", "url", "username", "password", "source"):
        if col not in cols:
            c.execute(f"ALTER TABLE combos ADD COLUMN {col} TEXT")
    if "added_at" not in cols:
        c.execute("ALTER TABLE combos ADD COLUMN added_at REAL")
    try:
        c.execute("COMMIT")
    except sqlite3.OperationalError:
        pass          # autocommit connection: DDL already committed


def _combo_copy_watermark(c: sqlite3.Connection) -> int:
    if not _table_cols(c, "migration_progress"):
        return 0
    r = c.execute(
        "SELECT watermark FROM migration_progress WHERE name='combo_v0_copy'"
    ).fetchone()
    return int(r[0]) if r else 0


def _save_combo_copy_watermark(c: sqlite3.Connection, wm: int) -> None:
    c.execute(
        "INSERT INTO migration_progress(name, watermark) VALUES('combo_v0_copy', ?)"
        " ON CONFLICT(name) DO UPDATE SET watermark=excluded.watermark",
        (wm,),
    )


def _copy_legacy_combos_chunked(c: sqlite3.Connection, batch: int = 50000,
                                log_every: int = 20) -> int:
    """Move combos_v0 rows into v1 combos in kill-resumable chunks.

    The original single-transaction copy of the production 20M-row table
    stalled boot for minutes and, when killed, rolled the whole thing back;
    chunking makes each unit of work O(batch) and persists a rowid watermark
    ('combo_v0_copy') per committed chunk, so a restart resumes where it
    stopped.  combos_v0 is rowid-backed (k TEXT PRIMARY KEY, no WITHOUT
    ROWID) and frozen once the stable build stops writing to it, so the
    rowid cursor never chases moving rows.
    """
    have = _table_cols(c, "combos_v0")
    if not have:
        _mark_migration(c, "v0_combos")
        return 0
    v_sel = "v" if "v" in have else "k"
    src_sel = "src" if "src" in have else "''"
    added_sel = "added" if "added" in have else "0"
    now = time.time()
    wm = _combo_copy_watermark(c)
    total = 0
    while True:
        end = c.execute(
            "SELECT MAX(rowid) FROM ("
            "SELECT rowid FROM combos_v0 WHERE rowid > ? ORDER BY rowid LIMIT ?)",
            (wm, batch),
        ).fetchone()[0]
        if end is None:
            break
        end = int(end)
        c.execute("SAVEPOINT combo_v0_copy_chunk")
        try:
            cur = c.execute(
                f"INSERT OR IGNORE INTO combos(line, source, added_at)"
                f" SELECT {v_sel}, {src_sel}, COALESCE(NULLIF({added_sel}, 0), ?)"
                f" FROM combos_v0 WHERE rowid > ? AND rowid <= ?"
                f" AND {v_sel} IS NOT NULL",
                (now, wm, end),
            )
            total += int(cur.rowcount or 0)
            _save_combo_copy_watermark(c, end)
            c.execute("RELEASE SAVEPOINT combo_v0_copy_chunk")
        except BaseException:
            c.execute("ROLLBACK TO SAVEPOINT combo_v0_copy_chunk")
            c.execute("RELEASE SAVEPOINT combo_v0_copy_chunk")
            raise
        wm = end
        if log_every and total and (total // batch) % log_every == 0:
            log.info("combo v0 copy: %d rows, watermark=%d", total, wm)
    _mark_migration(c, "v0_combos")
    return total


def _copy_legacy_queue(c: sqlite3.Connection) -> int:
    """Move pending v0 dump_queue rows into the v1 queue (idempotent).

    Without this, the 2000+ files still pending in v0's dump_queue would be
    orphaned by the update (v1 only drains its own `queue` table).  The v1
    fetcher re-downloads from Telegram via item_ref (chat_id:message_id),
    exactly what the v0 rows carry.  Re-running on every boot is a cheap
    no-op: a row the v1 queue already holds is skipped (NOT EXISTS guard,
    with INSERT OR IGNORE as the final backstop), and it picks up anything
    the stable build enqueued during a rollback.  'done' rows are skipped
    (already ingested by v0), and the dump_queue table itself is left
    untouched so a rollback keeps draining it.

    item_path: the v0 filename when unique among pending rows, suffixed
    with unique_id on name collisions (or when the name is empty, in which
    case unique_id stands in for the name).  A pending row whose name
    collides with a PRE-EXISTING v1 queue row carrying a different item_ref
    is suffixed too -- INSERT OR IGNORE alone would silently drop it and
    orphan the v0 download.  A row the v1 queue already holds (same path,
    same ref) is skipped, which is what makes every-boot re-runs a no-op.
    """
    if not _table_cols(c, "dump_queue"):
        return 0
    cur = c.execute(
        "INSERT OR IGNORE INTO queue(item_path, item_kind, item_ref,"
        " status, attempts, created_at)"
        " SELECT src.item_path, 'file', src.item_ref, 'queued', 0, src.created_at"
        " FROM ("
        "  SELECT CASE"
        "    WHEN TRIM(COALESCE(d.name, '')) = '' THEN d.unique_id"
        "    WHEN dup.cnt > 1 THEN d.name || '#' || d.unique_id"
        "    WHEN v1q.item_path IS NOT NULL AND COALESCE(v1q.item_ref, '')"
        "         != COALESCE(d.chat_id, '') || ':' || COALESCE(CAST(d.message_id AS TEXT), '0')"
        "         THEN d.name || '#' || d.unique_id"
        "    ELSE d.name END AS item_path,"
        "   COALESCE(d.chat_id, '') || ':' || COALESCE(CAST(d.message_id AS TEXT), '0') AS item_ref,"
        "   COALESCE(d.queued_at, 0) AS created_at"
        "  FROM dump_queue d"
        "  LEFT JOIN ("
        "    SELECT name, COUNT(*) cnt FROM dump_queue"
        "    WHERE state != 'done' AND TRIM(COALESCE(name, '')) != ''"
        "    GROUP BY name) dup ON dup.name = d.name"
        "  LEFT JOIN queue v1q ON v1q.item_path = d.name"
        "  WHERE d.state != 'done' AND COALESCE(d.unique_id, '') != ''"
        " ) src"
        " WHERE NOT EXISTS (SELECT 1 FROM queue q WHERE q.item_path = src.item_path)",
    )
    return int(cur.rowcount or 0)


def _backfill_combo_fields(c: sqlite3.Connection, watermark: int = 0,
                           batch: int = 50000, log_every: int = 20) -> int:
    """v0 rows have no url/username/password: parse them out of the line.

    Resumable: the watermark (last processed combos.id) is persisted in
    migration_progress, so a kill/restart mid-run never re-scans completed
    ids.  Each batch is O(batch): the id-watermark makes the WHERE clause a
    forward walk, and NULLs only ever get *filled*, so no row resurfaces.

    Runs on a non-transactional (autocommit) connection; savepoints make the
    batch atomic without assuming the caller is or is not in a transaction.
    """
    total = 0
    last_wm = watermark
    while True:
        rows = c.execute(
            "SELECT id, line FROM combos WHERE url IS NULL AND id > ?"
            " ORDER BY id LIMIT ?",
            (last_wm, batch),
        ).fetchall()
        if not rows:
            break
        c.execute("SAVEPOINT combo_backfill_batch")
        try:
            c.executemany(
                "UPDATE combos SET url=?, username=?, password=? WHERE id=?",
                [(*parse_ulp(r["line"]), r["id"]) for r in rows],
            )
            last_wm = rows[-1]["id"]
            total += len(rows)
            c.execute(
                "INSERT INTO migration_progress(name, watermark) VALUES('combo_backfill', ?)"
                " ON CONFLICT(name) DO UPDATE SET watermark=excluded.watermark",
                (last_wm,),
            )
            c.execute("RELEASE SAVEPOINT combo_backfill_batch")
        except BaseException:
            c.execute("ROLLBACK TO SAVEPOINT combo_backfill_batch")
            c.execute("RELEASE SAVEPOINT combo_backfill_batch")
            raise
        if log_every and (total // batch) % log_every == 0:
            log.info("combo backfill: %d rows, watermark=%d", total, last_wm)
    return total


def _backfill_watermark(c: sqlite3.Connection) -> int:
    if not _table_cols(c, "migration_progress"):
        return 0
    r = c.execute(
        "SELECT watermark FROM migration_progress WHERE name='combo_backfill'"
    ).fetchone()
    return int(r[0]) if r else 0


def start_combo_backfill(path: Optional[str] = None,
                         force: bool = False) -> Optional[threading.Thread]:
    """Run the legacy migration pipeline in a daemon thread; never blocks startup.

    Pipeline steps (each kill-resumable):
      1. _copy_legacy_queue           pending v0 dump_queue -> v1 queue
                                      (idempotent, O(pending rows), every boot)
      2. _copy_legacy_combos_chunked  combos_v0 -> combos in chunks
                                      (watermark 'combo_v0_copy', marker 'v0_combos')
      3. _backfill_combo_fields       parse url/username/password out of each
                                      legacy line (watermark 'combo_backfill',
                                      marker 'v0_combo_backfill')

    The bot serves users while a multi-million-row catch-up runs in the
    background.  Early-returns only when BOTH combo markers are set and no
    v0 queue rows are pending.  Poisoned-state safe: if a previous boot
    marked 'v0_combo_backfill' before the copy had committed (combos still
    empty), the missing 'v0_combos' marker re-runs step 2, and the fresh
    copy's reinserted NULLs force step 3 to run again.
    """
    # connect(), not conn(): this check runs on the caller's thread (main in
    # production), and conn() caches one handle per (thread, path).  Closing a
    # cached handle would hand the next conn() call on this thread a closed
    # connection ("Cannot operate on a closed database" in main()'s
    # load_state()).  A transient handle keeps the cache untouched.
    c0 = connect(path)
    pending_q = 0
    try:
        if not force:
            if _migration_done(c0, "v0_combos") and _migration_done(c0, "v0_combo_backfill"):
                if _table_cols(c0, "dump_queue"):
                    pending_q = int(c0.execute(
                        "SELECT COUNT(*) FROM dump_queue WHERE state != 'done'"
                    ).fetchone()[0])
                if pending_q == 0:
                    return None
    finally:
        try:
            c0.close()
        except Exception:
            pass

    def _run() -> None:
        c = conn(path)
        c.execute(
            "CREATE TABLE IF NOT EXISTS migration_progress ("
            "name TEXT PRIMARY KEY, watermark INTEGER NOT NULL DEFAULT 0)"
        )
        nq = 0
        try:
            nq = _copy_legacy_queue(c)
        except Exception:
            log.exception("legacy queue copy failed (retries next boot)")
        copied = 0
        try:
            if force or not _migration_done(c, "v0_combos"):
                copied = _copy_legacy_combos_chunked(c)
        except Exception:
            log.exception("combo v0 copy failed (resumes next boot)")
        try:
            if force or not _migration_done(c, "v0_combo_backfill") or copied > 0:
                n = _backfill_combo_fields(c, watermark=_backfill_watermark(c))
                _mark_migration(c, "v0_combo_backfill")
                if n:
                    log.info("combo backfill finished: %d rows", n)
        except Exception:
            log.exception("combo backfill failed (will resume next boot)")
        finally:
            try:
                c.close()
            except Exception:
                pass
        if nq:
            log.info("legacy queue: %d pending v0 rows moved to v1 queue", nq)

    t = threading.Thread(target=_run, name="combo-backfill", daemon=True)
    t.start()
    log.info("legacy migration pipeline started in background")
    return t


def init_db(path: Optional[str] = None) -> sqlite3.Connection:
    """Make the DB v1-ready and return the connection.  O(1): the legacy
    row copy and field backfill run in the background pipeline
    (start_combo_backfill) so a 20M-row catch-up never blocks boot."""
    c = conn(path)
    _migrate_legacy(c)
    _ensure_combo_cols(c)
    c.executescript(SCHEMA)
    if not _table_cols(c, "combos_v0"):
        # Fresh DB (or fully migrated): record the copy marker now so the
        # pipeline only has to run the cheap queue catch-up + backfill pass.
        _mark_migration(c, "v0_combos")
    return c


# --------------------------------------------------------------------------- #
# combos
# --------------------------------------------------------------------------- #

_ULP_RE = re.compile(
    r"^(?P<url>[^\s:]+://[^\s:]+|(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?|[a-z0-9.\-]+\.[a-z]{2,}(?::\d+)?)"
    r":(?P<user>[^:\s]+):(?P<pass>.+)$",
    re.IGNORECASE,
)


def parse_ulp(line: str) -> Tuple[str, str, str]:
    """url:user:pass -> (url, user, pass).  Never raises."""
    line = (line or "").strip()
    if not line:
        return "", "", ""
    m = _ULP_RE.match(line)
    if m:
        return m.group("url"), m.group("user"), m.group("pass")
    parts = line.split(":", 2)
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return parts[0], parts[1], ""
    return "", line, ""


def insert_combos(
    lines: Iterable[str], source: Optional[str] = None, db: Optional[sqlite3.Connection] = None
) -> int:
    """Dedupe-insert; returns how many rows were new.  One transaction."""
    c = db or conn()
    now = time.time()
    rows = []
    for raw in lines:
        line = (raw or "").strip()
        if not line or len(line) > 4096:
            continue
        url, user, pw = parse_ulp(line)
        rows.append((line, url, user, pw, source, now))
    if not rows:
        return 0
    before = c.total_changes
    c.execute("BEGIN IMMEDIATE")
    try:
        c.executemany(
            "INSERT OR IGNORE INTO combos(line,url,username,password,source,added_at)"
            " VALUES(?,?,?,?,?,?)",
            rows,
        )
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass          # sqlite already unwound it
        raise
    return c.total_changes - before


def count_combos(db: Optional[sqlite3.Connection] = None) -> int:
    return int((db or conn()).execute("SELECT COUNT(*) FROM combos").fetchone()[0])


def combo_stats(db: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    c = db or conn()
    total = count_combos(c)
    domains = int(c.execute("SELECT COUNT(DISTINCT url) FROM combos").fetchone()[0] or 0)
    last = c.execute("SELECT MAX(added_at) FROM combos").fetchone()[0]
    return {"total": total, "domains": domains, "last_added": last}


def search_combos(
    keyword: str = "",
    limit: int = 50,
    mode: str = "line",
    db: Optional[sqlite3.Connection] = None,
) -> List[str]:
    """substring search.  mode='line' -> full ULP line, 'combo' -> user:pass."""
    c = db or conn()
    limit = max(1, min(int(limit), 5000))
    if keyword:
        rows = c.execute(
            "SELECT url,username,password,line FROM combos WHERE line LIKE ?"
            " ORDER BY id DESC LIMIT ?",
            (f"%{keyword}%", limit),
        ).fetchall()
    else:
        rows = c.execute(
            "SELECT url,username,password,line FROM combos ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    if mode == "combo":
        return [f"{r['username']}:{r['password']}" for r in rows]
    return [r["line"] for r in rows]


def iter_combos(db: Optional[sqlite3.Connection] = None, chunk: int = 5000) -> Iterator[str]:
    c = db or conn()
    for row in c.execute("SELECT line FROM combos ORDER BY id"):
        yield row["line"]


# --------------------------------------------------------------------------- #
# claim-based queue
# --------------------------------------------------------------------------- #

def enqueue(
    item_path: str,
    kind: str = "file",
    ref: Optional[str] = None,
    db: Optional[sqlite3.Connection] = None,
) -> int:
    c = db or conn()
    cur = c.execute(
        "INSERT OR IGNORE INTO queue(item_path,item_kind,item_ref,status,created_at)"
        " VALUES(?,?,?,'queued',?)",
        (item_path, kind, ref, time.time()),
    )
    return int(cur.lastrowid or 0)


def claim_queue_batch(
    n: int = 50,
    worker_id: Optional[str] = None,
    now: Optional[float] = None,
    db: Optional[sqlite3.Connection] = None,
    stale_after: float = STALE_CLAIM_SECONDS,
    kinds: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Atomically claim up to n rows.

    A row is claimable when it is 'queued', or when it is 'claimed' but the
    claim is older than `stale_after` seconds (worker died mid-batch).  Two
    workers calling this concurrently can never get the same row, and a crash
    never causes duplicate work because the row is not re-handed-out until the
    claim goes stale.
    """
    c = db or conn()
    worker_id = worker_id or f"{host_tag()}_{os.getpid()}"
    now = time.time() if now is None else now
    cutoff = now - stale_after
    out: List[Dict[str, Any]] = []
    c.execute("BEGIN IMMEDIATE")
    try:
        kind_sql = ""
        kind_args: List[Any] = []
        if kinds:
            kind_sql = " AND item_kind IN (" + ",".join("?" * len(kinds)) + ")"
            kind_args = list(kinds)
        rows = c.execute(
            "SELECT id FROM queue WHERE (status='queued'"
            " OR (status='claimed' AND claimed_at < ?))" + kind_sql +
            " ORDER BY id LIMIT ?",
            [cutoff, *kind_args, n],
        ).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            q = ",".join("?" * len(ids))
            c.execute(
                f"UPDATE queue SET status='claimed', worker_id=?, claimed_at=?,"
                f" attempts=attempts+1"
                f" WHERE id IN ({q}) AND (status='queued'"
                f" OR (status='claimed' AND claimed_at < ?))",
                [worker_id, now, *ids, cutoff],
            )
            for r in c.execute(
                f"SELECT id,item_path,item_kind,item_ref,attempts,worker_id,claimed_at"
                f" FROM queue WHERE id IN ({q}) AND status='claimed' AND worker_id=?"
                f" AND claimed_at=? ORDER BY id",
                [*ids, worker_id, now],
            ):
                out.append(dict(r))
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass          # sqlite already unwound it
        raise
    return out


def mark_queue_done_and_ingested(
    job_id: int,
    lines: Iterable[str] = (),
    source: Optional[str] = None,
    db: Optional[sqlite3.Connection] = None,
) -> Dict[str, int]:
    """Insert the combos AND flip the queue row, in ONE transaction.

    Either the lines are in the DB and the job is done, or neither happened.
    """
    c = db or conn()
    now = time.time()
    lines = [l.strip() for l in lines if l and l.strip()]
    rows = []
    for line in lines:
        if len(line) > 4096:
            continue
        url, user, pw = parse_ulp(line)
        rows.append((line, url, user, pw, source, now))
    c.execute("BEGIN IMMEDIATE")
    try:
        before = c.total_changes
        if rows:
            c.executemany(
                "INSERT OR IGNORE INTO combos(line,url,username,password,source,added_at)"
                " VALUES(?,?,?,?,?,?)",
                rows,
            )
        inserted = c.total_changes - before
        cur = c.execute(
            "UPDATE queue SET status='done', done_at=?, worker_id=NULL, claimed_at=NULL"
            " WHERE id=? AND status='claimed'",
            (now, job_id),
        )
        flipped = cur.rowcount
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass          # sqlite already unwound it
        raise
    return {"inserted": inserted, "flipped": flipped, "seen": len(rows)}


def mark_queue_failed(
    job_id: int, note: str = "", db: Optional[sqlite3.Connection] = None
) -> int:
    c = db or conn()
    cur = c.execute(
        "UPDATE queue SET status='failed', note=?, done_at=?, worker_id=NULL, claimed_at=NULL"
        " WHERE id=?",
        (note[:500], time.time(), job_id),
    )
    return cur.rowcount


def mark_queue_requeued(
    job_id: int, note: str = "", max_attempts: int = 3,
    db: Optional[sqlite3.Connection] = None,
) -> str:
    """Put a row back in the queue for the slow path, or fail it out.

    Used by the forward fast path: if a file cannot be forwarded, the download
    worker should get a shot at it. After `max_attempts` it stops bouncing and
    is marked failed so a permanently broken row cannot ping-pong forever.
    """
    c = db or conn()
    row = c.execute("SELECT attempts FROM queue WHERE id=?", (job_id,)).fetchone()
    attempts = int(row[0] if row else 0)
    if attempts >= max_attempts:
        mark_queue_failed(job_id, f"{note} (after {attempts} attempts)", db=c)
        return "failed"
    c.execute(
        "UPDATE queue SET status='queued', note=?, worker_id=NULL, claimed_at=NULL"
        " WHERE id=?",
        (note[:500], job_id),
    )
    return "queued"


def queue_stats(db: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    c = db or conn()
    out: Dict[str, Any] = {}
    for row in c.execute("SELECT status, COUNT(*) n FROM queue GROUP BY status"):
        out[row["status"]] = int(row["n"])
    for k in ("queued", "claimed", "done", "failed"):
        out.setdefault(k, 0)
    out["total"] = sum(out[k] for k in ("queued", "claimed", "done", "failed"))
    out["stale"] = int(
        c.execute(
            "SELECT COUNT(*) FROM queue WHERE status='claimed' AND claimed_at < ?",
            (time.time() - STALE_CLAIM_SECONDS,),
        ).fetchone()[0]
    )
    return out


# --------------------------------------------------------------------------- #
# check cache
# --------------------------------------------------------------------------- #

def cache_key(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}:{value}".encode("utf-8", "ignore")).hexdigest()


def value_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "ignore")).hexdigest()


_CACHE_COLUMNS = ("type", "status", "detail", "checked_at", "expires_at")
_CACHE_CHUNK = 400          # keep every IN (...) well under SQLite's param limit
CLOCK_SKEW = 300.0          # a row stamped further in the future than this is junk


def check_cache_get(
    kind: str, value: str, now: Optional[float] = None, db: Optional[sqlite3.Connection] = None
) -> Optional[Dict[str, Any]]:
    """Only returns live (unexpired) entries."""
    hit = check_cache_get_many([(kind, value)], now=now, db=db)
    return hit.get(cache_key(kind, value))


def check_cache_get_many(
    pairs: Iterable[Tuple[str, str]],
    now: Optional[float] = None,
    db: Optional[sqlite3.Connection] = None,
) -> Dict[str, Dict[str, Any]]:
    """{cache_key: row} for the live entries among `pairs`.

    Chunked IN (...) instead of one round-trip per key: a 200k-line run was
    spending minutes in per-row queries.
    """
    c = db or conn()
    now = time.time() if now is None else now
    newest = now + CLOCK_SKEW
    keys = [cache_key(k, v) for k, v in pairs]
    out: Dict[str, Dict[str, Any]] = {}
    for i in range(0, len(keys), _CACHE_CHUNK):
        chunk = keys[i:i + _CACHE_CHUNK]
        q = ",".join("?" * len(chunk))
        for row in c.execute(
            "SELECT key,type,status,detail,checked_at,expires_at FROM check_results"
            f" WHERE key IN ({q})",
            chunk,
        ):
            # expired, or stamped in the future (clock moved backwards) -> unusable
            if row["expires_at"] <= now or row["checked_at"] > newest:
                continue
            out[row["key"]] = {col: row[col] for col in _CACHE_COLUMNS}
    return out


def check_cache_store(
    kind: str,
    value: str,
    status: str,
    detail: str = "",
    ttl: float = CHECK_CACHE_TTL,
    db: Optional[sqlite3.Connection] = None,
) -> None:
    check_cache_store_many([(kind, value, status, detail)], ttl=ttl, db=db)


def check_cache_store_many(
    rows: Iterable[Tuple[str, str, str, str]],
    ttl: float = CHECK_CACHE_TTL,
    db: Optional[sqlite3.Connection] = None,
    now: Optional[float] = None,
) -> int:
    """Upsert (kind, value, status, detail) rows in one transaction."""
    c = db or conn()
    now = time.time() if now is None else now
    prepared = [
        (cache_key(kind, value), kind, value_hash(value), status, (detail or "")[:200],
         now, now + ttl)
        for kind, value, status, detail in rows
    ]
    if not prepared:
        return 0
    c.execute("BEGIN IMMEDIATE")
    try:
        c.executemany(
            "INSERT INTO check_results(key,type,value_hash,status,detail,checked_at,expires_at)"
            " VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET status=excluded.status,detail=excluded.detail,"
            " checked_at=excluded.checked_at, expires_at=excluded.expires_at",
            prepared,
        )
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass          # sqlite already unwound it
        raise
    return len(prepared)


def check_cache_stats(db: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    c = db or conn()
    now = time.time()
    per_type = {
        row["type"]: {"valid": 0, "invalid": 0, "unknown": 0}
        for row in c.execute("SELECT DISTINCT type FROM check_results")
    }
    for row in c.execute(
        "SELECT type,status,COUNT(*) n FROM check_results WHERE expires_at > ?"
        " GROUP BY type,status",
        (now,),
    ):
        per_type.setdefault(row["type"], {"valid": 0, "invalid": 0, "unknown": 0})
        per_type[row["type"]][row["status"]] = int(row["n"])
    live = int(c.execute("SELECT COUNT(*) FROM check_results WHERE expires_at > ?", (now,)).fetchone()[0])
    return {"live": live, "per_type": per_type}


# --------------------------------------------------------------------------- #
# 36-type key extractor
# --------------------------------------------------------------------------- #
#
# Order is load-bearing: specific patterns first, `generic_key` dead last.
# `ctx` means the pattern is too loose to trust by itself and only counts when
# the surrounding line names the provider.

class KeySig(tuple):
    __slots__ = ()

    def __new__(cls, name: str, pattern: str, ctx: Tuple[str, ...] = ()) -> "KeySig":
        return tuple.__new__(cls, (name, re.compile(pattern), ctx))

    @property
    def name(self) -> str:
        return self[0]

    @property
    def rx(self) -> "re.Pattern[str]":
        return self[1]

    @property
    def ctx(self) -> Tuple[str, ...]:
        return self[2]


_KEYS: Tuple[KeySig, ...] = (
    # ---- AI / model providers ------------------------------------------- #
    KeySig("anthropic", r"sk-ant-(?:api\d\d-)?[A-Za-z0-9_\-]{24,}"),
    KeySig("openrouter", r"sk-or-v1-[A-Za-z0-9]{16,}"),
    KeySig("deepseek", r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{32}(?![A-Za-z0-9])"),
    KeySig(
        "openai",
        r"(?<![A-Za-z0-9])sk-(?:proj|svcacct|admin)-[A-Za-z0-9_\-]{20,}"
        r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9]{48}(?![A-Za-z0-9])",
    ),
    KeySig("groq", r"gsk_[A-Za-z0-9]{40,}"),
    KeySig("huggingface", r"hf_[A-Za-z0-9]{30,}"),
    KeySig("replicate", r"r8_[A-Za-z0-9]{30,}"),
    KeySig("mistral", r"(?<![A-Za-z0-9])[A-Za-z0-9]{32}(?![A-Za-z0-9])", ("mistral",)),
    KeySig("cohere", r"(?<![A-Za-z0-9])[A-Za-z0-9]{40}(?![A-Za-z0-9])", ("cohere",)),
    KeySig("postmark", r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
           ("postmark", "pm-server")),
    # ---- dev / cloud ----------------------------------------------------- #
    KeySig("notion", r"secret_[A-Za-z0-9]{43}|ntn_[A-Za-z0-9]{40,}"),
    KeySig("github", r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,}"),
    KeySig("gitlab", r"glpat-[A-Za-z0-9_\-]{20,}"),
    KeySig("slack_token", r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    KeySig("discord_bot",
           r"mfa\.[A-Za-z0-9_\-]{80,}"
           r"|(?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{23,28}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{27,40}"),
    KeySig("telegram_bot", r"(?<!\d)\d{8,10}:AA[A-Za-z0-9_\-]{33}"),
    # ---- mail ------------------------------------------------------------ #
    KeySig("sendgrid", r"SG\.[A-Za-z0-9_\-]{16,32}\.[A-Za-z0-9_\-]{32,64}"),
    KeySig("mailgun", r"(?<![A-Za-z0-9])key-[A-Za-z0-9]{32}(?![A-Za-z0-9])"),
    # ---- payments / commerce -------------------------------------------- #
    KeySig("stripe", r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    KeySig("vercel", r"(?<![A-Za-z0-9])vercel_[A-Za-z0-9]{20,}"),
    KeySig("digitalocean", r"do[oprsu]_v1_[a-f0-9]{64}"),
    # ---- google ---------------------------------------------------------- #
    KeySig("gemini", r"AIza[0-9A-Za-z_\-]{35}", ("gemini", "generativelanguage", "makersuite")),
    KeySig("google_maps", r"AIza[0-9A-Za-z_\-]{35}"),
    # ---- crypto (structural only -- never sent anywhere) ----------------- #
    KeySig("evm_private_key", r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])"),
    KeySig("eth_address", r"(?<![0-9a-fA-Fx])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])"),
    KeySig("tron_wallet", r"(?<![1-9A-HJ-NP-Za-km-z])T[1-9A-HJ-NP-Za-km-z]{33}(?![1-9A-HJ-NP-Za-km-z])"),
    KeySig("bitcoin_wallet",
           r"(?:bc1[a-z0-9]{25,39}|[13][1-9A-HJ-NP-Za-km-z]{25,34})"),
    KeySig(
        "solana_wallet",
        r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{43,44}(?![1-9A-HJ-NP-Za-km-z])",
        ("sol", "solana", "phantom"),
    ),
    # ---- creds / opaque -------------------------------------------------- #
    KeySig("aws_access_key", r"(?:AKIA|ASIA)[0-9A-Z]{16}"),
    KeySig("jwt", r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    KeySig("ssh_private_key", r"-----BEGIN (?:OPENSSH|RSA|EC|DSA|PGP) PRIVATE KEY-----"),
    KeySig("braintree", r"(?<![A-Za-z0-9])[0-9a-f]{32}(?![0-9a-f])", ("braintree",)),
    # ---- webhooks: recorded, never pinged -------------------------------- #
    KeySig("slack_webhook", r"https://hooks\.slack\.com/services/[A-Za-z0-9/_\-]{20,}"),
    KeySig("discord_webhook",
           r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d{10,}/[A-Za-z0-9_\-]{20,}"),
    # ---- last: contextual, then generic ---------------------------------- #
    KeySig("smtp_password", r"(?:smtp|imap|pop3|mail)[^\s|]{0,40}:[^\s|]{2,64}:[^\s|]{2,64}"),
    KeySig("generic_key",
           r"(?<![A-Za-z0-9])(?=[A-Za-z0-9_\-]{32,64}(?![A-Za-z0-9_\-]))"
           r"(?=[A-Za-z0-9_\-]*[0-9])(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{32,64}"),
)

KEY_TYPES: Tuple[str, ...] = tuple(k.name for k in _KEYS)

_KEY_INDEX: Dict[str, KeySig] = {k.name: k for k in _KEYS}


def key_categories() -> List[str]:
    """All 36 categories, in classifier priority order."""
    return list(KEY_TYPES)


def extract_key_type(value: str, context: str = "") -> Optional[str]:
    """Single value -> type name, or None.  `context` = the whole source line."""
    if not value:
        return None
    value = value.strip()
    ctx = (context or "").lower()
    for sig in _KEYS:
        if sig.ctx and not any(tok in ctx for tok in sig.ctx):
            continue
        if sig.rx.fullmatch(value) or sig.rx.fullmatch(value.strip("'\"")):
            return sig.name
    for sig in _KEYS:
        if sig.ctx and not any(tok in ctx for tok in sig.ctx):
            continue
        if sig.rx.search(value):
            return sig.name
    return None


def all_keys(text: str) -> List[Tuple[str, str]]:
    """(type, value) for every key found in a blob, longest-first, no dupes."""
    found: List[Tuple[str, str]] = []
    seen = set()
    lines = text.splitlines() or [text]
    for line in lines:
        low = line.lower()
        for sig in _KEYS:
            if sig.ctx and not any(tok in low for tok in sig.ctx):
                continue
            for m in sig.rx.finditer(line):
                val = m.group(0)
                if val in seen:
                    continue
                seen.add(val)
                found.append((sig.name, val))
    return found


def keys_by_type(text: str) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for kind, val in all_keys(text):
        bucket = out.setdefault(kind, [])
        if val not in bucket:
            bucket.append(val)
    return out


IP_PORT_RE = re.compile(
    r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3}):(\d{1,5})(?![\d.])"
)
IP_PORT_PORTS = {3389: "rdp", 22: "ssh", 5900: "vnc", 1080: "socks", 3128: "proxy", 8080: "http"}


def extract_ip_ports(text: str, ports: Optional[Sequence[int]] = None) -> List[str]:
    """ip:port rows, optionally filtered to `ports` (e.g. (3389, 22, 5900))."""
    want = set(ports) if ports else None
    out: List[str] = []
    seen = set()
    for m in IP_PORT_RE.finditer(text or ""):
        ip, port = m.group(1), int(m.group(2))
        if not 0 < port < 65536:
            continue
        if not all(0 <= int(o) <= 255 for o in ip.split(".")):
            continue
        if want and port not in want:
            continue
        row = f"{ip}:{port}"
        if row not in seen:
            seen.add(row)
            out.append(row)
    return out
