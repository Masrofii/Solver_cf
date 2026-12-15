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


def _load_env_file(path: str = ".env") -> None:
    """Load .env for local runs; real environment variables always win."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))
    except OSError:
        pass


_load_env_file()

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
                      extract_all_from_file as combo_extract_all_file, get_stats)
from archiver import extract as arc_extract, read_txt_lines, is_archive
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
from emojis import e, esc

logger = logging.getLogger(__name__)
logging.basicConfig(format="%(asctime)s %(levelname)s — %(message)s",
                    level=logging.INFO)
# httpx logs full request URLs, which contain the bot token — keep it quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Long-running background jobs keyed by user id (kept outside persisted
# user_data — PicklePersistence cannot serialize asyncio.Task objects).
_DUMPDB_TASKS: dict[int, asyncio.Task] = {}

# Forward-receiver bot (dedicated fast MTProto client, e.g. @Hmc_kitty_bot).
# The user session forwards channel files to it; it downloads + dedupes.
_FORWARD_CLIENT = None
_FORWARD_STATS = {"received": 0, "added": 0, "last_at": 0.0}
_FORWARD_ACTIVE_FLAG = False  # pause bulk drainer while a snipe/forward runs

MAX_TG_FILE    = 20 * 1024 * 1024       # 20 MB Telegram Bot-API limit
MAX_LINK_MB    = 500
MAX_FILE_BYTES = 200 * 1024 ** 3        # 200 GB hard cap per file
DISK_RESERVE   = 512 * 1024 * 1024     # keep 512 MB free at all times
LARGE_TXT_BYTES = 25 * 1024 * 1024     # bigger txt loads stream from disk
STREAM_RESULT_LIMIT = 250_000          # max combos per stream extract
PREVIEW_LINES  = 12
PROGRESS_UPDATE_INTERVAL = 1            # seconds between progress bar edits
DONE_BAR_PAUSE = 0.8                    # seconds the 100% bar stays visible before ✅ message


# ── States ────────────────────────────────────────────────────────────────────
class S:
    IDLE          = "IDLE"
    WAIT_PASS     = "WAIT_PASS"       # waiting for archive password text
    WAIT_KEYWORD  = "WAIT_KEYWORD"    # waiting for keyword(s) input
    WAIT_COMBO    = "WAIT_COMBO"      # /combo -> waiting for keyword
    BATCH         = "BATCH"           # /batch URL mode active
    COLLECT_FILES = "COLLECT_FILES"   # /batchfiles - collecting files before processing
    ADM_GIVE_ID   = "ADM_GIVE_ID"     # admin panel: waiting for target user id
    ADM_REVOKE_ID = "ADM_REVOKE_ID"   # admin panel: waiting for target user id
    ADM_BAN_ID    = "ADM_BAN_ID"       # admin panel: waiting for target user id
    ADM_UNBAN_ID  = "ADM_UNBAN_ID"     # admin panel: waiting for target user id
    ADM_BROADCAST = "ADM_BROADCAST"   # admin panel: waiting for broadcast text
    ADM_ADDR      = "ADM_ADDR"         # admin panel: waiting for new crypto address


# ── Keyboards ──────────────────────────────────────────────────────────────────

def _kb_password(batch_info: dict = None):
    rows = [[
        InlineKeyboardButton("🔓 No Password",  callback_data="pass_none"),
        InlineKeyboardButton("🔐 Has Password", callback_data="pass_yes"),
    ]]
    if batch_info:
        current = batch_info["current"]
        total   = batch_info["total"]
        rows.append([
            InlineKeyboardButton(
                f"⏭ Skip File ({current}/{total})",
                callback_data="next_file",
            )
        ])
    return InlineKeyboardMarkup(rows)


def _kb_domains(top_domains: list, batch_info: dict = None) -> InlineKeyboardMarkup:
    """Build simple keyboard: Extract All + Done (+ Next File if batch)."""
    rows = [
        [InlineKeyboardButton("📥 Extract All", callback_data="extract_all")],
        [InlineKeyboardButton("✅ Done",         callback_data="done")],
    ]
    if batch_info:
        current = batch_info["current"]
        total   = batch_info["total"]
        rows.append([
            InlineKeyboardButton(
                f"➡️ Next File ({current}/{total})",
                callback_data="next_file",
            )
        ])
    return InlineKeyboardMarkup(rows)


def _kb_combo_mode(current: str):
    def mark(key):
        return "✅ " if current == key else ""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"{mark('combo')}user:pass", callback_data="mode_combo"),
            InlineKeyboardButton(f"{mark('full')}url:user:pass", callback_data="mode_full"),
        ],
        [
            InlineKeyboardButton(f"{mark('mail_pass')}mail:pass", callback_data="mode_mail_pass"),
            InlineKeyboardButton(f"{mark('user_pass')}user (no @)", callback_data="mode_user_pass"),
        ],
        [
            InlineKeyboardButton(f"{mark('phone_pass')}phone:pass", callback_data="mode_phone_pass"),
            InlineKeyboardButton(f"{mark('id_pass')}id:pass", callback_data="mode_id_pass"),
        ],
        [
            InlineKeyboardButton(f"{mark('all')}ALL formats", callback_data="mode_all"),
        ],
    ])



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
        free = shutil.disk_usage(_data_base()).free / (1024 ** 3)
        return f"CPU: {cpu:.1f}% │ RAM: {ram:.1f}% │ Free: {free:.2f} GiB"
    except Exception:
        return ""


def _disk_free() -> str:
    """Return free disk space on /tmp as a human-readable string."""
    try:
        free = shutil.disk_usage(_data_base()).free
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
        free = shutil.disk_usage(_data_base()).free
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
    """Format seconds into human-readable ETA string."""
    if seconds <= 0 or seconds > 86400:
        return "—"
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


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
        eta     = (total - done) / speed
        eta_str = _eta_str(eta)
        pct     = done * 100 // total
        base = (f"⏳ {_bar(pct)}  {_fmt_size(done)} / {_fmt_size(total)}"
                f"  •  {spd_str}  •  ETA {eta_str}")
    elif total:
        pct  = done * 100 // total
        base = f"⏳ {_bar(pct)}  {_fmt_size(done)} / {_fmt_size(total)}"
    else:
        SNAKE = 4
        W     = 12
        pos   = int(done / (50 * 1_048_576)) % (W + SNAKE)
        bar   = "".join("█" if pos <= i < pos + SNAKE else "░" for i in range(W))
        base  = f"⏳ {bar}  {_fmt_size(done)}  •  {spd_str}"

    if mode_label:
        base += f"  [{mode_label}]"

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
            base += "\n" + "  •  ".join(parts)

    return base


def _mode(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    return ctx.user_data.get("combo_mode", "combo")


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

def _data_base() -> str:
    """Scratch/download dir: the 1000 GB persistent disk on Render (/data),
    falling back to the system temp dir locally."""
    return "/data" if os.path.isdir("/data") else tempfile.gettempdir()


def _mkdtemp(prefix: str = "combo_") -> str:
    return tempfile.mkdtemp(prefix=prefix, dir=_data_base())


def _make_tmp(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    tmp = ctx.user_data.get("tmp_dir")
    if not tmp or not os.path.isdir(tmp):
        tmp = _mkdtemp(prefix="combo_")
        ctx.user_data["tmp_dir"] = tmp
    return tmp


async def _extract_with_progress(msg, ctx, lines, keyword, full_ln: bool, source_name: str):
    """Run combo extract with live progress board (lines / hits / ETA / keyword)."""
    import time as _time
    total = len(lines) if lines else 0
    status = await msg.reply_text(
        f"🔍 Extracting…\n"
        f"{'━' * 23}\n"
        f"[░░░░░░░░░░░░░░░░░░░░] 0%\n"
        f"📄 Lines  •• 0 / {total:,}\n"
        f"✅ Hits   •• 0\n"
        f"⚡ Speed  •• —\n"
        f"⏳ ETA    •• —\n"
        f"🔑 Key    •• {keyword or 'ALL'}\n"
        f"{'━' * 23}"
    )
    state = {"last": 0.0, "t0": _time.time()}

    def progress(done, tot, hits):
        state["done"] = done
        state["tot"] = tot
        state["hits"] = hits

    # run in thread; poll state and edit message
    loop = asyncio.get_event_loop()
    fut = loop.run_in_executor(
        None,
        lambda: (
            combo_extract_all(lines, full_ln, progress)
            if not keyword or keyword.lower() in ("all", "*")
            else combo_extract(lines, keyword, full_ln, progress)
        ),
    )
    while not fut.done():
        await asyncio.sleep(0.8)
        now = _time.time()
        if now - state["last"] < 0.7:
            continue
        state["last"] = now
        done = state.get("done", 0)
        tot = state.get("tot", total) or total or 1
        hits = state.get("hits", 0)
        elapsed = max(0.1, now - state["t0"])
        speed = done / elapsed
        left = max(0, tot - done)
        eta = left / speed if speed > 0 else 0
        pct = int(100 * done / tot) if tot else 0
        bar_n = min(20, int(20 * pct / 100))
        bar = "█" * bar_n + "░" * (20 - bar_n)
        eta_m, eta_s = divmod(int(eta), 60)
        text = (
            f"🔍 Extracting…\n"
            f"{'━' * 23}\n"
            f"[{bar}] {pct}%\n"
            f"📄 Lines  •• {done:,} / {tot:,}\n"
            f"✅ Hits   •• {hits:,}\n"
            f"⚡ Speed  •• {speed:,.0f} lines/s\n"
            f"⏳ ETA    •• {eta_m}m {eta_s:02d}s\n"
            f"🔑 Key    •• {keyword or 'ALL'}\n"
            f"🧩 Mode   •• {_mode(ctx)}\n"
            f"{'━' * 23}"
        )
        try:
            await status.edit_text(text)
        except Exception:
            pass
    results, label = await fut
    results = _filter_mode_results(results, _mode(ctx))
    elapsed = _time.time() - state["t0"]
    hits = len(results)
    try:
        await status.edit_text(
            f"✅ Done · {elapsed:.1f}s\n"
            f"{'━' * 23}\n"
            f"📄 Lines  •• {total:,}\n"
            f"✅ Hits   •• {hits:,}\n"
            f"🔑 Key    •• {keyword or 'ALL'}\n"
            f"🧩 Mode   •• {_mode(ctx)}\n"
            f"{'━' * 23}"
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
        await msg.reply_text(
            f"❌ No combos found for {label} in `{source_name}`.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    await msg.reply_markdown(f"✅ {label} — `{count:,}` combos")

    safe    = label.strip('"@').replace(".", "_")[:30]
    outname = f"{source_name.rsplit('.', 1)[0]}_{safe}.txt"
    await ctx.bot.send_document(
        chat_id  = msg.chat.id,
        document = io.BytesIO("\n".join(results).encode()),
        filename = outname,
        caption  = f"🗂 {label} • {count:,} combos",
    )


async def _stream_extract(msg, ctx: ContextTypes.DEFAULT_TYPE, fpath: str,
                          fname: str, keyword: str, full_ln: bool):
    """Extract from an on-disk file without loading it into RAM."""
    kw = (keyword or "").strip()
    if not kw or kw.lower() in ("all", "*"):
        results, label = await asyncio.to_thread(
            combo_extract_all_file, fpath, full_ln, STREAM_RESULT_LIMIT)
    else:
        results, label = await asyncio.to_thread(
            combo_extract_file, fpath, kw, full_ln, STREAM_RESULT_LIMIT)
    capped = len(results) >= STREAM_RESULT_LIMIT
    results = _filter_mode_results(results, _mode(ctx))
    await _send_results(msg, ctx, results, label, fname)
    if capped:
        await msg.reply_text(
            f"⚠️ Stopped at {STREAM_RESULT_LIMIT:,} combos — use a more "
            "specific keyword for a smaller result.")
    return results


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
    "3d":  "3 days full access",
    "7d":  "7 days full access",
    "14d": "14 days full access · best value",
}

_VIP_PERKS = (
    "♾️ Unlimited extractions & downloads\n"
    "⚡ Priority processing — no queue\n"
    "📦 Batch links & batch Telegram files\n"
    "🗜️ Archive support (.zip .rar .7z)\n"
    "🤖 Auto VIP activation on payment"
)


def _plans_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for code, pl in plans.PLANS.items():
        em = _PLAN_EMOJI.get(code, "💎")
        rows.append([InlineKeyboardButton(
            f"{em} {pl['label']} — ${pl['price']} 💳", callback_data=f"buy:{code}")])
    rows.append([InlineKeyboardButton("📊 My status 📋", callback_data="status")])
    rows.append([InlineKeyboardButton("🎁 I have a key 🔑", callback_data="havekey")])
    return InlineKeyboardMarkup(rows)


async def send_plans(message, note: str = ""):
    note = (esc(note.replace("`", "").replace("*", "")) + "\n\n") if note else ""
    lines = [
        f"{note}"
        f"{e('diamond')} <b>ULP PREMIUM PLANS</b> {e('fire')}",
        f"<i>Instant VIP · pay with Litecoin · 100% automatic</i>",
        "",
    ]
    for code, pl in plans.PLANS.items():
        em = _PLAN_EMOJI.get(code, "💎")
        lines.append(
            f"{em} <b>{esc(pl['label'])}</b> — <b>${pl['price']}</b> "
            f"<i>({_PLAN_FEATURES.get(code, '')})</i>"
        )
    lines += [
        "",
        f"{e('spark')} <b>Every VIP plan includes:</b>",
        _VIP_PERKS,
        f"{e('free')} <b>Free tier:</b> {FREE_DAILY_LIMIT} extraction/download per day.",
        f"{e('key')} Have a key? Tap <b>🎁 I have a key</b> or use <code>/redeem KEY</code>.",
        "",
        f"{e('cart')} <b>Pick a plan below to pay with Litecoin 👇</b>",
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
            f"{e('crown')} You are an <b>admin</b> — unlimited access, no limits.")
        return
    if st["authorised"] and not st["expires_at"]:
        await reply_html(update.effective_message,
            f"{e('diamond')} You have <b>LIFETIME</b> VIP access {e('crown')}\n"
            f"{e('bolt')} Unlimited · no queue · priority processing.")
        return
    if st["authorised"] and st["expires_at"]:
        await reply_html(update.effective_message,
            f"{e('ok')} <b>VIP active</b> — plan <b>{esc(st['plan'])}</b>\n"
            f"{e('alarm')} Until <code>{st['expires_at'][:10]}</code> (UTC)\n"
            f"{e('bolt')} Unlimited + no queue. Extend anytime with /buy.")
        return
    left = free_uses_left(uid)
    await send_plans(update.effective_message,
                     note=f"Free tier: {left}/{FREE_DAILY_LIMIT} use left today.")


def _start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💎 Plans & Pricing 💳", callback_data="goto_plans")],
        [InlineKeyboardButton("📊 My Status 📋", callback_data="status"),
         InlineKeyboardButton("📖 Help ❓", callback_data="goto_help")],
    ])


def _main_menu_keyboard() -> InlineKeyboardMarkup:
    """Rich main menu with every feature behind buttons."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔎 Search DB (/combo)", callback_data="menu_combo")],
        [InlineKeyboardButton("🔑 Extract Keys (/keys)", callback_data="menu_keys")],
        [InlineKeyboardButton("📂 ULP Dumps (/dumps)", callback_data="menu_dumps")],
        [InlineKeyboardButton("📊 DB & System Stats", callback_data="menu_stats")],
        [InlineKeyboardButton("⚙️ Output Format (/combo_mode)", callback_data="menu_mode")],
        [InlineKeyboardButton("🎯 Snipe Red Hub #5563", callback_data="menu_snipe")],
        [InlineKeyboardButton("💎 Plans 💳", callback_data="goto_plans"),
         InlineKeyboardButton("❓ Help 📖", callback_data="goto_help")],
        [InlineKeyboardButton("👑 Admin Panel", callback_data="adm:back")],
    ])


def _stats_text() -> str:
    """Unified dashboard: bot stats + combo DB + system."""
    import db_dump
    try:
        db = db_dump.stats()
        qs = db_dump.queue_stats()
    except Exception:
        db = {"total": 0, "ingested": 0, "added_today": 0, "top_source": "",
              "by_source": {}}
        qs = {"queued": 0, "done": 0}
    s = key_stats()
    try:
        import psutil
        cpu = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory().used / (1024**3)
        memtot = psutil.virtual_memory().total / (1024**3)
    except Exception:
        cpu, mem, memtot = 0, 0, 0
    try:
        free = shutil.disk_usage(_data_base()).free / (1024**3)
    except Exception:
        free = 0
    srcs = " · ".join(f"{k}: {v:,}" for k, v in list(db["by_source"].items())[:5])
    return (
        f"{e('chart')} <b>📊 Bot & DB Dashboard</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{e('box')} <b>Combo DB</b>\n"
        f"  🗄 Total unique combos: <b>{db['total']:,}</b>\n"
        f"  🆕 Added (24h): <b>{db['added_today']:,}</b>\n"
        f"  📁 Files ingested: <b>{db['ingested']:,}</b>\n"
        f"  ⏳ Dump queue: <b>{qs.get('queued', 0):,} pending</b> · "
        f"{qs.get('done', 0):,} done\n"
        + (f"  🏆 Top source: <code>{esc(db['top_source'][:50])}</code>\n" if db["top_source"] else "")
        + (f"  📚 Sources: {srcs}\n" if srcs else "")
        + f"\n{e('crown')} <b>Bot</b>\n"
        f"  👥 Users: <b>{s['users']}</b> · Keys used: <b>{s['used']}/{s['total_keys']}</b>\n"
        f"  💎 VIP: <b>{s['active_paid']}</b> · Lifetime: <b>{s['lifetime']}</b>\n"
        f"  💰 Revenue: <b>${s['revenue_usd']:.2f}</b>\n"
        f"\n{e('chip')} <b>System</b>\n"
        f"  🖥 CPU: <b>{cpu:.0f}%</b> · RAM: <b>{mem:.1f}/{memtot:.1f} GB</b>\n"
        f"  💾 Free disk: <b>{free:.1f} GB</b>\n"
    )


async def cmd_menu(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    """Open the main menu."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    await reply_html(update.message,
        f"{e('bolt')} <b>⚡ ULP → Combo Bot — Main Menu</b>\n\n"
        f"Pick an action below 👇",
        reply_markup=_main_menu_keyboard())


async def cmd_stats(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    """Dashboard: DB + bot + system stats."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    msg = await update.message.reply_text("📊 Computing dashboard…")
    try:
        text = await asyncio.to_thread(_stats_text)
    except Exception as exc:
        try:
            await msg.edit_text(f"❌ Stats failed: {esc(exc)}",
                                parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return
    try:
        await msg.edit_text(text, parse_mode=ParseMode.HTML)
    except Exception:
        pass


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    _reset(ctx)
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    kb = _main_menu_keyboard()
    if not is_authorised(uid):
        left = free_uses_left(uid)
        await reply_html(update.message,
            f"{e('wave')} <b>Welcome to ⚡ ULP → Combo Bot!</b> {e('rocket')}\n\n"
            f"{e('box')} Send me a <code>.txt</code> file, an archive "
            f"(<code>.zip .rar .7z</code>), or a direct download link — "
            f"I'll extract <code>mail:pass</code> / <code>user:pass</code> (no @) / <code>phone:pass</code> / <code>id:pass</code> or full ULP.\n\n"
            f"{e('free')} <b>Free tier:</b> {left}/{FREE_DAILY_LIMIT} extraction left today.\n"
            f"{e('diamond')} Want unlimited? Check the plans below 👇",
            reply_markup=kb)
        return
    st = access_status(uid)
    plan_txt = "LIFETIME 👑" if not st.get("expires_at") else f"{esc(st.get('plan') or 'VIP')} ⏳"
    await reply_html(update.message,
        f"{e('bolt')} <b>⚡ ULP → Combo Bot</b> {e('diamond')}\n\n"
        f"{e('crown')} <b>VIP active</b> ({plan_txt}) — unlimited.\n\n"
        f"{e('box')} Send a <code>.txt</code>, archive (<code>.zip .rar .7z</code>), or a "
        f"direct link.\nFormats (no url): <code>mail:pass</code> · <code>user:pass</code> (no @) · <code>phone:pass</code> · <code>id:pass</code> · ALL\nWith url: <code>url:user:pass</code>\n\n"
        f"{e('doc')} <b>Quick commands:</b>\n"
        f"  <code>/batch url1 ; url2</code> — batch links\n"
        f"  <code>/batchfiles</code> — batch Telegram files\n"
        f"  <code>/combo_mode</code> — output format\n"
        f"  <code>/plans</code> — extend VIP · <code>/cancel</code> · <code>/help</code>",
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
        "📖 <b>Help — ULP / Combo Bot</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "👑 VIP · unlimited extract\n"
        "\n"
        "📦 <b>Send</b>\n"
        "  • .txt / .zip / .rar / .7z\n"
        "  • direct download link\n"
        "  • password asked if archive is locked\n"
        "\n"
        "⚙️ <b>Output formats</b> <code>/combo_mode</code>\n"
        "  • mail:pass\n"
        "  • user:pass (no @)\n"
        "  • phone:pass\n"
        "  • id:pass\n"
        "  • url:user:pass (full ULP)\n"
        "  • ALL\n"
        "\n"
        "📄 <b>Commands</b>\n"
        "  /start or /menu — main menu (buttons)\n"
        "  /stats — DB & system dashboard\n"
        "  /combo — search the deduped ULP DB\n"
        "  /combo_mode — pick output format\n"
        "  /keys — menu: Discord, AI, wallets, payments…\n"
        "  /apikeys — all API/AI keys in one file\n"
        "  /ipports — extract IP:port (rdp/ssh/vnc/proxy)\n"
        "  /dumps — list ULP .txt found in your chats\n"
        "  /dumped 3 — download & extract that file\n"
        "  /dumpdb — (admin) pull ALL ULPs into the DB\n"
        "  /logs_ulp — full ULP from stealer/log zips\n"
        "  /coupons — promo / coupon codes only\n"
        "  /batch url1 ; url2 — batch download links\n"
        "  /batchfiles — send many TG files then /done\n"
        "  /done — finish batch collection\n"
        "  /cancel — stop current job\n"
        "  /plans — VIP plans\n"
        "  /status — account status\n"
        "\n"
        "💡 Large archives supported (up to ~8 GB unpacked).\n"
    )
    if is_admin(uid):
        text += (
            "\n👑 <b>Admin</b>: /admin /give /revoke /ban /unban /lock /unlock\n"
            "📂 /dumps — list ULP .txt · /dumped #N — extract one\n"
            "🗄 /dumpdb — build/refresh the combo DB\n"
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

# ── User-session login flow (admin only) ──────────────────────────────────────
# Stores temporary pyrogram client + phone_code_hash per admin user_id
_login_pending: dict[int, dict] = {}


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
    from keys import ADMIN_IDS as _ADM
    role = "admin" if is_admin(uid) else "user"
    admins = ", ".join(str(x) for x in sorted(_ADM))
    await reply_html(update.message,
        f"{e('idcard')} 🪪 Your Telegram ID:\n<code>{uid}</code>\n"
        f"role: <b>{role}</b>\n"
        f"admins: <code>{admins}</code>")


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
    demo_addr = plans.ltc_address()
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
    """/login +PhoneNumber  — start user-session auth (admin only)."""
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("⛔ Admin only.")
        return

    args = update.message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        await update.message.reply_markdown(
            "Usage: `/login +9665XXXXXXXX`\n"
            "Send your phone number in international format."
        )
        return

    phone = args[1].strip()
    from pyrogram import Client as _PyroClient

    await update.message.reply_text("⏳ Sending code to your Telegram…")
    try:
        tmp = _PyroClient(
            name=f"login_{uid}",
            api_id=int(os.getenv("TELEGRAM_API_ID", "2040")),
            api_hash=os.getenv("TELEGRAM_API_HASH", "b18441a1ff607e10a989891a5462e627"),
            in_memory=True,
            no_updates=True,
        )
        await tmp.connect()
        sent = await tmp.send_code(phone)
        _login_pending[uid] = {
            "client": tmp,
            "phone": phone,
            "phone_code_hash": sent.phone_code_hash,
        }
        await update.message.reply_markdown(
            "✅ Code sent!\n"
            "Send me the code you received on Telegram.\n"
            "_(If it's `12345` send exactly `12345`)_"
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to send code: {e}")


async def _finish_login(update: Update, uid: int, tmp):
    """Export session string and clean up after successful sign-in."""
    session_string = await tmp.export_session_string()
    await tmp.disconnect()
    _login_pending.pop(uid, None)

    await update.message.reply_markdown(
        "✅ *Logged in successfully!*\n\n"
        "Add this as a Replit Secret:\n"
        "• Key: `TELEGRAM_USER_SESSION`\n"
        "• Value: (see next message)\n\n"
        "_After saving, ask the agent to restart the bot._"
    )
    await update.message.reply_text(session_string)


async def _handle_login_code(update: Update, text: str):
    """Called from on_text when admin is in login flow."""
    from pyrogram.errors import SessionPasswordNeeded

    uid   = update.effective_user.id
    state = _login_pending.get(uid)
    if not state:
        return False  # not in login flow

    tmp: "Client" = state["client"]

    # ── Step 2b: waiting for 2FA password ─────────────────────────────────────
    if state.get("step") == "wait_password":
        try:
            await tmp.check_password(text.strip())
            await _finish_login(update, uid, tmp)
        except Exception as e:
            await update.message.reply_text(f"❌ Wrong password: {e}\nTry /login again.")
            try:
                await tmp.disconnect()
            except Exception:
                pass
            _login_pending.pop(uid, None)
        return True

    # ── Step 2a: waiting for SMS/app code ──────────────────────────────────────
    code             = text.strip().replace(" ", "")
    phone            = state["phone"]
    phone_code_hash  = state["phone_code_hash"]

    try:
        await tmp.sign_in(phone, phone_code_hash, code)
        await _finish_login(update, uid, tmp)
    except Exception as e:
        err = str(e)
        if "SESSION_PASSWORD_NEEDED" in err or "PASSWORD_NEEDED" in err:
            state["step"] = "wait_password"
            await update.message.reply_markdown(
                "🔐 *Two-Step Verification is enabled.*\n"
                "Send me your Telegram password:"
            )
        else:
            await update.message.reply_text(f"❌ Wrong code or error: {e}\nTry /login again.")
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

async def cmd_dumps(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/dumps — search every chat for ULP .txt files (deduped)."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return

    from tg_downloader import search_ulp_txt, session_user_id

    sid = await session_user_id()
    if not (is_admin(uid) or (sid and uid == sid)):
        await update.message.reply_text(
            "⛔ Dump commands are restricted to the dump owner account.")
        return

    status = await update.message.reply_text(
        "🔎 Searching all chats for ULP .txt files…\n"
        "Channels, groups, DMs and Saved Messages — can take a minute.")

    async def progress(scanned: int, found: int):
        try:
            await status.edit_text(
                f"🔎 Scanned {scanned} chats — {found} ULP file(s) found…")
        except Exception:
            pass

    try:
        rows = await search_ulp_txt(progress=progress)
    except Exception as exc:
        await status.edit_text(f"❌ Search failed: {esc(exc)}",
                               parse_mode=ParseMode.HTML)
        return

    ctx.user_data["dump_results"] = rows
    if not rows:
        await status.edit_text(
            "📂 No <code>.txt</code> files with <b>ULP</b> in the name or "
            "caption were found in your chats.", parse_mode=ParseMode.HTML)
        return

    lines = [f"📂 <b>ULP .txt files</b> — {len(rows)} found (deduped)\n"]
    show = rows[:25]
    for i, row in enumerate(show, 1):
        name = esc(row["name"][:70])
        lines.append(
            f"{i}. <code>{name}</code> — {row['size'] / 1_048_576:.1f} MB\n"
            f"    ▸ {esc(row['chat'][:40])}")
    if len(rows) > len(show):
        lines.append(
            f"\n<i>Showing newest {len(show)} of {len(rows)} — "
            "<code>/dumped &lt;name&gt;</code> also works for the rest.</i>")
    lines.append(
        "\n<code>/dumped 3</code> — download &amp; extract that file\n"
        "<code>/dumped 1.3M</code> — match by name\n"
        "<code>/dumped</code> — newest <code>ALL.txt</code> from the dump job")
    await status.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_dumped(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/dumped [number|name] — download a ULP .txt and extract it."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return

    from tg_downloader import download_dump, fetch_saved_txt, session_user_id

    sid = await session_user_id()
    if not (is_admin(uid) or (sid and uid == sid)):
        await update.message.reply_text(
            "⛔ Dump commands are restricted to the dump owner account.")
        return

    if _in_batch(ctx) or _state(ctx) != S.IDLE:
        await update.message.reply_text(
            "⚠️ Finish the current job or /cancel first.")
        return

    raw = " ".join(ctx.args).strip()
    cached = list(ctx.user_data.get("dump_results") or [])
    pick = None
    if raw.isdigit():
        idx = int(raw)
        if 1 <= idx <= len(cached):
            pick = cached[idx - 1]
        else:
            await update.message.reply_text(
                f"❌ No dump #{idx}. Run /dumps first.")
            return
    elif raw and cached:
        needle = raw.lower()
        pick = next((r for r in cached if needle in r["name"].lower()), None)

    _reset(ctx)
    if cached:
        ctx.user_data["dump_results"] = cached
    tmp = _make_tmp(ctx)

    dest = os.path.join(tmp, "saved_dump.txt")
    try:
        free = shutil.disk_usage(_data_base()).free
    except OSError:
        free = 0
    budget = max(0, free - DISK_RESERVE) if free else 0

    if pick:
        label = (f"<code>{esc(pick['name'][:60])}</code>\n"
                 f"from {esc(pick['chat'][:40])}")
    else:
        label = f"<code>{esc(raw)}</code> from Saved Messages" if raw \
            else "latest <code>ALL.txt</code> from Saved Messages"
    status = await update.message.reply_text(
        f"⏳ Downloading {label}…\nLarge files can take a minute.",
        parse_mode=ParseMode.HTML)

    try:
        if pick:
            info = await download_dump(pick, dest, max_bytes=budget)
        else:
            info = await fetch_saved_txt(raw, dest, max_bytes=budget)
    except Exception as exc:
        await status.edit_text(f"❌ Download failed: {esc(exc)}",
                               parse_mode=ParseMode.HTML)
        _reset(ctx)
        return

    if not info:
        await status.edit_text(
            "❌ No matching .txt file found. Try /dumps for the list.",
            parse_mode=ParseMode.HTML)
        _reset(ctx)
        return

    if info.get("too_large"):
        await status.edit_text(
            f"❌ <b>{esc(info['name'])}</b> is {info['size'] / 1_048_576:.1f} MB — "
            f"only {budget / 1_048_576:.0f} MB of disk is free.\n"
            "Pick a smaller file with /dumps.",
            parse_mode=ParseMode.HTML)
        _reset(ctx)
        return

    final = os.path.join(tmp, os.path.basename(info["name"]))
    if os.path.abspath(info["path"]) != os.path.abspath(final):
        os.replace(info["path"], final)

    await status.edit_text(
        f"✅ <b>{esc(info['name'])}</b> — {info['size'] / 1_048_576:.1f} MB\n"
        "Preparing extractor…",
        parse_mode=ParseMode.HTML)

    try:
        await _handle_input(update, ctx, final, info["name"], info["size"])
    except Exception as exc:
        await status.edit_text(f"❌ Could not load file: {esc(exc)}",
                               parse_mode=ParseMode.HTML)
        _reset(ctx)
        return
    try:
        await status.delete()
    except Exception:
        pass


async def cmd_combo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/combo — search the deduped ULP DB by keyword."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    if not is_authorised(uid):
        await send_plans(update.message,
                         note="🔐 /combo DB search is a subscriber feature.")
        return

    import db_dump
    total = db_dump.count()
    if not total:
        await update.message.reply_text(
            "📂 The combo DB is still empty.\n"
            "Run <code>/dumpdb</code> to pull all your ULP files and build it, "
            "then search here.",
            parse_mode=ParseMode.HTML)
        return

    ctx.user_data["combo_mode"] = "combo"
    _set_state(ctx, S.WAIT_COMBO)
    mode_label = "combo (any login:pass)"
    if ctx.user_data.get("combo_mode") in ("mail_pass", "user_pass", "phone_pass", "id_pass", "full", "all"):
        mode_label = ctx.user_data["combo_mode"]
    await update.message.reply_text(
        f"🔎 <b>DB search</b> — {total:,} deduped combos\n"
        "Type a keyword (domain / email / username / brand):\n"
        "e.g. <code>netflix</code> · <code>gmail.com</code> · <code>amazon</code>\n\n"
        f"Current format: <code>{mode_label}</code> — change with /combo_mode",
        parse_mode=ParseMode.HTML)


async def cmd_dumpdb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/dumpdb — pull every ULP .txt from your chats into the deduped DB."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    if not is_admin(uid):
        await update.message.reply_text("⛔ Admin only.")
        return

    import db_dump
    # Track the running task OUTSIDE persisted user_data — PicklePersistence
    # cannot pickle asyncio.Task objects (would crash the bot loop).
    if uid in _DUMPDB_TASKS and not _DUMPDB_TASKS[uid].done():
        await update.message.reply_text("⏳ A DB build is already running.")
        return

    status = await update.message.reply_text("⏳ Searching all chats for ULP .txt…")
    chat_id = update.effective_chat.id
    task = asyncio.create_task(_run_dumpdb(chat_id, ctx.application.bot, uid))
    _DUMPDB_TASKS[uid] = task


async def _run_dumpdb(chat_id: int, bot, uid: int = 0):
    """Persistent, resumable dump: enqueue found files into dump_queue, then
    ingest every queued row (state != done). Survives restarts — the queue and
    'ingested' table live on the persistent disk."""
    import db_dump
    from tg_downloader import search_ulp_txt, download_dump

    status = None
    try:
        status = await bot.send_message(
            chat_id, "⏳ Searching all chats for ULP .txt…")
    except Exception:
        pass

    def edit(text: str, **kw):
        async def _do():
            nonlocal status
            if status is None:
                return
            try:
                await status.edit_text(text, **kw)
            except Exception:
                pass
        return _do()

    # ── 1) scan chats and enqueue everything not yet ingested ──────────────
    async def progress(scanned: int, found: int):
        await edit(f"🔎 Scanned {scanned} chats — {found} ULP file(s) found…")

    rows: list[dict] = []
    newly = 0
    skipped_done = 0
    scanned_via_known = 0
    try:
        known = db_dump.known_channels(limit=200)
        productive = [c for c in known if c.get("last_yield", 0) > 0]
        if productive:
            # FAST PATH: scan only proven chats by stored id (no dialog sweep).
            import drain_queue as _dq
            for i, ch in enumerate(productive, 1):
                if i % 10 == 0:
                    await edit(f"🔎 Smart scan {i}/{len(productive)} known chats…")
                await _dq.scan_channel(ch["chat_id"], db_dump)
                scanned_via_known += 1
            newly = len(db_dump.pending_queue(limit=20000))
        else:
            rows = await search_ulp_txt(max_dialogs=400, max_results=1000,
                                        progress=progress)
            if not rows:
                await edit("📂 No ULP .txt files found in your chats.",
                           parse_mode=ParseMode.HTML)
                if uid:
                    _DUMPDB_TASKS.pop(uid, None)
                return
            fresh = [r for r in rows
                     if not db_dump.is_ingested(r.get("unique_id") or "")]
            newly = db_dump.queue_files(fresh)
            skipped_done = len(rows) - len(fresh)
    except Exception as exc:
        await edit(f"❌ Search failed: {esc(exc)}", parse_mode=ParseMode.HTML)
        if uid:
            _DUMPDB_TASKS.pop(uid, None)
        return
    queue = db_dump.pending_queue(limit=20000)

    if not queue:
        total = db_dump.count()
        qs = db_dump.queue_stats()
        await edit(
            f"✅ <b>Nothing new to ingest</b>\n"
            f"{len(rows) or scanned_via_known} ULP files found · {qs.get('done', 0)} already in DB.\n"
            f"Total unique in DB: <b>{total:,}</b>",
            parse_mode=ParseMode.HTML)
        if uid:
            _DUMPDB_TASKS.pop(uid, None)
        return

    tmp = _mkdtemp(prefix="dbdump_")
    dl_dir = os.path.join(tmp, "dbdump")
    os.makedirs(dl_dir, exist_ok=True)
    try:
        free = shutil.disk_usage(_data_base()).free
    except OSError:
        free = 0
    budget = max(0, free - DISK_RESERVE) if free else 0
    if not budget:
        budget = 40 * 1024 * 1024 * 1024
    budget = min(budget, 40 * 1024 * 1024 * 1024)
    per_file = 6 * 1024 * 1024 * 1024   # single files up to 6 GB

    await edit(
        f"⏳ Ingesting <b>{len(queue)}</b> ULP file(s)\n"
        f"({newly} newly queued · {skipped_done} already in DB)\n"
        f"Queue is persistent — resumes after any restart.")

    added = 0
    done = 0
    used = 0
    failed = 0
    workers = 6

    async def ingest_one(row):
        nonlocal added, done, used, failed
        size = int(row.get("size") or 0)
        if size > per_file or used + size > budget:
            return
        name = os.path.basename(row["name"] or "dump.txt")
        dest = os.path.join(dl_dir, f"{row['message_id']}_{name}")
        try:
            info = await download_dump(row, dest, max_bytes=per_file)
        except Exception:
            return
        if not info or info.get("too_large"):
            return
        try:
            r = await asyncio.to_thread(
                db_dump.insert_files, [info["path"]], tag=row["name"])
            added += r["added"]
        except Exception:
            failed += 1
            return
        try:
            os.remove(info["path"])
        except OSError:
            pass
        # Persist progress: mark ingested + queue done BEFORE moving on.
        db_dump.mark_ingested(row["unique_id"] or "", row.get("name") or "", size)
        db_dump.mark_queue_done(row["unique_id"] or "")
        done += 1
        used += size

    async def worker(queue_obj):
        while True:
            try:
                row = await queue_obj.get()
            except Exception:
                return
            try:
                await ingest_one(row)
            finally:
                queue_obj.task_done()

    workq = asyncio.Queue()
    for row in queue:
        workq.put_nowait(row)
    tasks = [asyncio.create_task(worker(workq)) for _ in range(workers)]
    t0 = time.time()
    while not workq.empty():
        if done and done % 10 == 0:
            qs = db_dump.queue_stats()
            await edit(
                f"⏳ {done}/{len(queue)} done · {added:,} new combos · "
                f"{used / 1_048_576:.0f} MB · {qs.get('queued', 0)} left · "
                f"{time.time()-t0:.0f}s")
        await asyncio.sleep(3)
    for t in tasks:
        try:
            await asyncio.wait_for(t, timeout=600)
        except Exception:
            t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    total = db_dump.count()
    qs = db_dump.queue_stats()
    try:
        shutil.rmtree(dl_dir, ignore_errors=True)
    except Exception:
        pass
    await edit(
        f"✅ <b>DB updated</b>\n"
        f"{done} files ingested this run · {added:,} new combos · "
        f"{failed} failed\n"
        f"Queue remaining: {qs.get('queued', 0)} · Total in DB: <b>{total:,}</b>\n\n"
        f"Search it with <code>/combo</code>.",
        parse_mode=ParseMode.HTML)
    if uid:
        _DUMPDB_TASKS.pop(uid, None)


async def _start_forward_receiver():
    """Start the dedicated receiver bot client (fast downloads, own session)."""
    global _FORWARD_CLIENT
    token = os.environ.get("FORWARD_BOT_TOKEN", "").strip()
    if not token:
        return
    try:
        from pyrogram import Client, filters
        from tg_downloader import fetch_and_ingest
        sem = asyncio.Semaphore(6)

        client = Client(
            "fwd_recv",
            api_id=int(os.environ.get("TELEGRAM_API_ID", "2040")),
            api_hash=os.environ.get("TELEGRAM_API_HASH", ""),
            bot_token=token,
            no_updates=False,
            workers=64,
            max_concurrent_transmissions=20,
        )

        @client.on_message(filters.document)
        async def _on_doc(c, msg):
            try:
                if msg.from_user and msg.from_user.id not in ADMIN_IDS:
                    return
                doc = msg.document
                _FORWARD_STATS["received"] += 1
                _FORWARD_STATS["last_at"] = time.time()
                logger.info("forward receiver: got %s (%s bytes)",
                            getattr(doc, "file_name", "?"), getattr(doc, "file_size", 0))
                async with sem:
                    n = await fetch_and_ingest(c, msg, tag="forward:kitty")
                _FORWARD_STATS["added"] += n
                logger.info("forward receiver: ingested +%s combos", n)
            except Exception as exc:
                logger.warning("forward receiver: %s", exc)

        # clean orphaned downloads from previous (killed) receiver tasks
        try:
            import glob as _glob
            for _p in _glob.glob(os.path.join(_data_base(), "fwd_*.txt")):
                try:
                    os.remove(_p)
                except OSError:
                    pass
        except Exception:
            pass
        await client.start()
        _FORWARD_CLIENT = client
        me = await client.get_me()
        logger.info("Forward receiver up: @%s (%s)", me.username, me.id)
    except Exception as exc:
        logger.warning("Forward receiver failed to start: %s", exc)


async def cmd_forwardump(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/forwardump — forward queued ULPs to the kitty bot, it downloads them."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    if not is_admin(uid):
        await update.message.reply_text("⛔ Admin only.")
        return
    if _FORWARD_CLIENT is None:
        await update.message.reply_text(
            "📨 Forward receiver not running (FORWARD_BOT_TOKEN not set).")
        return
    if uid in _DUMPDB_TASKS and not _DUMPDB_TASKS[uid].done():
        await update.message.reply_text("⏳ A DB build is already running.")
        return
    status = await update.message.reply_text("📨 Forwarding ULPs to receiver bot…")
    task = asyncio.create_task(_run_forward_dump(
        update.effective_chat.id, ctx.application.bot, uid, status))
    _DUMPDB_TASKS[uid] = task


async def _run_forward_dump(chat_id: int, bot, uid: int = 0, status=None):
    """Forward pending ULP files to the receiver bot; it downloads+dedupes."""
    import db_dump
    import drain_queue as dq
    from tg_downloader import _get_user_client

    async def edit(text: str, **kw):
        if status is None:
            return
        try:
            await status.edit_text(text, **kw)
        except Exception:
            pass

    try:
        if _FORWARD_CLIENT is None:
            await edit("❌ Forward receiver not running.")
            return
        ucl = await _get_user_client()
        if not ucl:
            await edit("❌ User session unavailable.")
            return
        bot_username = os.environ.get("FORWARD_BOT_USERNAME", "Hmc_kitty_bot")

        # harvest Red Hub + numeric channel (deduped by metadata)
        for chat in await dq.find_channels(ucl, "Red Hub"):
            await dq.scan_channel(chat.id, db_dump)
        await dq.scan_channel(-1004363569216, db_dump)

        pending = db_dump.pending_queue(limit=20000)
        if not pending:
            await edit("📂 Queue empty — nothing to forward.",
                       parse_mode=ParseMode.HTML)
            return
        try:
            await ucl.send_message(bot_username, "/start")
        except Exception:
            pass

        base_received = _FORWARD_STATS["received"]
        by_chat: dict[str, list[dict]] = {}
        for row in pending:
            by_chat.setdefault(str(row.get("chat_id")), []).append(row)

        forwarded = 0
        for cid, rows in by_chat.items():
            try:
                from_chat = int(cid)
            except Exception:
                from_chat = cid
            for i in range(0, len(rows), 100):
                chunk = rows[i:i + 100]
                ids = [int(r["message_id"]) for r in chunk]
                try:
                    await ucl.forward_messages(bot_username, from_chat, ids)
                    forwarded += len(ids)
                    if forwarded % 200 == 0:
                        await edit(
                            f"📨 Forwarded {forwarded}/{len(pending)} · "
                            f"bot received {_FORWARD_STATS['received'] - base_received}…")
                except Exception as exc:
                    logger.warning("forward batch failed: %s", exc)
                await asyncio.sleep(1)

        await edit(f"📨 {forwarded} forwarded — waiting for bot downloads…")
        deadline = time.time() + 3600
        while time.time() < deadline:
            got = _FORWARD_STATS["received"] - base_received
            if got >= forwarded:
                break
            if forwarded and time.time() - _FORWARD_STATS["last_at"] > 240 and got:
                break
            await asyncio.sleep(10)

        qs = db_dump.queue_stats()
        ts = db_dump.stats()
        await edit(
            f"✅ <b>Forward dump done</b>\n"
            f"Forwarded {forwarded} · bot received "
            f"{_FORWARD_STATS['received'] - base_received} · "
            f"+{_FORWARD_STATS['added']:,} combos received\n"
            f"Queue left: {qs.get('queued', 0)} · Total: <b>{ts['total']:,}</b>",
            parse_mode=ParseMode.HTML)
    except Exception as exc:
        await edit(f"❌ Forward dump failed: {esc(exc)}",
                   parse_mode=ParseMode.HTML)
    finally:
        if uid:
            _DUMPDB_TASKS.pop(uid, None)


async def _run_snipe(chat_id: int, bot, uid: int = 0, status=None,
                     src_chat: int = -1004363569216, src_msg: int = 5563):
    """Snipe ONE file: forward it once to the receiver bot, which downloads
    it fast and dedupes into the DB. Single gentle action — no bulk flood."""
    global _FORWARD_ACTIVE_FLAG
    _FORWARD_ACTIVE_FLAG = True
    import db_dump
    from tg_downloader import _get_user_client

    async def edit(text: str, **kw):
        if status is None:
            return
        try:
            await status.edit_text(text, **kw)
        except Exception:
            pass

    try:
        if _FORWARD_CLIENT is None:
            await edit("❌ Receiver bot not running.")
            return
        ucl = await _get_user_client()
        if not ucl:
            await edit("❌ User session unavailable.")
            return
        bot_username = os.environ.get("FORWARD_BOT_USERNAME", "Hmc_kitty_bot")
        base_received = _FORWARD_STATS["received"]
        base_added = _FORWARD_STATS["added"]
        try:
            await ucl.send_message(bot_username, "/start")
        except Exception:
            pass
        await edit(f"🎯 Sniping msg <code>{src_msg}</code> → @{esc(bot_username)}…",
                   parse_mode=ParseMode.HTML)
        logger.info("snipe: forwarding msg %s -> @%s", src_msg, bot_username)
        from tg_downloader import _prime_peer
        await _prime_peer(ucl, int(src_chat))
        await ucl.forward_messages(bot_username, int(src_chat), [int(src_msg)])
        await edit("📨 Forwarded! Kitty bot downloading…")
        logger.info("snipe: forwarded, waiting for receiver")
        deadline = time.time() + 45
        ticks = 0
        while time.time() < deadline:
            if _FORWARD_STATS["received"] > base_received:
                break
            ticks += 1
            if ticks % 4 == 0:
                await edit(f"📨 Forwarded… kitty receiving ({ticks * 3}s)")
            await asyncio.sleep(3)
        got = _FORWARD_STATS["received"] - base_received
        added = _FORWARD_STATS["added"] - base_added
        if not got:
            # Fallback: download the SAME single file directly (one file only).
            await edit("⚠️ Bot slow — downloading that one file directly…")
            logger.info("snipe: receiver silent, direct fallback")
            from tg_downloader import download_dump
            row = {"chat_id": int(src_chat), "message_id": int(src_msg),
                   "name": "snipe.txt", "size": 0}
            dest = os.path.join(_data_base(), f"snipe_{src_msg}.txt")
            info = await download_dump(row, dest)
            if info and info.get("path"):
                r = await asyncio.to_thread(
                    db_dump.insert_files, [info["path"]], tag=f"snipe:{src_msg}")
                added = int(r.get("added", 0))
                got = 1
                try:
                    m = await ucl.get_messages(int(src_chat), int(src_msg))
                    doc = getattr(m, "document", None)
                    if doc and getattr(doc, "file_unique_id", ""):
                        db_dump.mark_ingested(doc.file_unique_id,
                                              doc.file_name or "",
                                              int(doc.file_size or 0))
                        db_dump.mark_queue_done(doc.file_unique_id)
                except Exception:
                    pass
                try:
                    os.remove(info["path"])
                except OSError:
                    pass
        total = db_dump.count()
        if got:
            await edit(
                f"✅ <b>Sniped!</b> bot got the file · +{added:,} combos\n"
                f"Total in DB: <b>{total:,}</b>",
                parse_mode=ParseMode.HTML)
        else:
            await edit("⚠️ Forwarded, but bot hasn't picked it up yet "
                       "(check @Hmc_kitty_bot chat).",
                       parse_mode=ParseMode.HTML)
    except Exception as exc:
        await edit(f"❌ Snipe failed: {esc(exc)}", parse_mode=ParseMode.HTML)
    finally:
        _FORWARD_ACTIVE_FLAG = False
        if uid:
            _DUMPDB_TASKS.pop(uid, None)


async def cmd_snipe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/snipe [msg_id] — snipe one Red Hub file via the receiver bot."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    if not is_admin(uid):
        await update.message.reply_text("⛔ Admin only.")
        return
    if _FORWARD_CLIENT is None:
        await update.message.reply_text(
            "📨 Receiver bot not running (FORWARD_BOT_TOKEN not set).")
        return
    if uid in _DUMPDB_TASKS and not _DUMPDB_TASKS[uid].done():
        await update.message.reply_text("⏳ A job is already running.")
        return
    src_msg = 5563
    if ctx.args:
        try:
            src_msg = int(ctx.args[0])
        except ValueError:
            await update.message.reply_text("Usage: /snipe <msg_id> (default 5563)")
            return
    status = await update.message.reply_text("🎯 Sniping…")
    task = asyncio.create_task(_run_snipe(
        update.effective_chat.id, ctx.application.bot, uid, status,
        -1004363569216, src_msg))
    _DUMPDB_TASKS[uid] = task


async def cmd_apikeys(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Extract AI/API keys (sk-…, ghp_…, etc.) from the combo DB."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    if not is_authorised(uid):
        await send_plans(update.message)
        return
    import db_dump
    status = await update.message.reply_text("🔑 Scanning DB for API keys…")
    try:
        lines = await asyncio.to_thread(db_dump.search, "", None, 200_000, "combo")
        keys  = await asyncio.to_thread(db_dump.extract_api_keys, lines, 5000)
    except Exception as exc:
        await status.edit_text(f"❌ API key scan failed: {esc(exc)}",
                               parse_mode=ParseMode.HTML)
        return
    if not keys:
        await status.edit_text("🔑 No API keys found in the DB.")
        return
    out = "\n".join(keys)
    if len(out) > 40000:
        out = out[:40000] + "\n…(truncated)"
    fname = "api_keys.txt"
    await status.edit_text(f"✅ {len(keys):,} API keys")
    await ctx.bot.send_document(
        chat_id=update.effective_chat.id,
        document=io.BytesIO(out.encode()),
        filename=fname,
        caption=f"🔑 {len(keys):,} API keys (deduped)",
    )


async def cmd_keys(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/keys — pick a category to extract (Discord, OpenAI, wallets, …)."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    if not is_authorised(uid):
        await send_plans(update.message)
        return
    import db_dump
    cats = db_dump.key_categories()
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=f"key:{name}")]
         for name, label in cats.items()])
    await update.message.reply_text(
        "🔑 <b>Extract from the combo DB</b>\n"
        "Pick a category — I'll scan every stored line and pull matching keys/tokens.",
        parse_mode=ParseMode.HTML,
        reply_markup=kb)


async def _run_key_extract(update, ctx, q, kind: str):
    """Run one key-category extraction, send file, done message."""
    import db_dump
    label = db_dump.key_categories().get(kind, kind)
    try:
        await q.edit_message_text(f"🔑 Scanning DB for <b>{esc(label)}</b>…",
                                  parse_mode=ParseMode.HTML)
    except Exception:
        pass
    try:
        lines = await asyncio.to_thread(db_dump.search, "", None, 200_000, "combo")
        vals  = await asyncio.to_thread(db_dump.extract_key_type, lines, kind, 5000)
    except Exception as exc:
        try:
            await q.edit_message_text(f"❌ Scan failed: {esc(exc)}",
                                      parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return
    if not vals:
        try:
            await q.edit_message_text(
                f"🔑 No <code>{esc(label)}</code> found in the DB.",
                parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return
    out = "\n".join(vals)
    if len(out) > 40000:
        out = out[:40000] + "\n…(truncated)"
    safe = re.sub(r"[^A-Za-z0-9]+", "_", kind).strip("_") or "keys"
    try:
        await q.edit_message_text(f"✅ {len(vals):,} <code>{esc(label)}</code>",
                                  parse_mode=ParseMode.HTML)
    except Exception:
        pass
    await ctx.bot.send_document(
        chat_id=q.message.chat.id,
        document=io.BytesIO(out.encode()),
        filename=f"{safe}.txt",
        caption=f"🔑 {len(vals):,} {label} (deduped)",
    )


async def cmd_ipports(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Extract IP:port rows (rdp/3389, ssh/22, vnc/5900, proxies) from DB."""
    uid = update.effective_user.id
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
        return
    if not is_authorised(uid):
        await send_plans(update.message)
        return
    import db_dump
    status = await update.message.reply_text("🌐 Scanning DB for IP:port rows…")
    try:
        lines = await asyncio.to_thread(db_dump.search, "", None, 200_000, "combo")
        ips   = await asyncio.to_thread(db_dump.extract_ip_ports, lines, 5000)
    except Exception as exc:
        await status.edit_text(f"❌ IP:port scan failed: {esc(exc)}",
                               parse_mode=ParseMode.HTML)
        return
    if not ips:
        await status.edit_text("🌐 No IP:port rows found in the DB.")
        return
    out = "\n".join(ips)
    if len(out) > 40000:
        out = out[:40000] + "\n…(truncated)"
    await status.edit_text(f"✅ {len(ips):,} IP:port entries")
    await ctx.bot.send_document(
        chat_id=update.effective_chat.id,
        document=io.BytesIO(out.encode()),
        filename="ip_ports.txt",
        caption=f"🌐 {len(ips):,} IP:port (rdp/ssh/vnc/proxy)",
    )


async def cmd_combo_mode(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    current = _mode(ctx)
    await update.message.reply_text(
        f"Current mode: *{'Combo Only' if current == 'combo' else 'Full Line'}*\n"
        "Choose output format:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=_kb_combo_mode(current),
    )

async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    task: asyncio.Task | None = ctx.user_data.get("_active_task")
    if task and not task.done():
        task.cancel()
        await update.message.reply_text("🛑 Cancelling download…")
        # _reset() will be called by the handler once CancelledError is caught
    else:
        _reset(ctx)
        await update.message.reply_text("✅ Cancelled. Send a new file or link.")


async def cmd_batchfiles(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/batchfiles — collect multiple Telegram files then extract all at once."""
    if not is_authorised(update.effective_user.id):
        await send_plans(update.message, note="📂 Batch files is a subscriber feature.")
        return
    if _in_batch(ctx) or _state(ctx) == S.COLLECT_FILES:
        await update.message.reply_text(
            "⚠️ Already collecting or processing files.\n"
            "Use /cancel to start over."
        )
        return
    _reset(ctx)
    _make_tmp(ctx)
    ctx.user_data["batchfiles_queue"] = []   # list of {file_id, name, size}
    _set_state(ctx, S.COLLECT_FILES)
    await update.message.reply_markdown(
        "📂 *Batch Files mode*\n\n"
        "Send your files one by one (any size — up to 50 GB total).\n"
        "When you're done, type /done to start extracting.\n\n"
        "Use /cancel to abort."
    )


async def cmd_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/done — finish collecting files and ask for keyword."""
    if _state(ctx) != S.COLLECT_FILES:
        await update.message.reply_text(
            "ℹ️ Use /done after /batchfiles to start processing collected files."
        )
        return
    queue = ctx.user_data.get("batchfiles_queue", [])
    if not queue:
        await update.message.reply_text(
            "⚠️ No files collected yet. Send at least one file first."
        )
        return
    total_mb = sum(f["size"] for f in queue) / 1_048_576
    _set_state(ctx, S.WAIT_KEYWORD)
    ctx.user_data["batchfiles_mode"] = True
    await update.message.reply_markdown(
        f"✅ *{len(queue)} file(s) collected* — `{total_mb:.0f} MB` total\n\n"
        "🌐 *Which keyword do you want to extract from all files?*\n"
        "_Type now:_\n\n"
        "`netflix` · `gmail.com` · `netflix, spotify`"
    )


async def cmd_batch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle /batch url1 ; url2 ; url3 — download and process sequentially."""
    if not is_authorised(update.effective_user.id):
        await send_plans(update.message, note="📋 Batch links is a subscriber feature.")
        return
    text = update.message.text or ""
    # Strip the command prefix (/batch or /batch@botname)
    parts = text.split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_markdown(
            "⚠️ Usage: `/batch url1 ; url2 ; url3`\n"
            "Provide at least 2 URLs separated by `;`."
        )
        return

    raw_urls = [u.strip() for u in parts[1].split(";") if u.strip()]
    urls = [u for u in raw_urls if u.startswith(("http://", "https://"))]

    if len(urls) < 2:
        await update.message.reply_markdown(
            "⚠️ Please provide at least *2* valid HTTP/HTTPS URLs separated by `;`.\n"
            "For a single link just send it directly."
        )
        return

    if _in_batch(ctx):
        current  = ctx.user_data.get("batch_current", 1)
        total_ex = ctx.user_data.get("batch_total", "?")
        await update.message.reply_text(
            f"⚠️ A batch is already running (file {current}/{total_ex}).\n"
            "Use /cancel to stop it before starting a new one."
        )
        return

    _reset(ctx)
    ctx.user_data["batch_urls_pending"] = urls
    _set_state(ctx, S.WAIT_KEYWORD)
    await update.message.reply_markdown(
        f"📋 *{len(urls)} links queued.*\n\n"
        "🌐 *Which domain or keyword do you want to extract from all files?*\n"
        "_Type it now — I'll download and extract each file automatically:_\n\n"
        "`netflix` · `gmail.com` · `netflix, spotify`"
    )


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
        await update.effective_message.reply_text(
            f"📦 *{file_name}*  ({size_mb:.1f} MB)\n\nIs the archive password protected?",
            parse_mode=ParseMode.MARKDOWN,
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
        size = os.path.getsize(txt_path)
    except OSError:
        size = 0

    if size > LARGE_TXT_BYTES:
        # Giant dump — never load it into RAM. Follow-up keywords stream from disk.
        ctx.user_data["file_path"] = txt_path
        ctx.user_data["file_name"] = file_name
        ctx.user_data["large_file"] = True
        ctx.user_data["source"] = "txt"
        _set_state(ctx, S.WAIT_KEYWORD)
        await update.effective_message.reply_text(
            f"📄 *{file_name}* — {size / 1_048_576:.0f} MB\n"
            "Large file: extraction streams from disk.\n\n"
            "Send a keyword to extract — e.g. `netflix`, `gmail.com`, "
            "or `all`.",
            parse_mode=ParseMode.MARKDOWN)
        # Also add the user's own file to the searchable DB (deduped).
        try:
            import db_dump
            r = await asyncio.to_thread(
                db_dump.insert_files, [txt_path], tag=f"mydump:{file_name}")
            if r["added"]:
                await update.effective_message.reply_text(
                    f"🗄 Added <b>{r['added']:,}</b> new combos from your file "
                    f"to the DB — searchable with <code>/combo</code>.",
                    parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return

    try:
        # Stream line-by-line - avoids doubling RAM usage on large files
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
    # Also add the user's own file to the searchable DB (deduped).
    try:
        import db_dump
        if db_dump.count() >= 0:
            r = await asyncio.to_thread(
                db_dump.insert_files, [txt_path], tag=f"mydump:{file_name}")
            if r["added"]:
                n = r["added"]
                await update.effective_message.reply_text(
                    f"🗄 Added <b>{n:,}</b> new combos from your file to the DB — "
                    f"searchable with <code>/combo</code>.",
                    parse_mode=ParseMode.HTML)
    except Exception:
        pass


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
        batch_label = f" _{batch_info['current']}/{batch_info['total']}_"

    fsize_str = ""
    fsize = ctx.user_data.get("pending_tg_size") or (
        os.path.getsize(ctx.user_data["file_path"])
        if ctx.user_data.get("file_path") and os.path.exists(ctx.user_data.get("file_path",""))
        else 0
    )
    if fsize:
        fsize_str = f"  📏 `{fsize/1_048_576:.0f} MB`"

    stats_line = _sys_stats()
    header = (
        f"✅ *{file_name}*{batch_label}{fsize_str}\n"
        f"📊 `{s['total']:,}` lines · `{s['combos']:,}` combos · `{s['unique']:,}` unique\n"
        f"🔍 Format: `{s['format']}`\n"
        + (f"`{stats_line}`\n" if stats_line else "") +
        f"\n✏️ Type a keyword to extract — e.g. `netflix` · `gmail.com`"
    )

    kb = _kb_domains(top, batch_info=batch_info)
    await msg.reply_markdown(header, reply_markup=kb)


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
        await update.message.reply_markdown(
            f"📦 *{name}*\n"
            f"📏 Size: `{file_size/1_048_576:.0f} MB`   💾 Free: `{_disk_free()}`\n\n"
            "🌐 *Which domain or keyword do you want to extract?*\n"
            "_Type now — I'll download and extract in one step:_\n\n"
            "`netflix` · `gmail.com` · `netflix, spotify`"
        )
        return
    else:
        # Small file — standard Bot API
        await ctx.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
        try:
            tg = await doc.get_file()
            await tg.download_to_drive(fpath)
        except Exception as e:
            await update.message.reply_text(f"❌ Could not download file from Telegram: {e}")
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

    # Login code interception — must be before auth check (admin flow)
    uid = update.effective_user.id
    if uid in _login_pending:
        await _handle_login_code(update, text)
        return

    # ── global access gate: banned / maintenance ──────────────────────────
    gate = _access_gate(uid)
    if gate:
        await reply_html(update.message, gate)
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
        if state in (S.WAIT_KEYWORD, S.WAIT_PASS, S.COLLECT_FILES, S.WAIT_COMBO):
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
            await update.message.reply_markdown(
                f"📋 *{len(urls)} links queued.*\n\n"
                "🌐 *Which domain or keyword do you want to extract from all files?*\n"
                "_Type it now — I'll download and extract each file automatically:_\n\n"
                "`netflix` · `gmail.com` · `netflix, spotify`"
            )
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

    # /combo keyword — search the deduped DB
    if state == S.WAIT_COMBO:
        await _process_combo_keyword(update, ctx, text)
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
            await status.edit_text(f"⏳ Downloading ({label})…")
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
    await update.message.reply_markdown(
        "🔗 Link received.\n\n"
        "🌐 *Which domain or keyword do you want to extract?*\n"
        "_Type it now — I'll download and extract in one step:_\n\n"
        "`netflix` · `gmail.com` · `netflix, spotify, amazon`"
    )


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
        f"⏳ [{current}/{total}] Downloading…"
    )

    async def on_mode(label: str):
        _cur_mode[0] = label
        try:
            await status_msg.edit_text(f"⏳ [{current}/{total}] Downloading ({label})…")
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
        txt = f"[{current}/{total}] " + bar_txt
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

    summary = f"✅ [{current}/{total}] Downloaded: `{fname}`  ({_fmt_size(fsize)}) — {_eta_str(elapsed)} at {_fmt_speed(speed)}"
    if _worker_count[0] > 1:
        summary += f" using {_worker_count[0]} workers"
    await status_msg.edit_text(summary, parse_mode=ParseMode.MARKDOWN)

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
            "mode_combo": ("combo", "any login:pass"),
            "mode_full": ("full", "url:user:pass"),
            "mode_mail_pass": ("mail_pass", "mail:pass"),
            "mode_user_pass": ("user_pass", "user:pass (no @)"),
            "mode_id_pass": ("id_pass", "id:pass"),
            "mode_phone_pass": ("phone_pass", "phone:pass"),
            "mode_all": ("all", "ALL without url"),
        }
        mode_key, mode_name = mode_map.get(data, ("combo", "any login:pass"))
        ctx.user_data["combo_mode"] = mode_key
        await q.edit_message_text(
            f"✅ Output mode set to: *{mode_name}*",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    # ── /keys category extract ─────────────────────────────────────────────
    if data.startswith("key:"):
        if not is_authorised(q.from_user.id):
            await _safe_answer(q, "🔐 Subscriber feature.", show_alert=True)
            return
        await _run_key_extract(update, ctx, q, data[len("key:"):])
        return

    # ── main menu buttons ──────────────────────────────────────────────────
    if data == "menu_combo":
        if not is_authorised(q.from_user.id):
            await _safe_answer(q, "🔐 Subscriber feature.", show_alert=True)
            return
        await q.edit_message_text("🔎 <b>DB search</b> — type a keyword:",
                                  parse_mode=ParseMode.HTML)
        _set_state(ctx, S.WAIT_COMBO)
        return
    if data == "menu_keys":
        if not is_authorised(q.from_user.id):
            await _safe_answer(q, "🔐 Subscriber feature.", show_alert=True)
            return
        import db_dump
        cats = db_dump.key_categories()
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(label, callback_data=f"key:{name}")]
             for name, label in cats.items()])
        try:
            await q.edit_message_text(
                "🔑 <b>Extract from the combo DB</b>\n"
                "Pick a category — I'll scan every stored line and pull "
                "matching keys/tokens.",
                parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            pass
        return
    if data == "menu_dumps":
        if not is_authorised(q.from_user.id):
            await _safe_answer(q, "🔐 Subscriber feature.", show_alert=True)
            return
        from tg_downloader import list_saved_txt
        docs = await list_saved_txt(8)
        lines = [f"📂 <b>ULP files</b>\n"]
        if not docs:
            lines.append("No .txt files found.")
        for i, d in enumerate(docs, 1):
            lines.append(f"{i}. <code>{esc(d['name'][:60])}</code> — {d['size']/1_048_576:.1f} MB")
        lines.append("\n<code>/dumped 3</code> — download & extract")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📥 Dump ALL into DB", callback_data="menu_dumpdb")],
            [InlineKeyboardButton("📨 Forward via Kitty Bot (fast)", callback_data="menu_forward")],
            [InlineKeyboardButton("🔙 Main Menu", callback_data="menu_main")],
        ])
        try:
            await q.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML,
                                      reply_markup=kb)
        except Exception:
            pass
        return
    if data == "menu_stats":
        try:
            await q.edit_message_text("📊 Computing dashboard…")
            text = await asyncio.to_thread(_stats_text)
            await q.edit_message_text(text, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return
    if data == "menu_mode":
        await q.edit_message_text(
            "⚙️ Pick output format:", reply_markup=_kb_combo_mode(_mode(ctx)))
        return
    if data == "menu_dumpdb":
        if not is_admin(q.from_user.id):
            await _safe_answer(q, "⛔ Admin only.", show_alert=True)
            return
        await q.edit_message_text("🔄 Starting DB dump…")
        if q.from_user.id in _DUMPDB_TASKS and not _DUMPDB_TASKS[q.from_user.id].done():
            await q.edit_message_text("⏳ A DB build is already running.")
            return
        chat_id = q.message.chat.id
        task = asyncio.create_task(_run_dumpdb(chat_id, ctx.application.bot,
                                               q.from_user.id))
        _DUMPDB_TASKS[q.from_user.id] = task
        return
    if data == "menu_forward":
        if not is_admin(q.from_user.id):
            await _safe_answer(q, "⛔ Admin only.", show_alert=True)
            return
        if _FORWARD_CLIENT is None:
            await _safe_answer(q, "📨 Receiver bot not running.", show_alert=True)
            return
        if q.from_user.id in _DUMPDB_TASKS and not _DUMPDB_TASKS[q.from_user.id].done():
            await _safe_answer(q, "⏳ A DB build is already running.", show_alert=True)
            return
        status_msg = await ctx.bot.send_message(
            q.message.chat.id, "📨 Forwarding ULPs to receiver bot…")
        task = asyncio.create_task(_run_forward_dump(
            q.message.chat.id, ctx.application.bot, q.from_user.id, status_msg))
        _DUMPDB_TASKS[q.from_user.id] = task
        return
    if data == "menu_snipe":
        if not is_admin(q.from_user.id):
            await _safe_answer(q, "⛔ Admin only.", show_alert=True)
            return
        if _FORWARD_CLIENT is None:
            await _safe_answer(q, "📨 Receiver bot not running.", show_alert=True)
            return
        if q.from_user.id in _DUMPDB_TASKS and not _DUMPDB_TASKS[q.from_user.id].done():
            await _safe_answer(q, "⏳ A job is already running.", show_alert=True)
            return
        status_msg = await ctx.bot.send_message(
            q.message.chat.id, "🎯 Sniping msg <code>5563</code>…",
            parse_mode=ParseMode.HTML)
        task = asyncio.create_task(_run_snipe(
            q.message.chat.id, ctx.application.bot, q.from_user.id, status_msg,
            -1004363569216, 5563))
        _DUMPDB_TASKS[q.from_user.id] = task
        return
    if data == "menu_main":
        try:
            await q.edit_message_text(
                f"{e('bolt')} <b>⚡ ULP → Combo Bot — Main Menu</b>\n\n"
                f"Pick an action below 👇",
                parse_mode=ParseMode.HTML, reply_markup=_main_menu_keyboard())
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

async def _process_combo_keyword(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str):
    """/combo flow: keyword → DB search → send results (deduped)."""
    import db_dump
    kw = text.strip()
    if not kw:
        await update.message.reply_text("⚠️ Type a keyword, e.g. <code>netflix</code>.")
        return

    mode = _mode(ctx)
    status = await update.message.reply_text(f"🔎 Searching DB for <code>{esc(kw)}</code>…",
                                             parse_mode=ParseMode.HTML)
    try:
        rows = await asyncio.to_thread(db_dump.search, kw, None, 20_000, mode)
    except Exception as exc:
        await status.edit_text(f"❌ Search failed: {esc(exc)}",
                               parse_mode=ParseMode.HTML)
        _set_state(ctx, S.IDLE)
        return

    if not rows:
        await status.edit_text(f"❌ No combos found for <code>{esc(kw)}</code>.",
                               parse_mode=ParseMode.HTML)
        _set_state(ctx, S.IDLE)
        return

    await status.edit_text(f"✅ {len(rows):,} combos for <code>{esc(kw)}</code> "
                           f"[{mode}] — sending file…",
                           parse_mode=ParseMode.HTML)
    out = "\n".join(rows)
    if len(out) > 40000:
        out = out[:40000] + "\n…(truncated)"
    fname = f"{kw.replace(' ', '_')[:30]}.txt"
    await ctx.bot.send_document(
        chat_id=update.effective_chat.id,
        document=io.BytesIO(out.encode()),
        filename=fname,
        caption=f"🔎 {kw} • {len(rows):,} combos [{mode}]",
    )
    _set_state(ctx, S.IDLE)


async def _process_keywords(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str):
    """Handle typed keyword(s) — extract combos then re-show domain menu."""
    keywords = [k.strip() for k in text.replace("،", ",").split(",") if k.strip()]
    if not keywords:
        await update.message.reply_text("⚠️ Please type at least one keyword.")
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
            f"⏳ Connecting…  {tg_name} ({tg_size/1_048_576:.0f} MB)"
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
                    f"⏳ Downloading ({label})…  {tg_name} ({tg_size/1_048_576:.0f} MB)"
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
                prog = _progress_text(done, total, _start, _prev, mode_label=_tg_mode[0] or "", chunk_speed=_latest_chunk_speed[0])
                if _tg_mode[0]:
                    prog = (
                        f"⏳ Downloading ({_tg_mode[0]})…  {tg_name}"
                        f" ({tg_size/1_048_576:.0f} MB)\n" + prog
                    )
                await status_msg.edit_text(prog)
            except Exception:
                pass

        try:
            dl_task = asyncio.create_task(download_tg_file(
                pending_tg, fpath, _tg_prog,
                chat_id=tg_chat_id, message_id=tg_msg_id,
                fwd_chat_id=tg_fwd_chat_id, fwd_message_id=tg_fwd_msg_id,
                mode_cb=_tg_mode_cb,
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
        except Exception as e:
            await status_msg.edit_text(f"❌ Download failed: {e}")
            _reset(ctx)
            return
        finally:
            ctx.user_data.pop("_active_task", None)

        actual = os.path.getsize(fpath)
        await status_msg.edit_text(f"✅ Downloaded: {tg_name}  ({actual/1_048_576:.1f} MB)")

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
            await ctx.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)
            await _stream_extract(msg, ctx, fpath, tg_name, kw, full_ln)

        _set_state(ctx, S.WAIT_KEYWORD)
        await msg.reply_markdown(
            "✅ Done! Type another keyword to extract more:\n"
            "_e.g._ `spotify` · `amazon`\n\n"
            "Or /cancel to finish."
        )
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
        except Exception as e:
            await msg.reply_text(f"❌ Could not read file: {e}")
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
        fname = ctx.user_data.get("file_name", "file.txt")
        for kw in keywords:
            await ctx.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)
            await _stream_extract(msg, ctx, fpath, fname, kw, full_ln)
        _set_state(ctx, S.WAIT_KEYWORD)
        await msg.reply_markdown(
            "✅ Done! Type another keyword to extract more, or /cancel to finish."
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
    except Exception as e:
        logger.exception("Processing error")
        await msg.reply_text(f"❌ Error during processing: {e}")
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

    await msg.reply_markdown(
        f"⚙️ Processing `{total}` file(s) for: `{', '.join(keywords)}`\n"
        "_Downloading & extracting — combined results sent at the end…_"
    )

    # keyword → {seen set for dedup, results list}
    merged: dict[str, dict] = {kw: {"seen": set(), "results": [], "label": kw} for kw in keywords}

    for idx, file_info in enumerate(queue, 1):
        fid   = file_info["file_id"]
        fname = file_info["name"]
        fsize = file_info["size"]
        fpath = os.path.join(tmp, f"{idx}_{fname}")

        status_msg = await msg.reply_text(
            f"⏳ [{idx}/{total}] Connecting…  {fname} ({fsize/1_048_576:.0f} MB)"
        )
        last_upd = [0]
        _prev    = [0, _time.monotonic()]
        _start   = _time.monotonic()

        _ml = [None]  # shared mutable mode label for this file

        async def _mode_cb(label: str, _sm=status_msg, _fn=fname, _fs=fsize, _i=idx, _t=total, _ml=_ml):
            _ml[0] = label
            try:
                await _sm.edit_text(
                    f"⏳ [{_i}/{_t}] Downloading ({label})…  {_fn} ({_fs/1_048_576:.0f} MB)"
                )
            except Exception:
                pass

        async def _prog(done, total_b, _sm=status_msg, _fn=fname, _i=idx, _t=total, _ml=_ml):
            now = asyncio.get_running_loop().time()
            if now - last_upd[0] < PROGRESS_UPDATE_INTERVAL:
                return
            last_upd[0] = now
            mode_part = f" ({_ml[0]})" if _ml[0] else ""
            txt = f"[{_i}/{_t}] {_fn}{mode_part}\n" + _progress_text(done, total_b, _start, _prev, mode_label=_ml[0] or "")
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
        except Exception as e:
            await status_msg.edit_text(f"❌ [{idx}/{total}] {fname} — download failed: {e}")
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
            except Exception as e:
                kw_counts.append(f"`{kw}` ❌ {e}")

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
            await msg.reply_text(f"❌ No combos found for {label} across all files.")
            continue

        safe    = label.strip('"@').replace(".", "_")[:40]
        outname = f"{safe}_combined.txt"
        await ctx.bot.send_document(
            chat_id  = msg.chat.id,
            document = io.BytesIO("\n".join(results).encode()),
            filename = outname,
            caption  = f"🗂 {label} • {count:,} combos (merged {total} files)",
        )
        any_sent = True

    await msg.reply_markdown(
        f"✅ *Done — {total} file(s) merged.*\n"
        "Send new files or use /batchfiles again."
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
    status_msg = await msg.reply_markdown(
        f"⚙️ Processing *{total}* link(s) for: `{', '.join(keywords)}`\n"
        "_Downloading & extracting — combined results sent at the end…_"
    )

    for idx, url in enumerate(urls, 1):
        ctx.user_data["batch_current"] = idx
        ctx.user_data["batch_total"]   = total

        try:
            await status_msg.edit_text(f"⏳ [{idx}/{total}] Downloading…")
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
                await status_msg.edit_text(f"⏳ [{_idx}/{total}] Downloading ({label})…")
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
                await status_msg.edit_text(f"[{_idx}/{total}] {bar}")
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
        except Exception as e:
            try:
                await status_msg.edit_text(f"❌ [{idx}/{total}] Download failed: {e}")
            except Exception:
                pass
            continue

        fname = os.path.basename(fpath)
        fsize = os.path.getsize(fpath)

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
            except Exception as e:
                kw_counts.append(f"`{kw}` ❌ {e}")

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
            await msg.reply_text(f"❌ No combos found for {label} across all {total} file(s).")
            continue

        safe    = label.strip('"@').replace(".", "_")[:40]
        outname = f"{safe}_combined.txt"
        await ctx.bot.send_document(
            chat_id  = msg.chat.id,
            document = io.BytesIO("\n".join(results).encode()),
            filename = outname,
            caption  = f"🗂 {label} • {count:,} combos (merged {total} files)",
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

async def _startup_seed_db(application):
    """On boot: resume any pending dump-queue items, and seed from Saved
    Messages only if the DB is still empty."""
    import db_dump
    try:
        # Resume persistent dump queue if there's unfinished work.
        pending = db_dump.pending_queue(limit=5000)
        if pending:
            logger.info("Resuming dump queue: %s files pending", len(pending))
            asyncio.create_task(_drain_queue(application.bot, pending))
            return
        if db_dump.count() > 0:
            return
        from tg_downloader import list_saved_txt, download_dump
        logger.info("DB empty — seeding from Saved Messages…")
        docs = await list_saved_txt(8)
        tmp = _mkdtemp(prefix="dbseed_")
        added = 0
        for i, d in enumerate(docs):
            if int(d.get("size") or 0) > 4 * 1024 * 1024 * 1024:
                continue
            row = dict(d, chat_id="me", chat="me")
            dest = os.path.join(tmp, f"seed{i}.txt")
            try:
                info = await download_dump(row, dest)
            except Exception:
                continue
            if not info or info.get("too_large"):
                continue
            try:
                r = db_dump.insert_files([info["path"]], tag=d.get("name", "saved"))
                added += r["added"]
            except Exception as exc:
                logger.warning("seed insert failed: %s", exc)
            try:
                os.remove(info["path"])
            except OSError:
                pass
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass
        logger.info("DB seeded: %s combos added, total=%s", added,
                    db_dump.count())
    except Exception as exc:
        logger.warning("DB seed failed: %s", exc)


async def _drain_queue(bot, rows, workers: int = 6):
    """Ingest queued ULP rows (persistent — survives restarts)."""
    import db_dump
    from tg_downloader import download_dump
    tmp = _mkdtemp(prefix="dbqueue_")
    dl_dir = os.path.join(tmp, "dl")
    os.makedirs(dl_dir, exist_ok=True)
    try:
        free = shutil.disk_usage(_data_base()).free
    except OSError:
        free = 0
    budget = max(0, free - DISK_RESERVE) if free else 0
    if not budget:
        budget = 40 * 1024 * 1024 * 1024
    budget = min(budget, 40 * 1024 * 1024 * 1024)
    per_file = 6 * 1024 * 1024 * 1024

    added = done = used = failed = 0
    q = asyncio.Queue()
    for row in rows:
        q.put_nowait(row)

    async def ingest_one(row):
        nonlocal added, done, used, failed
        size = int(row.get("size") or 0)
        if size > per_file or used + size > budget:
            return
        name = os.path.basename(row.get("name") or "dump.txt")
        dest = os.path.join(dl_dir, f"{row.get('message_id', 0)}_{name}")
        try:
            info = await download_dump(row, dest, max_bytes=per_file)
        except Exception:
            return
        if not info or info.get("too_large"):
            return
        try:
            r = await asyncio.to_thread(
                db_dump.insert_files, [info["path"]], tag=row.get("name", ""))
            added += r["added"]
        except Exception:
            failed += 1
            return
        try:
            os.remove(info["path"])
        except OSError:
            pass
        db_dump.mark_ingested(row.get("unique_id") or "",
                              row.get("name") or "", size)
        db_dump.mark_queue_done(row.get("unique_id") or "")
        done += 1
        used += size

    async def worker():
        while True:
            while _FORWARD_ACTIVE_FLAG:
                await asyncio.sleep(2)
            try:
                row = await q.get()
            except Exception:
                return
            try:
                await ingest_one(row)
            finally:
                q.task_done()

    tasks = [asyncio.create_task(worker()) for _ in range(workers)]
    try:
        await q.join()
    except Exception:
        pass
    for t in tasks:
        try:
            await asyncio.wait_for(t, timeout=600)
        except Exception:
            t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    try:
        shutil.rmtree(tmp, ignore_errors=True)
    except Exception:
        pass
    qs = db_dump.queue_stats()
    total = db_dump.count()
    logger.info("Queue drained: %s done · %s new combos · %s left · db=%s",
                done, added, qs.get("queued", 0), total)
    if bot and done:
        try:
            await bot.send_message(
                8319534224,
                f"✅ <b>Dump queue drained</b> (auto-resume)\n"
                f"{done} files · {added:,} new combos · "
                f"{qs.get('queued', 0)} left\nTotal: <b>{total:,}</b>",
                parse_mode=ParseMode.HTML)
        except Exception:
            pass


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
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
    app.add_handler(CommandHandler("menu",        cmd_menu))
    app.add_handler(CommandHandler("stats",       cmd_stats))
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
    app.add_handler(CommandHandler("dumps",       cmd_dumps))
    app.add_handler(CommandHandler("dumped",      cmd_dumped))
    app.add_handler(CommandHandler("combo",       cmd_combo))
    app.add_handler(CommandHandler("dumpdb",      cmd_dumpdb))
    app.add_handler(CommandHandler("forwardump",  cmd_forwardump))
    app.add_handler(CommandHandler("snipe",       cmd_snipe))
    app.add_handler(CommandHandler("apikeys",     cmd_apikeys))
    app.add_handler(CommandHandler("keys",        cmd_keys))
    app.add_handler(CommandHandler("ipports",     cmd_ipports))
    app.add_handler(CommandHandler("cancel",      cmd_cancel))
    app.add_handler(CommandHandler("login",       cmd_login))
    app.add_handler(CommandHandler("id",          cmd_id))
    app.add_handler(CommandHandler("ban",         cmd_ban))
    app.add_handler(CommandHandler("unban",       cmd_unban))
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
        asyncio.create_task(_startup_seed_db(application))
        asyncio.create_task(_start_forward_receiver())     # kitty receiver bot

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
    logger.info("Bot starting… admins=%s", sorted(ADMIN_IDS))
    # Python 3.14 removed the implicit main-thread event loop; PTB 21.x still
    # calls asyncio.get_event_loop() inside run_polling().
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
        poll_interval=0.0,
        timeout=30,
    )


if __name__ == "__main__":
    main()
