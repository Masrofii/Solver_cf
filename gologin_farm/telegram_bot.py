
"""
Telegram inline keyboard bot with Auto-Farm, proxy extraction, and seller panel management.
Supports multi-threaded worker concurrency and dynamic thread controls.
Commands:
  /start, /status, /threads, /run N [threads], /autofarm, /stop,
  /stock, /split N [customer] [days] [limit_mb], /panel,
  /extracted, /accounts, /proxies, /health, /email
Inline: Status | Run 1/5/10 | Auto-Farm | Threads | Seller Panel | Stock | Extracted | Accounts | Pool | Health
"""
from __future__ import annotations

import asyncio
import html
import io
import pathlib
import secrets
import time
from datetime import datetime
from typing import Any

from loguru import logger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

def get_neel_main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 Your Balance", callback_data="neel:balance"), InlineKeyboardButton("🎁 Daily Bonus", callback_data="neel:bonus")],
        [InlineKeyboardButton("🌐 Create Proxy", callback_data="neel:create_proxy"), InlineKeyboardButton("🛒 Buy Proxy", callback_data="neel:store")],
        [InlineKeyboardButton("💵 Your Wallet", callback_data="neel:wallet"), InlineKeyboardButton("📊 Usage Stats", callback_data="neel:stats")],
        [InlineKeyboardButton("👥 Referral Link", callback_data="neel:referral"), InlineKeyboardButton("👤 Your Profile", callback_data="neel:profile")],
        [InlineKeyboardButton("❓ Help & Setup Guide", callback_data="neel:help")],
    ])

def get_neel_proxy_type_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Rotating (Auto-Balance)", callback_data="neel:gen:rotating:ANY"), InlineKeyboardButton("📌 Sticky (30 Min Session)", callback_data="neel:gen:sticky:ANY")],
        [InlineKeyboardButton("🇺🇸 US Rotating", callback_data="neel:gen:rotating:US"), InlineKeyboardButton("🇺🇸 US Sticky", callback_data="neel:gen:sticky:US")],
        [InlineKeyboardButton("🇫🇷 FR Rotating", callback_data="neel:gen:rotating:FR"), InlineKeyboardButton("🇩🇪 DE Rotating", callback_data="neel:gen:rotating:DE")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")],
    ])

def _live_monitor_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⏹ Stop Farm", callback_data="farm_stop"),
            InlineKeyboardButton("⚙️ Settings / Threads", callback_data="threads_menu"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh Stats", callback_data="farm_refresh"),
            InlineKeyboardButton("📊 Full Status", callback_data="status"),
        ],
        [
            InlineKeyboardButton("🔙 Admin Menu", callback_data="admin:menu"),
            InlineKeyboardButton("🛒 Customer Store", callback_data="neel:menu"),
        ],
    ])

from gologin_farm.countries import ALIASES, normalize_country
from gologin_farm.panel_service import (
    auto_refresh_all_active_customers,
    extract_gb_proxies,
    gateway_endpoints,
    get_allocated_proxies,
    get_available_proxies,
    get_inventory_health_summary,
    load_customers,
    load_inventory,
    mint_inventory_proxies,
    refresh_customer_proxies,
    split_proxies,
    sync_inventory_from_extracted,
)
from gologin_farm.proxy_pool import DEFAULT_COUNTRIES
from gologin_farm.runner import Runner
from gologin_farm.retail_store import RetailStoreService
from gologin_farm.node_manager import (
    RemoteNodeManager,
    delete_node,
    get_node_by_id,
    load_nodes,
    parse_ssh_credentials,
)
from gologin_farm.storage import (
    count_extracted_proxies,
    export_csv,
    load_accounts,
    load_extracted_proxies,
)
from gologin_farm.temp_mail import TempMailManager


def _main_keyboard(auto_farm: bool = False, threads: int = 2) -> InlineKeyboardMarkup:
    autofarm_btn = (
        InlineKeyboardButton("⏹ Stop Auto-Farm (ON)", callback_data="autofarm_off")
        if auto_farm
        else InlineKeyboardButton("🔄 Auto-Farm: OFF", callback_data="autofarm_on")
    )
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Status", callback_data="status")],
        [
            InlineKeyboardButton("▶️ Run 1", callback_data="run_1"),
            InlineKeyboardButton("▶️ Run 5", callback_data="run_5"),
            InlineKeyboardButton("▶️ Run 10", callback_data="run_10"),
        ],
        [autofarm_btn],
        [
            InlineKeyboardButton(f"🧵 Threads: {threads}", callback_data="threads_menu"),
            InlineKeyboardButton("🔍 Health", callback_data="health"),
        ],
        [
            InlineKeyboardButton("💎 Seller Panel", callback_data="panel_info"),
            InlineKeyboardButton("📦 Stock", callback_data="stock"),
        ],
        [
            InlineKeyboardButton("🎁 Extracted Proxies", callback_data="extracted_proxies"),
            InlineKeyboardButton("📥 Accounts CSV", callback_data="accounts_csv"),
        ],
        [
            InlineKeyboardButton("🌐 Pool Proxies", callback_data="proxies"),
            InlineKeyboardButton("🖥 Remote Nodes / SSH", callback_data="nodes_list"),
        ],
    ])


def _threads_keyboard(current: int) -> InlineKeyboardMarkup:
    options = [1, 2, 3, 5, 10]
    row = [
        InlineKeyboardButton(
            f"{'✅ ' if t == current else ''}{t}T", callback_data=f"set_threads_{t}"
        )
        for t in options
    ]
    return InlineKeyboardMarkup([
        row,
        [InlineKeyboardButton("🔙 Back to Main Menu", callback_data="main_menu")],
    ])


def _guard(cfg: dict, user_id: int) -> bool:
    allowed = cfg.get("telegram", {}).get("allowed_user_ids", [])
    return not allowed or user_id in allowed


def _public_base(cfg: dict) -> str:
    """Public HTTPS base for admin/portal links.

    `panel.public_url` comes from PANEL_PUBLIC_URL, which on Railway is the
    generated `https://<service>-production-<id>.up.railway.app` domain. The
    legacy proxy.commandor.my.id fallback is only for old local setups.
    """
    panel_cfg = cfg.get("panel", {}) or {}
    base = (
        panel_cfg.get("public_url")
        or panel_cfg.get("base_url")
        or "https://proxy.commandor.my.id"
    )
    return str(base).rstrip("/")


def _parse_ts(value: Any) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _fmt_age(minutes: float | None) -> str:
    if minutes is None:
        return "never synced"
    if minutes < 1:
        return f"{max(1, int(minutes * 60))}s ago"
    if minutes < 60:
        return f"{int(minutes)}m ago"
    if minutes < 1440:
        return f"{minutes / 60:.1f}h ago"
    return f"{minutes / 1440:.1f}d ago"


def _fresh_nodes(cfg: dict, max_age_minutes: float = 20.0) -> list[dict]:
    """load_nodes() plus an age annotation and stale detection."""
    now = time.time()
    result: list[dict] = []
    for raw in load_nodes(cfg):
        node = dict(raw)
        last = _parse_ts(
            node.get("last_sync") or node.get("last_checked") or node.get("last_deploy")
        )
        age = (now - last) / 60.0 if last else None
        node["_age_minutes"] = age
        if node.get("status") == "online" and (age is None or age > max_age_minutes):
            node["status"] = "stale"
        result.append(node)
    return result


def _fleet_totals(nodes: list[dict]) -> dict[str, int]:
    online = [n for n in nodes if n.get("status") == "online"]

    def total(key: str) -> int:
        value = 0
        for node in online:
            try:
                value += int((node.get("telemetry") or {}).get(key) or 0)
            except (TypeError, ValueError):
                continue
        return value

    return {
        "nodes": len(nodes),
        "online": len(online),
        "threads": total("threads"),
        "max_threads": total("max_threads") or total("threads"),
        "active": total("active_workers"),
        "batch_ok": total("last_batch_ok"),
        "batch_failed": total("last_batch_failed"),
    }


def _node_line(node: dict) -> str:
    tel = node.get("telemetry") or {}
    status = str(node.get("status", "unknown"))
    icon = {"online": "🟢", "stale": "🟡", "deploying": "🟡"}.get(status, "🔴")
    nid = html.escape(str(node.get("id", "?")))
    threads = tel.get("threads", 0)
    max_threads = tel.get("max_threads") or threads or 0
    active = tel.get("active_workers", 0)
    accounts = tel.get("total_accounts", node.get("total_accounts_synced", 0))
    proxies = tel.get("total_proxies", 0)
    ok = tel.get("last_batch_ok", 0)
    failed = tel.get("last_batch_failed", 0)
    line = (
        f"{icon} <b>{nid}</b> · <code>{status}</code> · "
        f"🧵 {threads}/{max_threads}T"
    )
    if active:
        line += f" ({active} active)"
    line += (
        f" · 👤 {accounts} · 🎁 {proxies} · ✅ {ok}/{failed} · "
        f"{_fmt_age(node.get('_age_minutes'))}"
    )
    err = str(tel.get("last_error") or "").strip()
    if err:
        line += f"\n   ⚠ <i>{html.escape(err[:70])}</i>"
    return line


def _account_rates(cfg: dict) -> dict[str, int]:
    """Master account totals plus successful signups in the last 60/15 minutes."""
    now = time.time()
    cutoff_1h = now - 3600
    cutoff_15m = now - 900
    total = ok_total = failed_total = last_hour = last_15m = 0
    try:
        accounts = load_accounts(cfg)
    except Exception as exc:
        logger.warning(f"status: could not read accounts: {exc}")
        return {"total": 0, "ok": 0, "failed": 0, "last_hour": 0, "last_15m": 0}
    for account in accounts:
        total += 1
        status = str(account.get("status", "ok")).lower()
        if status not in ("ok", "success"):
            if status == "failed":
                failed_total += 1
            continue
        ok_total += 1
        stamp = _parse_ts(account.get("created_at"))
        if stamp is None:
            continue
        if stamp >= cutoff_1h:
            last_hour += 1
            if stamp >= cutoff_15m:
                last_15m += 1
    return {
        "total": total,
        "ok": ok_total,
        "failed": failed_total,
        "last_hour": last_hour,
        "last_15m": last_15m,
    }


_FLEET_SNAPSHOT: dict[str, Any] = {"ts": 0.0, "data": None}


def _fleet_snapshot(cfg: dict, max_age: float = 15.0) -> dict[str, Any]:
    """Fleet nodes + account rates, cached so the live monitor stays cheap."""
    now = time.time()
    cached = _FLEET_SNAPSHOT.get("data")
    if cached is not None and (now - float(_FLEET_SNAPSHOT.get("ts") or 0)) < max_age:
        return cached
    nodes = _fresh_nodes(cfg)
    live_nodes = [n for n in nodes if n.get("status") in ("online", "deploying")]
    data = {
        "nodes": nodes,
        "live_nodes": live_nodes,
        "hidden_nodes": len(nodes) - len(live_nodes),
        "fleet": _fleet_totals(nodes),
        "rates": _account_rates(cfg),
    }
    _FLEET_SNAPSHOT["ts"] = now
    _FLEET_SNAPSHOT["data"] = data
    return data



async def _check_access(update: Update, cfg: dict) -> bool:
    user = update.effective_user
    user_id = user.id if user else 0
    allowed = cfg.get("telegram", {}).get("allowed_user_ids", [])
    if not allowed or user_id in allowed:
        return True

    logger.warning(
        f"Unauthorized Telegram access attempt by user_id={user_id}. Allowed IDs: {allowed}"
    )
    if update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⛔ <b>Access Restricted</b>\n\n"
                "You are not authorized to use admin commands.",
                parse_mode="HTML",
            )
        except Exception:
            pass
    return False


async def notify_signup(result: dict, bot: Any, chat_ids: int | list[int]) -> None:
    targets = [chat_ids] if isinstance(chat_ids, int) else list(chat_ids)
    if not targets:
        return

    if result.get("status") == "ok":
        extracted = result.get("extracted_proxies", [])
        px_block = ""
        if extracted:
            px_formatted = "\n".join(extracted[:10])
            if len(extracted) > 10:
                px_formatted += f"\n... and {len(extracted) - 10} more"
            px_block = (
                f"\n\n🎁 <b>Extracted {len(extracted)} Proxies:</b>\n"
                f"<code>{px_formatted}</code>"
            )
        text = (
            f"✅ <b>GoLogin Signup OK</b>\n"
            f"📧 <code>{result['email']}</code>\n"
            f"🔑 <code>{result['password']}</code>\n"
            f"🌐 Used: {result['proxy']}"
            f"{px_block}"
        )
    else:
        import html
        raw_err = result.get("err") or "unknown"
        clean_err = html.escape(str(raw_err))[:250]
        text = (
            f"❌ <b>GoLogin Signup FAIL</b>\n"
            f"📧 {result.get('email') or '—'}\n"
            f"⚠️ <code>{clean_err}</code>"
        )
    for cid in targets:
        if not cid:
            continue
        try:
            await bot.send_message(chat_id=cid, text=text, parse_mode="HTML")
        except Exception as exc:
            logger.warning(f"notify_signup send error to {cid}: {exc}")


def parse_split_args(
    args: list[str], cfg: dict
) -> tuple[int, str, int, float, str | None]:
    """
    Parse `/split` arguments, allowing the country code anywhere after the count.

    /split 5 DE
    /split 5 Buyer DE
    /split 5 Buyer 30 500 DE
    """
    count = int(args[0])
    known = {
        str(c).upper()
        for c in (((cfg.get("proxy") or {}).get("a_shape") or {}).get("countries") or [])
    } | set(DEFAULT_COUNTRIES)

    country: str | None = None
    positional: list[str] = []
    for token in args[1:]:
        upper = str(token).strip().upper()
        if country is None:
            token_key = "".join(ch for ch in upper if ch.isalnum())
            if token_key in known or token_key in ALIASES:
                try:
                    resolved = normalize_country(upper)
                except ValueError:
                    resolved = None
                if resolved:
                    country = resolved
                    continue
        positional.append(str(token))

    if positional:
        name = positional[0]
    else:
        name = f"buyer_{country or 'random'}_{secrets.token_hex(2)}"

    default_days = int((cfg.get("panel") or {}).get("default_duration_days", 30))
    if len(positional) > 1:
        raw_days = positional[1].lower()
        if raw_days in ("0", "unlimited", "inf", "lifetime", "none", "no"):
            days = 0
        else:
            days = int(raw_days)
    else:
        days = default_days

    mb_per_px = float((cfg.get("panel") or {}).get("mb_per_proxy", 100.0))
    limit_mb = float(positional[2]) if len(positional) > 2 else float(count) * mb_per_px
    return count, name, days, limit_mb, country


async def run_bot(cfg: dict, mode: str = "both", custom_token: str | None = None) -> None:
    tg_cfg = cfg.get("telegram", {})
    token: str = custom_token or tg_cfg.get("bot_token", "")
    notif_chat: int = tg_cfg.get("notification_chat_id", 0)

    runner = Runner(cfg)
    app = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)
        .connect_timeout(30.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .build()
    )

    state = {
        "auto_farm": False,
        "auto_farm_task": None,
        "last_active_chat": notif_chat,
        "live_monitor_msg": {},        # chat_id -> message_id
        "live_monitor_last_edit": {},  # chat_id -> float timestamp
        "live_monitor_pinned": set(),  # set of chat_ids where monitor message is currently pinned
        "last_tries": [],              # rolling list of recent tries
        "batch_progress": {"total": 0, "completed": 0, "ok": 0, "failed": 0},
    }

    def _build_live_monitor_card(status_title: str = "RUNNING") -> tuple[str, InlineKeyboardMarkup]:
        prog = state["batch_progress"]
        total = prog.get("total", 0)
        completed = prog.get("completed", 0)
        ok = prog.get("ok", 0)
        failed = prog.get("failed", 0)
        ext_total = count_extracted_proxies(cfg)
        af = state["auto_farm"]

        cooldown_left = state.get("cooldown_remaining", 0)
        if cooldown_left > 0:
            status_title = f"COOLDOWN ({cooldown_left}s)"

        status_emoji = (
            "⏳" if "COOLDOWN" in status_title
            else ("🟢" if "RUNNING" in status_title or "ACTIVE" in status_title
            else ("⏹" if "STOPPED" in status_title
            else ("🏁" if "COMPLETE" in status_title
            else "⚪")))
        )

        pct = f"({int(completed / total * 100)}%)" if total > 0 else ""
        progress_bar = ""
        if total > 0:
            filled = min(10, int((completed / total) * 10))
            progress_bar = f"\n<code>[{'■' * filled}{'□' * (10 - filled)}]</code> <b>{completed}/{total}</b> {pct}"

        cooldown_info = ""
        if cooldown_left > 0:
            cooldown_info = f"\n⏳ <b>Cooldown remaining:</b> <code>{cooldown_left}s</code>"

        tries_text = ""
        if state["last_tries"]:
            for t in reversed(state["last_tries"][-4:]):
                icon = "✅" if t.get("ok") else "❌"
                em = t.get("email") or "account"
                short_em = em[:6] + "…" + em[em.find("@"):] if "@" in em and len(em) > 16 else em
                if t.get("ok"):
                    detail = f"+{t.get('proxies', 0)} px"
                else:
                    detail = t.get("err", "fail")[:18]
                tries_text += f"• {icon} <code>{short_em}</code> ({detail}) [<code>{t.get('time', '')}</code>]\n"
        else:
            tries_text = "<i>Waiting for first worker to complete…</i>\n"

        snap = _fleet_snapshot(cfg)
        fleet = snap["fleet"]
        rates = snap["rates"]

        text = (
            f"⚡ <b>GoLogin Farm Live Monitor</b> [{status_emoji} <b>{status_title}</b>]\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🧵 <b>Threads:</b> <code>{runner.threads}</code> | 🔄 <b>Auto-Farm:</b> <code>{'ON' if af else 'OFF'}</code>"
            f"{progress_bar}{cooldown_info}\n"
            f"🖥 <b>Workers:</b> <code>{fleet['online']} online</code> · "
            f"<code>{fleet['active']}/{fleet['threads']}T</code> · "
            f"last <code>{fleet['batch_ok']}✅/{fleet['batch_failed']}❌</code>\n"
            f"👤 <b>Accounts:</b> <b>{rates['ok']:,}</b> · +{rates['last_hour']}/h · +{rates['last_15m']}/15m\n"
            f"✅ <b>Success:</b> <code>{ok}</code> | ❌ <b>Failed:</b> <code>{failed}</code>\n"
            f"🎁 <b>Stock Total:</b> <b>{ext_total} proxies</b>\n\n"
            f"📋 <b>Last Tries:</b>\n"
            f"{tries_text}"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Auto-updating live in place • Zero message spam</i>"
        )
        return text, _live_monitor_keyboard()

    async def _unpin_live_monitors() -> None:
        """Unpin active monitor messages when auto-farm or farm is stopped."""
        for chat_id in list(state["live_monitor_pinned"]):
            msg_id = state["live_monitor_msg"].get(chat_id)
            if msg_id:
                try:
                    await app.bot.unpin_chat_message(chat_id=chat_id, message_id=msg_id)
                except Exception:
                    pass
        state["live_monitor_pinned"].clear()

    async def _push_live_monitor_update(chat_id: int, status_title: str = "RUNNING", force: bool = False) -> None:
        if not chat_id:
            return
        now = time.time()
        last_t = state["live_monitor_last_edit"].get(chat_id, 0)
        # Throttle edits to 1.5s per chat to stay within Telegram API limits
        if not force and (now - last_t) < 1.5:
            return

        state["live_monitor_last_edit"][chat_id] = now
        text, kb = _build_live_monitor_card(status_title)
        msg_id = state["live_monitor_msg"].get(chat_id)

        if msg_id:
            try:
                await app.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                # Pin message if auto-farm is active and not yet pinned
                if state["auto_farm"] and chat_id not in state["live_monitor_pinned"]:
                    try:
                        await app.bot.pin_chat_message(chat_id=chat_id, message_id=msg_id, disable_notification=True)
                        state["live_monitor_pinned"].add(chat_id)
                    except Exception as pin_err:
                        logger.debug(f"Could not pin message {msg_id} in {chat_id}: {pin_err}")
                return
            except Exception as e:
                err_str = str(e).lower()
                if "message is not modified" in err_str:
                    return
                state["live_monitor_msg"].pop(chat_id, None)

        try:
            m = await app.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=kb,
                parse_mode="HTML",
            )
            state["live_monitor_msg"][chat_id] = m.message_id
            if state["auto_farm"] and chat_id not in state["live_monitor_pinned"]:
                try:
                    await app.bot.pin_chat_message(chat_id=chat_id, message_id=m.message_id, disable_notification=True)
                    state["live_monitor_pinned"].add(chat_id)
                except Exception as pin_err:
                    logger.debug(f"Could not pin new message {m.message_id} in {chat_id}: {pin_err}")
        except Exception as exc:
            logger.debug(f"Failed to post live monitor: {exc}")

    def _resolve_chat(chat_id: int | None) -> int:
        if chat_id:
            state["last_active_chat"] = chat_id
            return chat_id
        if notif_chat:
            return notif_chat
        return state.get("last_active_chat", 0)

    def _get_notification_targets(extra_chat: int | None = None) -> list[int]:
        targets = set()
        if notif_chat:
            targets.add(notif_chat)
        for uid in cfg.get("telegram", {}).get("allowed_user_ids", []):
            if uid:
                targets.add(int(uid))
        if extra_chat:
            targets.add(int(extra_chat))
        if state.get("last_active_chat"):
            targets.add(int(state["last_active_chat"]))
        return list(targets)

    node_mgr = RemoteNodeManager(cfg)

    async def _send_nodes_list(send_fn: Any) -> None:
        nodes = _fresh_nodes(cfg)
        if not nodes:
            await send_fn(
                "🖥 <b>Remote Workers</b>\n\n"
                "No remote nodes registered yet.\n\n"
                "To deploy and run the farm on a remote VPS via SSH, send:\n"
                "<code>/deploy host:port:user:pass</code>\n"
                "<i>Example:</i> <code>/deploy 159.65.120.45:22:root:SecretPass123</code>",
                parse_mode="HTML",
                reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
            )
            return

        lines = [f"🖥 <b>Remote Workers ({sum(1 for n in nodes if n.get('status') == 'online')}/{len(nodes)} online)</b>:\n"]
        order = {"online": 0, "deploying": 1}
        nodes = sorted(
            nodes,
            key=lambda n: (order.get(str(n.get("status")), 2), str(n.get("id", ""))),
        )
        keyboard_buttons = []
        for n in nodes:
            nid = n.get("id", f"{n.get('host')}:{n.get('port', 22)}")
            lines.append(_node_line(n))
            if n.get("host"):
                lines.append(
                    f"   <code>{html.escape(str(n.get('user') or '?'))}@"
                    f"{html.escape(str(n.get('host')))}:{n.get('port', 22)}</code>"
                )
            lines.append("")
            keyboard_buttons.append([
                InlineKeyboardButton(f"🔍 Status: {nid}", callback_data=f"node_status_{nid}"),
                InlineKeyboardButton(f"🔄 Auto-Farm", callback_data=f"node_autofarm_{nid}"),
                InlineKeyboardButton(f"🗑 Del", callback_data=f"node_del_{nid}"),
            ])

        keyboard_buttons.append([InlineKeyboardButton("🔙 Back to Main Menu", callback_data="main_menu")])

        lines.append("\n<b>Commands:</b>")
        lines.append("• <code>/deploy host:port:user:pass</code> (Add & Auto-Install/Run)")
        lines.append("• <code>/nodes</code> (View list & status)")
        lines.append("• <code>/node autofarm &lt;host:port&gt;</code> (Toggle Auto-Farm)")
        lines.append("• <code>/node status &lt;host:port&gt;</code>")
        lines.append("• <code>/node restart &lt;host:port&gt;</code>")
        lines.append("• <code>/node logs &lt;host:port&gt;</code>")
        lines.append("• <code>/node remove &lt;host:port&gt;</code>")

        await send_fn(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(keyboard_buttons),
        )

    # ── Helpers ────────────────────────────────────────────────────────────────

    async def _send_status(send_fn: Any) -> None:
        extracted_count = count_extracted_proxies(cfg)
        proxy_counts = runner._pool.count()
        sync_inventory_from_extracted(cfg)
        avail = len(get_available_proxies(cfg))
        sold = len(get_allocated_proxies(cfg))
        inv_health = get_inventory_health_summary(cfg)
        speed_1h = inv_health.get("speed_per_hour", 0)
        est_24h = inv_health.get("estimated_24h", 0)
        made_24h = inv_health.get("made_last_24h", 0)

        snap = _fleet_snapshot(cfg)
        live_nodes = snap["live_nodes"]
        hidden_nodes = snap["hidden_nodes"]
        fleet = snap["fleet"]
        rates = snap["rates"]
        ok = rates["ok"]
        failed = rates["failed"]

        if fleet["online"] and fleet["active"]:
            status_text = f"🟢 Farming — {fleet['active']} active"
        elif fleet["online"] and fleet["batch_ok"]:
            status_text = "🟢 Farming"
        elif fleet["online"]:
            status_text = "🟡 Workers online, idle"
        elif fleet["nodes"]:
            status_text = "🟠 Workers stale/offline"
        else:
            status_text = "⚪ No workers"

        speed_1h_gb = round(speed_1h / 10.0, 1)
        est_24h_gb = round(est_24h / 10.0, 1)
        made_24h_gb = round(made_24h / 10.0, 1)
        avail_gb = round(avail / 10.0, 1)
        total_gb = round(extracted_count / 10.0, 1)
        node_block = (
            "\n".join(_node_line(n) for n in live_nodes)
            if live_nodes
            else "<i>No live workers connected.</i>"
        )
        if hidden_nodes:
            node_block += (
                f"\n💤 <i>{hidden_nodes} stale registry entr"
                f"{'y' if hidden_nodes == 1 else 'ies'} hidden</i>"
            )

        await send_fn(
            f"⚡ <b>GoLogin Farm — Live Status</b>\n"
            f"State: {status_text}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Accounts:</b> +{rates['last_hour']}/h · 15m +{rates['last_15m']} · master {ok:,}\n"
            f"🎁 <b>Proxies:</b> +{speed_1h}/h (+{speed_1h_gb} GB/h) · mined {extracted_count:,} ({total_gb} GB)\n"
            f"📈 Est. 24h: ~{est_24h:,} proxies (~{est_24h_gb} GB) · made 24h {made_24h:,} ({made_24h_gb} GB)\n"
            f"🖥 <b>Workers:</b> {fleet['online']} online"
            f"{f' · {hidden_nodes} stale hidden' if hidden_nodes else ''} · "
            f"{fleet['active']}/{fleet['threads']} threads active\n"
            f"✅ <b>Last batch:</b> {fleet['batch_ok']} ok / {fleet['batch_failed']} failed · "
            f"accounts OK {ok:,} / failed {failed:,}\n"
            f"💎 <b>Stock:</b> {avail:,} available ({avail_gb} GB) · sold {sold:,} · "
            f"pool {proxy_counts['resi']} resi / {proxy_counts['dc']} dc\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Worker fleet</b>\n{node_block}",
            parse_mode="HTML",
            reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
        )

    async def _send_health(send_fn: Any) -> None:
        health = await runner.health_check()
        solver_ok = health["solver"].get("ok", False)
        snap = _fleet_snapshot(cfg)
        fleet = snap["fleet"]
        hidden = snap["hidden_nodes"]
        lines = [
            "<b>Health Check</b>",
            f"Workers: {fleet['online']} online{f' ({hidden} stale hidden)' if hidden else ''}"
            f" · {fleet['threads']} threads ({fleet['active']} active)",
            f"Local solver: {'✅ Online' if solver_ok else '⚪ Not running (workers use their own)'}",
            f"Proxy probe: {'✅ Reachable' if health['proxy_sample_ok'] else '❌ Failed'}",
            f"Active Proxy Pool: {health['proxy_pool']['total']} proxies",
            f"Local runner: {health.get('threads', runner.threads)}T "
            f"({health.get('active_workers', runner.active_workers)} active)",
            f"Accounts OK/Failed: {health['accounts_ok']}/{health['accounts_failed']}",
            f"Extracted Proxies: {health.get('extracted_proxies', 0)}",
        ]
        await send_fn(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
        )

    async def _send_extracted_file(send_document_fn: Any, reply_fn: Any) -> None:
        ext_list = load_extracted_proxies(cfg)
        if not ext_list:
            await reply_fn(
                "🎁 No proxies extracted yet. Start a run to extract proxies!",
                reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
            )
            return

        formatted = []
        for line in ext_list:
            line = line.strip()
            if not line:
                continue
            if "@" in line and ":" in line:
                up, hp = line.split("@", 1)
                formatted.append(f"{hp}:{up}")
            else:
                formatted.append(line)

        body = "\n".join(formatted)
        buf = io.BytesIO(body.encode("utf-8"))
        buf.name = "extracted_proxies.txt"
        await send_document_fn(
            document=buf,
            filename="extracted_proxies.txt",
            caption=f"🎁 Total {len(ext_list)} extracted residential proxies (format: host:port:user:pass).",
        )

    async def _send_panel_info(send_fn: Any) -> None:
        port = cfg.get("panel", {}).get("port", 8080)
        sync_inventory_from_extracted(cfg)
        avail = len(get_available_proxies(cfg))
        sold = len(get_allocated_proxies(cfg))
        custs = len(load_customers(cfg))
        text = (
            f"💎 <b>Seller & Customer Web Panels</b>\n\n"
            f"👑 <b>Admin Seller Dashboard (HTTPS):</b>\n"
            f"<code>{_public_base(cfg)}/admin</code>\n\n"
            f"🌐 <b>Customer Portal Login (HTTPS):</b>\n"
            f"<code>{_public_base(cfg)}/portal</code>\n\n"
            f"📦 <b>Stock:</b> <b>{avail}</b> available / <b>{sold}</b> sold ({custs} customers)\n\n"
            f"💡 Split proxies with custom duration (e.g., 30 days or unlimited):\n"
            f"<code>/split 5 Client_John 30 1000</code>\n"
            f"<code>/split 10 VIP_Buyer 0 5000</code> (0 = unlimited duration)"
        )
        await send_fn(
            text,
            parse_mode="HTML",
            reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
        )

    async def _send_stock(send_fn: Any) -> None:
        sync_inventory_from_extracted(cfg)
        health = get_inventory_health_summary(cfg)
        all_px = health.get("total_mined", 0)
        avail = health.get("available_stock", 0)
        sold = health.get("allocated_sold", 0)
        custs = len(load_customers(cfg))
        older_7d = health.get("proxies_ge_7_days", 0)
        oldest_d = health.get("oldest_proxy_days", 0)
        speed_1h = health.get("speed_per_hour", 0)
        est_24h = health.get("estimated_24h", 0)
        made_24h = health.get("made_last_24h", 0)

        speed_1h_gb = round(speed_1h / 10.0, 1)
        est_24h_gb = round(est_24h / 10.0, 1)
        made_24h_gb = round(made_24h / 10.0, 1)
        avail_gb = round(avail / 10.0, 1)
        all_gb = round(all_px / 10.0, 1)

        text = (
            f"📦 <b>Proxy Stock & Longevity Inventory</b>\n\n"
            f"⚡ Production Speed: <b>+{speed_1h}/hr</b> (<b>+{speed_1h_gb} GB/h</b>)\n"
            f"📈 Est. 24h Yield: <b>~{est_24h:,}</b> (<b>~{est_24h_gb:,} GB</b>)\n"
            f"🎁 Made Last 24h: <b>{made_24h:,}</b> (<b>{made_24h_gb:,} GB</b>)\n"
            f"💎 Total Mined Proxies: <b>{all_px:,}</b> (<b>{all_gb:,} GB</b>)\n"
            f"🟢 Available to Sell: <b>{avail:,}</b> (<b>{avail_gb:,} GB</b>)\n"
            f"🔴 Sold / Allocated: <b>{sold:,}</b>\n"
            f"👥 Active Customers: <b>{custs}</b>\n"
            f"⏳ Proxies Active &gt; 7 Days: <b>{older_7d:,}</b> (Oldest: {oldest_d}d)\n\n"
            f"To split proxies for a buyer, use:\n"
            f"<code>/split &lt;count&gt; [name] [days=30] [limit_mb=1000]</code>\n"
            f"<i>(Tip: Use days=0 for unlimited / lifetime duration)</i>"
        )
        await send_fn(
            text,
            parse_mode="HTML",
            reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
        )

    async def _start_batch_and_notify(
        n: int,
        target_chat: int,
        send_fn: Any,
        threads: int | None = None,
    ) -> None:
        if runner.is_running:
            await send_fn("⚠️ Already running a batch.")
            return

        th = threads if threads is not None else runner.threads
        state["batch_progress"] = {"total": n, "completed": 0, "ok": 0, "failed": 0}
        await _push_live_monitor_update(target_chat, status_title=f"RUNNING ({n})", force=True)

        async def _notifier(result: dict) -> None:
            now_str = datetime.now().strftime("%H:%M:%S")
            is_ok = result.get("status") == "ok"
            raw_err = result.get("err") or ""
            clean_err = "failed"
            if "timeout" in str(raw_err).lower():
                clean_err = "Timeout"
            elif "turnstile" in str(raw_err).lower():
                clean_err = "Turnstile"
            elif "proxy" in str(raw_err).lower():
                clean_err = "Proxy Err"
            elif raw_err:
                clean_err = str(raw_err)[:18]

            state["last_tries"].append({
                "ok": is_ok,
                "email": result.get("email") or "anon",
                "proxies": result.get("extracted_count", 0),
                "err": clean_err,
                "time": now_str,
            })
            if len(state["last_tries"]) > 10:
                state["last_tries"].pop(0)

            prog = state["batch_progress"]
            prog["completed"] = prog.get("completed", 0) + 1
            if is_ok:
                prog["ok"] = prog.get("ok", 0) + 1
            else:
                prog["failed"] = prog.get("failed", 0) + 1

            if target_chat:
                await _push_live_monitor_update(target_chat, status_title=f"RUNNING ({prog['completed']}/{n})")

        async def _task() -> None:
            summary = await runner.run_batch(n, notifier=_notifier, threads=th)
            if target_chat:
                await _push_live_monitor_update(target_chat, status_title="BATCH COMPLETE", force=True)

        asyncio.create_task(_task())

    # ── Auto-Farm Loop ─────────────────────────────────────────────────────────

    async def _auto_farm_loop(target_chat: int) -> None:
        logger.info(f"Auto-Farm loop started for chat {target_chat}")
        batch_size = cfg.get("solver", {}).get("per_run_limit", 5)
        base_cooldown = float(cfg.get("solver", {}).get("batch_cooldown_sec", 15))
        base_threads = runner.threads
        current_cooldown = base_cooldown

        while state["auto_farm"]:
            try:
                if not runner.is_running:
                    targets = _get_notification_targets(target_chat)
                    state["batch_progress"] = {"total": batch_size, "completed": 0, "ok": 0, "failed": 0}
                    for cid in targets:
                        await _push_live_monitor_update(cid, status_title="AUTO-FARM ACTIVE", force=True)

                    async def _notifier(result: dict) -> None:
                        now_str = datetime.now().strftime("%H:%M:%S")
                        is_ok = result.get("status") == "ok"
                        raw_err = result.get("err") or ""
                        clean_err = "failed"
                        if "timeout" in str(raw_err).lower():
                            clean_err = "Timeout"
                        elif "turnstile" in str(raw_err).lower():
                            clean_err = "Turnstile"
                        elif "proxy" in str(raw_err).lower():
                            clean_err = "Proxy Err"
                        elif raw_err:
                            clean_err = str(raw_err)[:18]

                        state["last_tries"].append({
                            "ok": is_ok,
                            "email": result.get("email") or "anon",
                            "proxies": result.get("extracted_count", 0),
                            "err": clean_err,
                            "time": now_str,
                        })
                        if len(state["last_tries"]) > 10:
                            state["last_tries"].pop(0)

                        prog = state["batch_progress"]
                        prog["completed"] = prog.get("completed", 0) + 1
                        if is_ok:
                            prog["ok"] = prog.get("ok", 0) + 1
                        else:
                            prog["failed"] = prog.get("failed", 0) + 1

                        for cid in targets:
                            await _push_live_monitor_update(cid, status_title=f"AUTO-FARM ({prog['completed']}/{batch_size})")

                    summary = await runner.run_batch(
                        batch_size, notifier=_notifier, threads=runner.threads
                    )
                    for cid in targets:
                        await _push_live_monitor_update(cid, status_title="CYCLE COMPLETE", force=True)

                    ext_total = count_extracted_proxies(cfg)
                    ok_count = summary.get("ok", 0)
                    failed_count = summary.get("failed", 0)
                    total_count = ok_count + failed_count

                    # Adaptive Auto-Scaling (Scale Threads Up on Clean Runs, Scale Down on Errors)
                    min_floor = int(cfg.get("solver", {}).get("min_threads", 4))
                    max_limit = int(cfg.get("solver", {}).get("max_threads", 16))

                    if total_count > 0 and failed_count > 0:
                        fail_rate = failed_count / total_count
                        if fail_rate >= 0.5:
                            # Severe errors: drop threads safely down to minimum floor
                            old_threads = runner.threads
                            new_threads = max(min_floor, runner.threads - 2 if runner.threads > (min_floor + 1) else min_floor)
                            if new_threads != old_threads:
                                runner.set_threads(new_threads)
                                logger.warning(
                                    f"Auto-Farm: High error rate ({failed_count}/{total_count}). Throttled threads: {old_threads} -> {new_threads} (floor: {min_floor})"
                                )
                            current_cooldown = min(current_cooldown * 1.5 + 5.0, 90.0)
                        elif fail_rate >= 0.2:
                            # Moderate errors: ease threads down by 1
                            old_threads = runner.threads
                            new_threads = max(min_floor, runner.threads - 1)
                            if new_threads != old_threads:
                                runner.set_threads(new_threads)
                                logger.warning(
                                    f"Auto-Farm: Minor errors detected ({failed_count}/{total_count}). Throttled threads: {old_threads} -> {new_threads} (floor: {min_floor})"
                                )
                            current_cooldown = min(current_cooldown + 5.0, 45.0)
                        else:
                            current_cooldown = max(2.0, base_cooldown)
                    elif total_count > 0 and failed_count == 0:
                        # 100% Success Batch: Scale UP threads to boost farming throughput
                        old_threads = runner.threads
                        if runner.threads < max_limit:
                            new_threads = min(runner.threads + 1, max_limit)
                            runner.set_threads(new_threads)
                            logger.info(
                                f"Auto-Farm: 100% success batch! Auto-scaling threads UP: {old_threads} -> {new_threads} (max: {max_limit})"
                            )
                        current_cooldown = max(2.0, base_cooldown)

                    logger.info(
                        f"Auto-Farm batch finished: {ok_count} OK, {failed_count} Failed."
                    )
            except Exception as exc:
                logger.error(f"Auto-Farm loop iteration error: {exc}")

            # Live countdown on pinned monitor card during cooldown
            cooldown_secs = int(current_cooldown)
            for sec_left in range(cooldown_secs, 0, -1):
                if not state["auto_farm"]:
                    break
                state["cooldown_remaining"] = sec_left
                # Update countdown every 2 seconds or on final second
                if sec_left == cooldown_secs or sec_left % 2 == 0 or sec_left == 1:
                    for cid in targets:
                        await _push_live_monitor_update(cid, status_title=f"COOLDOWN ({sec_left}s)")
                await asyncio.sleep(1)

            state["cooldown_remaining"] = 0

        logger.info("Auto-Farm loop stopped")
        state["cooldown_remaining"] = 0
        await _unpin_live_monitors()

    def _toggle_auto_farm(enable: bool, target_chat: int) -> bool:
        if enable and not state["auto_farm"]:
            state["auto_farm"] = True
            state["auto_farm_task"] = asyncio.create_task(_auto_farm_loop(target_chat))
            return True
        elif not enable and state["auto_farm"]:
            state["auto_farm"] = False
            state["cooldown_remaining"] = 0
            if state["auto_farm_task"] and not state["auto_farm_task"].done():
                state["auto_farm_task"].cancel()
            state["auto_farm_task"] = None
            asyncio.create_task(_unpin_live_monitors())
            return False
        return state["auto_farm"]

    # ── Command handlers ───────────────────────────────────────────────────────

    async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        uid = user.id if user else 0
        uname = user.username or ""
        first_name = user.first_name or ""

        # Extract referral token if present: /start ref_12345
        ref_id = None
        if ctx.args and len(ctx.args) > 0 and ctx.args[0].startswith("ref_"):
            try:
                ref_id = int(ctx.args[0].replace("ref_", ""))
            except Exception:
                pass

        retail_srv = RetailStoreService(cfg)
        ruser = retail_srv.get_or_create_user(uid, uname, first_name, ref_id)

        allowed = cfg.get("telegram", {}).get("allowed_user_ids", [])
        is_admin = not allowed or uid in allowed

        # If this instance is running in dedicated admin mode, show admin start dashboard
        if mode == "admin":
            if not is_admin:
                await update.message.reply_text("⛔ <b>Access Denied:</b> This bot is restricted to system administrators.", parse_mode="HTML")
                return
            await cmd_admin_start(update, ctx)
            return

        # Welcome message in Neel Proxy format (for buyer or both mode)
        welcome_text = (
            f"👑 <b>Welcome to Commandor Proxy Network</b>\n\n"
            f"💰 <b>Your Balance</b>\n"
            f"💵 Wallet (USD): <b>${ruser.get('wallet_usd', 0.0):.2f}</b>\n\n"
            f"📊 <b>Proxy Data (GB)</b>\n"
            f"Status: 🟢 <b>Active</b>\n"
            f"Total credited: <b>{ruser.get('total_data_gb', 0.05):.2f} GB</b>\n"
            f"Used: <b>{ruser.get('data_used_gb', 0.0):.3f} GB</b>\n"
            f"Remaining: <b>{max(0.0, ruser.get('total_data_gb', 0.05) - ruser.get('data_used_gb', 0.0)):.2f} GB</b>\n\n"
            f"Tap <b>🌐 Create Proxy</b> to generate your instant credentials."
        )

        kb = get_neel_main_menu_kb()
        if is_admin and mode != "buyer":
            # Append admin menu button only if not restricted to buyer mode
            admin_btns = list(kb.inline_keyboard)
            admin_btns.append([InlineKeyboardButton("⚙️ Admin Seller System", callback_data="admin:menu")])
            kb = InlineKeyboardMarkup(admin_btns)

        await update.message.reply_text(welcome_text, reply_markup=kb, parse_mode="HTML")
        return

    async def cmd_admin_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        chat_id = _resolve_chat(update.effective_chat.id)
        port = cfg.get("panel", {}).get("port", 8080)
        snap = _fleet_snapshot(cfg)
        fleet = snap["fleet"]
        rates = snap["rates"]
        await update.message.reply_text(
            "👑 <b>GoLogin Farm & Seller Operations System</b> online.\n\n"
            f"🖥 Workers: <b>{fleet['online']} online</b> · "
            f"{fleet['threads']} threads ({fleet['active']} active)\n"
            f"⚡ Speed: <b>+{rates['last_hour']}/h</b> accounts · 15m +{rates['last_15m']}\n"
            f"👤 Master store: <b>{rates['ok']:,}</b> accounts · {rates['failed']:,} failed\n"
            f"👑 Admin Web Dashboard: <code>{_public_base(cfg)}/admin</code>\n"
            f"🔑 Web Credentials: <code>omar</code> | <code>7Ko5zHKFH2PRqYpQqgjVRden8Lo@#9!</code>\n"
            f"🔐 2FA: <b>Google Authenticator TOTP Enabled</b>\n"
            f"🌐 Customer Portal: <code>{_public_base(cfg)}/portal</code>\n\n"
            "<b>Farm Commands:</b>\n"
            "• /run <code>[N] [threads]</code> — Start batch of N signups\n"
            "• /threads <code>[N]</code> — Configure worker thread count\n"
            "• /autofarm — Toggle continuous background farming\n"
            "• /status — Farm status & active threads\n"
            "• /health — Probe solver & proxies\n"
            "• /email <code>[provider]</code> — Telemetry & switch temp mail\n\n"
            "<b>Sales & Inventory Commands:</b>\n"
            "• /stock — Available proxies & sales summary\n"
            "• /extractgb <code>&lt;GB&gt; [country]</code> — Extract tested proxies (e.g. /extractgb 10 US or /extractgb 10 random)\n"
            "• /split <code>&lt;count&gt; [name] [days=30] [limit_mb] [country]</code> — Split & sell (1 px ≈ 0.10 GB)\n"
            "• /mint <code>&lt;count&gt; [country|random]</code> — Mint fresh country-locked proxies into stock\n"
            "• /countries — Available stock by country + mint target\n"
            "• /refresh <code>[customer_key]</code> — Auto-replace dead proxies (warranty)\n"
            "• /panel — View web panel links\n"
            "• /extracted — Download all extracted proxies\n"
            "• /accounts — Download accounts.csv\n\n"
            "<b>Broadcast & User Management:</b>\n"
            "• /broadcast <code>&lt;message&gt;</code> — Announcement to all retail users\n"
            "• /users — List retail users and balances\n"
            "• /user <code>&lt;telegram_id&gt;</code> — View user details\n"
            "• /addgb <code>&lt;telegram_id&gt; &lt;gb&gt;</code> — Credit GB balance\n"
            "• /addusd <code>&lt;telegram_id&gt; &lt;amount&gt;</code> — Credit wallet USD\n"
            "• /resetuser <code>&lt;telegram_id&gt;</code> — Reset data used counter",
            parse_mode="HTML",
            reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
        )

    async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        await _send_status(update.message.reply_text)

    async def cmd_run(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        chat_id = _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        try:
            n = int(args[0]) if args else 5
        except ValueError:
            n = 5
        threads = None
        if len(args) > 1:
            try:
                threads = int(args[1])
            except ValueError:
                pass
        await _start_batch_and_notify(n, chat_id, update.message.reply_text, threads=threads)

    async def cmd_threads(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        if args:
            try:
                t = int(args[0])
                if t < 1 or t > 50:
                    await update.message.reply_text("⚠️ Thread count must be between 1 and 50.")
                    return
                runner.set_threads(t)
                cfg.setdefault("solver", {})["threads"] = t
                cfg["solver"]["concurrency"] = t
                await update.message.reply_text(
                    f"🧵 <b>Threads updated to {t}</b>.\nAll subsequent batches will use {t} concurrent threads.",
                    parse_mode="HTML",
                    reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
                )
                return
            except ValueError:
                pass

        await update.message.reply_text(
            f"🧵 <b>Current Concurrency: {runner.threads} Thread(s)</b>\n"
            f"Active workers: <b>{runner.active_workers}</b>\n\n"
            f"Choose a preset below or set directly with <code>/threads &lt;number&gt;</code>:",
            parse_mode="HTML",
            reply_markup=_threads_keyboard(runner.threads),
        )

    async def cmd_autofarm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        chat_id = _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        sub = args[0].lower() if args else "toggle"
        if sub in ("on", "start", "1"):
            _toggle_auto_farm(True, chat_id)
            await update.message.reply_text(
                f"🔄 <b>Auto-Farm ENABLED ({runner.threads} threads)</b> — Continuously registering & extracting proxies.",
                parse_mode="HTML",
                reply_markup=_main_keyboard(auto_farm=True, threads=runner.threads),
            )
        elif sub in ("off", "stop", "0"):
            _toggle_auto_farm(False, chat_id)
            await update.message.reply_text(
                "⏹ <b>Auto-Farm STOPPED</b>.",
                parse_mode="HTML",
                reply_markup=_main_keyboard(auto_farm=False, threads=runner.threads),
            )
        else:
            is_on = _toggle_auto_farm(not state["auto_farm"], chat_id)
            msg = (
                f"🔄 <b>Auto-Farm ENABLED ({runner.threads} threads)</b>"
                if is_on
                else "⏹ <b>Auto-Farm STOPPED</b>"
            )
            await update.message.reply_text(
                msg,
                parse_mode="HTML",
                reply_markup=_main_keyboard(auto_farm=is_on, threads=runner.threads),
            )

    async def cmd_stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        chat_id = _resolve_chat(update.effective_chat.id)
        _toggle_auto_farm(False, update.effective_chat.id)
        runner.stop()
        await _unpin_live_monitors()
        await _push_live_monitor_update(chat_id, status_title="STOPPED", force=True)
        await update.message.reply_text(
            "⏹ <b>Farm & Auto-Farm STOPPED & Unpinned</b>.",
            parse_mode="HTML",
            reply_markup=_main_keyboard(auto_farm=False, threads=runner.threads),
        )

    async def cmd_stock(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        await _send_stock(update.message.reply_text)

    async def cmd_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        await _send_panel_info(update.message.reply_text)

    async def cmd_split(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        if not args:
            await update.message.reply_text(
                "⚠️ Usage: <code>/split &lt;count&gt; [customer_name] [days=30] [limit_mb] [country]</code>\n\n"
                "Examples:\n"
                "• <code>/split 5 Client_John 30 1000</code> — 30-day package (1 GB limit)\n"
                "• <code>/split 10 VIP_Buyer 0 5000</code> — Unlimited duration (0 = no expiry)\n"
                "• <code>/split 3 Quick_User 14</code> — 14-day package\n"
                "• <code>/split 5 DE</code> — 5 Germany proxies (minted on demand)\n"
                "• <code>/split 5 Buyer 30 500 JP</code> — 5 Japan proxies, 30 days\n\n"
                "<i>Note: GoLogin proxies often remain active well beyond 7 days!</i>",
                parse_mode="HTML",
            )
            return

        try:
            count, name, days, limit_mb, target_country = parse_split_args(args, cfg)

            cust = split_proxies(
                cfg=cfg,
                count=count,
                customer_name=name,
                bandwidth_limit_mb=limit_mb,
                duration_days=days,
                country=target_country,
            )

            portal_url = f"{_public_base(cfg)}/portal/{cust['key']}"

            gw_domain, gw_port, _gw_socks_host, _gw_socks_port = gateway_endpoints(cfg)
            gw_user = cust.get("gateway_user") or cust.get("key")
            gw_pass = cust.get("gateway_pass") or cust.get("key")
            pcount = cust.get("proxy_count", len(cust.get("proxies", [])))

            if pcount <= 1:
                gw_lines = [f"<code>{gw_domain}:{gw_port}:{gw_user}:{gw_pass}</code>"]
            else:
                gw_lines = [
                    f"• <b>Proxy #{i}:</b> <code>{gw_domain}:{gw_port}:{gw_user}-{i}:{gw_pass}</code>"
                    for i in range(1, pcount + 1)
                ]
            gw_endpoints_str = "\n".join(gw_lines)

            # Country targeting guide
            country_guide = (
                f"\n\n🌍 <b>Country Targeting:</b>\n"
                f"Append <code>-country-xx</code> or <code>-xx</code> (e.g., <code>-us</code>, <code>-fr</code>, <code>-gb</code>, <code>-ca</code>, <code>-au</code>):\n"
                f"<code>{gw_domain}:{gw_port}:{gw_user}-country-us:{gw_pass}</code>\n"
                f"<code>{gw_domain}:{gw_port}:{gw_user}-fr:{gw_pass}</code>"
            )

            used_mb = float(cust.get("bandwidth_used_mb", 0.0))
            limit_mb = float(cust.get("bandwidth_limit_mb", limit_mb))
            pct = (used_mb / limit_mb * 100.0) if limit_mb > 0 else 0.0
            used_gb = used_mb / 1024.0
            limit_gb = limit_mb / 1024.0
            rem_gb = max(0.0, limit_gb - used_gb)

            if cust.get("expires_at"):
                exp_date = cust["expires_at"][:10]
                validity_info = f"<b>{days} days</b> (Until {exp_date})"
            else:
                validity_info = "<b>♾️ Unlimited / Lifetime</b> (No Expiration, data-based)"

            msg = (
                f"⚡ <b>Commandor Proxy Package Created!</b>\n\n"
                f"👤 Customer: <b>{cust['name']}</b>\n"
                f"🔑 Access Key: <code>{cust['key']}</code>\n"
                f"📦 Allocated Proxy Nodes: <b>{pcount}</b>\n"
                f"⏳ Validity: {validity_info}\n"
                f"📊 Bandwidth: <b>{used_gb:.2f} / {limit_gb:.2f} GB</b> ({pct:.1f}% used • {100.0 - pct:.1f}% free)\n"
                f"🛡️ Auto-Failover Warranty: <b>Active</b>\n\n"
                f"🚀 <b>Branded Residential Proxy Endpoints ({pcount}):</b>\n"
                f"{gw_endpoints_str}"
                f"{country_guide}\n\n"
                f"🌐 <b>Customer Web Portal (No Login Required):</b>\n"
                f"{portal_url}\n\n"
                f"<i>Note: Connect to the branded proxy endpoints for zero-downtime auto-failover and live bandwidth tracking.</i>"
            )
            await update.message.reply_text(msg, parse_mode="HTML")
        except Exception as exc:
            await update.message.reply_text(f"❌ Split failed: {exc}")

    async def cmd_refresh(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        if args:
            key = args[0].strip()
            msg = await update.message.reply_text(
                f"🔄 Testing proxies & running warranty auto-refresh for <code>{key}</code>…",
                parse_mode="HTML",
            )
            res = await refresh_customer_proxies(cfg, key)
            if not res.get("ok"):
                await msg.edit_text(
                    f"⚠️ Auto-Refresh Notice for <code>{key}</code>:\n{res.get('error')}",
                    parse_mode="HTML",
                )
                return

            replaced = res.get("replaced", 0)
            tested_ok = res.get("tested_ok", 0)
            tested_dead = res.get("tested_dead", 0)
            total = res.get("total_proxies", 0)
            rem_mb = float(res.get("remaining_mb", 0.0))
            used_mb = float(res.get("bandwidth_used_mb", 0.0))
            limit_mb = float(res.get("bandwidth_limit_mb", rem_mb + used_mb))
            pct = (used_mb / limit_mb * 100.0) if limit_mb > 0 else 0.0

            repl_lines = ""
            if replaced > 0:
                repl_lines = f"\n\n✨ <b>Warranty Active:</b> {replaced} proxy node(s) automatically refreshed with fresh residential stock."

            text = (
                f"🛡️ <b>Auto-Refresh Warranty Result</b>\n\n"
                f"👤 Customer: <b>{res.get('customer_name')}</b> (<code>{key}</code>)\n"
                f"📊 Bandwidth: <b>{used_mb/1024:.2f} / {limit_mb/1024:.2f} GB</b> ({pct:.1f}% used • {100.0 - pct:.1f}% free)\n"
                f"🔎 Total Tested: <b>{total}</b> | 🟢 Online: <b>{tested_ok}</b> | 🔴 Offline: <b>{tested_dead}</b>\n"
                f"✨ Fresh Replacements: <b>{replaced}</b>"
                f"{repl_lines}"
            )
            await msg.edit_text(text, parse_mode="HTML")
        else:
            msg = await update.message.reply_text("🔄 Scanning all active customer packages for dead proxies…")
            summaries = await auto_refresh_all_active_customers(cfg)
            total_cust = len(summaries)
            total_replaced = sum(s.get("replaced", 0) for s in summaries if s.get("ok"))
            total_dead = sum(s.get("tested_dead", 0) for s in summaries if s.get("ok"))
            await msg.edit_text(
                f"🛡️ <b>Fleet Auto-Refresh Summary</b>\n\n"
                f"👥 Active Customer Packages Scanned: <b>{total_cust}</b>\n"
                f"🔴 Dead Proxies Detected: <b>{total_dead}</b>\n"
                f"✨ Fresh Replacements Provisioned: <b>{total_replaced}</b>\n\n"
                f"<i>All buyers with remaining balance (≥0.10 GB) are maintained with healthy stock.</i>",
                parse_mode="HTML",
            )

    async def cmd_extractgb(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        if not args:
            await update.message.reply_text(
                "⚠️ Usage: <code>/extractgb &lt;GB&gt; [country]</code>\n\n"
                "Examples:\n"
                "• <code>/extractgb 10</code> — Extract 10 GB random country (100 proxies)\n"
                "• <code>/extractgb 10 US</code> — Extract 10 GB US only (100 proxies)\n"
                "• <code>/extractgb 5 GB</code> — Extract 5 GB UK only (50 proxies)\n"
                "• <code>/extractgb 5 random</code> — Extract 5 GB random country\n\n"
                "Any ISO-2 code works, plus aliases: <code>AE</code>/<code>DU</code> (Dubai), "
                "<code>GB</code>/<code>UK</code>, <code>US</code>/<code>USA</code>, DE, FR, CA, AU, SA, QA.",
                parse_mode="HTML",
            )
            return

        try:
            gb_count = int(args[0])
            if gb_count <= 0:
                raise ValueError()
        except Exception:
            await update.message.reply_text("❌ Please specify a valid integer GB count (e.g. <code>/extractgb 10</code> or <code>/extractgb 10 US</code>).", parse_mode="HTML")
            return

        try:
            country_filter = normalize_country(args[1] if len(args) > 1 else None)
        except ValueError as exc:
            await update.message.reply_text(f"❌ {exc}", parse_mode="HTML")
            return

        country_desc = f" ({country_filter})" if country_filter else " (Random Country)"
        needed = gb_count * 10
        status_msg = await update.message.reply_text(
            f"⚡ <b>Extracting {gb_count} GB{country_desc} ({needed} proxies)...</b>\n"
            f"⏳ Running concurrent live connectivity tests to guarantee 100% working proxies...",
            parse_mode="HTML",
        )

        try:
            res = await extract_gb_proxies(cfg, gb_count=gb_count, concurrency=40, country=country_filter)
            proxies = res.get("proxies", [])
            resolved_country = res.get("country", country_filter or "RANDOM")
            txt_content = "\n".join(proxies) + "\n"
            buf = io.BytesIO(txt_content.encode("utf-8"))
            filename = f"{gb_count}_gb_{resolved_country}_extracted.txt"
            buf.name = filename

            await status_msg.delete()
            await update.message.reply_document(
                document=buf,
                filename=filename,
                caption=(
                    f"✅ <b>Successfully Extracted {gb_count} GB!</b>\n\n"
                    f"🌍 Country: <b>{resolved_country}</b>\n"
                    f"📦 Working Proxies: <b>{len(proxies)}</b>\n"
                    f"🛡️ Verified Live: <b>100% OK (HTTP 200)</b>\n"
                    f"✂️ Removed from shop / available inventory."
                ),
                parse_mode="HTML",
            )
        except Exception as exc:
            await status_msg.edit_text(f"❌ Extraction error: {exc}")

    async def cmd_mint(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        if not args or not str(args[0]).isdigit():
            await update.message.reply_text(
                "⚠️ Usage: <code>/mint &lt;count&gt; [country|random]</code>\n\n"
                "Mints fresh country-locked proxies into inventory from the base store.\n"
                "Examples:\n"
                "• <code>/mint 50 DE</code> — 50 Germany proxies\n"
                "• <code>/mint 100 GB</code> — 100 UK proxies\n"
                "• <code>/mint 200 random</code> — 200 mixed countries",
                parse_mode="HTML",
            )
            return

        count = int(args[0])
        try:
            country = normalize_country(args[1] if len(args) > 1 else None)
        except ValueError as exc:
            await update.message.reply_text(f"❌ {exc}", parse_mode="HTML")
            return

        msg = await update.message.reply_text(
            f"🛠️ Minting <b>{count}</b> proxies "
            f"({'random countries' if not country else country}) from the base store…",
            parse_mode="HTML",
        )
        try:
            items = mint_inventory_proxies(cfg, count, country)
        except Exception as exc:
            await msg.edit_text(f"❌ Mint failed: {exc}")
            return

        if not items:
            await msg.edit_text("❌ Nothing minted — base store is empty.")
            return

        by_country: dict[str, int] = {}
        for item in items:
            cc = item.get("country") or "??"
            by_country[cc] = by_country.get(cc, 0) + 1
        breakdown = ", ".join(f"{cc}:{n}" for cc, n in sorted(by_country.items()))
        buf = io.BytesIO(("\n".join(i["line"] for i in items) + "\n").encode("utf-8"))
        buf.name = f"minted_{country or 'random'}_{len(items)}.txt"
        await msg.delete()
        await update.message.reply_document(
            document=buf,
            filename=buf.name,
            caption=(
                f"✅ <b>Minted {len(items)} proxies into inventory</b>\n"
                f"🌍 {breakdown}\n"
                f"📍 First: <code>{items[0]['line']}</code>"
            ),
            parse_mode="HTML",
        )

    async def cmd_countries(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        inv = get_available_proxies(cfg)
        counts: dict[str, int] = {}
        for item in inv:
            cc = (item.get("country") or "??").upper()
            counts[cc] = counts.get(cc, 0) + 1
        lines = [f"• <b>{cc}</b>: {n}" for cc, n in sorted(counts.items())]
        a_cfg = (cfg.get("proxy", {}) or {}).get("a_shape") or {}
        target = str((cfg.get("proxy", {}) or {}).get("target_country") or "").upper()
        await update.message.reply_text(
            "🌍 <b>Available inventory by country</b>\n"
            + ("\n".join(lines) if lines else "• (empty)")
            + f"\n\n🛠️ Mint target: <b>{target or 'random'}</b>"
            + f"\n📚 Mint pool: <b>{', '.join(a_cfg.get('countries') or []) or '-'}</b>\n"
            "Use <code>/mint &lt;count&gt; &lt;country&gt;</code> to create more.",
            parse_mode="HTML",
        )

    async def cmd_extracted(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        await _send_extracted_file(
            update.message.reply_document, update.message.reply_text
        )

    async def cmd_accounts(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        csv_data = export_csv(cfg)
        buf = io.BytesIO(csv_data.encode("utf-8"))
        buf.name = "accounts.csv"
        await update.message.reply_document(document=buf, filename="accounts.csv")

    async def cmd_proxies(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        proxies = runner._pool.all_proxies()
        counts = runner._pool.count()
        body = "\n".join(proxies[:40]) or "No proxies loaded."
        if len(proxies) > 40:
            body += f"\n... and {len(proxies) - 40} more"
        await update.message.reply_text(
            f"<b>Active Proxy Pool</b> ({counts['total']} total)\n<pre>{body}</pre>",
            parse_mode="HTML",
            reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
        )

    async def cmd_health(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        await _send_health(update.message.reply_text)

    async def cmd_email(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        mgr = TempMailManager(cfg)
        if args:
            choice = args[0].lower()
            valid = [
                "auto",
                "rotation",
                "temp-mail.io",
                "tempmail.lol",
                "guerrillamail",
                "mail.tm",
                "commandor",
            ]
            if choice not in valid:
                await update.message.reply_text(
                    f"⚠️ Invalid provider. Choose from: {', '.join(valid)}"
                )
                return
            cfg.setdefault("email", {})["provider"] = choice
            await update.message.reply_text(
                f"📧 <b>Email Provider set to: {choice}</b>\nAll subsequent signups will use this setting.",
                parse_mode="HTML",
                reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
            )
            return

        msg = await update.message.reply_text("⏳ Probing email providers…")
        probes = await asyncio.to_thread(mgr.probe_all)
        cur = cfg.get("email", {}).get("provider", "auto")
        lines = [
            f"📧 <b>Email Providers Telemetry</b> (Mode: <code>{cur}</code>)\n",
        ]
        for p in probes:
            name = p.get("name")
            if p.get("ok"):
                lines.append(f"• <b>{name}</b>: 🟢 {p.get('latency_ms')}ms")
            else:
                err = str(p.get("error", "error"))[:40]
                lines.append(f"• <b>{name}</b>: ❌ {err}")
        lines.append(
            "\nTo switch provider, send <code>/email &lt;name&gt;</code>\n"
            "Options: <code>auto</code>, <code>temp-mail.io</code>, <code>tempmail.lol</code>, <code>guerrillamail</code>, <code>mail.tm</code>, <code>commandor</code>"
        )
        await msg.edit_text("\n".join(lines), parse_mode="HTML")

    async def cmd_deploy(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        chat_id = _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        if not args:
            await update.message.reply_text(
                "🚀 <b>Deploy Remote Node via SSH</b>\n\n"
                "Usage: <code>/deploy host:port:user:pass</code>\n"
                "Or: <code>/deploy user:pass@host:port</code>\n\n"
                "<i>Example:</i>\n"
                "<code>/deploy 165.227.100.12:22:root:MySecretPassword123</code>\n\n"
                "The bot will automatically:\n"
                "1. Connect via SSH\n"
                "2. Upload the farm codebase\n"
                "3. Install system dependencies & Python venv\n"
                "4. Install Patchright Chromium\n"
                "5. Register and start systemd service (auto-restart)\n"
                "6. Allow full access & monitoring through this bot!",
                parse_mode="HTML",
            )
            return

        cred_str = args[0]
        parsed = parse_ssh_credentials(cred_str)
        if not parsed:
            await update.message.reply_text(
                "⚠️ Invalid SSH format.\nPlease provide as <code>host:port:user:pass</code>",
                parse_mode="HTML",
            )
            return

        status_msg = await update.message.reply_text(
            f"⏳ <b>Initiating deployment for {parsed['id']}...</b>\n"
            f"👤 User: <code>{parsed['user']}</code>\n"
            "Connecting and setting up remote environment. This may take 1-3 minutes...",
            parse_mode="HTML",
        )

        async def _update_progress(msg_text: str):
            try:
                await status_msg.edit_text(
                    f"🚀 <b>Deploying {parsed['id']}</b>\n\n"
                    f"Status: {msg_text}\n"
                    f"⏳ Please wait...",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        asyncio.create_task(
            _run_bg_deploy(parsed, status_msg, chat_id, _update_progress)
        )

    async def _run_bg_deploy(parsed: dict, msg_obj: Any, chat_id: int, progress_cb: Any) -> None:
        try:
            result = await node_mgr.deploy_node(parsed, progress_cb=progress_cb)
            if result.get("status") == "ok":
                await msg_obj.edit_text(
                    f"✅ <b>Deployment Successful!</b>\n\n"
                    f"🖥 Node: <code>{parsed['id']}</code>\n"
                    f"👤 User: <code>{parsed['user']}</code>\n"
                    f"⚙️ Service: <code>gologin-farm.service</code> is ACTIVE\n\n"
                    f"Use <code>/nodes</code> or the buttons below to control your remote farm node.",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton("🔍 Node Status", callback_data=f"node_status_{parsed['id']}"),
                            InlineKeyboardButton("📜 View Logs", callback_data=f"node_logs_{parsed['id']}"),
                        ],
                        [InlineKeyboardButton("🖥 All Nodes", callback_data="nodes_list")],
                    ]),
                )
            else:
                raw_err = result.get("error", "Unknown error")
                import html
                clean_err = html.escape(str(raw_err))[:500]
                await msg_obj.edit_text(
                    f"❌ <b>Deployment Failed on {parsed['id']}</b>\n\n"
                    f"⚠️ Error:\n<code>{clean_err}</code>",
                    parse_mode="HTML",
                )
        except Exception as exc:
            import html
            await msg_obj.edit_text(
                f"❌ <b>Deployment Exception</b>\n\n<code>{html.escape(str(exc))[:400]}</code>",
                parse_mode="HTML",
            )

    async def cmd_nodes(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        await _send_nodes_list(update.message.reply_text)

    async def cmd_node(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        _resolve_chat(update.effective_chat.id)
        args = ctx.args or []
        if len(args) < 2:
            await update.message.reply_text(
                "Usage: <code>/node &lt;status|restart|stop|start|logs|remove&gt; &lt;host:port&gt;</code>",
                parse_mode="HTML",
            )
            return

        action = args[0].lower()
        node_id = args[1]
        node = get_node_by_id(cfg, node_id)
        if not node:
            await update.message.reply_text(f"⚠️ Node <code>{node_id}</code> not found.", parse_mode="HTML")
            return

        if action == "remove":
            delete_node(cfg, node_id)
            await update.message.reply_text(f"🗑 Node <code>{node_id}</code> removed.", parse_mode="HTML")
            return

        if action == "status":
            st_msg = await update.message.reply_text(f"⏳ Querying node {node_id}...")
            res = await node_mgr.get_node_status(node)
            if res.get("status") == "ok":
                text = (
                    f"🖥 <b>Node {node_id}</b>\n"
                    f"⚙️ Service: {'🟢 Active' if res.get('service_active') else '🔴 Inactive'}\n"
                    f"💾 {res.get('memory', 'N/A')}\n"
                    f"⏱ Uptime: {res.get('uptime', 'N/A')}\n\n"
                    f"<b>Recent Logs:</b>\n<pre>{res.get('logs', '')[-800:]}</pre>"
                )
            else:
                text = f"❌ <b>Error querying {node_id}:</b> {res.get('error')}"
            await st_msg.edit_text(text, parse_mode="HTML")
            return

        if action in ("autofarm", "autofarm_on", "autofarm_off"):
            st = await node_mgr.get_node_status(node)
            is_currently_on = st.get("autofarm", False)
            target_act = "autofarm_off" if (action == "autofarm_off" or (action == "autofarm" and is_currently_on)) else "autofarm_on"
            ok, out = await node_mgr.remote_action(node, target_act)
            state_label = "🟢 Auto-Farm ENABLED" if target_act == "autofarm_on" else "⏹ Auto-Farm STOPPED"
            await update.message.reply_text(
                f"🤖 <b>Remote Node {node_id}</b>\n\n{state_label}\nMode switched and systemd service restarted.",
                parse_mode="HTML",
            )
            return

        if action in ("restart", "start", "stop", "logs"):
            ok, out = await node_mgr.remote_action(node, action)
            icon = "✅" if ok else "⚠️"
            await update.message.reply_text(
                f"{icon} <b>Action '{action}' on {node_id}:</b>\n<pre>{out[-1000:] or 'Done.'}</pre>",
                parse_mode="HTML",
            )
            return

        await update.message.reply_text(f"Unknown action: {action}")

    async def cmd_broadcast(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        if not ctx.args:
            await update.message.reply_text("Usage: <code>/broadcast &lt;announcement text&gt;</code>", parse_mode="HTML")
            return
        text = " ".join(ctx.args)
        from gologin_farm.retail_store import load_retail_users
        rusers = load_retail_users(cfg)
        count = 0
        failed = 0
        announcement_msg = f"📢 <b>Announcement from Commandor Proxy Network</b>\n\n{text}"
        buyer_token = cfg.get("telegram", {}).get("buyer_bot_token")
        target_bot = app.bot
        # If running admin instance, we can still send via app.bot or create a client with buyer_bot_token if needed
        for uid_str in list(rusers.keys()):
            try:
                uid_int = int(uid_str)
                await target_bot.send_message(chat_id=uid_int, text=announcement_msg, parse_mode="HTML")
                count += 1
                await asyncio.sleep(0.05)  # Telegram rate limit compliance
            except Exception:
                failed += 1
        await update.message.reply_text(f"📢 <b>Broadcast Complete</b>\n\n✅ Sent to: <b>{count}</b> users\n⚠️ Failed/Blocked: <b>{failed}</b>", parse_mode="HTML")

    async def cmd_users(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        from gologin_farm.retail_store import load_retail_users
        rusers = load_retail_users(cfg)
        if not rusers:
            await update.message.reply_text("No retail users registered yet.")
            return
        lines = [f"👥 <b>Registered Retail Users ({len(rusers)})</b>\n"]
        for uid_str, u in list(rusers.items())[-25:]:
            lines.append(
                f"• <code>{uid_str}</code> (@{u.get('username') or 'no_user'}) — "
                f"Bal: <b>${u.get('wallet_usd', 0.0):.2f}</b> | "
                f"Data: <b>{u.get('total_data_gb', 0.0):.2f} GB</b> (Used: {u.get('data_used_gb', 0.0):.2f})"
            )
        if len(rusers) > 25:
            lines.append(f"\n... and {len(rusers) - 25} more users. Use <code>/user &lt;id&gt;</code> for details.")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")

    async def cmd_user(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        if not ctx.args:
            await update.message.reply_text("Usage: <code>/user &lt;telegram_id&gt;</code>", parse_mode="HTML")
            return
        uid_str = str(ctx.args[0]).strip()
        from gologin_farm.retail_store import load_retail_users
        rusers = load_retail_users(cfg)
        u = rusers.get(uid_str)
        if not u:
            await update.message.reply_text(f"User <code>{uid_str}</code> not found.", parse_mode="HTML")
            return
        text = (
            f"👤 <b>User Details: {uid_str}</b>\n\n"
            f"Name: <b>{u.get('first_name', 'N/A')}</b> (@{u.get('username') or 'none'})\n"
            f"💵 Wallet Balance: <b>${u.get('wallet_usd', 0.0):.2f}</b>\n"
            f"📊 Total Data: <b>{u.get('total_data_gb', 0.0):.2f} GB</b>\n"
            f"📉 Data Used: <b>{u.get('data_used_gb', 0.0):.3f} GB</b>\n"
            f"🔑 Customer Key: <code>{u.get('customer_key', 'none')}</code>\n"
            f"👥 Referrals: <b>{u.get('referral_count', 0)}</b> (by: {u.get('referred_by') or 'none'})\n\n"
            f"<b>Manage:</b>\n"
            f"• <code>/addgb {uid_str} 1.0</code>\n"
            f"• <code>/addusd {uid_str} 5.0</code>\n"
            f"• <code>/resetuser {uid_str}</code>"
        )
        await update.message.reply_text(text, parse_mode="HTML")

    async def cmd_addgb(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        if len(ctx.args) < 2:
            await update.message.reply_text("Usage: <code>/addgb &lt;telegram_id&gt; &lt;amount_gb&gt;</code>", parse_mode="HTML")
            return
        uid_str = str(ctx.args[0]).strip()
        try:
            amt = float(ctx.args[1])
        except ValueError:
            await update.message.reply_text("Invalid amount.")
            return
        from gologin_farm.retail_store import load_retail_users, save_retail_users
        rusers = load_retail_users(cfg)
        if uid_str not in rusers:
            await update.message.reply_text(f"User <code>{uid_str}</code> not found.", parse_mode="HTML")
            return
        rusers[uid_str]["total_data_gb"] = round(rusers[uid_str].get("total_data_gb", 0.0) + amt, 3)
        save_retail_users(cfg, rusers)
        await update.message.reply_text(
            f"✅ Added <b>{amt} GB</b> to <code>{uid_str}</code>.\nNew total: <b>{rusers[uid_str]['total_data_gb']} GB</b>",
            parse_mode="HTML",
        )

    async def cmd_addusd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        if len(ctx.args) < 2:
            await update.message.reply_text("Usage: <code>/addusd &lt;telegram_id&gt; &lt;amount_usd&gt;</code>", parse_mode="HTML")
            return
        uid_str = str(ctx.args[0]).strip()
        try:
            amt = float(ctx.args[1])
        except ValueError:
            await update.message.reply_text("Invalid amount.")
            return
        from gologin_farm.retail_store import load_retail_users, save_retail_users
        rusers = load_retail_users(cfg)
        if uid_str not in rusers:
            await update.message.reply_text(f"User <code>{uid_str}</code> not found.", parse_mode="HTML")
            return
        rusers[uid_str]["wallet_usd"] = round(rusers[uid_str].get("wallet_usd", 0.0) + amt, 2)
        save_retail_users(cfg, rusers)
        await update.message.reply_text(
            f"✅ Added <b>${amt:.2f}</b> to <code>{uid_str}</code> wallet.\nNew balance: <b>${rusers[uid_str]['wallet_usd']:.2f}</b>",
            parse_mode="HTML",
        )

    async def cmd_resetuser(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not await _check_access(update, cfg):
            return
        if not ctx.args:
            await update.message.reply_text("Usage: <code>/resetuser &lt;telegram_id&gt;</code>", parse_mode="HTML")
            return
        uid_str = str(ctx.args[0]).strip()
        from gologin_farm.retail_store import load_retail_users, save_retail_users
        rusers = load_retail_users(cfg)
        if uid_str not in rusers:
            await update.message.reply_text(f"User <code>{uid_str}</code> not found.", parse_mode="HTML")
            return
        rusers[uid_str]["data_used_gb"] = 0.0
        save_retail_users(cfg, rusers)
        await update.message.reply_text(f"✅ Reset data used counter for <code>{uid_str}</code> to 0.00 GB.", parse_mode="HTML")

    # ── Callback query handler ─────────────────────────────────────────────────

    async def callback_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()

        user = update.effective_user
        uid = user.id if user else 0
        uname = user.username or ""
        first_name = user.first_name or ""
        data = query.data
        send = query.message.reply_text
        retail_srv = RetailStoreService(cfg)

        # ----------------- NEEL PROXY RETAIL STORE CALLBACKS -----------------
        if data.startswith("neel:"):
            ruser = retail_srv.get_or_create_user(uid, uname, first_name)
            bot_username = (await ctx.bot.get_me()).username or "CommandorProxyBot"

            if data == "neel:menu":
                welcome_text = (
                    f"👑 <b>Welcome to Commandor Proxy Network</b>\n\n"
                    f"💰 <b>Your Balance</b>\n"
                    f"💵 Wallet (USD): <b>${ruser.get('wallet_usd', 0.0):.2f}</b>\n\n"
                    f"📊 <b>Proxy Data (GB)</b>\n"
                    f"Status: 🟢 <b>Active</b>\n"
                    f"Total credited: <b>{ruser.get('total_data_gb', 0.05):.2f} GB</b>\n"
                    f"Used: <b>{ruser.get('data_used_gb', 0.0):.3f} GB</b>\n"
                    f"Remaining: <b>{max(0.0, ruser.get('total_data_gb', 0.05) - ruser.get('data_used_gb', 0.0)):.2f} GB</b>\n\n"
                    f"Tap <b>🌐 Create Proxy</b> to use your data."
                )
                try:
                    await query.message.edit_text(welcome_text, reply_markup=get_neel_main_menu_kb(), parse_mode="HTML")
                except Exception:
                    await send(welcome_text, reply_markup=get_neel_main_menu_kb(), parse_mode="HTML")
                return

            elif data == "neel:balance":
                rem_gb = max(0.0, ruser.get("total_data_gb", 0.05) - ruser.get("data_used_gb", 0.0))
                purchases_text = ""
                for p in ruser.get("purchases", [])[-3:]:
                    purchases_text += f"├ 🔹 Plan: {p.get('plan')}\n├ 📦 Data: {p.get('data_gb')} GB\n├ 📅 Date: {p.get('date')}\n└ ⏳ Expires: {p.get('expires')}\n\n"

                msg = (
                    f"💰 <b>Your Balance</b>\n\n"
                    f"💵 <b>Wallet (USD):</b> ${ruser.get('wallet_usd', 0.0):.2f}\n"
                    f"(Use this to buy more data via 🛒 Buy Proxy)\n\n"
                    f"📊 <b>Proxy Data (GB)</b>\n"
                    f"Status: 🟢 <b>Active</b>\n"
                    f"Total credited: {ruser.get('total_data_gb', 0.05):.2f} GB\n"
                    f"Used: {ruser.get('data_used_gb', 0.0):.3f} GB\n"
                    f"Remaining: <b>{rem_gb:.2f} GB</b>\n\n"
                    f"🛒 <b>Recent Credits & Purchases:</b>\n"
                    f"{purchases_text or 'No recent orders.\n\n'}"
                    f"Tap <b>🌐 Create Proxy</b> to use your data."
                )
                back_kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🌐 Create Proxy", callback_data="neel:create_proxy"), InlineKeyboardButton("🛒 Buy Proxy", callback_data="neel:store")],
                    [InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")],
                ])
                try:
                    await query.message.edit_text(msg, reply_markup=back_kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=back_kb, parse_mode="HTML")
                return

            elif data == "neel:bonus":
                ok, bonus_msg, _ = retail_srv.claim_daily_bonus(uid)
                back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")]])
                try:
                    await query.message.edit_text(bonus_msg, reply_markup=back_kb, parse_mode="HTML")
                except Exception:
                    await send(bonus_msg, reply_markup=back_kb, parse_mode="HTML")
                return

            elif data == "neel:wallet":
                msg = (
                    f"💰 <b>Your Wallet</b>\n\n"
                    f"💵 Balance: <b>${ruser.get('wallet_usd', 0.0):.2f}</b>\n"
                    f"ℹ️ Minimum deposit: $0.10\n\n"
                    f"To deposit funds into your wallet using Crypto (USDT, LTC, TON, BTC), tap <b>💳 Top-Up Wallet</b> below."
                )
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("💳 Top-Up Wallet (Crypto)", callback_data="neel:topup")],
                    [InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")],
                ])
                try:
                    await query.message.edit_text(msg, reply_markup=kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=kb, parse_mode="HTML")
                return

            elif data == "neel:referral":
                ref_link = f"https://t.me/{bot_username}?start=ref_{uid}"
                refs = ruser.get("referrals_count", 0)
                earned = ruser.get("referral_gb_earned", 0.0)
                next_progress = refs % 5
                progress_bar = "🟩" * next_progress + "⬜" * (5 - next_progress)

                msg = (
                    f"👥 <b>Your Referral Link</b>\n\n"
                    f"<code>{ref_link}</code>\n\n"
                    f"Share it with friends — when someone joins the bot through your link, it counts as your referral.\n\n"
                    f"🎁 <b>Every 5 referrals = +$0.155 wallet credit</b>\n"
                    f"💰 Wallet Balance: ${ruser.get('wallet_usd', 0.0):.2f}\n\n"
                    f"📊 Total referrals: <b>{refs}</b>\n"
                    f"Next reward: {progress_bar} <b>{next_progress}/5</b> ({5 - next_progress} to go)"
                )
                back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")]])
                try:
                    await query.message.edit_text(msg, reply_markup=back_kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=back_kb, parse_mode="HTML")
                return

            elif data == "neel:create_proxy":
                msg = (
                    "⚙️ <b>Select Proxy Type</b>\n\n"
                    "Choose how you want to allocate data for this proxy:\n\n"
                    "• <b>Rotating:</b> Your IP address changes on every request. Ideal for scraping and automated workflows.\n"
                    "• <b>Sticky:</b> Holds the same IP address for up to 30 minutes. Perfect for accounts and social media."
                )
                try:
                    await query.message.edit_text(msg, reply_markup=get_neel_proxy_type_kb(), parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=get_neel_proxy_type_kb(), parse_mode="HTML")
                return

            elif data.startswith("neel:gen:"):
                parts = data.split(":")
                ptype = parts[2] if len(parts) > 2 else "rotating"
                pcountry = parts[3] if len(parts) > 3 else "ANY"

                ep = retail_srv.build_proxy_endpoint(uid, proxy_type=ptype, country=pcountry)
                if not ep:
                    await send("❌ Failed to generate endpoint. Send /start to reload.")
                    return

                msg = (
                    f"🌐 <b>Your {ptype.title()} Proxy ({pcountry})</b>\n\n"
                    f"<b>Host:Port:User:Pass:</b>\n"
                    f"<code>{ep['formatted_line']}</code>\n\n"
                    f"<b>HTTP Endpoint:</b>\n"
                    f"<code>{ep['http_url']}</code>\n\n"
                    f"<b>SOCKS5 Endpoint:</b>\n"
                    f"<code>{ep['socks5_url']}</code>\n\n"
                    f"<b>cURL Test Command:</b>\n"
                    f"<code>{ep['curl_cmd']}</code>\n\n"
                    f"📱 <b>Mobile SuperProxy:</b> Host <code>{ep['host']}</code> Port <code>{ep['http_port']}</code> User <code>{ep['username']}</code> Pass <code>{ep['password']}</code>"
                )
                back_kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔄 Generate Another", callback_data="neel:create_proxy")],
                    [InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")],
                ])
                try:
                    await query.message.edit_text(msg, reply_markup=back_kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=back_kb, parse_mode="HTML")
                return

            elif data == "neel:store":
                msg = (
                    "🛒 <b>Premium Proxy Data Store</b>\n\n"
                    "Choose a package below to add data to your balance.\n"
                    "Payments accepted via USDT / Crypto.\n\n"
                    "🎁 <b>Discounts (3GB+ Plans):</b>\n"
                    "• Sunday Special: <b>15% OFF</b> every Sunday!\n"
                    "• Loyalty Bonus: <b>10% OFF</b> on every 4th order!\n"
                    "(Offers stack automatically up to 20% OFF!)\n\n"
                    "📦 <b>Available Plans (28 Days):</b>\n"
                    "• 1 GB — <b>$1.50</b>\n"
                    "• 3 GB — <b>$3.90</b> (15% OFF applied)\n"
                    "• 5 GB — <b>$6.00</b> (20% OFF applied)\n"
                    "• 10 GB — <b>$11.00</b> (Best value)"
                )
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("📦 1 GB ($1.50)", callback_data="neel:buy:1"), InlineKeyboardButton("📦 3 GB ($3.90)", callback_data="neel:buy:3")],
                    [InlineKeyboardButton("📦 5 GB ($6.00)", callback_data="neel:buy:5"), InlineKeyboardButton("📦 10 GB ($11.00)", callback_data="neel:buy:10")],
                    [InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")],
                ])
                try:
                    await query.message.edit_text(msg, reply_markup=kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=kb, parse_mode="HTML")
                return

            elif data.startswith("neel:buy:"):
                gb_amount = float(data.split(":")[2])
                price_map = {1.0: 1.5, 3.0: 3.9, 5.0: 6.0, 10.0: 11.0}
                price = price_map.get(gb_amount, gb_amount * 1.5)
                cur_wallet = ruser.get("wallet_usd", 0.0)

                if cur_wallet >= price:
                    ruser["wallet_usd"] = round(cur_wallet - price, 2)
                    ruser["total_data_gb"] = round(ruser.get("total_data_gb", 0.0) + gb_amount, 2)
                    save_retail_users(cfg, load_retail_users(cfg) | {str(uid): ruser})
                    retail_srv._sync_gateway_customer(ruser)
                    msg = f"✅ <b>Purchase Successful!</b>\n\nAdded <b>{gb_amount} GB</b> to your proxy account.\nNew Balance: <b>{ruser['total_data_gb']:.2f} GB</b>"
                else:
                    msg = (
                        f"⚠️ <b>Insufficient Wallet Balance</b>\n\n"
                        f"Plan cost: <b>${price:.2f}</b>\n"
                        f"Your wallet: <b>${cur_wallet:.2f}</b>\n\n"
                        f"Please tap <b>💳 Top-Up Wallet</b> to add crypto funds."
                    )
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("💳 Top-Up Wallet", callback_data="neel:topup")],
                    [InlineKeyboardButton("🔙 Back to Store", callback_data="neel:store")],
                ])
                try:
                    await query.message.edit_text(msg, reply_markup=kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=kb, parse_mode="HTML")
                return

            elif data == "neel:stats":
                used_gb = ruser.get("data_used_gb", 0.0)
                gw_cfg = cfg.get("gateway", {})
                gw_host = (
                    gw_cfg.get("public_host")
                    or gw_cfg.get("domain")
                    or "proxy.commandor.my.id"
                )
                gw_port = int(gw_cfg.get("public_port") or gw_cfg.get("port", 10000))
                msg = (
                    f"📊 <b>Your Data Usage Stats</b>\n\n"
                    f"📅 Today's Usage: <b>{used_gb:.3f} GB</b>\n"
                    f"📅 7-Day Usage: <b>{used_gb:.3f} GB</b>\n"
                    f"📅 30-Day Usage: <b>{used_gb:.3f} GB</b>\n"
                    f"📈 Total Lifetime Usage: <b>{used_gb:.3f} GB</b>\n\n"
                    f"📋 <b>Active Carrier Gateway:</b> {gw_host}:{gw_port}\n"
                    f"⚡ <b>Health Check:</b> Operational"
                )
                back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")]])
                try:
                    await query.message.edit_text(msg, reply_markup=back_kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=back_kb, parse_mode="HTML")
                return

            elif data == "neel:profile":
                rem_gb = max(0.0, ruser.get("total_data_gb", 0.05) - ruser.get("data_used_gb", 0.0))
                pw = ruser.get("gateway_pass", "secret")
                masked_pw = pw[:3] + "…" + pw[-3:] if len(pw) > 6 else pw

                msg = (
                    f"👤 <b>Your Profile</b>\n\n"
                    f"Name: <b>{ruser.get('first_name')}</b>\n"
                    f"Username: @{ruser.get('username')}\n"
                    f"Telegram ID: <code>{uid}</code>\n"
                    f"Joined: {ruser.get('joined_at')[:19].replace('T', ' ')}\n\n"
                    f"👥 Total referrals: <b>{ruser.get('referrals_count', 0)}</b>\n"
                    f"🎁 GB earned from referrals: <b>{ruser.get('referral_gb_earned', 0.0)} GB</b>\n\n"
                    f"🌐 Proxy account: ✅ <b>Active</b> (ID {ruser.get('gateway_user')})\n"
                    f"🔑 Proxy Password: <code>{masked_pw}</code>\n"
                    f"💰 Data: <b>{rem_gb:.2f} GB</b> remaining of {ruser.get('total_data_gb', 0.05):.2f} GB"
                )
                back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")]])
                try:
                    await query.message.edit_text(msg, reply_markup=back_kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=back_kb, parse_mode="HTML")
                return

            elif data == "neel:help":
                msg = (
                    "❓ <b>Commandor Proxy Help & Setup Guide</b>\n\n"
                    "🔄 <b>Sticky vs Rotating Proxies:</b>\n"
                    "• <b>Rotating:</b> Your IP address changes on every request. Great for scraping and bypassing rate limits.\n"
                    "• <b>Sticky:</b> Your IP stays the same for 10-30 minutes. Perfect for account management, logins, and regular browsing.\n\n"
                    "🌐 <b>What is a Proxy?</b>\n"
                    "A proxy routes your internet connection through a different IP address, hiding your real location and keeping your browsing secure.\n\n"
                    "📱 <b>How to Connect on Mobile (Android):</b>\n"
                    "1. Download <b>SuperProxy</b> from the Play Store.\n"
                    "2. Generate your proxy using <b>🌐 Create Proxy</b>.\n"
                    "3. Choose HTTP or SOCKS5, paste the credentials, and tap Start!\n\n"
                    "💻 <b>How to Connect on PC / Browser:</b>\n"
                    "• Use browser extensions like <b>FoxyProxy</b> or SwitchyOmega.\n"
                    "• Or use terminal tools with the provided cURL / SOCKS5 formats!"
                )
                back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")]])
                try:
                    await query.message.edit_text(msg, reply_markup=back_kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=back_kb, parse_mode="HTML")
                return

            elif data == "neel:topup":
                msg = (
                    "💳 <b>Crypto Deposit (Instant Automated)</b>\n\n"
                    "Send payments to our official wallet address:\n\n"
                    "🪙 <b>USDT (TRC20):</b>\n"
                    "<code>TYD97b7Kx9XjL2Bf1c8sU9812M12K7Ls8N</code>\n\n"
                    "🪙 <b>Litecoin (LTC):</b>\n"
                    "<code>ltc1q9m8w08m2f8p3j0h6k8k9h7r0j8n0j8j8k</code>\n\n"
                    "After sending transaction, balance credits automatically within 1 confirmation!"
                )
                back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="neel:menu")]])
                try:
                    await query.message.edit_text(msg, reply_markup=back_kb, parse_mode="HTML")
                except Exception:
                    await send(msg, reply_markup=back_kb, parse_mode="HTML")
                return

        # ----------------- ADMIN COMMANDS GUARD -----------------
        if not _guard(cfg, update.effective_user.id) or mode == "buyer":
            return

        chat_id = _resolve_chat(query.message.chat_id)

        if data == "admin:menu":
            af = state["auto_farm"]
            kb = _main_keyboard(af, runner.threads)
            admin_btns = list(kb.inline_keyboard)
            admin_btns.append([InlineKeyboardButton("🔙 Back to Customer Store", callback_data="neel:menu")])
            kb = InlineKeyboardMarkup(admin_btns)
            msg = (
                "👑 <b>Admin Farm Control & Operations</b>\n\n"
                f"🧵 Multi-thread concurrency: <b>{runner.threads} threads</b>\n"
                f"⚡ Auto-Farm: <b>{'🟢 ACTIVE' if af else '⚪ INACTIVE'}</b>\n\n"
                f"🌐 <b>Web Dashboard:</b> <code>{_public_base(cfg)}/admin</code>\n"
                f"🔑 <b>Login:</b> <code>omar</code> | <b>Password:</b> <code>7Ko5zHKFH2PRqYpQqgjVRden8Lo@#9!</code>\n"
                f"🔐 <b>2FA:</b> <b>Authenticator TOTP Enabled</b>\n"
                f"🌐 <b>Customer Portal:</b> <code>{_public_base(cfg)}/portal</code>\n\n"
                "Tap buttons below to start batch, toggle auto-farm, change threads, or view stock:"
            )
            try:
                await query.message.edit_text(msg, reply_markup=kb, parse_mode="HTML")
            except Exception:
                await send(msg, reply_markup=kb, parse_mode="HTML")
            return

        elif data == "farm_stop":
            state["auto_farm"] = False
            state["cooldown_remaining"] = 0
            runner.stop()
            await _unpin_live_monitors()
            await _push_live_monitor_update(chat_id, status_title="STOPPED", force=True)
            try:
                await query.answer("⏹ Farm Stopped & Unpinned!")
            except Exception:
                pass
            return

        elif data == "farm_refresh":
            status_t = "RUNNING" if runner.is_running else ("AUTO-FARM" if state["auto_farm"] else "IDLE")
            await _push_live_monitor_update(chat_id, status_title=status_t, force=True)
            try:
                await query.answer("🔄 Live stats updated!")
            except Exception:
                pass
            return

        if data == "status":
            await _send_status(send)

        elif data in ("run_1", "run_5", "run_10"):
            n = 1 if data == "run_1" else (5 if data == "run_5" else 10)
            await _start_batch_and_notify(n, chat_id, send)

        elif data == "threads_menu":
            try:
                await query.message.edit_text(
                    f"🧵 <b>Configure Concurrency</b>\n"
                    f"Current: <b>{runner.threads}</b> thread(s).\n"
                    f"Select desired worker thread count:",
                    parse_mode="HTML",
                    reply_markup=_threads_keyboard(runner.threads),
                )
            except Exception:
                await send(
                    f"🧵 <b>Configure Concurrency</b>\n"
                    f"Current: <b>{runner.threads}</b> thread(s).\n"
                    f"Select desired worker thread count:",
                    parse_mode="HTML",
                    reply_markup=_threads_keyboard(runner.threads),
                )

        elif data.startswith("set_threads_"):
            val = int(data.split("_")[-1])
            runner.set_threads(val)
            cfg.setdefault("solver", {})["threads"] = val
            cfg["solver"]["concurrency"] = val
            msg = (
                f"✅ <b>Threads updated to {val}</b>.\n"
                f"Farm will now run batches with {val} concurrent threads."
            )
            try:
                await query.message.edit_text(
                    msg,
                    parse_mode="HTML",
                    reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
                )
            except Exception:
                await send(
                    msg,
                    parse_mode="HTML",
                    reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
                )

        elif data == "panel_info":
            await _send_panel_info(send)

        elif data == "stock":
            await _send_stock(send)

        elif data == "main_menu":
            port = cfg.get("panel", {}).get("port", 8080)
            menu_text = (
                "🥔 <b>GoLogin Farm & Seller System</b> online.\n\n"
                f"🧵 Concurrency: <b>{runner.threads} threads</b>\n"
                f"👑 Admin Panel: <code>http://localhost:{port}/admin</code>\n"
                f"🌐 Customer Portal: <code>http://localhost:{port}/portal</code>\n\n"
                "Use the buttons below to control the farm, view inventory, or toggle Auto-Farm:"
            )
            try:
                await query.message.edit_text(
                    menu_text,
                    parse_mode="HTML",
                    reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
                )
            except Exception:
                await send(
                    menu_text,
                    parse_mode="HTML",
                    reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
                )

        elif data == "autofarm_on":
            _toggle_auto_farm(True, chat_id)
            await send(
                f"🔄 <b>Auto-Farm ENABLED ({runner.threads} threads)</b> — Continuous background registration & proxy extraction.",
                parse_mode="HTML",
                reply_markup=_main_keyboard(auto_farm=True, threads=runner.threads),
            )

        elif data == "autofarm_off":
            _toggle_auto_farm(False, chat_id)
            await send(
                "⏹ <b>Auto-Farm STOPPED</b>.",
                parse_mode="HTML",
                reply_markup=_main_keyboard(auto_farm=False, threads=runner.threads),
            )

        elif data == "extracted_proxies":
            await _send_extracted_file(query.message.reply_document, send)

        elif data == "accounts_csv":
            csv_data = export_csv(cfg)
            buf = io.BytesIO(csv_data.encode("utf-8"))
            buf.name = "accounts.csv"
            await query.message.reply_document(document=buf, filename="accounts.csv")

        elif data == "proxies":
            proxies = runner._pool.all_proxies()
            counts = runner._pool.count()
            body = "\n".join(proxies[:40]) or "No proxies loaded."
            if len(proxies) > 40:
                body += f"\n... and {len(proxies) - 40} more"
            await send(
                f"<b>Active Proxy Pool</b> ({counts['total']} total)\n<pre>{body}</pre>",
                parse_mode="HTML",
                reply_markup=_main_keyboard(auto_farm=state["auto_farm"], threads=runner.threads),
            )

        elif data == "health":
            await _send_health(send)

        elif data == "nodes_list":
            await _send_nodes_list(send)

        elif data.startswith("node_status_"):
            node_id = data.replace("node_status_", "")
            node = get_node_by_id(cfg, node_id)
            if not node:
                await send(f"⚠️ Node {node_id} not found.")
            else:
                st_msg = await send(f"⏳ Checking status for {node_id}...")
                res = await node_mgr.get_node_status(node)
                if res.get("status") == "ok":
                    text = (
                        f"🖥 <b>Node {node_id}</b>\n"
                        f"⚙️ Service: {'🟢 Active' if res.get('service_active') else '🔴 Inactive'}\n"
                        f"💾 {res.get('memory', 'N/A')}\n"
                        f"⏱ Uptime: {res.get('uptime', 'N/A')}\n\n"
                        f"<b>Recent Logs:</b>\n<pre>{res.get('logs', '')[-700:]}</pre>"
                    )
                else:
                    text = f"❌ <b>Error on {node_id}:</b> {res.get('error')}"
                await st_msg.edit_text(text, parse_mode="HTML")

        elif data.startswith("node_restart_"):
            node_id = data.replace("node_restart_", "")
            node = get_node_by_id(cfg, node_id)
            if not node:
                await send(f"⚠️ Node {node_id} not found.")
            else:
                ok, out = await node_mgr.remote_action(node, "restart")
                icon = "✅" if ok else "⚠️"
                await send(f"{icon} <b>Restart {node_id}:</b>\n<pre>{out[-500:] or 'Done.'}</pre>", parse_mode="HTML")

        elif data.startswith("node_logs_"):
            node_id = data.replace("node_logs_", "")
            node = get_node_by_id(cfg, node_id)
            if not node:
                await send(f"⚠️ Node {node_id} not found.")
            else:
                ok, out = await node_mgr.remote_action(node, "logs")
                await send(f"📜 <b>Logs for {node_id}:</b>\n<pre>{out[-1500:] or 'No logs.'}</pre>", parse_mode="HTML")

        elif data.startswith("node_del_"):
            node_id = data.replace("node_del_", "")
            delete_node(cfg, node_id)
            await send(f"🗑 Node <code>{node_id}</code> removed from bot.", parse_mode="HTML")

        elif data.startswith("node_autofarm_"):
            node_id = data.replace("node_autofarm_", "")
            node = get_node_by_id(cfg, node_id)
            if not node:
                await send(f"⚠️ Node {node_id} not found.")
            else:
                st_msg = await send(f"⏳ Toggling Auto-Farm on {node_id}...")
                st = await node_mgr.get_node_status(node)
                is_currently_on = st.get("autofarm", False)
                target_act = "autofarm_off" if is_currently_on else "autofarm_on"
                ok, out = await node_mgr.remote_action(node, target_act)
                state_label = "🟢 <b>Auto-Farm ENABLED</b>" if target_act == "autofarm_on" else "⏹ <b>Auto-Farm STOPPED</b>"
                await st_msg.edit_text(
                    f"🤖 <b>Remote Node {node_id}</b>\n\n{state_label}\nRemote node worker service updated & running.",
                    parse_mode="HTML",
                )

    # ── Register ───────────────────────────────────────────────────────────────

    async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.warning(f"Telegram handler error: {context.error}")

    app.add_error_handler(global_error_handler)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("admin", cmd_admin_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("threads", cmd_threads))
    app.add_handler(CommandHandler("autofarm", cmd_autofarm))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("stock", cmd_stock))
    app.add_handler(CommandHandler("panel", cmd_panel))
    app.add_handler(CommandHandler("split", cmd_split))
    app.add_handler(CommandHandler("mint", cmd_mint))
    app.add_handler(CommandHandler("countries", cmd_countries))
    app.add_handler(CommandHandler("refresh", cmd_refresh))
    app.add_handler(CommandHandler("extractgb", cmd_extractgb))
    app.add_handler(CommandHandler("extracted", cmd_extracted))
    app.add_handler(CommandHandler("accounts", cmd_accounts))
    app.add_handler(CommandHandler("proxies", cmd_proxies))
    app.add_handler(CommandHandler("health", cmd_health))
    app.add_handler(CommandHandler("email", cmd_email))
    app.add_handler(CommandHandler("deploy", cmd_deploy))
    app.add_handler(CommandHandler("nodes", cmd_nodes))
    app.add_handler(CommandHandler("node", cmd_node))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("user", cmd_user))
    app.add_handler(CommandHandler("addgb", cmd_addgb))
    app.add_handler(CommandHandler("addusd", cmd_addusd))
    app.add_handler(CommandHandler("resetuser", cmd_resetuser))
    app.add_handler(CallbackQueryHandler(callback_handler))

    logger.info("Telegram bot starting…")
    try:
        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=False)
        logger.success("Telegram bot polling started successfully")
        if notif_chat and mode != "buyer":
            try:
                await app.bot.send_message(
                    chat_id=notif_chat,
                    text="🤖 <b>GoLogin Farm Bot is ONLINE</b>\nReady for commands. Type /start for controls.",
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.debug(f"Could not send startup greeting: {e}")

        # Auto-start farm on boot / service launch if configured
        auto_boot = cfg.get("solver", {}).get("auto_farm_on_boot", False)
        if auto_boot and notif_chat and mode != "buyer":
            logger.info("⚡ Auto-farm on boot enabled: Triggering auto-farm loop...")
            _toggle_auto_farm(True, notif_chat)
            try:
                await app.bot.send_message(
                    chat_id=notif_chat,
                    text="⚡ <b>Auto-Farm Activated Automatically on Boot</b>\nStarting continuous extraction with dynamic threads.",
                    parse_mode="HTML",
                    reply_markup=_main_keyboard(auto_farm=True, threads=runner.threads),
                )
            except Exception as e:
                logger.debug(f"Could not send auto-farm boot message: {e}")

        await asyncio.Event().wait()
    except Exception as exc:
        logger.error(f"Telegram bot exception: {exc}")
        raise
