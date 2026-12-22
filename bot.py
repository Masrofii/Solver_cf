"""bot.py -- the PTB application: every command, callback and file handler.

Polling only (no webhook, no port to expose).  One background worker process:

    python bot.py            # the bot
    python drain_queue.py    # the claim loop (separate Render worker)

Builder settings are deliberate and not tunable from the outside:
    get_updates_read_timeout(40.0)   long poll, 40 s
    pool_timeout(5.0)                fail fast instead of piling up
    connection_pool_size(2)          one worker box, one poller
"""

from __future__ import annotations

import asyncio
import functools
import html
import logging
import os
import pickle
import re
import shutil
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import checkers
import combo
import db_dump
import downloader
import emojis
import extractor
import keys
import ltcpay
import plans
import drain_queue
import emoji_search
from drain_queue import Processor

log = logging.getLogger("ulp-bot")

BOT_TOKEN = (os.environ.get("BOT_TOKEN")
             or os.environ.get("TELEGRAM_BOT_TOKEN") or "")
OWNER_ID = int(os.environ.get("OWNER_ID", "0") or 0)
STATE_PATH = os.environ.get("BOT_STATE_PATH", "/tmp/bot_state.pkl")
WORKDIR = os.environ.get("WORKDIR", "./work")
OUTDIR = os.environ.get("OUTDIR", "./out")
MAX_INPUT_BYTES = 20 * 1024 * 1024
FILE_SLICE = 40 * 1024
MAX_RESULT_FILES = 30
PAGE = 40

os.makedirs(WORKDIR, exist_ok=True)
os.makedirs(OUTDIR, exist_ok=True)

SESS: Dict[int, Dict[str, Any]] = {}
GROUP_ONLY = " ".join([])


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def load_state() -> None:
    try:
        with open(STATE_PATH, "rb") as fh:
            data = pickle.load(fh)
        if isinstance(data, dict):
            SESS.update(data)
    except Exception:
        pass


def save_state() -> None:
    try:
        with open(STATE_PATH, "wb") as fh:
            pickle.dump(dict(SESS), fh)
    except Exception as exc:  # pragma: no cover
        log.debug("state save failed: %s", exc)


def sess(uid: int) -> Dict[str, Any]:
    return SESS.setdefault(uid, {})


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (NetworkError, TimedOut, asyncio.TimeoutError)):
        return True
    text = str(exc).lower()
    return any(tok in text for tok in ("query is too old", "query id is invalid",
                                       "already answered", "message is not modified"))


async def safe_answer(query: Any, text: Optional[str] = None,
                      alert: bool = False) -> bool:
    """Callback answers that never blow up on a stale button."""
    try:
        await query.answer(text=text, show_alert=alert)
        return True
    except Exception as exc:
        if not is_transient(exc):
            log.debug("answer failed: %s", exc)
        return False


async def say(update: Update, text: str, kb: Any = None,
              preview: bool = False) -> Any:
    msg = update.effective_message
    try:
        return await msg.reply_text(text, parse_mode=ParseMode.HTML,
                                    reply_markup=kb,
                                    disable_web_page_preview=not preview)
    except BadRequest as exc:
        log.debug("send failed (%s), retrying as plain text", exc)
        return await msg.reply_text(re.sub(r"<[^>]+>", "", text))


def esc(text: str) -> str:
    return html.escape(str(text), quote=False)


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


# --------------------------------------------------------------------------- #
# access
# --------------------------------------------------------------------------- #

# every gated feature goes through this one call -- no second door
_access_gate = keys.gate


async def show_plans(update: Update, gate: Optional[Dict[str, Any]] = None) -> None:
    rows = [[f"{esc(p['label'])} — ${p['usd']}"] for p in plans.menu_rows()]
    tail = ""
    if gate and gate.get("reason") == "banned":
        tail = "\nYou are banned."
    elif gate and gate.get("reason") == "locked":
        tail = "\nYour access is locked."
    await say(update,
              f"{emojis.glyph('lock')} <b>Subscribers only</b>{tail}\n\n"
              "Pick a plan with /buy, or redeem a licence with /redeem CODE.\n"
              "Plans:\n" + "\n".join(r[0] for r in rows))


def gated(func):
    """The one and only gate.  No handler reaches the body without it."""
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id if update.effective_user else 0
        gate = _access_gate(uid)
        if not gate.get("ok"):
            await show_plans(update, gate)
            return None
        return await func(update, context)
    return wrapper


def admin_only(func):
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id if update.effective_user else 0
        if not keys.is_admin(uid):
            await safe_answer(update.callback_query) if update.callback_query else None
            await say(update, f"{emojis.glyph('no')} Owner only.")
            return None
        return await func(update, context)
    return wrapper


# --------------------------------------------------------------------------- #
# free commands
# --------------------------------------------------------------------------- #

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    keys.ensure_user(uid, note=getattr(update.effective_user, "username", "") or "")
    sub = "subscriber" if keys.is_authorised(uid) else "free"
    await say(update,
              f"{emojis.glyph('wave')} <b>ulp-bot</b>\n"
              f"uid <code>{uid}</code> · {sub}\n\n"
              "Ingest ULP dumps, search them, extract keys, check them.\n"
              "/menu for the buttons, /help for every command.")


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("Ingest", callback_data="menu:ingest"),
         InlineKeyboardButton("Extract", callback_data="menu:extract")],
        [InlineKeyboardButton("Check", callback_data="menu:check"),
         InlineKeyboardButton("Plans", callback_data="menu:plans")],
        [InlineKeyboardButton("Stats", callback_data="menu:stats"),
         InlineKeyboardButton("Help", callback_data="menu:help")],
        [InlineKeyboardButton("Emojis", callback_data="menu:emojis",
                              icon_custom_emoji_id=5427168083074628963)],
    ])
    await say(update, f"{emojis.glyph('gear')} <b>Menu</b>", kb=kb)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await say(update, HELP_TEXT)


HELP_TEXT = (
    "<b>Free</b>\n"
    "/start /menu /help /id /login /cancel\n\n"
    "<b>Ingest</b> (subscribers)\n"
    "/batch url1 ; url2 ; …\n"
    "/batchfiles … then /done — many Telegram files, one batch\n"
    "/dumps — what's in the queue and the DB\n"
    "/dumped N — newest N combos\n"
    "/snipe keyword — watch for new files matching a keyword\n"
    "/logs_ulp — extract from a stealer-log archive\n"
    "/coupons — untouched\n\n"
    "<b>Extract</b>\n"
    "/combo kw — substring search (bare /combo = interactive)\n"
    "/combo_mode — combo-only vs full ULP line\n"
    "/keys — the 36 categories\n"
    "/apikeys — every API/AI key as one .txt\n"
    "/ipports — 3389 / 22 / 5900 / proxies\n\n"
    "<b>Check</b>\n"
    "/checktoken VALUE\n"
    "/checkall — file or DB, offline or live, one .txt per type\n"
    "/checkstats — per-type tallies of the 24 h cache\n\n"
    "<b>Pay</b>\n"
    "/plans /buy /status INVxxxx /redeem CODE\n\n"
    "<b>Fun</b>\n"
    "/emojis [kw] — premium emoji ID lookup (live session or built-in bank)"
)


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    await say(update, f"uid <code>{u.id}</code>\nusername: {esc(u.username or '-')}\n"
                      f"plan: {esc(keys.get_user(u.id)['plan'])}\n"
                      f"days left: {keys.remaining_days(u.id)}")


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    await say(update,
              f"{emojis.glyph('key')} You're already identified by Telegram — "
              f"uid <code>{uid}</code>.\n"
              "Nothing to log into. Access is your subscription, not a password.")


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    st = sess(update.effective_user.id)
    st.pop("mode", None)
    st.pop("pending_files", None)
    st.pop("scan", None)
    save_state()
    await say(update, f"{emojis.glyph('ok')} Cancelled.")


# --------------------------------------------------------------------------- #
# ingest
# --------------------------------------------------------------------------- #

async def _ingest_one(update: Update, url: str, uid: int) -> Dict[str, Any]:
    name = f"{uid}_{int(time.time() * 1000)}"
    dest = os.path.join(WORKDIR, name)
    res = await asyncio.to_thread(downloader.fetch, url, dest)
    if not res.get("ok"):
        return {"url": url, "ok": False, "error": res.get("error")}
    try:
        lines = await asyncio.to_thread(extractor.extract_from_file, dest)
        inserted = await asyncio.to_thread(db_dump.insert_combos, lines, url)
        return {"url": url, "ok": True, "lines": len(lines), "inserted": inserted}
    finally:
        shutil.rmtree(dest, ignore_errors=True)


@gated
async def cmd_batch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    urls = combo.split_batch_arg(" ".join(context.args or []))
    if not urls:
        await say(update, "Usage: <code>/batch url1 ; url2 ; …</code>")
        return
    uid = update.effective_user.id
    await say(update, f"{emojis.glyph('down')} {len(urls)} file(s), sequential. This takes a while.")
    reports = []
    for url in urls[:20]:
        reports.append(await _ingest_one(update, url, uid))
    ok = [r for r in reports if r["ok"]]
    text = [f"{emojis.glyph('ok') if r['ok'] else emojis.glyph('no')} "
            f"{esc(r['url'][:80])} — "
            + (f"{r['lines']} lines, {r['inserted']} new" if r["ok"]
               else esc(str(r.get("error"))[:120])) for r in reports]
    await say(update, "\n".join(text) +
              f"\n\nDB now holds <b>{db_dump.count_combos():,}</b> lines.")


@gated
async def cmd_batchfiles(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    st = sess(update.effective_user.id)
    st["mode"] = "batchfiles"
    st["pending_files"] = []
    save_state()
    await say(update, f"{emojis.glyph('folder')} Send files one by one. /done when finished.")


@gated
async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    st = sess(uid)
    pending = st.get("pending_files") or []
    st["mode"] = None
    st["pending_files"] = []
    save_state()
    if not pending:
        await say(update, "Nothing queued. /batchfiles first.")
        return
    total_lines = total_new = 0
    failures = []
    for path in pending:
        try:
            lines = await asyncio.to_thread(extractor.extract_from_file, path)
            new = await asyncio.to_thread(db_dump.insert_combos, lines, "batchfiles")
            total_lines += len(lines)
            total_new += new
        except Exception as exc:
            failures.append(f"{os.path.basename(path)}: {exc}")
        finally:
            shutil.rmtree(path, ignore_errors=True)
    await say(update,
              f"{emojis.glyph('ok')} {len(pending)} file(s): {total_lines} lines, "
              f"{total_new} new.\nDB total: <b>{db_dump.count_combos():,}</b>"
              + ("\nFailed:\n" + "\n".join(esc(f) for f in failures[:5]) if failures else ""))


@gated
async def cmd_dumps(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = db_dump.queue_stats()
    c = db_dump.combo_stats()
    await say(update,
              f"{emojis.glyph('db')} <b>DB</b>\n"
              f"combos: {c['total']:,}\ndomains: {c['domains']:,}\n"
              f"last add: {time.strftime('%Y-%m-%d %H:%M', time.localtime(c['last_added'])) if c['last_added'] else '-'}\n\n"
              f"{emojis.glyph('queue')} <b>Queue</b>\n"
              f"queued {q['queued']} · claimed {q['claimed']} (stale {q['stale']}) · "
              f"done {q['done']} · failed {q['failed']}")


@gated
async def cmd_dumped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    n = 20
    if context.args:
        try:
            n = max(1, min(int(context.args[0]), 200))
        except ValueError:
            pass
    rows = await asyncio.to_thread(db_dump.search_combos, "", n, "line")
    if not rows:
        await say(update, "DB is empty.")
        return
    body = "\n".join(rows)
    if len(body) > 3800:
        body = body[:3800] + "\n…"
    await say(update, f"<b>newest {len(rows)}</b>\n<pre>{esc(body)}</pre>")


@gated
async def cmd_snipe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    kw = " ".join(context.args or []).strip()
    if not kw:
        await say(update, "Usage: <code>/snipe keyword</code>")
        return
    st = sess(update.effective_user.id)
    st["snipe"] = kw.lower()
    st["snipe_hits"] = 0
    save_state()
    await say(update, f"{emojis.glyph('search')} Sniping for <b>{esc(kw)}</b>. "
                      "Matching files get ingested and counted.")


@gated
async def cmd_coupons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await say(update, "Coupons aren't a thing here. Use /redeem CODE for licences.")


@gated
async def cmd_logs_ulp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    st = sess(update.effective_user.id)
    st["mode"] = "logs_ulp"
    save_state()
    await say(update, f"{emojis.glyph('doc')} Send the log archive (zip / rar / 7z).")


# --------------------------------------------------------------------------- #
# extract
# --------------------------------------------------------------------------- #

@gated
async def cmd_combo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    kw = " ".join(context.args or []).strip()
    if not kw:
        sess(uid)["mode"] = "combo_search"
        save_state()
        await say(update, f"{emojis.glyph('search')} Send a keyword.")
        return
    await _send_combos(update, kw)


async def _send_combos(update: Update, kw: str) -> None:
    uid = update.effective_user.id
    mode = sess(uid).get("combo_mode", "line")
    rows = await asyncio.to_thread(db_dump.search_combos, kw, PAGE, mode)
    if not rows:
        await say(update, f"No hits for <b>{esc(kw)}</b>.")
        return
    body = "\n".join(rows)
    title = "combo" if mode == "combo" else "ULP line"
    await say(update, f"<b>{len(rows)} hit(s)</b> · {title}\n<pre>{esc(body[:3600])}</pre>\n"
                      f"{emojis.glyph('info')} /combo_mode switches format.")


@gated
async def cmd_combo_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    cur = sess(uid).get("combo_mode", "line")
    sess(uid)["combo_mode"] = "combo" if cur == "line" else "line"
    save_state()
    await say(update, f"{emojis.glyph('refresh')} Output is now <b>{sess(uid)['combo_mode']}</b>.")


@gated
async def cmd_keys(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    cats = db_dump.key_categories()
    rows, row = [], []
    for i, name in enumerate(cats, 1):
        row.append(InlineKeyboardButton(f"{i}. {name}", callback_data=f"cat:{name}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    await say(update, f"{emojis.glyph('key')} <b>{len(cats)} categories</b>\n"
                      "Tap one to pull it out of the DB.", kb=InlineKeyboardMarkup(rows))


@gated
async def cmd_apikeys(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    started = time.time()
    text = await asyncio.to_thread(_join_db_text)
    found = db_dump.keys_by_type(text)
    wanted = [k for k in found if k not in NEVER_OUT]
    if not wanted:
        await say(update, "Nothing found in the DB yet.")
        return
    path = os.path.join(OUTDIR, f"apikeys_{uid}_{int(started)}.txt")
    with open(path, "w", encoding="utf-8") as fh:
        for kind in wanted:
            fh.write(f"# {kind}\n")
            fh.writelines(v + "\n" for v in found[kind])
    await update.effective_message.reply_document(
        path, filename="apikeys.txt",
        caption=f"{emojis.glyph('key')} {sum(len(found[k]) for k in wanted)} keys, "
                f"{len(wanted)} types.")


NEVER_OUT = {"smtp_password"}


@gated
async def cmd_ipports(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    text = await asyncio.to_thread(_join_db_text)
    rows = db_dump.extract_ip_ports(text, ports=(3389, 22, 5900, 1080, 3128, 8080, 8000, 443))
    if not rows:
        await say(update, "No ip:port rows found.")
        return
    path = os.path.join(OUTDIR, f"ipports_{uid}_{int(time.time())}.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(rows[:200000]))
    await update.effective_message.reply_document(
        path, filename="ipports.txt", caption=f"{len(rows)} rows (rdp/ssh/vnc/proxy).")


def _join_db_text(limit: int = 200000) -> str:
    out: List[str] = []
    for i, line in enumerate(db_dump.iter_combos()):
        if i >= limit:
            break
        out.append(line)
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# check
# --------------------------------------------------------------------------- #

@gated
async def cmd_checktoken(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    value = " ".join(context.args or []).strip()
    if not value:
        await say(update, "Usage: <code>/checktoken VALUE</code>")
        return
    res = await asyncio.to_thread(checkers.check_one, value)
    mark = emojis.glyph("ok") if res.status == "valid" else (
        emojis.glyph("no") if res.status == "invalid" else emojis.glyph("info"))
    await say(update,
              f"{mark} <b>{esc(res.kind)}</b> · {res.status}\n"
              f"<code>{esc(res.value[:120])}</code>\n{esc(res.detail)}")


@gated
async def cmd_checkstats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    stats = checkers.check_stats()
    if not stats["per_type"]:
        await say(update, "Cache is empty.")
        return
    lines = [f"<b>{stats['live']:,} live entries</b> (24 h TTL)"]
    for kind, tallies in sorted(stats["per_type"].items()):
        tot = sum(tallies.values())
        lines.append(f"{esc(kind):<22} {tot:>7}  "
                     f"{tallies.get('valid', 0)}/{tallies.get('invalid', 0)}/"
                     f"{tallies.get('unknown', 0)}")
    await say(update, "<pre>" + esc("\n".join(lines[:40])) + "</pre>")


@gated
async def cmd_checkall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    st = sess(update.effective_user.id)
    st["scan"] = {"stage": "source"}
    save_state()
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("Send a file", callback_data="scan:src:file"),
        InlineKeyboardButton("Use the DB", callback_data="scan:src:db"),
    ]])
    await say(update, f"{emojis.glyph('search')} <b>checkall</b> — where's the input?\n"
                      f"(file ≤ {MAX_INPUT_BYTES // 1024 // 1024} MB, or the combo DB)", kb=kb)


# --------------------------------------------------------------------------- #
# pay
# --------------------------------------------------------------------------- #

async def cmd_plans(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    rows = [[InlineKeyboardButton(f"{p['label']} — ${p['usd']}",
                                  callback_data=f"buy:{p['id']}")]
            for p in plans.menu_rows()]
    avail = [c for c in plans.available_currencies() if c["address"]]
    tail = "Litecoin first, everything else optional."
    if not avail:
        tail = "No payment address configured yet (admin)."
    await say(update, f"{emojis.glyph('money')} <b>Plans</b>\n{tail}",
              kb=InlineKeyboardMarkup(rows))


async def cmd_buy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    plan_id = args[0] if args else "vip_30"
    if plan_id not in plans.PLANS:
        await say(update, "Unknown plan. /plans")
        return
    try:
        inv = plans.new_invoice(update.effective_user.id, plan_id, "LTC")
    except ValueError as exc:
        await say(update, f"{emojis.glyph('warn')} {esc(str(exc))}")
        return
    await say(update, f"<pre>{esc(ltcpay.invoice_text(inv))}</pre>\n"
                      "Send the exact amount, then /status " + inv["inv_id"])


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    if not args:
        rows = plans.user_invoices(update.effective_user.id, 5)
        if not rows:
            await say(update, "No invoices. /plans")
            return
        await say(update, "<b>Recent invoices</b>\n" +
                  "\n".join(f"{r['inv_id']} · {r['plan_id']} · {r['status']} · "
                            f"{r['amount']} {r['currency']}" for r in rows))
        return
    inv = plans.get_invoice(args[0].upper())
    if not inv:
        await say(update, "No such invoice.")
        return
    if len(args) > 1:
        ltcpay.attach_txid(inv["inv_id"], args[1])
        result = await asyncio.to_thread(ltcpay.verify_once, inv["inv_id"])
        await say(update, f"<pre>{esc(ltcpay.invoice_text(plans.get_invoice(inv['inv_id'])))}</pre>\n"
                          f"{esc(str(result.get('status')))}")
        return
    await say(update, f"<pre>{esc(ltcpay.invoice_text(inv))}</pre>\n"
                      "Add the txid to verify: <code>/status " + inv["inv_id"] + " TXID</code>")


async def cmd_redeem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    code = " ".join(context.args or []).strip()
    if not code:
        await say(update, "Usage: <code>/redeem CODE</code>")
        return
    res = await asyncio.to_thread(keys.redeem, update.effective_user.id, code)
    if res.get("ok"):
        await say(update, f"{emojis.glyph('ok')} Redeemed: <b>{esc(res['plan'])}</b>, "
                          f"+{res['days']} days.")
    else:
        await say(update, f"{emojis.glyph('no')} {esc(res.get('reason', 'failed'))}")


# --------------------------------------------------------------------------- #
# admin
# --------------------------------------------------------------------------- #

@admin_only
async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = db_dump.queue_stats()
    c = db_dump.combo_stats()
    await say(update,
              f"{emojis.glyph('crown')} <b>admin</b>\n"
              f"combos {c['total']:,} · domains {c['domains']:,}\n"
              f"queue {q}\n"
              f"check cache {checkers.check_stats()['live']:,} live\n\n"
              "/give <uid> [days] [plan] · /revoke <uid>\n"
              "/ban /unban /lock /unlock <uid>\n"
              "/broadcast <text> · /dumpdb · /forwardump")


@admin_only
async def cmd_give(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    if not args:
        await say(update, "Usage: /give <uid> [days] [plan]")
        return
    uid = int(args[0])
    days = int(args[1]) if len(args) > 1 else 30
    plan = args[2] if len(args) > 2 else "vip"
    res = keys.grant(uid, plan, days, actor=update.effective_user.id)
    await say(update, f"{emojis.glyph('ok')} {uid} → {esc(res['plan'])} "
                      f"until {time.strftime('%Y-%m-%d', time.localtime(res['expires_at']))}")


@admin_only
async def cmd_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = int((context.args or ["0"])[0])
    ok = keys.revoke(uid, actor=update.effective_user.id)
    await say(update, f"{emojis.glyph('ok') if ok else emojis.glyph('no')} {uid}")


def _flag_cmd(flag: str, on: bool):
    @admin_only
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = int((context.args or ["0"])[0])
        ok = keys.set_flag(uid, flag, 1 if on else 0, actor=update.effective_user.id)
        await say(update, f"{emojis.glyph('ok') if ok else emojis.glyph('no')} {uid} {flag}={on}")
    return handler


@admin_only
async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = " ".join(context.args or []).strip()
    if not text:
        await say(update, "Usage: /broadcast <text>")
        return
    sent = failed = 0
    for row in keys.list_active(limit=2000):
        try:
            await context.bot.send_message(row["uid"], text)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
    await say(update, f"{emojis.glyph('ok')} sent {sent}, failed {failed}")


@admin_only
async def cmd_dumpdb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    path = os.path.join(OUTDIR, f"dump_{int(time.time())}.txt")
    def _write() -> int:
        n = 0
        with open(path, "w", encoding="utf-8") as fh:
            for line in db_dump.iter_combos():
                fh.write(line + "\n")
                n += 1
        return n
    n = await asyncio.to_thread(_write)
    await update.effective_message.reply_document(path, filename="dump.txt",
                                                  caption=f"{n} lines")


@admin_only
async def cmd_forwardump(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not os.environ.get("FORWARD_BOT_USERNAME"):
        await say(update, "FORWARD_BOT_USERNAME not set.")
        return
    await say(update, f"{emojis.glyph('up')} Forward drain runs in forward_drain.py "
                      f"→ {esc(os.environ['FORWARD_BOT_USERNAME'])}")


# --------------------------------------------------------------------------- #
# generic message handler (state machine)
# --------------------------------------------------------------------------- #

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    st = sess(uid)
    mode = st.get("mode")
    text = (update.effective_message.text or "").strip()

    if mode == "combo_search":
        st["mode"] = None
        if not _access_gate(uid).get("ok"):
            await show_plans(update)
            return
        await _send_combos(update, text)
        return

    if mode == "scan_txid":
        st["mode"] = None
        inv_id = st.get("scan_inv")
        if inv_id:
            ltcpay.attach_txid(inv_id, text)
            res = await asyncio.to_thread(ltcpay.verify_once, inv_id)
            await say(update, esc(str(res.get("status"))))
        return

    low = text.lower()
    st["snipe"] = low if low.startswith("snipe:") else st.get("snipe")
    save_state()
    await say(update, f"{emojis.glyph('info')} /help for commands.")


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    st = sess(uid)
    doc = update.effective_message.document
    if doc is None:
        return
    if doc.file_size and doc.file_size > MAX_INPUT_BYTES and st.get("mode") != "logs_ulp":
        await say(update, f"{emojis.glyph('warn')} That's "
                          f"{human_bytes(doc.file_size)}; limit is "
                          f"{human_bytes(MAX_INPUT_BYTES)} for checkall. "
                          "Queue big ones through /batchfiles for the worker.")
        return

    path = os.path.join(WORKDIR, f"{uid}_{doc.file_unique_id}_{doc.file_name or 'file'}")
    tg = await doc.get_file()
    await tg.download_to_drive(path)

    if st.get("mode") == "batchfiles":
        st.setdefault("pending_files", []).append(path)
        save_state()
        await say(update, f"{emojis.glyph('folder')} +1 "
                          f"({len(st['pending_files'])} queued). /done when finished.")
        return

    if st.get("mode") == "logs_ulp":
        st["mode"] = None
        saved = save_state()
        try:
            if not _access_gate(uid).get("ok"):
                await show_plans(update)
                return
            from archiver import unpack

            root, files = await asyncio.to_thread(unpack, path)
            try:
                buckets = await asyncio.to_thread(logparser.parse_tree, root)
                total_new = 0
                for bucket, lines in buckets.items():
                    total_new += await asyncio.to_thread(db_dump.insert_combos, lines, bucket)
                await say(update,
                          f"{emojis.glyph('ok')} log archive parsed\n" +
                          "\n".join(f"{esc(k)}: {len(v):,}" for k, v in buckets.items()) +
                          f"\nnew: {total_new:,}")
            finally:
                shutil.rmtree(root, ignore_errors=True)
        finally:
            shutil.rmtree(path, ignore_errors=True)
        return

    if st.get("mode") == "scan_file":
        st["mode"] = None
        await _scan_from_path(update, path)
        return

    await say(update, f"{emojis.glyph('info')} File received. Use /batchfiles or /logs_ulp "
                      "so I know what to do with it.")


# --------------------------------------------------------------------------- #
# checkall pipeline
# --------------------------------------------------------------------------- #

async def _scan_from_path(update: Update, path: str) -> None:
    uid = update.effective_user.id
    st = sess(uid)
    if not _access_gate(uid).get("ok"):
        await show_plans(update)
        return
    text = await asyncio.to_thread(lambda: "\n".join(extractor.extract_from_file(path)))
    st["scan"] = {"stage": "scope", "pairs": db_dump.all_keys(text)}
    save_state()
    shutil.rmtree(path, ignore_errors=True)
    await _ask_scope(update, len(st["scan"]["pairs"]))


async def _ask_scope(update: Update, count: int) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("Offline only", callback_data="scan:scope:offline"),
         InlineKeyboardButton("Offline + live all", callback_data="scan:scope:all")],
        [InlineKeyboardButton("Pick live types", callback_data="scan:scope:pick")],
    ])
    await say(update, f"{emojis.glyph('search')} <b>{count:,}</b> key(s) found. Scope?", kb=kb)


async def cb_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    q = update.callback_query
    uid = q.from_user.id
    st = sess(uid)
    scan = st.setdefault("scan", {})
    _, _, arg = q.data.split(":", 2)
    await safe_answer(q)

    if arg == "file":
        st["mode"] = "scan_file"
        save_state()
        await q.edit_message_text("Send the file now.")
        return

    if arg == "db":
        text = await asyncio.to_thread(_join_db_text)
        scan["pairs"] = db_dump.all_keys(text)
        scan["stage"] = "scope"
        save_state()
        await _ask_scope(update, len(scan["pairs"]))
        return

    if not _access_gate(uid).get("ok"):
        await show_plans(update)
        return

    if arg in ("offline", "all"):
        scan["scope"] = arg
        scan["stage"] = "run"
        save_state()
        await asyncio.to_thread(_run_scan, uid)
        await _deliver_scan(update, uid)
        return

    if arg == "pick":
        scan["scope"] = "pick"
        scan["types"] = set()
        scan["stage"] = "pick"
        save_state()
        await q.edit_message_text("Pick the live types to probe:",
                                  reply_markup=_type_keyboard(set()))
        return

    if arg == "go":
        scan["stage"] = "run"
        save_state()
        await asyncio.to_thread(_run_scan, uid)
        await _deliver_scan(update, uid)
        return


def _type_keyboard(selected: set) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    rows, row = [], []
    for kind in checkers.LIVE_TYPES:
        mark = "✅ " if kind in selected else ""
        row.append(InlineKeyboardButton(mark + kind, callback_data=f"scan:t:{kind}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("Run", callback_data="scan:go")])
    return InlineKeyboardMarkup(rows)


async def cb_scan_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    scan = sess(uid).setdefault("scan", {})
    kind = q.data.split(":", 2)[2]
    chosen = set(scan.get("types") or set())
    chosen.symmetric_difference_update({kind})
    scan["types"] = chosen
    save_state()
    await safe_answer(q, f"{kind}: {'on' if kind in chosen else 'off'}")
    try:
        await q.edit_message_reply_markup(reply_markup=_type_keyboard(chosen))
    except BadRequest:
        pass


def _run_scan(uid: int) -> Dict[str, Any]:
    st = SESS.setdefault(uid, {})
    scan = st.get("scan") or {}
    pairs = scan.get("pairs") or []
    scope = scan.get("scope", "offline")
    out_dir = os.path.join(OUTDIR, f"scan_{uid}_{int(time.time())}")
    os.makedirs(out_dir, exist_ok=True)
    accept = sorted(scan.get("types") or []) if scope == "pick" else None
    report = checkers.run_checks(
        pairs,
        live=(scope != "offline"),
        accept=accept,
    )
    files = _emit_results(out_dir, report.results)
    scan["files"] = files
    scan["summary"] = report.summary()
    st["scan"] = scan
    save_state()
    return scan["summary"]


def _emit_results(out_dir: str, results: Sequence[checkers.Result]) -> List[str]:
    by_type: Dict[str, List[str]] = {}
    for res in results:
        by_type.setdefault(res.kind, []).append(res.row())
    files: List[str] = []
    for kind, rows in sorted(by_type.items()):
        for i in range(0, len(rows), 2000):
            chunk = rows[i: i + 2000]
            body = "\n".join(chunk)
            if len(body.encode()) > FILE_SLICE:
                chunk = chunk[: max(1, len(chunk) // 2)]
                body = "\n".join(chunk)
            suffix = "" if i == 0 else f"_{(i // 2000) + 1}"
            path = os.path.join(out_dir, f"{kind}{suffix}.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(body + "\n")
            files.append(path)
            if len(files) >= MAX_RESULT_FILES:
                return files
    return files


async def _deliver_scan(update: Update, uid: int) -> None:
    scan = sess(uid).get("scan") or {}
    summary = scan.get("summary") or {}
    counts = summary.get("counts") or {}
    await say(update,
              f"{emojis.glyph('ok')} <b>checkall done</b>\n"
              f"valid {counts.get('valid', 0):,} · invalid {counts.get('invalid', 0):,} · "
              f"unknown {counts.get('unknown', 0):,}\n"
              f"calls {summary.get('calls', 0)} · cache {summary.get('cache_hits', 0)} · "
              f"offline-invalid {summary.get('offline_invalid', 0)}\n"
              f"scope: {esc(str(scan.get('scope', 'offline')))}")
    for path in scan.get("files", [])[:MAX_RESULT_FILES]:
        try:
            await update.effective_message.reply_document(
                path, filename=os.path.basename(path))
        except Exception as exc:
            log.debug("deliver failed: %s", exc)


async def cb_buy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await safe_answer(q)
    plan_id = q.data.split(":", 1)[1]
    try:
        inv = plans.new_invoice(q.from_user.id, plan_id, "LTC")
    except ValueError as exc:
        await q.edit_message_text(f"Can't invoice right now: {exc}")
        return
    await q.edit_message_text(ltcpay.invoice_text(inv))


async def cb_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await safe_answer(q)
    key = q.data.split(":", 1)[1]
    if key == "emojis":
        await _emoji_prompt(update, q)
        return
    text = {
        "ingest": "/batch url1 ; url2\n/batchfiles … /done\n/dumps /dumped N",
        "extract": "/combo kw\n/keys\n/apikeys\n/ipports",
        "check": "/checktoken VALUE\n/checkall\n/checkstats",
        "plans": "/plans /buy /status",
        "stats": f"combos {db_dump.count_combos():,}\nqueue {db_dump.queue_stats()}",
        "help": HELP_TEXT,
    }.get(key, HELP_TEXT)
    await q.edit_message_text(text, parse_mode=ParseMode.HTML)


async def cb_category(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await safe_answer(q)
    kind = q.data.split(":", 1)[1]
    if not keys.gate(q.from_user.id).get("ok"):
        await show_plans(update)
        return
    text = await asyncio.to_thread(_join_db_text)
    found = db_dump.keys_by_type(text).get(kind, [])[:50]
    if not found:
        await q.edit_message_text(f"No {kind} in the DB yet.")
        return
    await q.edit_message_text(f"<b>{esc(kind)}</b> ({len(found)})\n"
                              f"<pre>{esc(chr(10).join(found))[:3500]}</pre>",
                              parse_mode=ParseMode.HTML)


# --------------------------------------------------------------------------- #
# premium emoji ID lookup — Nexa style: <tg-emoji> tags + premium icons on the
# buttons. Live MTProto search via the owner user session; falls back to the
# built-in verified bank (works with no session at all) on any failure.
# --------------------------------------------------------------------------- #

import inspect as _inspect
from telegram import InlineKeyboardButton as _IKB

# The live Render image may run an older PTB that lacks `style` (and even
# `icon_custom_emoji_id`). Feature-detect once at import and only pass the
# kwargs the installed PTB actually accepts — a button build must never be
# able to crash the /emojis handler.
_IKB_PARAMS = set(_inspect.signature(_IKB.__init__).parameters)


def _ibutton(text: str, callback_data: str = None, style: str = None,
             icon: Optional[int] = None) -> "_IKB":
    """InlineKeyboardButton that tolerates old and new PTB builds."""
    kwargs = {"callback_data": callback_data}
    if icon is not None and "icon_custom_emoji_id" in _IKB_PARAMS:
        kwargs["icon_custom_emoji_id"] = icon
    if style is not None and "style" in _IKB_PARAMS:
        kwargs["style"] = style
    return _IKB(text, **kwargs)


_EMOJI_GRID_LIMIT = 48
_EMOJI_SAMPLES = ("gem", "fire", "sparkles", "crown", "check", "star")
_EMOJI_META: Dict[int, Dict[str, Any]] = {}  # doc id -> live details cache


def _bank(name: str) -> Dict[str, Any]:
    for e in emoji_search.BANK:
        if e["name"] == name:
            return e
    raise KeyError(name)


def _tg_emoji(doc_id: int, glyph: str) -> str:
    """Telegram's <tg-emoji> HTML tag — renders the premium emoji inline."""
    return f'<tg-emoji emoji-id="{doc_id}">{glyph}</tg-emoji>'


async def _emoji_show(update, q, text: str, kb=None) -> None:
    if q is not None:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML,
                                  reply_markup=kb)
    else:
        await say(update, text, kb=kb)


def _emoji_sample_kb():
    from telegram import InlineKeyboardMarkup
    entries = [e for n in _EMOJI_SAMPLES
               for e in emoji_search.catalog_search(n)[:1]]
    rows = [[_ibutton(e["name"], f"emojis:kw:{e['name']}",
                      style="success", icon=e["id"])
             for e in row]
            for row in emoji_search.chunk(entries, 3)]
    return InlineKeyboardMarkup(rows)


def _emoji_back_btn():
    b = _bank("back")
    return _ibutton(f"{b['glyph']} New search", "emojis:back",
                    style="danger", icon=b["id"])


async def _emoji_prompt(update, q) -> None:
    gem = _bank("gem")
    text = (f'{_tg_emoji(gem["id"], gem["glyph"])} <b>Premium emoji search</b>\n'
            f'Send a keyword or tap a sample — buttons wear the real '
            f'premium icons.\n'
            f'Live search rides the owner user session; the built-in bank '
            f'({len(emoji_search.BANK)} verified IDs) always works.\n\n'
            f'<code>/emojis fire</code> works too.')
    await _emoji_show(update, q, text, kb=_emoji_sample_kb())


async def _emoji_no_match(update, q, keyword: str) -> None:
    gem = _bank("gem")
    text = (f'{_tg_emoji(gem["id"], gem["glyph"])} No premium emoji match '
            f'<b>{esc(keyword)}</b>. Try a sample or a shorter keyword:')
    await _emoji_show(update, q, text, kb=_emoji_sample_kb())


async def _emoji_grid(update, q, keyword: str, doc_ids: List[int],
                     source: str) -> None:
    gem = _bank("gem")
    top = doc_ids[:_EMOJI_GRID_LIMIT]
    from telegram import InlineKeyboardMarkup
    rows = []
    for row in emoji_search.chunk(top, 3):
        btns = []
        for i in row:
            meta = _EMOJI_META.get(i) or {}
            entry = emoji_search.bank_entry(i)
            label = meta.get("alt") or (entry["name"] if entry else "custom emoji")
            btns.append(_ibutton(label, f"emojis:id:{i}", icon=i))
        rows.append(btns)
    rows.append([_emoji_back_btn()])
    more = f" (showing {len(top)})" if len(doc_ids) > len(top) else ""
    src = "live session" if source == "live" else "built-in bank"
    text = (f'{_tg_emoji(gem["id"], gem["glyph"])} <b>{esc(keyword)}</b> — '
            f'{len(doc_ids)} premium emoji{more} · via {src}\n'
            f'Tap for the ID:')
    await _emoji_show(update, q, text, kb=InlineKeyboardMarkup(rows))


async def _run_emoji_search(update, keyword: str, q) -> None:
    keyword = (keyword or "").strip()
    if not keyword:
        await _emoji_prompt(update, q)
        return
    if emoji_search.available():
        searcher = emoji_search.get_searcher()
        try:
            ids = await searcher.search(keyword)
        except Exception as exc:
            log.warning("live emoji search failed, using built-in bank: %s",
                        exc)
            ids = []
        if ids:
            top = ids[:_EMOJI_GRID_LIMIT]
            try:
                _EMOJI_META.update(await searcher.details(top))
            except Exception as exc:
                log.warning("emoji details failed: %s", exc)
            await _emoji_grid(update, q, keyword, top, "live")
            return
    hits = emoji_search.catalog_search(keyword)
    if not hits:
        await _emoji_no_match(update, q, keyword)
        return
    await _emoji_grid(update, q, keyword, [e["id"] for e in hits], "bank")


async def _emoji_detail(q, doc_id: int) -> None:
    entry = emoji_search.bank_entry(doc_id)
    meta = _EMOJI_META.get(doc_id) or {}
    name = meta.get("alt") or (entry["name"] if entry else "custom emoji")
    glyph = (entry or {}).get("glyph") or "🔎"
    free = meta.get("free")
    kind = "free" if free is True else (
        "premium" if free is False or entry else "custom")
    mime = meta.get("mime") or ""
    anim = " · animated" if "anim" in mime or "video" in mime else ""
    text = (f'{_tg_emoji(doc_id, glyph)} <b>{esc(name)}</b> · {kind}{anim}\n'
            f'Link:\n<pre>{emoji_search.link(doc_id)}</pre>\n'
            f'ID (copy):\n<pre>{doc_id}</pre>\n'
            f'Button icon: <code>icon_custom_emoji_id={doc_id}</code>')
    from telegram import InlineKeyboardMarkup
    kb = InlineKeyboardMarkup([[_emoji_back_btn()]])
    await q.edit_message_text(text, parse_mode=ParseMode.HTML,
                              reply_markup=kb)


async def cmd_emojis(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyword = " ".join(context.args or [])
    if keyword:
        await _run_emoji_search(update, keyword, None)
    else:
        await _emoji_prompt(update, None)


async def cb_emojis(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await safe_answer(q)
    parts = q.data.split(":", 2)
    kind = parts[1] if len(parts) > 1 else "back"
    if kind == "kw":
        await _run_emoji_search(update,
                                parts[2] if len(parts) > 2 else "", q)
    elif kind == "id" and len(parts) > 2 and parts[2].isdigit():
        await _emoji_detail(q, int(parts[2]))
    else:
        await _emoji_prompt(update, q)


# --------------------------------------------------------------------------- #
# errors + wiring
# --------------------------------------------------------------------------- #

async def on_error(update: Any, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if err is None:
        return
    if is_transient(err):
        log.debug("transient: %s", err)
        return
    log.exception("handler error", exc_info=err)


def build_app() -> Application:
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .get_updates_read_timeout(40.0)
        .pool_timeout(5.0)
        .connection_pool_size(2)
        .concurrent_updates(True)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("login", cmd_login))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("emojis", cmd_emojis))

    app.add_handler(CommandHandler("batch", cmd_batch))
    app.add_handler(CommandHandler("batchfiles", cmd_batchfiles))
    app.add_handler(CommandHandler("done", cmd_done))
    app.add_handler(CommandHandler("dumps", cmd_dumps))
    app.add_handler(CommandHandler("dumped", cmd_dumped))
    app.add_handler(CommandHandler("snipe", cmd_snipe))
    app.add_handler(CommandHandler("logs_ulp", cmd_logs_ulp))
    app.add_handler(CommandHandler("coupons", cmd_coupons))

    app.add_handler(CommandHandler("combo", cmd_combo))
    app.add_handler(CommandHandler("combo_mode", cmd_combo_mode))
    app.add_handler(CommandHandler("keys", cmd_keys))
    app.add_handler(CommandHandler("apikeys", cmd_apikeys))
    app.add_handler(CommandHandler("ipports", cmd_ipports))

    app.add_handler(CommandHandler("checktoken", cmd_checktoken))
    app.add_handler(CommandHandler("checkall", cmd_checkall))
    app.add_handler(CommandHandler("checkstats", cmd_checkstats))

    app.add_handler(CommandHandler("plans", cmd_plans))
    app.add_handler(CommandHandler("buy", cmd_buy))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("redeem", cmd_redeem))

    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("give", cmd_give))
    app.add_handler(CommandHandler("revoke", cmd_revoke))
    app.add_handler(CommandHandler("ban", _flag_cmd("banned", True)))
    app.add_handler(CommandHandler("unban", _flag_cmd("banned", False)))
    app.add_handler(CommandHandler("lock", _flag_cmd("locked", True)))
    app.add_handler(CommandHandler("unlock", _flag_cmd("locked", False)))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("dumpdb", cmd_dumpdb))
    app.add_handler(CommandHandler("forwardump", cmd_forwardump))

    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(cb_scan, pattern=r"^scan:(src|scope|go)"))
    app.add_handler(CallbackQueryHandler(cb_scan_type, pattern=r"^scan:t:"))
    app.add_handler(CallbackQueryHandler(cb_buy, pattern=r"^buy:"))
    app.add_handler(CallbackQueryHandler(cb_menu, pattern=r"^menu:"))
    app.add_handler(CallbackQueryHandler(cb_category, pattern=r"^cat:"))
    app.add_handler(CallbackQueryHandler(cb_emojis, pattern=r"^emojis:"))

    app.add_error_handler(on_error)
    return app


def start_inline_drain() -> None:
    """Run the claim loop beside the bot (single-worker deploys).

    ON by default (single-worker deploys must drain their own queue; the
    live Render service sets no env vars at all).  Disable with
    INLINE_DRAIN=0/false when dedicated drain processes run instead.  Safe
    either way: claims are transactional, so extra drain processes never
    duplicate work — they just idle.
    """
    if (os.environ.get("INLINE_DRAIN", "1") or "1").strip().lower() not in ("1", "true", "yes"):
        return

    def _run() -> None:
        try:
            drain_queue.worker_main()
        except Exception:
            log.exception("inline drain stopped")

    threading.Thread(target=_run, name="inline-drain", daemon=True).start()
    log.info("inline drain started")


def main() -> None:  # pragma: no cover
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN not set")
    log.info("Bot starting…")     # first line must appear before any DB work
    db_dump.init_db()
    db_dump.start_combo_backfill()   # background: never blocks polling startup
    load_state()
    start_inline_drain()
    build_app().run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":  # pragma: no cover
    main()
