"""
Smart Data Base — one SQLite file for every operational table.

Tuned for the bot's access pattern (many short writers, one shared file):

  • WAL journal              → readers never block the writer
  • synchronous = NORMAL     → durable across app crashes, fast
  • busy_timeout = 60 s      → writers wait instead of failing with "locked"
  • mmap_size = 4 GiB        → hot pages live in the page cache
  • temp_store = MEMORY      → temp sorts stay off disk
  • 64 MB page cache         → fewer syscalls on big scans

What lives here
---------------
  check_cache     domain + combo-hash → last verdict (24 h TTL)
  sniper_hits     confirmed hits from the Smart Sniper (per user)
  domain_profiles learned login form (url, field names, success/fail hints)
  user_sessions   per-user Telegram MTProto session (from /login)
  snipe_jobs      one row per sniper run so progress survives restarts
  kv              small key/value settings

Callers keep using normal sqlite3 statements; just do

    from smartdb import connect
    with connect() as conn: ...

`init()` is idempotent and runs at import time, so any module can rely on the
schema existing.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))


def db_path() -> str:
    """Resolved at call time so env changes (and tests) are picked up."""
    p = (
        os.environ.get("ULP_DB_PATH")
        or os.environ.get("KEYS_DB_PATH")
        or os.path.join(_HERE, "data", "ulp.db")
    )
    d = os.path.dirname(os.path.abspath(p))
    os.makedirs(d, exist_ok=True)
    return p


# ── pragmas ──────────────────────────────────────────────────────────────────

_PRAGMAS = (
    ("journal_mode", "WAL"),
    ("synchronous", "NORMAL"),
    ("busy_timeout", "60000"),
    ("mmap_size", "4294967296"),
    ("temp_store", "MEMORY"),
    ("cache_size", "-64000"),
    ("foreign_keys", "ON"),
)

_local = threading.local()
_init_lock = threading.Lock()
_initialised = False

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS check_cache (
        domain      TEXT NOT NULL,
        combo_hash  TEXT NOT NULL,
        combo       TEXT NOT NULL,
        status      TEXT NOT NULL,           -- hit | fail | unknown | blocked
        evidence    TEXT,
        checked_at  REAL NOT NULL,
        PRIMARY KEY (domain, combo_hash)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cache_time ON check_cache(checked_at)",
    """
    CREATE TABLE IF NOT EXISTS sniper_hits (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER NOT NULL,
        domain      TEXT NOT NULL,
        combo       TEXT NOT NULL,
        url         TEXT,
        evidence    TEXT,
        created_at  REAL NOT NULL,
        UNIQUE(user_id, domain, combo)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hits_user ON sniper_hits(user_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS domain_profiles (
        domain       TEXT PRIMARY KEY,
        login_url    TEXT,
        user_field   TEXT,
        pass_field   TEXT,
        extra_json   TEXT,
        success_hint TEXT,
        fail_hint    TEXT,
        confidence   INTEGER NOT NULL DEFAULT 1,
        updated_at   REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_sessions (
        user_id     INTEGER PRIMARY KEY,
        session     TEXT NOT NULL,
        phone       TEXT,
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS snipe_jobs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER NOT NULL,
        domain      TEXT,
        total       INTEGER NOT NULL DEFAULT 0,
        checked     INTEGER NOT NULL DEFAULT 0,
        hits        INTEGER NOT NULL DEFAULT 0,
        status      TEXT NOT NULL DEFAULT 'running',
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS kv (
        key         TEXT PRIMARY KEY,
        value       TEXT,
        updated_at  REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stored_ulp (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER NOT NULL,
        name        TEXT    NOT NULL,
        size        INTEGER NOT NULL,
        path        TEXT    NOT NULL,
        created_at  REAL    NOT NULL,
        origin      TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_stored_ulp_user ON stored_ulp(user_id, created_at)",
    # Per-chat dedupe ledger for the ULP auto-hunt: a file already seen
    # stays marked even after its stored_ulp row is FIFO-evicted, so it
    # is never re-downloaded on the next hourly pass. Rows are tiny.
    """
    CREATE TABLE IF NOT EXISTS hunt_seen (
        origin    TEXT PRIMARY KEY,
        seen_at   REAL NOT NULL
    )
    """,
    # When each chat was last checked by the auto-hunt — the rotation
    # always picks the 30 least-recently-checked dialogs first.
    """
    CREATE TABLE IF NOT EXISTS hunt_chat_ts (
        chat_id   INTEGER PRIMARY KEY,
        last_ts   REAL NOT NULL
    )
    """,
    # One row per auto-hunt pass (for /huntlog visibility) — capped at
    # the newest 50, oldest pruned on insert.
    """
    CREATE TABLE IF NOT EXISTS hunt_passes (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts       REAL NOT NULL,
        picked   INTEGER NOT NULL,
        hits     INTEGER NOT NULL,
        archived INTEGER NOT NULL,
        detail   TEXT NOT NULL
    )
    """,
)


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    for name, value in _PRAGMAS:
        try:
            conn.execute(f"PRAGMA {name}={value}")
        except sqlite3.DatabaseError:
            # journal_mode=WAL can refuse on read-only media — keep going.
            pass


def _migrate_stored_ulp(conn: sqlite3.Connection) -> None:
    """One-time: pre-origin production DBs (existing /data/keys.db) lack
    the stored_ulp.origin column. New DBs already have it from _SCHEMA."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(stored_ulp)").fetchall()}
    if "origin" not in cols:
        conn.execute("ALTER TABLE stored_ulp ADD COLUMN origin TEXT")


def connect(path: str | None = None) -> sqlite3.Connection:
    """Thread-local connection with the smart pragmas + schema applied."""
    global _initialised
    target = path or db_path()
    cached = getattr(_local, "conn", None)
    if cached is not None and getattr(_local, "path", None) == target:
        try:
            cached.execute("SELECT 1")
            return cached
        except sqlite3.Error:
            pass
    conn = sqlite3.connect(target, timeout=60, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _apply_pragmas(conn)
    if not _initialised:
        with _init_lock:
            if not _initialised:
                for sql in _SCHEMA:
                    conn.execute(sql)
                _migrate_stored_ulp(conn)
                conn.commit()
                _initialised = True
    _local.conn = conn
    _local.path = target
    return conn


def init(db: str | None = None) -> None:
    """Explicit schema init (safe to call many times)."""
    conn = connect(db)
    for sql in _SCHEMA:
        conn.execute(sql)
    _migrate_stored_ulp(conn)
    conn.commit()


def close() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    _local.conn = None
    _local.path = None


# ── check cache ──────────────────────────────────────────────────────────────

CACHE_TTL = int(os.environ.get("SNIPER_CACHE_TTL", "86400"))


def combo_hash(combo: str) -> str:
    return hashlib.sha1(combo.encode("utf-8", "replace")).hexdigest()[:20]


def cache_get(domain: str, combo: str, ttl: int | None = None) -> dict | None:
    ttl = CACHE_TTL if ttl is None else ttl
    cutoff = time.time() - ttl
    row = connect().execute(
        "SELECT status, evidence, checked_at FROM check_cache"
        " WHERE domain=? AND combo_hash=? AND checked_at>=?",
        (domain.lower(), combo_hash(combo), cutoff),
    ).fetchone()
    return dict(row) if row else None


def cache_put(domain: str, combo: str, status: str, evidence: str = "") -> None:
    conn = connect()
    conn.execute(
        "INSERT INTO check_cache(domain, combo_hash, combo, status, evidence, checked_at)"
        " VALUES(?,?,?,?,?,?)"
        " ON CONFLICT(domain, combo_hash) DO UPDATE SET"
        " status=excluded.status, evidence=excluded.evidence, checked_at=excluded.checked_at",
        (domain.lower(), combo_hash(combo), combo, status, evidence[:400], time.time()),
    )
    conn.commit()


def cache_prune(ttl: int | None = None) -> int:
    ttl = CACHE_TTL if ttl is None else ttl
    conn = connect()
    cur = conn.execute("DELETE FROM check_cache WHERE checked_at < ?",
                       (time.time() - ttl,))
    conn.commit()
    return cur.rowcount


def cache_stats() -> dict:
    row = connect().execute(
        "SELECT COUNT(*) AS total,"
        " SUM(status='hit') AS hits,"
        " SUM(status='fail') AS fails"
        " FROM check_cache"
    ).fetchone()
    return {"total": row["total"] or 0,
            "hits": row["hits"] or 0,
            "fails": row["fails"] or 0}


# ── hits ─────────────────────────────────────────────────────────────────────

def add_hit(user_id: int, domain: str, combo: str, url: str, evidence: str = "") -> bool:
    conn = connect()
    cur = conn.execute(
        "INSERT OR IGNORE INTO sniper_hits(user_id, domain, combo, url, evidence, created_at)"
        " VALUES(?,?,?,?,?,?)",
        (int(user_id), domain.lower(), combo, url, (evidence or "")[:300], time.time()),
    )
    conn.commit()
    return cur.rowcount > 0


def hits_for_user(user_id: int, domain: str | None = None, limit: int = 5000) -> list[dict]:
    if domain:
        rows = connect().execute(
            "SELECT domain, combo, url, evidence, created_at FROM sniper_hits"
            " WHERE user_id=? AND domain=? ORDER BY created_at DESC LIMIT ?",
            (int(user_id), domain.lower(), limit),
        ).fetchall()
    else:
        rows = connect().execute(
            "SELECT domain, combo, url, evidence, created_at FROM sniper_hits"
            " WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
            (int(user_id), limit),
        ).fetchall()
    return [dict(r) for r in rows]


def clear_hits(user_id: int, domain: str | None = None) -> int:
    conn = connect()
    if domain:
        cur = conn.execute("DELETE FROM sniper_hits WHERE user_id=? AND domain=?",
                           (int(user_id), domain.lower()))
    else:
        cur = conn.execute("DELETE FROM sniper_hits WHERE user_id=?", (int(user_id),))
    conn.commit()
    return cur.rowcount


# ── learned domain profiles ──────────────────────────────────────────────────

def get_profile(domain: str) -> dict | None:
    row = connect().execute(
        "SELECT * FROM domain_profiles WHERE domain=?", (domain.lower(),)
    ).fetchone()
    return dict(row) if row else None


def save_profile(domain: str, login_url: str, user_field: str, pass_field: str,
                 extra_json: str = "[]", success_hint: str = "",
                 fail_hint: str = "", confidence: int = 1) -> None:
    conn = connect()
    conn.execute(
        "INSERT INTO domain_profiles(domain, login_url, user_field, pass_field,"
        " extra_json, success_hint, fail_hint, confidence, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(domain) DO UPDATE SET"
        " login_url=excluded.login_url, user_field=excluded.user_field,"
        " pass_field=excluded.pass_field, extra_json=excluded.extra_json,"
        " success_hint=excluded.success_hint, fail_hint=excluded.fail_hint,"
        " confidence=domain_profiles.confidence + 1, updated_at=excluded.updated_at",
        (domain.lower(), login_url, user_field, pass_field, extra_json,
         success_hint, fail_hint, int(confidence), time.time()),
    )
    conn.commit()


# ── user sessions (/login) ───────────────────────────────────────────────────

def save_session(user_id: int, session: str, phone: str = "") -> None:
    now = time.time()
    conn = connect()
    conn.execute(
        "INSERT INTO user_sessions(user_id, session, phone, created_at, updated_at)"
        " VALUES(?,?,?,?,?)"
        " ON CONFLICT(user_id) DO UPDATE SET"
        " session=excluded.session, phone=excluded.phone, updated_at=excluded.updated_at",
        (int(user_id), session, phone, now, now),
    )
    conn.commit()


def get_session(user_id: int) -> str | None:
    row = connect().execute(
        "SELECT session FROM user_sessions WHERE user_id=?", (int(user_id),)
    ).fetchone()
    return row["session"] if row else None


def has_session(user_id: int) -> bool:
    return bool(get_session(user_id))


def delete_session(user_id: int) -> None:
    conn = connect()
    conn.execute("DELETE FROM user_sessions WHERE user_id=?", (int(user_id),))
    conn.commit()


# ── stored ULP files (archived to /data when an extraction session finishes) ─

def ulp_store_add(user_id: int, name: str, size: int, path: str,
                  created_at: float | None = None,
                  origin: str | None = None) -> int:
    conn = connect()
    cur = conn.execute(
        "INSERT INTO stored_ulp(user_id, name, size, path, created_at, origin)"
        " VALUES(?,?,?,?,?,?)",
        (int(user_id), name, int(size), path,
         created_at if created_at is not None else time.time(),
         origin),
    )
    conn.commit()
    return int(cur.lastrowid)


def ulp_store_list(limit: int = 15, user_id: int | None = None) -> list:
    conn = connect()
    if user_id is None:
        rows = conn.execute(
            "SELECT * FROM stored_ulp ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM stored_ulp WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (int(user_id), int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def ulp_store_get(row_id: int) -> dict | None:
    row = connect().execute(
        "SELECT * FROM stored_ulp WHERE id=?", (int(row_id),)
    ).fetchone()
    return dict(row) if row else None


def ulp_store_total() -> tuple[int, int]:
    """(file_count, total_bytes) across all archived ULPs."""
    row = connect().execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS b FROM stored_ulp"
    ).fetchone()
    return (int(row["n"]), int(row["b"]))


def ulp_store_oldest() -> dict | None:
    row = connect().execute(
        "SELECT * FROM stored_ulp ORDER BY id ASC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def ulp_store_delete(row_id: int) -> None:
    conn = connect()
    conn.execute("DELETE FROM stored_ulp WHERE id=?", (int(row_id),))
    conn.commit()


def ulp_store_known_origins() -> set[str]:
    """Origin keys (tg:<chat_id>:<msg_id>) currently archived in stored_ulp."""
    rows = connect().execute(
        "SELECT origin FROM stored_ulp WHERE origin IS NOT NULL"
    ).fetchall()
    return {r["origin"] for r in rows}


def ulp_store_search(keyword: str, limit: int = 50) -> list:
    """Search stored ULPs by name (case-insensitive substring match)."""
    kw = f"%{keyword.lower()}%"
    rows = connect().execute(
        "SELECT * FROM stored_ulp WHERE LOWER(name) LIKE ? ORDER BY id DESC LIMIT ?",
        (kw, int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]


def hunt_seen_add(origin: str) -> None:
    conn = connect()
    conn.execute(
        "INSERT OR IGNORE INTO hunt_seen(origin, seen_at) VALUES(?,?)",
        (origin, time.time()),
    )
    conn.commit()


def hunt_seen_all() -> set[str]:
    """Every origin the auto-hunt has ever handled — survives FIFO eviction,
    so an evicted file is not re-downloaded on the next hourly pass."""
    rows = connect().execute("SELECT origin FROM hunt_seen").fetchall()
    return {r["origin"] for r in rows}


def hunt_chat_ts_all() -> dict:
    """{chat_id: last-checked epoch} for every chat the auto-hunt has
    ever touched."""
    rows = connect().execute(
        "SELECT chat_id, last_ts FROM hunt_chat_ts"
    ).fetchall()
    return {int(r["chat_id"]): float(r["last_ts"]) for r in rows}


def hunt_chat_ts_set_many(mapping: dict) -> None:
    """Stamp last-checked times in one batch ({chat_id: epoch})."""
    if not mapping:
        return
    conn = connect()
    conn.executemany(
        "INSERT INTO hunt_chat_ts(chat_id, last_ts) VALUES(?,?)"
        " ON CONFLICT(chat_id) DO UPDATE SET last_ts=excluded.last_ts",
        [(int(c), float(t)) for c, t in mapping.items()],
    )
    conn.commit()


def hunt_pass_add(picked: int, hits: int, archived: int,
                 names: list) -> None:
    """Record one auto-hunt pass (detail = JSON list of archived names,
    capped at the newest 50 rows)."""
    conn = connect()
    conn.execute(
        "INSERT INTO hunt_passes(ts, picked, hits, archived, detail)"
        " VALUES(?,?,?,?,?)",
        (time.time(), int(picked), int(hits), int(archived),
         json.dumps(names[:10])),
    )
    conn.execute(
        "DELETE FROM hunt_passes WHERE id NOT IN"
        " (SELECT id FROM hunt_passes ORDER BY id DESC LIMIT 50)")
    conn.commit()


def hunt_pass_recent(n: int = 5) -> list:
    """The newest n auto-hunt passes, oldest-first."""
    rows = connect().execute(
        "SELECT ts, picked, hits, archived, detail FROM hunt_passes"
        " ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    out = []
    for r in reversed(rows):
        try:
            names = json.loads(r["detail"])
        except Exception:
            names = []
        out.append({"ts": float(r["ts"]), "picked": int(r["picked"]),
                    "hits": int(r["hits"]), "archived": int(r["archived"]),
                    "names": names})
    return out


# ── snipe jobs ───────────────────────────────────────────────────────────────

def new_job(user_id: int, domain: str | None, total: int) -> int:
    now = time.time()
    conn = connect()
    cur = conn.execute(
        "INSERT INTO snipe_jobs(user_id, domain, total, created_at, updated_at)"
        " VALUES(?,?,?,?,?)",
        (int(user_id), (domain or "").lower(), int(total), now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def update_job(job_id: int, checked: int, hits: int, status: str = "running") -> None:
    conn = connect()
    conn.execute(
        "UPDATE snipe_jobs SET checked=?, hits=?, status=?, updated_at=? WHERE id=?",
        (int(checked), int(hits), status, time.time(), int(job_id)),
    )
    conn.commit()


# ── kv ───────────────────────────────────────────────────────────────────────

def kv_get(key: str, default: str | None = None) -> str | None:
    row = connect().execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(key: str, value: str) -> None:
    conn = connect()
    conn.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, time.time()),
    )
    conn.commit()


def info() -> dict:
    """Small health/stat blob for /status and the health endpoint."""
    conn = connect()
    prag = {k: conn.execute(f"PRAGMA {k}").fetchone()[0]
            for k in ("journal_mode", "synchronous", "busy_timeout", "mmap_size")}
    size = os.path.getsize(db_path()) if os.path.exists(db_path()) else 0
    return {"path": db_path(), "size": size, "pragmas": prag, **cache_stats()}


init()
