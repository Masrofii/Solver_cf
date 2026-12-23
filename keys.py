"""
Key / licence / subscription system for the ULP Bot.

Storage: SQLite database at bot/keys.db (created automatically).
Set KEYS_DB_PATH to point the database at a persistent volume in production,
or set DATABASE_URL (postgresql://...) to use Postgres instead (e.g. Neon).

Access model
------------
  • Admins                       → always authorised (unlimited).
  • Key redeem (/redeem)         → lifetime access (plan='lifetime', no expiry).
  • Paid plans (/buy, Crypto Pay)→ time-limited access (expires_at set).
  • Everyone else (free tier)    → 1 extraction/download job per day.

Tables
------
  keys(key, used, used_by, created_at)
  users(user_id, plan, expires_at, authorised_at)      # authorised = active access
  free_usage(user_id, day, count)                      # free-tier daily counter
  payments(invoice_id, user_id, plan, days, status, created_at, paid_at)
"""

import json
import os
import random
import sqlite3
import string
import threading
from datetime import datetime, timedelta, timezone

ADMIN_IDS: set[int] = {8550198013, 8319534224}   # 8319534224 = owner (+966578285134)

FREE_DAILY_LIMIT = 1  # free (unsubscribed) extraction/download jobs per day

_DB_PATH = os.environ.get(
    "KEYS_DB_PATH",
    os.path.join(os.path.dirname(__file__), "keys.db"),
)
_LEGACY_JSON = os.path.join(os.path.dirname(__file__), "keys_db.json")

_DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
_USE_PG = _DATABASE_URL.startswith(("postgres://", "postgresql://"))

_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _today() -> str:
    return _now().strftime("%Y-%m-%d")


# ── connection / schema ────────────────────────────────────────────────────────

class _PgConn:
    """Minimal sqlite3-like wrapper over one shared psycopg2 connection.
    Callers already serialise access with _lock."""

    _raw = None

    @classmethod
    def _get(cls):
        import psycopg2
        if cls._raw is None or cls._raw.closed:
            cls._raw = psycopg2.connect(
                _DATABASE_URL, connect_timeout=15,
                keepalives=1, keepalives_idle=30,
                keepalives_interval=10, keepalives_count=3,
            )
        return cls._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        raw = type(self)._raw
        if raw is None or raw.closed:
            return False
        try:
            if exc_type:
                raw.rollback()
            else:
                raw.commit()
        except Exception:
            try:
                raw.close()
            except Exception:
                pass
        return False

    def execute(self, sql: str, params=()):
        import psycopg2
        sql = sql.replace("?", "%s")
        for attempt in (1, 2):
            raw = self._get()
            try:
                cur = raw.cursor()
                cur.execute(sql, tuple(params))
                return cur
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                try:
                    raw.close()
                except Exception:
                    pass
                if attempt == 2:
                    raise


def _connect():
    if _USE_PG:
        return _PgConn()
    # Smart DB: shared tuned connection (WAL, NORMAL, 60 s busy timeout, 4 GB mmap)
    try:
        import smartdb
        return smartdb.connect(_DB_PATH)
    except Exception:
        conn = sqlite3.connect(_DB_PATH, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=60000")
        return conn


_PG_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS keys (key TEXT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0,"
    " used_by BIGINT, created_at TEXT)",
    "CREATE TABLE IF NOT EXISTS users (user_id TEXT PRIMARY KEY, plan TEXT, expires_at TEXT,"
    " authorised_at TEXT)",
    "CREATE TABLE IF NOT EXISTS free_usage (user_id TEXT NOT NULL, day TEXT NOT NULL,"
    " count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, day))",
    "CREATE TABLE IF NOT EXISTS payments (invoice_id BIGINT PRIMARY KEY, user_id TEXT NOT NULL,"
    " plan TEXT, days INTEGER, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT, paid_at TEXT)",
    "CREATE TABLE IF NOT EXISTS orders (order_id TEXT PRIMARY KEY, user_id TEXT NOT NULL,"
    " plan TEXT NOT NULL, days INTEGER NOT NULL, usd DOUBLE PRECISION NOT NULL,"
    " address TEXT NOT NULL, amount_sat BIGINT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',"
    " txid TEXT, created_at TEXT, expires_at TEXT, paid_at TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)",
    "CREATE TABLE IF NOT EXISTS banned (user_id TEXT PRIMARY KEY, reason TEXT, banned_at TEXT,"
    " banned_by BIGINT)",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)",
]


def _column_names(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _ts_to_iso(v) -> str | None:
    """v1 stored timestamps as unix-epoch floats; v0 uses ISO-8601 text."""
    if not v:
        return None
    try:
        return datetime.fromtimestamp(float(v), timezone.utc).isoformat()
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def _migrate_v1(conn) -> None:
    """
    One-time migration from the old ulp-dump bot's v1 schema
    (users(uid INTEGER PK, plan, expires_at REAL, banned, ...),
    licenses, audit, migrations) to the v0 layout this module uses
    (users(user_id TEXT PK, ...), keys, banned).

    Original data is kept in users_v1 / licenses. Free-tier users are NOT
    copied into the authorised users table — they stay on the daily free
    tier. Banned v1 users land in the banned table, and unused v1 license
    codes become redeemable v0 keys.
    """
    v1_cols = _column_names(conn, "users_v1")
    if not v1_cols:
        cols = _column_names(conn, "users")
        if not cols or "user_id" in cols or "uid" not in cols:
            return          # fresh v0 DB — nothing to migrate
        # users table is still v1-shaped: rename it aside and recreate v0
        conn.execute("ALTER TABLE users RENAME TO users_v1")
        conn.execute(
            "CREATE TABLE users ("
            "  user_id TEXT PRIMARY KEY,"
            "  plan TEXT,"
            "  expires_at TEXT,"
            "  authorised_at TEXT"
            ")"
        )
        v1_cols = cols
    conn.execute(
        "CREATE TABLE IF NOT EXISTS migrations "
        "(name TEXT PRIMARY KEY, done_at REAL NOT NULL)"
    )
    if conn.execute("SELECT 1 FROM migrations WHERE name='v1_users'").fetchone():
        return             # already migrated
    now_iso = _now_iso()
    banned_cols = _column_names(conn, "banned")
    for uid, plan, exp_ts, banned, created_ts in conn.execute(
        "SELECT uid, plan, expires_at, banned, created_at FROM users_v1"
    ).fetchall():
        plan = plan or "free"
        if banned and "user_id" in banned_cols:
            try:
                conn.execute(
                    "INSERT INTO banned(user_id, reason, banned_at, banned_by) "
                    "VALUES(?,?,?,NULL) ON CONFLICT(user_id) DO NOTHING",
                    (str(uid), "migrated from v1", now_iso),
                )
            except sqlite3.Error:
                print(f"[keys] warn: could not migrate ban flag for uid={uid}", flush=True)
        if not exp_ts and plan == "free":
            continue       # free user: not an authorised row in v0
        conn.execute(
            "INSERT INTO users(user_id, plan, expires_at, authorised_at) "
            "VALUES(?,?,?,?) ON CONFLICT(user_id) DO NOTHING",
            (str(uid), plan, _ts_to_iso(exp_ts), _ts_to_iso(created_ts)),
        )
    if _column_names(conn, "licenses"):
        for code, used_by, issued_ts in conn.execute(
            "SELECT code, used_by, issued_at FROM licenses"
        ).fetchall():
            conn.execute(
                "INSERT INTO keys(key, used, used_by, created_at) "
                "VALUES(?,?,?,?) ON CONFLICT(key) DO NOTHING",
                (code, 0 if used_by is None else 1, used_by, _ts_to_iso(issued_ts)),
            )
    conn.execute(
        "INSERT INTO migrations(name, done_at) VALUES('v1_users', ?)",
        (_now().timestamp(),),
    )


def _init() -> None:
    if _USE_PG:
        with _lock, _connect() as conn:
            for stmt in _PG_SCHEMA:
                conn.execute(stmt)
        _migrate_legacy_json()
        return
    with _lock, _connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS keys ("
            "  key TEXT PRIMARY KEY,"
            "  used INTEGER NOT NULL DEFAULT 0,"
            "  used_by INTEGER,"
            "  created_at TEXT"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            "  user_id TEXT PRIMARY KEY,"
            "  plan TEXT,"
            "  expires_at TEXT,"
            "  authorised_at TEXT"
            ")"
        )
        # Upgrade older schemas that lacked plan/expires_at columns.
        cols = _column_names(conn, "users")
        if "plan" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN plan TEXT")
            conn.execute("UPDATE users SET plan='lifetime' WHERE plan IS NULL")
        if "expires_at" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN expires_at TEXT")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS free_usage ("
            "  user_id TEXT NOT NULL,"
            "  day TEXT NOT NULL,"
            "  count INTEGER NOT NULL DEFAULT 0,"
            "  PRIMARY KEY (user_id, day)"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS payments ("
            "  invoice_id INTEGER PRIMARY KEY,"
            "  user_id TEXT NOT NULL,"
            "  plan TEXT,"
            "  days INTEGER,"
            "  status TEXT NOT NULL DEFAULT 'pending',"
            "  created_at TEXT,"
            "  paid_at TEXT"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS orders ("
            "  order_id TEXT PRIMARY KEY,"
            "  user_id TEXT NOT NULL,"
            "  plan TEXT NOT NULL,"
            "  days INTEGER NOT NULL,"
            "  usd REAL NOT NULL,"
            "  address TEXT NOT NULL,"
            "  amount_sat INTEGER NOT NULL,"
            "  status TEXT NOT NULL DEFAULT 'pending',"   # pending|detected|paid|expired
            "  txid TEXT,"
            "  created_at TEXT,"
            "  expires_at TEXT,"
            "  paid_at TEXT"
            ")"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS banned ("
            "  user_id TEXT PRIMARY KEY,"
            "  reason TEXT,"
            "  banned_at TEXT,"
            "  banned_by INTEGER"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS settings ("
            "  key TEXT PRIMARY KEY,"
            "  value TEXT"
            ")"
        )
        _migrate_v1(conn)
    _migrate_legacy_json()


def _migrate_legacy_json() -> None:
    """One-time import of any existing keys_db.json into SQLite (lifetime access)."""
    if not os.path.exists(_LEGACY_JSON):
        return
    try:
        with open(_LEGACY_JSON, "r") as f:
            data = json.load(f)
    except Exception:
        return

    with _lock, _connect() as conn:
        for key, entry in (data.get("keys") or {}).items():
            conn.execute(
                "INSERT INTO keys(key, used, used_by, created_at) "
                "VALUES(?,?,?,?) ON CONFLICT(key) DO NOTHING",
                (key, 1 if entry.get("used") else 0, entry.get("used_by"), _now_iso()),
            )
        for user_id in (data.get("users") or {}).keys():
            conn.execute(
                "INSERT INTO users(user_id, plan, expires_at, authorised_at) "
                "VALUES(?,?,?,?) ON CONFLICT(user_id) DO NOTHING",
                (str(user_id), "lifetime", None, _now_iso()),
            )
    try:
        os.rename(_LEGACY_JSON, _LEGACY_JSON + ".imported")
    except Exception:
        pass


# ── access ─────────────────────────────────────────────────────────────────────

def is_admin(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    # The live OWNER_ID env var (set per-deployment in the dashboard) is always
    # an admin — owner account changes never need a code update.
    try:
        owner = int(os.environ.get("OWNER_ID", "") or 0)
    except ValueError:
        owner = 0
    return owner != 0 and user_id == owner


def _row(conn, user_id: int):
    return conn.execute(
        "SELECT plan, expires_at FROM users WHERE user_id=?", (str(user_id),)
    ).fetchone()


def is_authorised(user_id: int) -> bool:
    """True if the user has active paid/lifetime access (admins always)."""
    if is_admin(user_id):
        return True
    with _lock, _connect() as conn:
        row = _row(conn, user_id)
    if row is None:
        return False
    plan, expires_at = row
    if not expires_at:          # lifetime / key redeem
        return True
    try:
        return datetime.fromisoformat(expires_at) > _now()
    except Exception:
        return False


def access_status(user_id: int) -> dict:
    """Return {'authorised', 'plan', 'expires_at', 'admin'}."""
    if is_admin(user_id):
        return {"authorised": True, "plan": "admin", "expires_at": None, "admin": True}
    with _lock, _connect() as conn:
        row = _row(conn, user_id)
    if row is None:
        return {"authorised": False, "plan": None, "expires_at": None, "admin": False}
    plan, expires_at = row
    authorised = (not expires_at) or (
        _safe_dt(expires_at) is not None and _safe_dt(expires_at) > _now()
    )
    return {"authorised": authorised, "plan": plan, "expires_at": expires_at, "admin": False}


def _safe_dt(s):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def grant_plan(user_id: int, plan_name: str, days: int) -> str:
    """
    Grant/extend a time-limited plan. If the user already has active time,
    the new duration stacks on top of the remaining time. Lifetime users
    stay lifetime. Returns the new expiry ISO string (or 'lifetime').
    """
    with _lock, _connect() as conn:
        row = _row(conn, user_id)
        base = _now()
        if row is not None:
            plan, expires_at = row
            if not expires_at:          # already lifetime — nothing to add
                return "lifetime"
            cur = _safe_dt(expires_at)
            if cur is not None and cur > base:
                base = cur
        new_expiry = (base + timedelta(days=days)).isoformat()
        conn.execute(
            "INSERT INTO users(user_id, plan, expires_at, authorised_at) "
            "VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan, "
            "expires_at=excluded.expires_at",
            (str(user_id), plan_name, new_expiry, _now_iso()),
        )
    return new_expiry


# ── keys ───────────────────────────────────────────────────────────────────────

def generate_keys(n: int = 1) -> list[str]:
    chars = string.ascii_uppercase + string.digits
    new_keys: list[str] = []
    with _lock, _connect() as conn:
        while len(new_keys) < n:
            key = "-".join("".join(random.choices(chars, k=5)) for _ in range(4))
            cur = conn.execute(
                "INSERT INTO keys(key, used, used_by, created_at) VALUES(?,0,NULL,?) "
                "ON CONFLICT(key) DO NOTHING",
                (key, _now_iso()),
            )
            if cur.rowcount > 0:
                new_keys.append(key)
    return new_keys


def redeem_key(user_id: int, key: str) -> tuple[bool, str]:
    """Redeem a key → lifetime access. Atomic."""
    key = key.strip().upper()
    with _lock, _connect() as conn:
        row = _row(conn, user_id)
        if row is not None and not row[1]:   # already lifetime
            return False, "✅ You are already authorised."

        entry = conn.execute("SELECT used FROM keys WHERE key=?", (key,)).fetchone()
        if entry is None:
            return False, "❌ Invalid key."
        if entry[0]:
            return False, "❌ Key already used."

        cur = conn.execute(
            "UPDATE keys SET used=1, used_by=? WHERE key=? AND used=0", (user_id, key)
        )
        if cur.rowcount == 0:
            return False, "❌ Key already used."
        conn.execute(
            "INSERT INTO users(user_id, plan, expires_at, authorised_at) "
            "VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET plan='lifetime', expires_at=NULL",
            (str(user_id), "lifetime", None, _now_iso()),
        )
    return True, "✅ Key accepted — you now have lifetime access!"


# ── free tier ──────────────────────────────────────────────────────────────────

def free_uses_left(user_id: int) -> int:
    with _lock, _connect() as conn:
        row = conn.execute(
            "SELECT count FROM free_usage WHERE user_id=? AND day=?",
            (str(user_id), _today()),
        ).fetchone()
    used = row[0] if row else 0
    return max(0, FREE_DAILY_LIMIT - used)


def try_consume_free_use(user_id: int) -> bool:
    """Atomically consume one free daily use. Returns True if allowed."""
    with _lock, _connect() as conn:
        day = _today()
        row = conn.execute(
            "SELECT count FROM free_usage WHERE user_id=? AND day=?",
            (str(user_id), day),
        ).fetchone()
        used = row[0] if row else 0
        if used >= FREE_DAILY_LIMIT:
            return False
        conn.execute(
            "INSERT INTO free_usage(user_id, day, count) VALUES(?,?,1) "
            "ON CONFLICT(user_id, day) DO UPDATE SET count=free_usage.count+1",
            (str(user_id), day),
        )
    return True


# ── payments ───────────────────────────────────────────────────────────────────

def create_payment(invoice_id: int, user_id: int, plan: str, days: int) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO payments(invoice_id, user_id, plan, days, status, created_at) "
            "VALUES(?,?,?,?, 'pending', ?) "
            "ON CONFLICT(invoice_id) DO UPDATE SET user_id=excluded.user_id, "
            "plan=excluded.plan, days=excluded.days, status=excluded.status, "
            "created_at=excluded.created_at, paid_at=NULL",
            (int(invoice_id), str(user_id), plan, int(days), _now_iso()),
        )


def get_pending_payments() -> list[dict]:
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT invoice_id, user_id, plan, days FROM payments WHERE status='pending'"
        ).fetchall()
    return [
        {"invoice_id": r[0], "user_id": int(r[1]), "plan": r[2], "days": r[3]}
        for r in rows
    ]


def get_payment(invoice_id: int) -> dict | None:
    with _lock, _connect() as conn:
        r = conn.execute(
            "SELECT invoice_id, user_id, plan, days, status FROM payments WHERE invoice_id=?",
            (int(invoice_id),),
        ).fetchone()
    if not r:
        return None
    return {"invoice_id": r[0], "user_id": int(r[1]), "plan": r[2], "days": r[3], "status": r[4]}


def mark_payment_paid(invoice_id: int) -> bool:
    """
    Mark a pending payment as paid. Returns True only if this call performed
    the transition (so the caller grants access exactly once).
    """
    with _lock, _connect() as conn:
        cur = conn.execute(
            "UPDATE payments SET status='paid', paid_at=? "
            "WHERE invoice_id=? AND status='pending'",
            (_now_iso(), int(invoice_id)),
        )
        return cur.rowcount > 0


def expire_payment(invoice_id: int) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "UPDATE payments SET status='expired' WHERE invoice_id=? AND status='pending'",
            (int(invoice_id),),
        )


# ── LTC orders (direct on-chain payment) ────────────────────────────────────

def create_order(order_id: str, user_id: int, plan: str, days: int, usd: float,
                 address: str, amount_sat: int, ttl_seconds: int) -> None:
    now = _now()
    exp = (now + timedelta(seconds=ttl_seconds)).isoformat()
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO orders(order_id, user_id, plan, days, usd, "
            "address, amount_sat, status, created_at, expires_at) "
            "VALUES(?,?,?,?,?,?,?, 'pending', ?, ?) "
            "ON CONFLICT(order_id) DO UPDATE SET user_id=excluded.user_id, "
            "plan=excluded.plan, days=excluded.days, usd=excluded.usd, "
            "address=excluded.address, amount_sat=excluded.amount_sat, "
            "status=excluded.status, txid=NULL, created_at=excluded.created_at, "
            "expires_at=excluded.expires_at, paid_at=NULL",
            (order_id, str(user_id), plan, int(days), float(usd),
             address, int(amount_sat), now.isoformat(), exp),
        )


def used_amounts(address: str) -> set[int]:
    """Amounts (litoshi) currently reserved by open orders on this address —
    used to guarantee each new order gets a unique, unambiguous amount."""
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT amount_sat FROM orders "
            "WHERE address=? AND status IN ('pending','detected')",
            (address,),
        ).fetchall()
    return {int(r[0]) for r in rows}


def get_order(order_id: str) -> dict | None:
    with _lock, _connect() as conn:
        r = conn.execute(
            "SELECT order_id, user_id, plan, days, usd, address, amount_sat, "
            "status, txid, created_at, expires_at FROM orders WHERE order_id=?",
            (order_id,),
        ).fetchone()
    if not r:
        return None
    return {
        "order_id": r[0], "user_id": int(r[1]), "plan": r[2], "days": r[3],
        "usd": r[4], "address": r[5], "amount_sat": r[6], "status": r[7],
        "txid": r[8], "created_at": r[9], "expires_at": r[10],
    }


def open_orders() -> list[dict]:
    """All pending/detected orders (for the background watcher)."""
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT order_id, user_id, plan, days, usd, address, amount_sat, "
            "status, txid, created_at, expires_at FROM orders "
            "WHERE status IN ('pending','detected')"
        ).fetchall()
    return [{
        "order_id": r[0], "user_id": int(r[1]), "plan": r[2], "days": r[3],
        "usd": r[4], "address": r[5], "amount_sat": r[6], "status": r[7],
        "txid": r[8], "created_at": r[9], "expires_at": r[10],
    } for r in rows]


def mark_order_detected(order_id: str, txid: str) -> bool:
    """Flag that a matching tx was seen in the mempool (0-conf). Idempotent —
    returns True only on the pending→detected transition."""
    with _lock, _connect() as conn:
        cur = conn.execute(
            "UPDATE orders SET status='detected', txid=? "
            "WHERE order_id=? AND status='pending'",
            (txid, order_id),
        )
        return cur.rowcount > 0


def mark_order_paid(order_id: str, txid: str) -> bool:
    """Settle a confirmed order exactly once. Returns True only if this call
    performed the transition (caller grants VIP exactly once)."""
    with _lock, _connect() as conn:
        cur = conn.execute(
            "UPDATE orders SET status='paid', txid=?, paid_at=? "
            "WHERE order_id=? AND status IN ('pending','detected')",
            (txid, _now_iso(), order_id),
        )
        return cur.rowcount > 0


def expire_order(order_id: str) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "UPDATE orders SET status='expired' "
            "WHERE order_id=? AND status IN ('pending','detected')",
            (order_id,),
        )


def expire_stale_orders() -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "UPDATE orders SET status='expired' "
            "WHERE status='pending' AND expires_at IS NOT NULL AND expires_at < ?",
            (_now_iso(),),
        )


def active_amount_index(address: str) -> dict[int, dict]:
    """amount_sat → order dict, for fast matching of a scanned deposit."""
    return {o["amount_sat"]: o for o in open_orders() if o["address"] == address}


def txid_used(txid: str, exclude_order: str = "") -> bool:
    """True if another order already claimed this txid (one tx = one order)."""
    with _lock, _connect() as conn:
        r = conn.execute(
            "SELECT 1 FROM orders WHERE txid=? AND order_id<>? "
            "AND status IN ('detected','paid') LIMIT 1",
            (txid, exclude_order),
        ).fetchone()
    return r is not None


# ── admin management ─────────────────────────────────────────────────────────

def grant_lifetime(user_id: int) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO users(user_id, plan, expires_at, authorised_at) "
            "VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET plan='lifetime', expires_at=NULL",
            (str(user_id), "lifetime", None, _now_iso()),
        )


def revoke_access(user_id: int) -> bool:
    with _lock, _connect() as conn:
        cur = conn.execute("DELETE FROM users WHERE user_id=?", (str(user_id),))
        return cur.rowcount > 0


def revenue_usd() -> float:
    with _lock, _connect() as conn:
        r = conn.execute(
            "SELECT COALESCE(SUM(usd),0) FROM orders WHERE status='paid'"
        ).fetchone()
    return float(r[0] or 0)


# ── stats ──────────────────────────────────────────────────────────────────────

def stats() -> dict:
    with _lock, _connect() as conn:
        total = conn.execute("SELECT COUNT(*) FROM keys").fetchone()[0]
        used = conn.execute("SELECT COUNT(*) FROM keys WHERE used=1").fetchone()[0]
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        lifetime = conn.execute(
            "SELECT COUNT(*) FROM users WHERE expires_at IS NULL"
        ).fetchone()[0]
        active_paid = conn.execute(
            "SELECT COUNT(*) FROM users WHERE expires_at IS NOT NULL AND expires_at > ?",
            (_now_iso(),),
        ).fetchone()[0]
        paid_total = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE status='paid'"
        ).fetchone()[0]
        orders_paid = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE status='paid'"
        ).fetchone()[0]
        orders_open = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE status IN ('pending','detected')"
        ).fetchone()[0]
        rev = conn.execute(
            "SELECT COALESCE(SUM(usd),0) FROM orders WHERE status='paid'"
        ).fetchone()[0]
    return {
        "total_keys": total, "used": used, "unused": total - used,
        "users": users, "lifetime": lifetime, "active_paid": active_paid,
        "payments_paid": paid_total,
        "orders_paid": orders_paid, "orders_open": orders_open,
        "revenue_usd": float(rev or 0),
    }


# ── bans ─────────────────────────────────────────────────────────────────────

def ban_user(user_id: int, reason: str = "", by: int = 0) -> bool:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO banned(user_id, reason, banned_at, banned_by) "
            "VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET reason=excluded.reason, "
            "banned_at=excluded.banned_at, banned_by=excluded.banned_by",
            (str(user_id), reason or "", _now_iso(), by),
        )
    return True


def unban_user(user_id: int) -> bool:
    with _lock, _connect() as conn:
        cur = conn.execute("DELETE FROM banned WHERE user_id=?", (str(user_id),))
        return cur.rowcount > 0


def is_banned(user_id: int) -> bool:
    with _lock, _connect() as conn:
        r = conn.execute(
            "SELECT 1 FROM banned WHERE user_id=?", (str(user_id),)
        ).fetchone()
    return r is not None


def ban_info(user_id: int) -> dict | None:
    with _lock, _connect() as conn:
        r = conn.execute(
            "SELECT user_id, reason, banned_at, banned_by FROM banned WHERE user_id=?",
            (str(user_id),),
        ).fetchone()
    if not r:
        return None
    return {"user_id": r[0], "reason": r[1], "banned_at": r[2], "banned_by": r[3]}


def banned_list(limit: int = 50) -> list[dict]:
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT user_id, reason, banned_at FROM banned "
            "ORDER BY banned_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [{"user_id": r[0], "reason": r[1], "banned_at": r[2]} for r in rows]


# ── global settings (bot lock / maintenance mode) ────────────────────────────

def set_setting(key: str, value: str) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def get_setting(key: str, default: str = "") -> str:
    with _lock, _connect() as conn:
        r = conn.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ).fetchone()
    return r[0] if r else default


def set_locked(locked: bool, message: str = "") -> None:
    set_setting("bot_locked", "1" if locked else "0")
    if message:
        set_setting("lock_message", message)


def is_locked() -> tuple[bool, str]:
    locked = get_setting("bot_locked", "0") == "1"
    msg = get_setting("lock_message", "")
    return locked, msg


# ── admin listings ───────────────────────────────────────────────────────────

def all_user_ids(limit: int = 100000) -> list[int]:
    """Every user id ever seen (users table + orders + free_usage)."""
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT user_id FROM users "
            "UNION SELECT user_id FROM orders "
            "UNION SELECT user_id FROM free_usage "
            f"LIMIT {int(limit)}"
        ).fetchall()
    ids = []
    for (u,) in rows:
        try:
            ids.append(int(u))
        except (TypeError, ValueError):
            continue
    return ids


def vip_users(limit: int = 30) -> list[dict]:
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT user_id, plan, expires_at FROM users "
            "ORDER BY authorised_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [{"user_id": r[0], "plan": r[1], "expires_at": r[2]} for r in rows]


def recent_orders(limit: int = 15) -> list[dict]:
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT order_id, user_id, plan, usd, status, created_at FROM orders "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {"order_id": r[0], "user_id": r[1], "plan": r[2],
         "usd": r[3], "status": r[4], "created_at": r[5]}
        for r in rows
    ]


# Initialise on import.
_init()
