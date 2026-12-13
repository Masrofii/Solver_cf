#!/usr/bin/env python3
"""
ulp_dump.py — dump ULP .txt files from Telegram, pull more from HTTP/Render,
clean every line into deduped login:pass combos.

Sources
  tg      — your Telegram account (TELEGRAM_USER_SESSION) or bot session:
            scans chosen chats (or every dialog) for .txt documents and
            downloads them.
  url     — direct HTTP(S) links to .txt files.
  render  — Render-hosted endpoints. Resolves a service URL via the Render
            API (RENDER_API_KEY) then fetches file paths from it, or takes
            full URLs directly.

Pipeline
  download → (optional archive extract) → clean via combo.py → write per-file
  cleaned output + one deduped ALL combos file + report.json.

Examples
  python ulp_dump.py all --chat me --chat @my_channel
  python ulp_dump.py tg --limit 2000 --archives
  python ulp_dump.py url --url https://host/a.txt --url https://host/b.txt
  python ulp_dump.py render --render-name ulp-files --render-path /dump.txt
  python ulp_dump.py clean --clean-dir ulp_dump/raw
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import combo  # noqa: E402  (local module, path set above)
import archiver  # noqa: E402

TXT_EXT = (".txt",)
ARCHIVE_EXT = (".zip", ".rar", ".7z", ".7zip")
RENDER_API = "https://api.render.com/v1"


# ── env ───────────────────────────────────────────────────────────────────────

def load_env(path: Path = ROOT / ".env") -> None:
    """Minimal .env loader — no dependency, never overrides real env vars."""
    if not path.exists():
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key, val)
    except Exception as exc:
        print(f"[env] skipped {path}: {exc}")


def _env(key: str, default: str = "") -> str:
    return (os.environ.get(key) or default).strip()


# ── helpers ───────────────────────────────────────────────────────────────────

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(name: str, fallback: str = "dump") -> str:
    name = os.path.basename(name or "")
    name = _SAFE.sub("_", name).strip("._-")
    return name or fallback


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def short_hash(value: str) -> str:
    """Stable across runs (Python's hash() is salted per process)."""
    return hashlib.sha1(value.encode("utf-8", "replace")).hexdigest()[:8]


# ── source: Telegram ──────────────────────────────────────────────────────────

def _tg_client():
    """Build a Pyrogram client from env: user session first, bot session second."""
    # Pyrogram 2.x calls asyncio.get_event_loop() at import; Python 3.14 has none.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    from pyrogram import Client
    api_id = int(_env("TELEGRAM_API_ID", "2040"))
    api_hash = _env("TELEGRAM_API_HASH", "b18441a1ff607e10a989891a5462e627")
    session = _env("TELEGRAM_USER_SESSION")
    bot_token = _env("TELEGRAM_BOT_TOKEN")
    if session:
        client = Client(":memory:", api_id=api_id, api_hash=api_hash,
                        session_string=session, in_memory=True, workers=32,
                        no_updates=True)
        return client, "user session"
    if bot_token:
        client = Client(":memory:", api_id=api_id, api_hash=api_hash,
                        bot_token=bot_token, in_memory=True, workers=32,
                        no_updates=True)
        return client, "bot session"
    return None, ""


async def tg_dump(args, raw_dir: Path) -> list[Path]:
    """Scan Telegram chats for .txt (and optionally archive) documents."""
    try:
        client, who = _tg_client()
    except ImportError:
        log("pyrogram not installed — pip install pyrogram")
        return []
    if client is None:
        log("no TELEGRAM_USER_SESSION or TELEGRAM_BOT_TOKEN — run setup_session.py")
        return []

    wanted = tuple(e.lower() for e in
                   (TXT_EXT + (ARCHIVE_EXT if args.archives else ())))
    max_file = int(getattr(args, "max_file_mb", 0) or 0) * 1024 * 1024
    max_total = int(getattr(args, "max_total_mb", 0) or 0) * 1024 * 1024
    total_bytes = 0
    skipped = 0
    saved: list[Path] = []

    await client.start()
    try:
        me = await client.get_me()
        log(f"tg: connected as {me.first_name or ''} "
            f"{'@' + me.username if me.username else me.id} ({who})")

        targets: list[object] = list(args.chat or [])
        if not targets:
            targets = ["me"]
            log("tg: no --chat given — scanning Saved Messages + every dialog")
            async for dialog in client.get_dialogs(limit=args.limit_chats):
                targets.append(dialog.chat.id)

        seen_msgs: set = set()
        for chat in targets:
            try:
                log(f"tg: scanning {chat}")
                found = 0
                async for msg in client.get_chat_history(chat, limit=args.limit):
                    doc = getattr(msg, "document", None)
                    if not doc:
                        continue
                    # don't re-ingest our own ALL.txt uploads
                    if (getattr(msg, "caption", "") or "").startswith("ULP dump"):
                        continue
                    fname = (getattr(doc, "file_name", "") or "")
                    low = fname.lower()
                    if not low.endswith(wanted):
                        continue
                    key = getattr(doc, "file_unique_id", None) or f"{chat}:{msg.id}"
                    if key in seen_msgs:
                        continue
                    seen_msgs.add(key)

                    size = int(getattr(doc, "file_size", 0) or 0)
                    stem = safe_name(fname, f"doc_{msg.id}")
                    if max_file and size > max_file:
                        log(f"tg:   - skip {stem} ({human(size)} > {args.max_file_mb} MB cap)")
                        skipped += 1
                        continue
                    if max_total and total_bytes + size > max_total:
                        log(f"tg:   - skip {stem} (total cap {args.max_total_mb} MB)")
                        skipped += 1
                        continue

                    dest = raw_dir / f"{short_hash(str(chat))}_{msg.id}_{stem}"
                    if dest.exists() and dest.stat().st_size > 0:
                        saved.append(dest)
                        total_bytes += dest.stat().st_size
                        found += 1
                        continue
                    try:
                        path = await client.download_media(msg, file_name=str(dest))
                        if path and Path(path).exists() and Path(path).stat().st_size > 0:
                            actual = Path(path).stat().st_size
                            if max_file and actual > max_file:
                                log(f"tg:   - drop {stem} ({human(actual)} > cap)")
                                Path(path).unlink(missing_ok=True)
                                skipped += 1
                                continue
                            if max_total and total_bytes + actual > max_total:
                                log(f"tg:   - drop {stem} (total cap)")
                                Path(path).unlink(missing_ok=True)
                                skipped += 1
                                continue
                            total_bytes += actual
                            saved.append(Path(path))
                            found += 1
                            log(f"tg:   + {stem} ({human(actual)})")
                        else:
                            log(f"tg:   ! empty download for {fname or msg.id}")
                    except Exception as exc:
                        log(f"tg:   ! {fname or msg.id}: {exc}")
                log(f"tg:   {found} file(s) from {chat}")
            except Exception as exc:
                log(f"tg: chat {chat} failed: {exc}")
    finally:
        try:
            await client.stop()
        except Exception:
            pass

    if skipped:
        log(f"tg: skipped {skipped} file(s) over size caps")
    return saved


async def tg_send(files: list[Path], targets: list[str]) -> int:
    """Upload result files to Telegram chats. Returns count sent."""
    files = [f for f in files if f and Path(f).exists()]
    if not files or not targets:
        return 0
    if not _env("TELEGRAM_USER_SESSION"):
        log("send: needs TELEGRAM_USER_SESSION (a bot cannot message itself)")
        return 0
    try:
        client, who = _tg_client()
    except ImportError:
        log("send: pyrogram not installed")
        return 0
    if client is None:
        log("send: no session configured")
        return 0
    sent = 0
    await client.start()
    try:
        for chat in targets:
            existing: set[tuple[str, int]] = set()
            try:
                async for msg in client.get_chat_history(chat, limit=10):
                    doc = getattr(msg, "document", None)
                    if doc and getattr(doc, "file_name", None):
                        existing.add((doc.file_name, int(doc.file_size or 0)))
            except Exception as exc:
                log(f"send: history check failed: {exc}")
            for f in files:
                size = f.stat().st_size
                if (f.name, size) in existing:
                    log(f"send: {f.name} unchanged — skipped")
                    continue
                try:
                    await client.send_document(chat, document=str(f),
                                               caption=f"ULP dump — {f.name}")
                    sent += 1
                    log(f"send: {f.name} → {chat}")
                except Exception as exc:
                    log(f"send: {f.name} → {chat} failed: {exc}")
    finally:
        try:
            await client.stop()
        except Exception:
            pass
    return sent


# ── source: HTTP / Render ─────────────────────────────────────────────────────

def _filename_from(url: str, headers: dict) -> str:
    cd = headers.get("Content-Disposition") or headers.get("content-disposition") or ""
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^\";]+)"?', cd, re.I)
    if m:
        return safe_name(m.group(1))
    path = url.split("?")[0].split("#")[0].rstrip("/")
    return safe_name(path.rsplit("/", 1)[-1] or "download.txt")


async def _fetch(session, url: str, dest_dir: Path, headers: dict | None = None,
                 max_bytes: int = 0) -> Path | None:
    import aiohttp
    try:
        async with session.get(url, headers=headers or {}) as resp:
            if resp.status != 200:
                log(f"http: {url} → HTTP {resp.status}")
                return None
            name = _filename_from(url, dict(resp.headers))
            if not name.lower().endswith(TXT_EXT + ARCHIVE_EXT):
                name += ".txt"
            dest = dest_dir / f"http_{short_hash(url)}_{name}"
            length = resp.content_length or 0
            if max_bytes and length > max_bytes:
                log(f"http: {url} → skip ({human(length)} over cap)")
                return None
            chunks: list[bytes] = []
            got = 0
            async for chunk in resp.content.iter_chunked(1 << 16):
                got += len(chunk)
                if max_bytes and got > max_bytes:
                    log(f"http: {url} → skip (over {human(max_bytes)} cap)")
                    return None
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data:
                log(f"http: {url} → empty body")
                return None
            dest.write_bytes(data)
            log(f"http: + {name} ({human(len(data))})")
            return dest
    except Exception as exc:
        log(f"http: {url} failed: {exc}")
        return None


async def url_dump(urls: list[str], raw_dir: Path, headers: dict | None = None,
                   max_bytes: int = 0) -> list[Path]:
    import aiohttp
    out: list[Path] = []
    connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
    async with aiohttp.ClientSession(
            connector=connector, timeout=aiohttp.ClientTimeout(total=180)) as sess:
        for url in urls:
            got = await _fetch(sess, url, raw_dir, headers, max_bytes)
            if got:
                out.append(got)
    return out


async def render_resolve_service(key: str, *, service_id: str = "",
                                 name: str = "") -> str | None:
    """Return the public URL of a Render service by id or name."""
    import aiohttp
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
    async with aiohttp.ClientSession(
            connector=connector, timeout=aiohttp.ClientTimeout(total=30)) as sess:
        if not service_id and not name:
            return None
        async with sess.get(f"{RENDER_API}/services", headers=headers,
                            params={"limit": 100}) as resp:
            if resp.status != 200:
                log(f"render: services list → HTTP {resp.status}")
                return None
            rows = await resp.json(content_type=None)
    for row in rows or []:
        svc = row.get("service", row) if isinstance(row, dict) else {}
        sid = str(svc.get("id") or "")
        sname = str(svc.get("name") or "")
        if (service_id and sid != service_id) or (name and sname.lower() != name.lower()):
            continue
        details = svc.get("serviceDetails") or svc.get("service_details") or {}
        url = (details.get("url") or svc.get("url") or "").strip()
        if url and "://" not in url:
            host = url.split(":")[0]
            url = f"https://{host}" if "." in host else ""
        if url:
            log(f"render: {sid or sname} → {url}")
            return url.rstrip("/")
    log(f"render: no service matched id={service_id!r} name={name!r}")
    return None


async def render_dump(args, raw_dir: Path) -> list[Path]:
    key = (args.render_key or _env("RENDER_API_KEY")).strip()
    if not key:
        log("render: no RENDER_API_KEY (env) / --render-key given")
        return []

    base = ""
    if args.render_service or args.render_name:
        base = await render_resolve_service(
            key,
            service_id=args.render_service or _env("RENDER_SERVICE_ID"),
            name=args.render_name or _env("RENDER_SERVICE_NAME")) or ""
    elif args.render_base:
        base = args.render_base.rstrip("/")

    urls: list[str] = []
    for path in args.render_path or []:
        if path.startswith(("http://", "https://")):
            urls.append(path)
        elif base:
            urls.append(base.rstrip("/") + "/" + path.lstrip("/"))
        else:
            log(f"render: cannot resolve relative path {path!r} — need --render-base "
                f"or --render-service/--render-name")
    if not urls and base:
        for guess in ("/dump.txt", "/ulp.txt", "/data.txt", "/files.txt"):
            urls.append(base + guess)

    if not urls:
        log("render: nothing to fetch")
        return []

    headers = {}
    if args.render_auth == "bearer":
        headers["Authorization"] = f"Bearer {key}"
    elif args.render_auth == "key":
        headers["X-API-Key"] = key
    max_bytes = int(getattr(args, "max_file_mb", 0) or 0) * 1024 * 1024
    return await url_dump(urls, raw_dir, headers, max_bytes)


# ── archive extraction ────────────────────────────────────────────────────────

def expand_archives(paths: list[Path], raw_dir: Path) -> list[Path]:
    """Extract .zip/.rar/.7z into raw_dir/_extracted and return the .txt set."""
    out: list[Path] = []
    for p in paths:
        if p.suffix.lower() in TXT_EXT:
            out.append(p)
            continue
        if p.suffix.lower() not in ARCHIVE_EXT:
            continue
        dest = raw_dir / "_extracted" / safe_name(p.stem)
        dest.mkdir(parents=True, exist_ok=True)
        try:
            txts = archiver.extract(str(p), str(dest))
            log(f"zip: {p.name} → {len(txts)} txt file(s)")
            out.extend(Path(t) for t in txts)
        except Exception as exc:
            log(f"zip: {p.name} failed: {exc}")
    return out


# ── cleaning ──────────────────────────────────────────────────────────────────

def clean_files(paths: list[Path], clean_dir: Path, mode: str = "combo") -> dict:
    """Clean every .txt into deduped combos; write per-file + ALL + report.

    Dedupe lives in a temporary SQLite table so multi-hundred-MB dumps do not
    have to fit in RAM as one giant Python set.
    """
    clean_dir.mkdir(parents=True, exist_ok=True)
    full_line = mode == "full"
    db_path = clean_dir / "_dedupe.sqlite"
    try:
        db_path.unlink()
    except OSError:
        pass
    con = sqlite3.connect(str(db_path))
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    con.execute("PRAGMA cache_size=-65536")
    con.execute(
        "CREATE TABLE combos (k TEXT PRIMARY KEY, v TEXT NOT NULL, src TEXT NOT NULL)")
    per_file: list[dict] = []
    total_unique = 0
    all_path = None

    try:
        for path in paths:
            before = con.total_changes
            valid = 0
            batch: list[tuple] = []
            try:
                for item in combo.iter_all_from_file(str(path), full_line=full_line):
                    valid += 1
                    batch.append((item.lower(), item, path.name))
                    if len(batch) >= 5000:
                        con.executemany(
                            "INSERT OR IGNORE INTO combos (k, v, src) VALUES (?, ?, ?)",
                            batch)
                        batch = []
                if batch:
                    con.executemany(
                        "INSERT OR IGNORE INTO combos (k, v, src) VALUES (?, ?, ?)",
                        batch)
                con.commit()
            except Exception as exc:
                con.rollback()
                con.execute("DELETE FROM combos WHERE src = ?", (path.name,))
                con.commit()
                log(f"clean: {path.name} failed: {exc}")
                continue

            fresh = con.total_changes - before
            if fresh:
                out = clean_dir / f"{path.stem}.clean.txt"
                with open(out, "w", encoding="utf-8", newline="\n") as fh:
                    for (value,) in con.execute(
                            "SELECT v FROM combos WHERE src = ? ORDER BY rowid",
                            (path.name,)):
                        fh.write(value + "\n")
            per_file.append({
                "file": path.name,
                "valid": valid,
                "unique_new": fresh,
            })
            log(f"clean: {path.name} → {valid} valid, {fresh} new")

        total_unique = con.execute("SELECT COUNT(*) FROM combos").fetchone()[0]
        if total_unique:
            all_path = clean_dir / "ALL.txt"
            with open(all_path, "w", encoding="utf-8", newline="\n") as fh:
                for (value,) in con.execute("SELECT v FROM combos ORDER BY rowid"):
                    fh.write(value + "\n")
            log(f"clean: ALL.txt → {total_unique} unique combos")
    finally:
        con.close()
        try:
            db_path.unlink()
        except OSError:
            pass

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "mode": mode,
        "files_in": len(paths),
        "files_with_output": sum(1 for f in per_file if f["unique_new"]),
        "total_unique": total_unique,
        "all_file": str(all_path) if all_path else None,
        "files": per_file,
    }
    (clean_dir / "report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8")
    return report


# ── cli ───────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Dump ULP .txt files from Telegram/HTTP/Render and clean them.")
    p.add_argument("source", nargs="?",
                   choices=["tg", "url", "render", "all", "clean"],
                   default="all", help="what to ingest (default: all)")

    p.add_argument("--chat", action="append", default=[],
                   help="Telegram chat id/@username/'me' (repeatable)")
    p.add_argument("--limit", type=int, default=500,
                   help="messages scanned per chat (default 500)")
    p.add_argument("--limit-chats", dest="limit_chats", type=int, default=50,
                   help="dialogs scanned when no --chat given (default 50)")
    p.add_argument("--archives", action="store_true",
                   help="also download/extract .zip/.rar/.7z")
    p.add_argument("--max-file-mb", dest="max_file_mb", type=int, default=20,
                   help="skip any single file bigger than this MB (0 = no limit; default 20)")
    p.add_argument("--max-total-mb", dest="max_total_mb", type=int, default=60,
                   help="cap total download per run in MB (0 = no limit; default 60)")

    p.add_argument("--url", action="append", default=[],
                   help="direct .txt/archive URL (repeatable)")
    p.add_argument("--urls-file", dest="urls_file", default="",
                   help="file with one URL per line")

    p.add_argument("--render-key", dest="render_key", default="",
                   help="Render API key (default: RENDER_API_KEY env)")
    p.add_argument("--render-service", dest="render_service", default="",
                   help="Render service id (srv-...)")
    p.add_argument("--render-name", dest="render_name", default="",
                   help="Render service name")
    p.add_argument("--render-base", dest="render_base", default="",
                   help="service base URL — skips API lookup")
    p.add_argument("--render-path", dest="render_path", action="append", default=[],
                   help="path or full URL to fetch (repeatable)")
    p.add_argument("--render-auth", dest="render_auth", default="none",
                   choices=["none", "bearer", "key"],
                   help="auth header for Render fetches (default none)")

    p.add_argument("--out", default=str(ROOT / "ulp_dump"),
                   help="output root (default ./ulp_dump)")
    p.add_argument("--clean-dir", dest="clean_dir", default="",
                   help="with source=clean: existing folder of .txt files")
    p.add_argument("--mode", default="combo", choices=["combo", "full"],
                   help="combo = login:pass | full = url:login:pass")
    p.add_argument("--send-to", dest="send_to", action="append", default=[],
                   help="Telegram chat to upload results to (repeatable, 'me' allowed)")
    return p


async def _send_results(args, clean_dir: Path, report: dict) -> None:
    targets = list(args.send_to or [])
    if not targets:
        return
    if not report.get("total_unique"):
        log("send: skipped — no combos found")
        return
    files: list[Path] = []
    if report.get("all_file"):
        files.append(Path(report["all_file"]))
    rep = clean_dir / "report.json"
    if rep.exists():
        files.append(rep)
    await tg_send(files, targets)


async def run(args) -> int:
    out_root = Path(args.out).resolve()
    raw_dir = out_root / "raw"
    clean_dir = out_root / "clean"

    if args.source == "clean":
        src = Path(args.clean_dir).resolve() if args.clean_dir else raw_dir
        if not src.exists():
            log(f"clean: {src} does not exist")
            return 2
        paths = [p for p in src.rglob("*") if p.is_file() and p.suffix.lower() in TXT_EXT]
        log(f"clean: {len(paths)} txt file(s) in {src}")
        report = clean_files(paths, clean_dir, args.mode)
        await _send_results(args, clean_dir, report)
        print(json.dumps({k: report[k] for k in
                          ("files_in", "files_with_output", "total_unique")}, indent=2))
        return 0

    raw_dir.mkdir(parents=True, exist_ok=True)
    fetched: list[Path] = []

    if args.source in ("tg", "all"):
        fetched += await tg_dump(args, raw_dir)

    urls = list(args.url or [])
    if args.urls_file and Path(args.urls_file).exists():
        urls += [ln.strip() for ln in
                 Path(args.urls_file).read_text(encoding="utf-8").splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
    if urls and args.source in ("url", "all"):
        max_bytes = int(getattr(args, "max_file_mb", 0) or 0) * 1024 * 1024
        fetched += await url_dump(urls, raw_dir, max_bytes=max_bytes)

    if args.source in ("render", "all"):
        fetched += await render_dump(args, raw_dir)

    if not fetched:
        log("nothing downloaded — check sources/env")
        return 1

    txt_paths = expand_archives(fetched, raw_dir)
    log(f"pipeline: {len(fetched)} download(s), {len(txt_paths)} txt file(s) to clean")
    report = clean_files(txt_paths, clean_dir, args.mode)
    await _send_results(args, clean_dir, report)
    print(json.dumps({k: report[k] for k in
                      ("files_in", "files_with_output", "total_unique")}, indent=2))
    return 0


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    load_env()
    args = build_parser().parse_args()
    try:
        raise SystemExit(asyncio.run(run(args)))
    except KeyboardInterrupt:
        print("\nstopped", flush=True)
        raise SystemExit(130)


if __name__ == "__main__":
    main()
