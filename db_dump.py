"""
db_dump.py — persistent, deduped ULP combo database + pattern extractors.

What it does
------------
* Maintains one SQLite store (COMBO_DB) keyed by lowercased combo line.
  Inserting is UPSERT-style: identical lines collapse to one row regardless of
  which source file they came from ("no dups").
* count(), search(), insert_files(), stats() work against the DB.
* Pattern extractors for API keys (AI keys, generic) and IP:port services
  (rdp/3389, ssh/22, vnc/5900, proxy/8080/3128/1080 ...).

CLI
---
  python db_dump.py stats [--db path]
  python db_dump.py insert <files...> [--db path] [--tag name]
  python db_dump.py search KEYWORD [--db path] [--limit N] [--mode combo|mail_pass|...]
  python db_dump.py apikeys [--db path] [--limit N]
  python db_dump.py ipports [--db path] [--limit N]

The DB is the same file the cron worker uses, so /combo answers come from
"all my ULPs, deduped, no dupes".
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import combo  # noqa: E402

COMBO_DB = os.environ.get(
    "COMBO_DB_PATH",
    str(ROOT / "combo_db.sqlite"),
)


# ── connection / schema ───────────────────────────────────────────────────────

def connect(db_path: str = COMBO_DB) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=60000")
    con.execute("PRAGMA mmap_size=4294967296")
    con.execute("PRAGMA cache_size=-524288")
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("""
        CREATE TABLE IF NOT EXISTS combos (
            k      TEXT PRIMARY KEY,
            v      TEXT NOT NULL,
            src    TEXT NOT NULL DEFAULT '',
            n      INTEGER NOT NULL DEFAULT 1,
            added  REAL NOT NULL
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_combos_v ON combos(v)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_combos_src ON combos(src)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_combos_added ON combos(added)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS ingested (
            unique_id   TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            size        INTEGER NOT NULL,
            ingested_at REAL NOT NULL
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS dump_queue (
            unique_id   TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            size        INTEGER NOT NULL,
            chat_id     TEXT,
            message_id  INTEGER,
            chat_label  TEXT,
            state       TEXT NOT NULL DEFAULT 'queued',
            queued_at   REAL NOT NULL
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS channels (
            chat_id     TEXT PRIMARY KEY,
            title       TEXT,
            username    TEXT,
            last_scan   REAL NOT NULL DEFAULT 0,
            last_yield  INTEGER NOT NULL DEFAULT 0,
            total_yield INTEGER NOT NULL DEFAULT 0
        )
    """)
    return con


def record_channel(chat_id, title: str = "", username: str = "",
                   found: int = 0, db_path: str = COMBO_DB) -> None:
    """Remember a chat's ULP yield so future scans hit productive chats first
    and skip dead ones (smart search)."""
    if not chat_id:
        return
    con = connect(db_path)
    try:
        _retry(lambda: con.execute(
            """INSERT INTO channels (chat_id, title, username, last_scan,
               last_yield, total_yield) VALUES (?,?,?,?,?,?)
               ON CONFLICT(chat_id) DO UPDATE SET
               title=excluded.title, username=excluded.username,
               last_scan=excluded.last_scan, last_yield=excluded.last_yield,
               total_yield=channels.total_yield + excluded.last_yield""",
            (str(chat_id), title or "", (username or "").lstrip("@"),
             time.time(), int(found or 0), int(found or 0))))
        _retry(con.commit)
    finally:
        con.close()


def known_channels(db_path: str = COMBO_DB, limit: int = 200):
    """Channels ordered by yield (best first) for fast re-scans."""
    con = connect(db_path)
    try:
        rows = [dict(chat_id=c, title=t, username=u, last_scan=ls,
                     last_yield=ly, total_yield=ty)
                for c, t, u, ls, ly, ty in _retry(lambda: con.execute(
                    "SELECT chat_id, title, username, last_scan, last_yield, "
                    "total_yield FROM channels "
                    "ORDER BY (last_yield > 0) DESC, total_yield DESC, "
                    "last_scan DESC LIMIT ?", (limit,)).fetchall())]
    finally:
        con.close()
    return rows


def queue_files(rows, db_path: str = COMBO_DB):
    """Insert found ULP files into the persistent dump queue.
    Returns number newly queued (skips already queued/done)."""
    con = connect(db_path)
    added = 0
    batch = []
    for r in rows:
        uid = r.get("unique_id") or ""
        if not uid:
            continue
        batch.append((uid, r.get("name") or "", int(r.get("size") or 0),
                      str(r.get("chat_id") or ""), int(r.get("message_id") or 0),
                      r.get("chat") or "", time.time()))
        if len(batch) >= 500:
            cur = con.executemany(
                "INSERT OR IGNORE INTO dump_queue "
                "(unique_id, name, size, chat_id, message_id, chat_label, queued_at) "
                "VALUES (?,?,?,?,?,?,?)", batch)
            added += cur.rowcount
            batch = []
    if batch:
        cur = con.executemany(
            "INSERT OR IGNORE INTO dump_queue "
            "(unique_id, name, size, chat_id, message_id, chat_label, queued_at) "
            "VALUES (?,?,?,?,?,?,?)", batch)
        added += cur.rowcount
    con.commit()
    con.close()
    return added


def pending_queue(db_path: str = COMBO_DB, limit: int = 5000):
    """Return rows still needing ingestion (state != done)."""
    con = connect(db_path)
    try:
        rows = [dict(
            unique_id=u, name=n, size=s, chat_id=c, message_id=m,
            chat=l, state=st)
            for u, n, s, c, m, l, st in _retry(lambda: con.execute(
                "SELECT unique_id, name, size, chat_id, message_id, chat_label, state "
                "FROM dump_queue WHERE state != 'done' ORDER BY queued_at "
                "LIMIT ?", (limit,)).fetchall())]
    finally:
        con.close()
    return rows


def mark_queue_done(unique_id: str, db_path: str = COMBO_DB) -> None:
    if not unique_id:
        return
    con = connect(db_path)
    try:
        _retry(lambda: con.execute(
            "UPDATE dump_queue SET state='done' WHERE unique_id=?", (unique_id,)))
        _retry(con.commit)
    finally:
        con.close()


def queue_stats(db_path: str = COMBO_DB) -> dict:
    con = connect(db_path)
    try:
        q = con.execute(
            "SELECT state, COUNT(*) FROM dump_queue GROUP BY state").fetchall()
    finally:
        con.close()
    out = {"queued": 0, "done": 0}
    for st, n in q:
        out[st] = n
    return out


def _retry(fn, attempts: int = 5):
    """Run fn() retrying transient SQLite 'database is locked' errors."""
    import sqlite3 as _s
    for i in range(attempts):
        try:
            return fn()
        except _s.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            time.sleep(0.4 * (i + 1))
    return fn()


def is_ingested(unique_id: str, db_path: str = COMBO_DB) -> bool:
    """True if a Telegram file (by unique id) was already downloaded/inserted."""
    if not unique_id:
        return False
    con = connect(db_path)
    try:
        row = _retry(lambda: con.execute(
            "SELECT 1 FROM ingested WHERE unique_id = ?", (unique_id,)).fetchone())
        return row is not None
    finally:
        con.close()


def mark_ingested(unique_id: str, name: str, size: int,
                  db_path: str = COMBO_DB) -> None:
    if not unique_id:
        return
    con = connect(db_path)
    try:
        _retry(lambda: con.execute(
            "INSERT OR IGNORE INTO ingested (unique_id, name, size, ingested_at) "
            "VALUES (?,?,?,?)", (unique_id, name or "", int(size or 0), time.time())))
        _retry(con.commit)
    finally:
        con.close()


def ingested_count(db_path: str = COMBO_DB) -> int:
    con = connect(db_path)
    try:
        return _retry(lambda: con.execute(
            "SELECT COUNT(*) FROM ingested").fetchone()[0])
    finally:
        con.close()


def count(db_path: str = COMBO_DB) -> int:
    con = connect(db_path)
    try:
        return con.execute("SELECT COUNT(*) FROM combos").fetchone()[0]
    finally:
        con.close()


def insert_files(files, db_path: str = COMBO_DB, tag: str = "", progress=None):
    """Stream every txt file through combo.iter_all_from_file and insert
    deduped rows. Returns dict{files, lines, added, total}."""
    con = connect(db_path)
    con.execute("PRAGMA synchronous=OFF")
    try:
        lines = added = 0
        batch: list[tuple] = []

        def flush(b):
            nonlocal added
            _retry(lambda: con.executemany(
                """INSERT INTO combos (k, v, src, added) VALUES (?,?,?,?)
                   ON CONFLICT(k) DO UPDATE SET
                   n = combos.n + 1""", b))
            # Commit per batch: short write locks let other writers (drainer,
            # receiver bot, /combo reads) interleave instead of starving.
            _retry(con.commit)
            added += len(b)

        for path in files:
            try:
                for item in combo.iter_all_from_file(str(path), full_line=False):
                    lines += 1
                    batch.append((item.lower(), item, tag or os.path.basename(path),
                                  time.time()))
                    if len(batch) >= 5000:
                        flush(batch)
                        batch = []
            except Exception as exc:
                # Lock contention must NOT be swallowed: caller must not mark
                # the file ingested/done when its combos were not stored.
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    raise
                print(f"[db] {path} failed: {exc}", file=sys.stderr)
        if batch:
            flush(batch)
        _retry(con.commit)
    finally:
        con.close()
    total = count(db_path)
    return {"files": len(files), "lines": lines, "added": added, "total": total}


def _search_sql() -> str:
    return ("SELECT v FROM combos WHERE v LIKE ? ESCAPE '\\' "
            "ORDER BY rowid DESC LIMIT ?")


def search(keyword: str, db_path: str | None = COMBO_DB, limit: int = 5000,
           mode: str = "combo"):
    """Case-insensitive substring search over the DB, then format."""
    if not db_path:
        db_path = COMBO_DB
    con = connect(db_path)
    try:
        kw = (keyword or "").strip().lower()
        if not kw:
            rows = [r[0] for r in con.execute(
                "SELECT v FROM combos ORDER BY rowid DESC LIMIT ?", (limit,))]
        else:
            rows = [r[0] for r in con.execute(
                "SELECT v FROM combos WHERE v LIKE ? ESCAPE '\\' "
                "ORDER BY rowid DESC LIMIT ?",
                (f"%{kw}%", limit))]
    finally:
        con.close()
    if mode and mode not in ("combo", "full", "ulp"):
        rows = combo.extract_combos_formatted(rows, "", mode)
    return rows


# ── pattern extractors ────────────────────────────────────────────────────────

# Discord token formats:
#   mfa.<base64>.<base64>  (MFA tokens)
#   <64 hex or 24-26 base64-ish chars>.<16+ chars>.<24+ chars>  (bot/user tokens)
_DISCORD_TOKEN = re.compile(
    r"(?:mfa\.[A-Za-z0-9_\-]{40,}\.[A-Za-z0-9_\-]{15,}"
    r"|[A-Za-z0-9_\-]{24}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{25,})")

# Generic "token" after a label, e.g. token=..., token: ...
_TOKEN_LABEL = re.compile(
    r"(?i)(?:discord[_-]?token|auth[_-]?token|access[_-]?token|session[_-]?token|"
    r"client[_-]?secret|refresh[_-]?token|bearer)\s*[=:]\s*[\"']?([A-Za-z0-9._\-]{20,})[\"']?")

_KEYS = {
    "openai": re.compile(
        r"\bsk-(?:proj|admin|live|test)?[-]?[A-Za-z0-9]{20,}\b", re.I),
    "openai_org": re.compile(
        r"\borg-[A-Za-z0-9]{20,}\b", re.I),
    "anthropic": re.compile(
        r"\bsk-ant-[A-Za-z0-9\-_]{20,}\b", re.I),
    "google_gemini": re.compile(
        r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    "google_maps": re.compile(
        r"\bAIzaSy[0-9A-Za-z\-_]{33}\b"),
    "openrouter": re.compile(
        r"\bsk-or-v1-[0-9A-Za-z\-_]{20,}\b", re.I),
    "perplexity": re.compile(
        r"\bpplx-[0-9A-Za-z\-_]{20,}\b", re.I),
    "grok/xai": re.compile(
        r"\bxai-[0-9A-Za-z\-_]{20,}\b", re.I),
    "deepseek": re.compile(
        r"\bsk-[0-9a-f]{32}\b", re.I),
    "cohere": re.compile(
        r"(?i)(?:cohere)(?:api[_-]?key)?[\s:=]*([A-Za-z0-9]{40})"),
    "huggingface": re.compile(
        r"\bhf_[A-Za-z0-9]{20,}\b"),
    "replicate": re.compile(
        r"\br8_[A-Za-z0-9]{20,}\b", re.I),
    "elevenlabs": re.compile(
        r"\b[0-9a-f]{32}\b", re.I),
    "github": re.compile(
        r"\bghp_[0-9A-Za-z]{30,}\b"),
    "github_oauth": re.compile(
        r"\bgho_[0-9A-Za-z]{30,}\b"),
    "github_app": re.compile(
        r"\bghu_[0-9A-Za-z]{30,}\b"),
    "gitlab": re.compile(
        r"\bglpat-[0-9A-Za-z\-_]{20,}\b"),
    "aws": re.compile(
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "azure": re.compile(
        r"(?i)azure[_-]?(?:key|token|secret)[\s:=]*([0-9a-f]{32})"),
    "digitalocean": re.compile(
        r"\bdop_v1_[0-9a-f]{64}\b"),
    "stripe": re.compile(
        r"\bsk_live_[0-9A-Za-z]{20,}\b", re.I),
    "stripe_test": re.compile(
        r"\bsk_test_[0-9A-Za-z]{20,}\b", re.I),
    "paypal": re.compile(
        r"(?i)paypal[\s:=]*([A-Z0-9]{16,})"),
    "shopify": re.compile(
        r"\bshp[at]_[0-9a-f]{32}\b"),
    "square": re.compile(
        r"\bsq0atp_[0-9A-Za-z\-_]{20,}\b", re.I),
    "braintree": re.compile(
        r"(?i)braintree[_-]?(?:token|key)[\s:=]*([0-9a-f]{32})"),
    "slack": re.compile(
        r"\bxox[baprs]-[0-9A-Za-z\-]{20,}\b", re.I),
    "discord_token": _DISCORD_TOKEN,
    "discord_webhook": re.compile(
        r"https://discord(?:app)?\.com/api/webhooks/\d{15,20}/[A-Za-z0-9_\-]{60,}", re.I),
    "telegram_bot": re.compile(
        r"\b\d{6,10}:[A-Za-z0-9_-]{30,}\b"),
    "twitter_api": re.compile(
        r"(?i)(?:twitter|bearer)[_-]?token[\s:=]*([A-Za-z0-9\-_%]{20,})"),
    "twilio": re.compile(
        r"\bSK[0-9a-f]{32}\b", re.I),
    "sendgrid": re.compile(
        r"\bSG\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}\b"),
    "mailgun": re.compile(
        r"(?i)key-[0-9a-f]{32}"),
    "smtp_password": re.compile(
        r"(?i)(?:smtp|mail)[_-]?password[\s:=]*([^@\s]{8,})"),
    "twitch": re.compile(
        r"(?i)twitch[\s:=]*([A-Za-z0-9]{30})"),
    "nft/polygon": re.compile(
        r"\b0x[a-fA-F0-9]{64}\b"),
    "eth_wallet": re.compile(
        r"\b0x[a-fA-F0-9]{40}\b"),
    "btc_wallet": re.compile(
        r"\b[13][a-km-zA-HJ-NP-Z1-9]{25,34}\b"),
    "sol_wallet": re.compile(
        r"\b[2-9A-HJ-NP-Za-km-z]{32,44}\b"),
    "jwt": re.compile(
        r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    "discord_webhook_url": re.compile(
        r"https://discord(?:app)?\.com/api/webhooks/\d{15,20}/[A-Za-z0-9_\-]{50,}", re.I),
    "generic_key": re.compile(
        r"(?i)(?:api[_-]?key|apikey|access[_-]?token|secret[_-]?key|"
        r"bearer[= ]|x[_-]?api[_-]?key)\s*[=:]\s*[\"']?([0-9A-Za-z\-_.]{16,})[\"']?"),
}

_SERVICES = {
    "rdp":   (3389, re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})\s*[:\s]\s*3389\b", re.I)),
    "ssh":   (22,   re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})\s*[:\s]\s*22\b", re.I)),
    "vnc":   (5900, re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})\s*[:\s]\s*5900\b", re.I)),
    "rdp_alt": (3389, re.compile(r"(rdp)[^\d]{0,6}(\d{1,3}(?:\.\d{1,3}){3}):?(\d{2,5})", re.I)),
    "proxy_http": (8080, re.compile(
        r"(\d{1,3}(?:\.\d{1,3}){3})\s*[:@]\s*(?:80|8080|8081|3128|8888|10000)\b", re.I)),
    "proxy_socks": (1080, re.compile(
        r"(\d{1,3}(?:\.\d{1,3}){3})\s*[:@]\s*(?:1080|9050|4145|9150)\b", re.I)),
}

_IP_PORT = re.compile(
    r"(\d{1,3}(?:\.\d{1,3}){3})\s*[:@\s]\s*(\d{1,5})\b")


def _looks_ip(ip: str) -> bool:
    parts = ip.split(".")
    return len(parts) == 4 and all(0 <= int(p) <= 255 for p in parts)


def extract_api_keys(lines, limit: int = 5000):
    """Extract API keys from raw lines (from any chat txt or the DB)."""
    out: dict[str, set] = {k: set() for k in _KEYS}
    for raw in lines:
        line = raw.rstrip("\r\n")
        for kind, rx in _KEYS.items():
            for m in rx.finditer(line):
                # Prefer an explicit capture group (the actual key/token value).
                val = (m.group(1) if m.lastindex else m.group(0)).strip("'\"")
                if not val:
                    continue
                if len(val) < 8:
                    continue
                out[kind].add(val)
    flat: list[str] = []
    for kind in _KEYS:
        vals = sorted(out[kind])
        if vals:
            flat.append(f"# {kind}: {len(vals)}")
            flat.extend(vals)
    return flat[:limit]


def extract_key_type(lines, kind: str, limit: int = 5000):
    """Extract only one key type (kind in _KEYS). Returns list of values."""
    rx = _KEYS.get((kind or "").strip())
    if rx is None:
        return []
    vals: set[str] = set()
    for raw in lines:
        for m in rx.finditer(raw):
            val = (m.group(1) if m.lastindex else m.group(0)).strip("'\"")
            if len(val) >= 8:
                vals.add(val)
    return sorted(vals)[:limit]


def key_categories() -> dict[str, str]:
    """Return {machine_name: friendly_label} for the /keys menu."""
    return {
        "openai": "OpenAI (sk-proj…)",
        "anthropic": "Anthropic (sk-ant…)",
        "google_gemini": "Google Gemini / GCP",
        "openrouter": "OpenRouter (sk-or-v1…)",
        "perplexity": "Perplexity (pplx…)",
        "grok/xai": "xAI / Grok",
        "deepseek": "DeepSeek",
        "cohere": "Cohere",
        "huggingface": "HuggingFace (hf_…)",
        "replicate": "Replicate (r8_…)",
        "elevenlabs": "ElevenLabs",
        "github": "GitHub (ghp_…)",
        "gitlab": "GitLab (glpat-)",
        "aws": "AWS (AKIA…)",
        "azure": "Azure",
        "digitalocean": "DigitalOcean (dop_v1_)",
        "stripe": "Stripe live (sk_live_)",
        "paypal": "PayPal",
        "shopify": "Shopify (shpat_)",
        "square": "Square (sq0atp_)",
        "slack": "Slack (xox…)",
        "discord_token": "Discord Tokens",
        "discord_webhook": "Discord Webhooks",
        "telegram_bot": "Telegram Bot Tokens",
        "twilio": "Twilio (SK…)",
        "sendgrid": "SendGrid (SG.)",
        "mailgun": "Mailgun (key-)",
        "twitch": "Twitch",
        "nft/polygon": "Polygon Keys (0x…64)",
        "eth_wallet": "Ethereum Wallets (0x…40)",
        "btc_wallet": "Bitcoin Wallets",
        "sol_wallet": "Solana Wallets",
        "jwt": "JWT Tokens",
        "generic_key": "Generic API Keys",
    }


def extract_ip_ports(lines, limit: int = 5000):
    """Extract IP:port with the known service ports (rdp/ssh/vnc/proxy)."""
    hits: list[tuple] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        m = _IP_PORT.search(line)
        if not m:
            continue
        ip, port = m.group(1), m.group(2)
        if not _looks_ip(ip) or not (1 <= int(port) <= 65535):
            continue
        p = int(port)
        if p == 3389:
            label = "rdp"
        elif p == 22:
            label = "ssh"
        elif p in (5900, 5901):
            label = "vnc"
        elif p in (1080, 9050, 4145, 9150):
            label = "socks"
        elif p in (80, 443, 8080, 8081, 3128, 8888, 10000):
            label = "http"
        else:
            label = "proxy"
        key = (ip, p)
        if any(h[0] == ip and h[1] == p for h in hits):
            continue
        hits.append((ip, p, label))
        if len(hits) >= limit:
            break
    return [f"{ip}:{p} [{label}]" for ip, p, label in hits]


# ── stats ─────────────────────────────────────────────────────────────────────

_STATS_CACHE: dict = {}
_SRC_CACHE: dict = {}


def stats(db_path: str = COMBO_DB, refresh: bool = False) -> dict:
    """Instant dashboard stats: counts cached 2 min, per-source breakdown
    (the expensive GROUP BY over ~30M rows) cached 15 min, one scan."""
    import time as _t
    now = _t.time()
    con = connect(db_path)
    try:
        c = _STATS_CACHE.get(db_path)
        if c and not refresh and now - c["ts"] < 120:
            counts = c["data"]
        else:
            counts = {
                "total": con.execute("SELECT COUNT(*) FROM combos").fetchone()[0],
                "ingested": con.execute(
                    "SELECT COUNT(*) FROM ingested").fetchone()[0],
                "added_today": con.execute(
                    "SELECT COUNT(*) FROM combos WHERE added >= ?",
                    (time.time() - 86400,)).fetchone()[0],
            }
            _STATS_CACHE[db_path] = {"ts": now, "data": counts}
        s = _SRC_CACHE.get(db_path)
        if s and not refresh and now - s["ts"] < 900:
            by_src, top_source = s["data"]
        else:
            rows = con.execute(
                "SELECT src, COUNT(*) FROM combos GROUP BY src "
                "ORDER BY 2 DESC LIMIT 12").fetchall()
            by_src = dict(rows)
            top_source = rows[0][0] if rows else ""
            _SRC_CACHE[db_path] = {"ts": now, "data": (by_src, top_source)}
    finally:
        con.close()
    return {
        **counts,
        "sources": by_src,
        "by_source": by_src,
        "top_source": top_source,
    }


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    p = argparse.ArgumentParser(description="ULP combo database + extractors")
    p.add_argument("cmd", choices=["stats", "insert", "search", "apikeys", "ipports"])
    p.add_argument("args", nargs="*", help="files or keyword")
    p.add_argument("--db", default=COMBO_DB)
    p.add_argument("--tag", default="")
    p.add_argument("--limit", type=int, default=5000)
    p.add_argument("--mode", default="combo",
                   help="combo|mail_pass|user_pass|phone_pass|id_pass|full|all")
    a = p.parse_args()

    if a.cmd == "stats":
        s = stats(a.db)
        print(f"total unique: {s['total']:,}")
        for src, n in s["sources"].items():
            print(f"  {src}: {n:,}")

    elif a.cmd == "insert":
        if not a.args:
            print("usage: db_dump.py insert file.txt [file2.txt ...]"); return
        r = insert_files(a.args, a.db, a.tag)
        print(f"files: {r['files']}  lines: {r['lines']:,}  "
              f"added: {r['added']:,}  db total: {r['total']:,}")

    elif a.cmd == "search":
        kw = " ".join(a.args)
        rows = search(kw, a.db, a.limit, a.mode)
        print(f"{len(rows):,} result(s) for {kw!r}")
        for r in rows:
            print(r)

    elif a.cmd == "apikeys":
        rows = search("", a.db, 200_000, "combo")
        flat = extract_api_keys(rows, a.limit)
        print(f"{len(flat):,} api key(s)")
        for r in flat:
            print(r)

    elif a.cmd == "ipports":
        rows = search("", a.db, 200_000, "combo")
        flat = extract_ip_ports(rows, a.limit)
        print(f"{len(flat):,} ip:port(s)")
        for r in flat:
            print(r)


if __name__ == "__main__":
    main()
