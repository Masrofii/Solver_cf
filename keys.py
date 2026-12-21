"""keys.py -- access control.  Separate keys.db, never the combo DB.

Every gated handler goes through exactly one chain:

    _access_gate(uid) -> is_authorised(uid) -> (show plans if not)

There is no second door: a new command that calls _access_gate cannot skip it,
and a command that forgets to call it simply never runs.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import string
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

KEYS_DB_PATH = os.environ.get("KEYS_DB_PATH", "./keys.db")
OWNER_ID = int(os.environ.get("OWNER_ID", "0") or 0)
DEFAULT_PLAN_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    uid        INTEGER PRIMARY KEY,
    plan       TEXT    NOT NULL DEFAULT 'free',
    expires_at REAL,
    banned     INTEGER NOT NULL DEFAULT 0,
    locked     INTEGER NOT NULL DEFAULT 0,
    note       TEXT,
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS licenses (
    code       TEXT PRIMARY KEY,
    plan       TEXT    NOT NULL,
    days       INTEGER NOT NULL,
    issued_by  INTEGER,
    issued_at  REAL    NOT NULL,
    used_by    INTEGER,
    used_at    REAL
);
CREATE INDEX IF NOT EXISTS idx_licenses_unused ON licenses(used_by);
CREATE TABLE IF NOT EXISTS audit (
    id     INTEGER PRIMARY KEY,
    ts     REAL NOT NULL,
    actor  INTEGER,
    action TEXT NOT NULL,
    target TEXT,
    meta   TEXT
);

CREATE TABLE IF NOT EXISTS migrations (
    name    TEXT PRIMARY KEY,
    done_at REAL NOT NULL
);
"""

PLAN_LABEL = {"free": "Free", "vip": "VIP", "vip_pro": "VIP Pro"}


def connect(path: Optional[str] = None) -> sqlite3.Connection:
    c = sqlite3.connect(path or KEYS_DB_PATH, timeout=60.0, isolation_level=None,
                        check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA busy_timeout=60000")
    _migrate_legacy_users(c)
    c.executescript(SCHEMA)
    _copy_legacy_users(c)
    return c


# --------------------------------------------------------------------------- #
# legacy (v0) schema migration -- no data loss
#
# v0:  users(user_id TEXT PK, plan, expires_at TEXT ISO, authorised_at)
#      + keys / free_usage / payments / orders / banned / settings
# v1:  users(uid INTEGER PK, plan, expires_at REAL, banned, locked, ...)
#      + licenses / audit / migrations
#
# connect() runs these on every startup; each is idempotent:
#   1. _migrate_legacy_users  rename the v0 users table -> users_v0 (kept as a
#                            permanent backup, never dropped -> no data loss)
#   2. executescript(SCHEMA)  build v1 users/licenses/audit/migrations
#   3. _copy_legacy_users     move users_v0 rows into v1 users (once, marked),
#                            converting user_id TEXT -> uid INTEGER and
#                            expires_at ISO -> REAL, preserving access
# --------------------------------------------------------------------------- #

def _table_cols(c: sqlite3.Connection, table: str) -> set:
    try:
        return {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.DatabaseError:
        return set()


def _migration_done(c: sqlite3.Connection, name: str) -> bool:
    if not _table_cols(c, "migrations"):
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


def _iso_to_ts(value: Any) -> Optional[float]:
    """Old keys.db stored expiry as an ISO-8601 string; new code wants REAL."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _migrate_legacy_users(c: sqlite3.Connection) -> None:
    """Rename a v0-shaped users table out of the way (data stays in users_v0)."""
    cols = _table_cols(c, "users")
    if cols and "uid" not in cols and "user_id" in cols:
        c.execute("ALTER TABLE users RENAME TO users_v0")


def _copy_legacy_users(c: sqlite3.Connection) -> int:
    """Move users_v0 rows into v1 users.  Runs once, guarded by a marker."""
    if _migration_done(c, "v0_users"):
        return 0
    if not _table_cols(c, "users_v0"):
        _mark_migration(c, "v0_users")
        return 0
    now = time.time()
    far = now + 10 * 365 * 86400          # paid/lifetime users keep access
    banned_ids = set()
    if "user_id" in _table_cols(c, "banned"):
        banned_ids = {str(r["user_id"]).strip()
                      for r in c.execute("SELECT user_id FROM banned")}
    c.execute("BEGIN IMMEDIATE")
    try:
        n = 0
        for r in c.execute("SELECT * FROM users_v0"):
            raw = r["user_id"]
            try:
                uid = int(str(raw).strip())
            except (ValueError, TypeError):
                continue
            plan = (r["plan"] if "plan" in r.keys() else None) or "free"
            exp_iso = r["expires_at"] if "expires_at" in r.keys() else None
            if exp_iso:
                exp_ts = _iso_to_ts(exp_iso)
            elif plan != "free":
                exp_ts = far               # lifetime / paid with no expiry date
            else:
                exp_ts = None
            auth_iso = r["authorised_at"] if "authorised_at" in r.keys() else None
            created = _iso_to_ts(auth_iso) or now
            banned = 1 if (str(raw).strip() in banned_ids or uid in banned_ids) else 0
            c.execute(
                "INSERT OR IGNORE INTO users(uid, plan, expires_at, banned, locked,"
                " created_at, updated_at) VALUES(?, ?, ?, ?, 0, ?, ?)",
                (uid, plan, exp_ts, banned, created, now),
            )
            n += 1
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass          # sqlite already unwound it
        raise
    _mark_migration(c, "v0_users")
    return n


_local = threading.local()
_all: Dict[sqlite3.Connection, Tuple[int, str]] = {}   # conn -> (owner tid, abspath)
_lock = threading.Lock()
_epoch = 0


def reset(path: Optional[str] = None) -> None:
    """Close cached handles (tests, or after KEYS_DB_PATH changes)."""
    global _epoch
    target = os.path.abspath(path) if path else None
    with _lock:
        _epoch += 1
        doomed = [c for c, (_tid, p) in _all.items() if target is None or p == target]
        for c in doomed:
            _all.pop(c, None)
    cache = getattr(_local, "conns", None) or {}
    for p in list(cache):
        if target is None or p == target:
            cache.pop(p, None)
    for c in doomed:
        try:
            c.close()
        except Exception:
            pass


def db() -> sqlite3.Connection:
    """One handle per thread -- sharing a single connection lets two callers
    trample each other's BEGIN/COMMIT (the redeem path opens a transaction)."""
    p = os.path.abspath(KEYS_DB_PATH)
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
    with _lock:
        _all[c] = (threading.get_ident(), p)
    return c


def _audit(actor: Optional[int], action: str, target: str = "", meta: str = "") -> None:
    db().execute(
        "INSERT INTO audit(ts,actor,action,target,meta) VALUES(?,?,?,?,?)",
        (time.time(), actor, action, target, meta),
    )


def ensure_user(uid: int, note: str = "") -> Dict[str, Any]:
    now = time.time()
    db().execute(
        "INSERT OR IGNORE INTO users(uid,plan,expires_at,banned,locked,note,created_at,updated_at)"
        " VALUES(?, 'free', NULL, 0, 0, ?, ?, ?)",
        (uid, note, now, now),
    )
    return get_user(uid)


def get_user(uid: int) -> Dict[str, Any]:
    row = db().execute("SELECT * FROM users WHERE uid=?", (uid,)).fetchone()
    if row is None:
        return ensure_user(uid)
    return dict(row)


def is_admin(uid: int) -> bool:
    return bool(OWNER_ID) and int(uid) == int(OWNER_ID)


def is_authorised(uid: int) -> bool:
    if is_admin(uid):
        return True
    u = get_user(uid)
    if u["banned"] or u["locked"]:
        return False
    if u["plan"] == "free":
        return False
    exp = u["expires_at"]
    return bool(exp) and float(exp) > time.time()


def remaining_days(uid: int) -> int:
    u = get_user(uid)
    exp = u.get("expires_at")
    if not exp:
        return 0
    return max(0, int((float(exp) - time.time()) // 86400))


def _new_code() -> str:
    alphabet = string.ascii_uppercase + string.digits
    body = "".join(secrets.choice(alphabet) for _ in range(20))
    return "-".join(body[i:i + 5] for i in range(0, 20, 5))


def issue(plan: str = "vip", days: int = DEFAULT_PLAN_DAYS, issued_by: Optional[int] = None,
          count: int = 1) -> List[str]:
    codes = []
    now = time.time()
    for _ in range(max(1, min(count, 100))):
        code = _new_code()
        db().execute(
            "INSERT INTO licenses(code,plan,days,issued_by,issued_at) VALUES(?,?,?,?,?)",
            (code, plan, int(days), issued_by, now),
        )
        codes.append(code)
    _audit(issued_by, "issue", ",".join(codes[:3]), f"{plan}/{days}d x{len(codes)}")
    return codes


def redeem(uid: int, code: str) -> Dict[str, Any]:
    """Atomic: mark the license used and extend the user in one transaction."""
    code = (code or "").strip().upper()
    c = db()
    c.execute("BEGIN IMMEDIATE")
    try:
        row = c.execute("SELECT * FROM licenses WHERE code=?", (code,)).fetchone()
        if row is None:
            c.execute("ROLLBACK")
            return {"ok": False, "reason": "unknown code"}
        if row["used_by"] is not None:
            c.execute("ROLLBACK")
            return {"ok": False, "reason": "already used"}
        u = get_user(uid)
        base = float(u["expires_at"] or 0)
        start = max(base, time.time())
        new_exp = start + int(row["days"]) * 86400
        c.execute(
            "UPDATE licenses SET used_by=?, used_at=? WHERE code=? AND used_by IS NULL",
            (uid, time.time(), code),
        )
        c.execute(
            "UPDATE users SET plan=?, expires_at=?, updated_at=? WHERE uid=?",
            (row["plan"], new_exp, time.time(), uid),
        )
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass          # sqlite already unwound it
        raise
    _audit(uid, "redeem", str(uid), code)
    return {"ok": True, "plan": row["plan"], "expires_at": new_exp, "days": row["days"]}


def grant(uid: int, plan: str = "vip", days: int = DEFAULT_PLAN_DAYS,
          actor: Optional[int] = None) -> Dict[str, Any]:
    u = ensure_user(uid)
    base = float(u["expires_at"] or 0)
    start = max(base, time.time())
    exp = start + int(days) * 86400
    db().execute(
        "UPDATE users SET plan=?, expires_at=?, updated_at=? WHERE uid=?",
        (plan, exp, time.time(), uid),
    )
    _audit(actor, "grant", str(uid), f"{plan}/{days}d")
    return {"uid": uid, "plan": plan, "expires_at": exp}


def revoke(uid: int, actor: Optional[int] = None) -> bool:
    cur = db().execute(
        "UPDATE users SET plan='free', expires_at=NULL, updated_at=? WHERE uid=?",
        (time.time(), uid),
    )
    _audit(actor, "revoke", str(uid))
    return cur.rowcount > 0


def set_flag(uid: int, field: str, value: int, actor: Optional[int] = None) -> bool:
    if field not in ("banned", "locked"):
        raise ValueError("bad field")
    cur = db().execute(
        f"UPDATE users SET {field}=?, updated_at=? WHERE uid=?", (value, time.time(), uid)
    )
    _audit(actor, field, str(uid), str(value))
    return cur.rowcount > 0


def ban(uid: int, actor: Optional[int] = None) -> bool:
    return set_flag(uid, "banned", 1, actor)


def unban(uid: int, actor: Optional[int] = None) -> bool:
    return set_flag(uid, "banned", 0, actor)


def lock(uid: int, actor: Optional[int] = None) -> bool:
    return set_flag(uid, "locked", 1, actor)


def unlock(uid: int, actor: Optional[int] = None) -> bool:
    return set_flag(uid, "locked", 0, actor)


def list_active(limit: int = 500) -> List[Dict[str, Any]]:
    now = time.time()
    rows = db().execute(
        "SELECT uid,plan,expires_at FROM users WHERE plan!='free' AND expires_at>?"
        " AND banned=0 AND locked=0 ORDER BY expires_at LIMIT ?",
        (now, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def gate(uid: int) -> Dict[str, Any]:
    """The single gate.  Every gated handler calls this, nothing else."""
    if is_admin(uid):
        return {"ok": True, "reason": "admin", "plan": "owner"}
    u = get_user(uid)
    if u["banned"]:
        return {"ok": False, "reason": "banned", "plan": u["plan"]}
    if u["locked"]:
        return {"ok": False, "reason": "locked", "plan": u["plan"]}
    if not is_authorised(uid):
        return {"ok": False, "reason": "no_subscription", "plan": u["plan"]}
    return {"ok": True, "reason": "subscriber", "plan": u["plan"],
            "days_left": remaining_days(uid)}
