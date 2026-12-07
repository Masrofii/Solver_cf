"""
Dedicated Telegram Bot for Old Scraped + New Scraped Proxies (@Old_go_proxy_bot)
Commands & Features:
- /start, /stats — Dashboard with real-time counters & interactive menu
- /checkdead — Fast probe to check & isolate dead proxies
- /extractold — Pull all working proxies from historical mined accounts (accounts.json)
- /addproxy <proxy> — Manually add a proxy to the active pool
- /delproxy <proxy> — Remove/delete a proxy from all files
- /purgedead — Remove all dead proxies from the active extracted pool
- Interactive inline buttons for audits, top 10 speed list, and file export
"""
import asyncio
import io
import time
from typing import Optional
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters, ContextTypes
from loguru import logger

from gologin_farm.config import load_config
from gologin_farm.proxy_checker import ProxyAuditor


def _keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🌾 Fresh Farmed", callback_data="fresh_view"),
            InlineKeyboardButton("📦 Old Scraped", callback_data="old_view"),
        ],
        [
            InlineKeyboardButton("⚡ Top 10 Fastest", callback_data="top10"),
            InlineKeyboardButton("📊 Pool Stats", callback_data="stats"),
        ],
        [
            InlineKeyboardButton("🔍 Audit Fresh", callback_data="audit_fresh"),
            InlineKeyboardButton("🔍 Audit Old", callback_data="audit_old"),
        ],
        [
            InlineKeyboardButton("♻️ Extract from Accounts", callback_data="extract_accounts"),
            InlineKeyboardButton("🧹 Purge Dead", callback_data="purge_dead"),
        ],
        [
            InlineKeyboardButton("📥 Export Fresh TXT", callback_data="export_fresh"),
            InlineKeyboardButton("💀 Dead Isolated", callback_data="dead_stats"),
        ]
    ])


async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    auditor = ProxyAuditor()
    s = auditor.stats()
    text = (
        "🤖 <b>GoLogin Farm — Proxy Hub & Manager</b> (@Old_go_proxy_bot)\n\n"
        f"🌾 <b>Fresh Farmed (New):</b> <code>{s['new_scraped_total']}</code>\n"
        f"📦 <b>Old Scraped Pool:</b> <code>{s['old_total']}</code>\n"
        f"⚡ <b>Verified Working:</b> <code>{s['working_total']}</code>\n"
        f"💀 <b>Dead Isolated:</b> <code>{s['dead_total']}</code>\n\n"
        "<b>Available Commands:</b>\n"
        "• <code>/checkdead</code> — Scan pool & isolate dead proxies\n"
        "• <code>/extractold</code> — Extract proxies from mined accounts\n"
        "• <code>/addproxy &lt;line&gt;</code> — Add proxy to active pool\n"
        "• <code>/delproxy &lt;line&gt;</code> — Delete proxy across all files\n"
        "• <code>/purgedead</code> — Wipe dead proxies from pool\n\n"
        "Or use the buttons below:"
    )
    if update.message:
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=_keyboard())
    elif update.callback_query:
        await update.callback_query.message.edit_text(text, parse_mode="HTML", reply_markup=_keyboard())


async def cmd_checkdead(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    auditor = ProxyAuditor()
    if auditor.is_auditing:
        await update.message.reply_text("⏳ An audit is already running in the background...")
        return
    msg = await update.message.reply_text("🔍 <b>Starting dead proxy sweep...</b>", parse_mode="HTML")
    res = await auditor.run_audit_async(target="new", limit=150)
    await msg.edit_text(
        f"✅ <b>Sweep Complete!</b>\n\n"
        f"• Verified Working: <code>{res.get('working', 0)}</code>\n"
        f"• Dead Isolated: <code>{res.get('dead', 0)}</code>\n\n"
        "Dead proxies were automatically moved to <code>storage/dead_proxies.txt</code>.",
        parse_mode="HTML"
    )


async def cmd_extractold(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    auditor = ProxyAuditor()
    added = auditor.extract_from_accounts()
    s = auditor.stats()
    await update.message.reply_text(
        f"♻️ <b>Extraction Completed!</b>\n\n"
        f"• New Unique Extracted: <code>{added}</code>\n"
        f"• Total Extracted Pool: <code>{s['new_scraped_total']}</code>",
        parse_mode="HTML"
    )


async def cmd_addproxy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: <code>/addproxy &lt;proxy_line&gt;</code>", parse_mode="HTML")
        return
    proxy_line = " ".join(context.args)
    auditor = ProxyAuditor()
    ok = auditor.add_proxy(proxy_line, target="new")
    if ok:
        await update.message.reply_text(f"✅ Added proxy to active pool:\n<code>{proxy_line}</code>", parse_mode="HTML")
    else:
        await update.message.reply_text("❌ Failed to add proxy.")


async def cmd_delproxy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: <code>/delproxy &lt;ip_or_proxy_line&gt;</code>", parse_mode="HTML")
        return
    target = " ".join(context.args)
    auditor = ProxyAuditor()
    counts = auditor.delete_proxy(target)
    total_del = sum(counts.values())
    if total_del > 0:
        await update.message.reply_text(
            f"🗑 <b>Deleted {total_del} occurrence(s) of '{target}'</b>\n"
            f"• Extracted: {counts.get('new', 0)}\n"
            f"• Working: {counts.get('working', 0)}\n"
            f"• Dead: {counts.get('dead', 0)}",
            parse_mode="HTML"
        )
    else:
        await update.message.reply_text(f"⚠️ Proxy matching '<code>{target}</code>' not found.", parse_mode="HTML")


async def cmd_purgedead(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    auditor = ProxyAuditor()
    removed = auditor.purge_dead()
    await update.message.reply_text(f"🧹 Purged <b>{removed}</b> dead proxies from the active pool.", parse_mode="HTML")


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data
    auditor = ProxyAuditor()

    if data == "stats":
        s = auditor.stats()
        text = (
            "📊 <b>Full Proxy Telemetry</b>\n\n"
            f"• 🌾 <b>New Farmed (Total):</b> <code>{s['new_scraped_total']}</code>\n"
            f"• 📦 <b>Old Scraped Pool:</b> <code>{s['old_total']}</code>\n"
            f"• ⚡ <b>Ranked Working:</b> <code>{s['working_total']}</code>\n"
            f"• 💀 <b>Dead Isolated:</b> <code>{s['dead_total']}</code>\n"
            f"• ⚙️ <b>Audit Engine:</b> <code>{'AUDITING...' if auditor.is_auditing else 'IDLE'}</code>\n"
        )
        await query.message.edit_text(text, parse_mode="HTML", reply_markup=_keyboard())

    elif data == "fresh_view":
        s = auditor.stats()
        fresh_samples = auditor.load_new_scraped(limit=5)
        text = (
            "🌾 <b>Fresh Farmed Proxies</b>\n\n"
            f"• Total Farmed: <code>{s['new_scraped_total']}</code>\n\n"
            "<b>Latest 5 Extractions:</b>\n"
        )
        for idx, p in enumerate(fresh_samples, 1):
            text += f"{idx}. <code>{p}</code>\n"
        await query.message.edit_text(text, parse_mode="HTML", reply_markup=_keyboard())

    elif data == "old_view":
        s = auditor.stats()
        old_samples = auditor.load_old(limit=5)
        text = (
            "📦 <b>Old Scraped Pool</b>\n\n"
            f"• Total Loaded: <code>{s['old_total']}</code>\n\n"
            "<b>Sample Old Proxies:</b>\n"
        )
        for idx, p in enumerate(old_samples, 1):
            text += f"{idx}. <code>{p}</code>\n"
        await query.message.edit_text(text, parse_mode="HTML", reply_markup=_keyboard())

    elif data == "top10":
        ranked = auditor.get_top_ranked(10, source="new")
        if not ranked:
            await query.message.edit_text(
                "⚠️ No ranked proxies yet. Click <b>Audit Fresh</b> first.",
                parse_mode="HTML",
                reply_markup=_keyboard()
            )
            return

        lines = ["⚡ <b>Top Fastest Proxies:</b>\n"]
        for idx, item in enumerate(ranked, 1):
            lines.append(f"{idx}. <code>{item['line']}</code> — <b>{int(item['latency_ms'])}ms</b>")
        
        await query.message.edit_text("\n".join(lines), parse_mode="HTML", reply_markup=_keyboard())

    elif data == "dead_stats":
        s = auditor.stats()
        text = (
            f"💀 <b>Dead Proxies Isolated:</b> <code>{s['dead_total']}</code>\n\n"
            "All dead/offline proxies detected during audits are isolated into "
            "<code>storage/dead_proxies.txt</code>."
        )
        await query.message.edit_text(text, parse_mode="HTML", reply_markup=_keyboard())

    elif data in ("audit_fresh", "audit_old"):
        if auditor.is_auditing:
            await query.message.reply_text("⏳ An audit is already running in the background...")
            return

        target_pool = "new" if data == "audit_fresh" else "old"
        asyncio.create_task(auditor.run_audit_async(target=target_pool, limit=200))
        await query.message.edit_text(
            f"🚀 <b>Audit & Rank started for [{target_pool.upper()}]!</b>\n"
            "Testing latency, sorting speed, and isolating dead proxies in background.\n"
            "Check back in a minute.",
            parse_mode="HTML",
            reply_markup=_keyboard()
        )

    elif data == "extract_accounts":
        added = auditor.extract_from_accounts()
        s = auditor.stats()
        await query.message.edit_text(
            f"♻️ <b>Extraction Completed!</b>\n\n"
            f"• New Unique Extracted: <code>{added}</code>\n"
            f"• Total Extracted Pool: <code>{s['new_scraped_total']}</code>",
            parse_mode="HTML",
            reply_markup=_keyboard()
        )

    elif data == "purge_dead":
        removed = auditor.purge_dead()
        await query.message.edit_text(
            f"🧹 Purged <b>{removed}</b> dead proxies from the active pool.",
            parse_mode="HTML",
            reply_markup=_keyboard()
        )

    elif data == "export_fresh":
        fresh = auditor.load_new_scraped(limit=0)
        if not fresh:
            await query.message.reply_text("No fresh proxies scraped yet.")
            return

        payload = "\n".join(fresh).encode("utf-8")
        bio = io.BytesIO(payload)
        bio.name = "fresh_farmed_proxies.txt"
        await query.message.reply_document(
            document=bio,
            caption=f"🌾 Exported {len(fresh)} fresh proxies scraped by the farmer."
        )


async def run_proxy_bot(token: str) -> None:
    logger.info(f"Starting Unified Proxy Bot (@Old_go_proxy_bot) with token: {token[:12]}...")
    app = Application.builder().token(token).build()
    
    # Commands
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("stats", start_handler))
    app.add_handler(CommandHandler("checkdead", cmd_checkdead))
    app.add_handler(CommandHandler("extractold", cmd_extractold))
    app.add_handler(CommandHandler("addproxy", cmd_addproxy))
    app.add_handler(CommandHandler("delproxy", cmd_delproxy))
    app.add_handler(CommandHandler("purgedead", cmd_purgedead))
    
    # Callback queries
    app.add_handler(CallbackQueryHandler(callback_handler))

    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    logger.info("Unified Proxy Bot (@Old_go_proxy_bot) running.")
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


if __name__ == "__main__":
    cfg = load_config()
    tok = cfg.get("telegram", {}).get("proxy_bot_token")
    if tok:
        asyncio.run(run_proxy_bot(tok))
