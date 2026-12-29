"""
Pyrogram/pyrofork-based downloader for large Telegram files (> 20 MB).

Two clients:
  • User client  — uses TELEGRAM_USER_SESSION string session → full DC speed
  • Bot client   — fallback when no user session is configured

Download strategy (fast path):
  The user session is a DIFFERENT account from the users who send files.
  It cannot access private chats between the bot and other users.

  Fast path: bot MTProto client forwards the file message to the user session
  account's inbox.  The user session then downloads from its own received
  message — which is in its own DC, giving full user-account speed.

  Fallback: bot MTProto client downloads directly (works, ~300-850 KB/s).
"""

import asyncio
import logging
import os

from pyrogram import Client

logger = logging.getLogger(__name__)

_API_ID       = int(os.getenv("TELEGRAM_API_ID",  "2040"))
_API_HASH     = os.getenv("TELEGRAM_API_HASH",     "b18441a1ff607e10a989891a5462e627")
_BOT_TOKEN    = os.environ["TELEGRAM_BOT_TOKEN"]
_SESSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "owner_session.txt")


def _read_session_file() -> list[str]:
    """Injected session file next to the code (ships with the deploy).

    Lets the fast ⚡ path work without any dashboard env var:
    setup_session.py appends fresh strings here, commit+push, done.
    One session per line.
    """
    out: list[str] = []
    try:
        if os.path.exists(_SESSION_FILE):
            with open(_SESSION_FILE, "r", encoding="utf-8") as f:
                out = [ln.strip() for ln in f if ln.strip()]
            if out:
                logger.info("⚡ injected %d session(s) from file %s", len(out), _SESSION_FILE)
    except Exception as _e:
        logger.warning("Could not read session file %s: %s", _SESSION_FILE, _e)
    return out


def _build_pool_sessions(env_main: str, env_extra: str, file_sessions: list[str]) -> list[str]:
    """Ordered, deduped pool of downloader accounts. Env wins, file last."""
    seen: set[str] = set()
    out: list[str] = []
    for s in (env_main + "\n" + env_extra + "\n" + "\n".join(file_sessions)).splitlines():
        s = s.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


# Multi-account download pool: EVERY session here is a ⚡ downloader and
# concurrent files are spread across the accounts round-robin, so total
# throughput scales with the number of live user sessions.
_pool_sessions: list[str] = _build_pool_sessions(
    os.getenv("TELEGRAM_USER_SESSION", ""),
    os.getenv("TELEGRAM_EXTRA_SESSIONS", ""),
    _read_session_file(),
)

# Primary downloader = first pool member (also what auto-hunt / warmup use).
_USER_SESSION = _pool_sessions[0] if _pool_sessions else ""

_BOT_ID       = int(_BOT_TOKEN.split(":")[0])
_BOT_USERNAME: str = ""   # set at startup via set_bot_username()
_USER_SESSION_UID: int = 0   # resolved at startup — user session's own user ID


def set_bot_username(username: str):
    global _BOT_USERNAME
    _BOT_USERNAME = username.lstrip("@")

_bot_client:  Client | None = None
_user_client: Client | None = None
_bot_lock  = asyncio.Lock()
_user_lock = asyncio.Lock()

_COMMON = dict(
    api_id=_API_ID,
    api_hash=_API_HASH,
    no_updates=True,
    sleep_threshold=60,
)


# per-user sessions collected through /login  (hash(session) -> Client)
_user_clients: dict[str, Client] = {}
# that account's user id (hash(session) -> uid) — the fast-path forward
# chain must target the account that actually downloads, not a different one
_client_uids:  dict[str, int] = {}

# download-pool bookkeeping: which pool accounts are started / uid / busy
_pool_clients:  dict[str, Client] = {}
_pool_uids:     dict[str, int] = {}
_pool_inflight: dict[str, int] = {}
_pool_bad: set[str] = set()
_pool_rr: int = 0


def _session_key(session: str) -> str:
    import hashlib
    return hashlib.sha1(session.encode("utf-8", "replace")).hexdigest()[:16]


async def _start_user_client(session_string: str) -> Client | None:
    try:
        kwargs = dict(
            **_COMMON,
            name=":memory:",
            session_string=session_string,
            in_memory=True,
            workers=128,
        )
        try:
            cl = Client(**kwargs, max_concurrent_transmissions=128)
        except TypeError:
            cl = Client(**kwargs)
        await cl.start()
        return cl
    except Exception as e:
        logger.warning("User client failed to start: %s", e)
        return None


async def _resolve_client_uid(cl: Client) -> int:
    """This client's own account id — the target of the fast-path forward.

    Resolved at client start (not only by the background warmup task), so a
    download that lands before warm-up finishes still gets the fast path.
    """
    try:
        me = await cl.get_me()
        return int(me.id)
    except Exception:
        return 0


async def _get_user_client(
    session_string: str | None = None,
) -> tuple[Client | None, int]:
    """Return (client, account_uid) for a session string.

    • session_string given (from /login, stored in smartdb) → that account
    • otherwise the bot-wide TELEGRAM_USER_SESSION

    The uid is the downloading account's own user id; returning it here
    (instead of relying on the global _USER_SESSION_UID) keeps per-user
    /login sessions from pointing the forward chain at the wrong account.
    """
    global _user_client, _USER_SESSION_UID

    if session_string:
        key = _session_key(session_string)
        async with _user_lock:
            cl = _user_clients.get(key)
            uid = _client_uids.get(key, 0)
            if cl is not None and cl.is_connected and uid:
                return cl, uid
            if cl is None or not cl.is_connected:
                cl = await _start_user_client(session_string)
            if cl is None:
                return None, 0
            _user_clients[key] = cl
            if not uid:
                uid = await _resolve_client_uid(cl)
                _client_uids[key] = uid
            logger.info("Per-user MTProto client ready (%s) uid=%d", key[:6], uid)
            return cl, uid

    if not _USER_SESSION:
        return None, 0
    async with _user_lock:
        cl = _user_client
        if cl is None or not cl.is_connected:
            cl = await _start_user_client(_USER_SESSION)
            if cl is not None:
                _user_client = cl
                logger.info("User MTProto client started (fast mode)")
        uid = _USER_SESSION_UID
        if cl is not None and not uid:
            uid = await _resolve_client_uid(cl)
            _USER_SESSION_UID = uid
        if cl is None:
            return None, 0
        return cl, uid


async def _ensure_pool_client(session: str) -> tuple[Client | None, int]:
    """Start + resolve uid for one pool session (no in-flight accounting)."""
    key = _session_key(session)
    if key in _pool_bad:
        return None, 0
    if _USER_SESSION and key == _session_key(_USER_SESSION):
        # Primary account: share the single _user_client (auto-hunt uses it
        # too — two live clients on one session fight over the auth key).
        cl, uid = await _get_user_client()
        if cl is None:
            _pool_bad.add(key)
            logger.warning("Primary pool session failed to start — excluded from rotation")
            return None, 0
        return cl, uid
    async with _user_lock:
        cl = _pool_clients.get(key)
        if cl is not None and cl.is_connected:
            uid = _pool_uids.get(key, 0)
            if uid:
                return cl, uid
        if cl is None or not cl.is_connected:
            cl = await _start_user_client(session)
            if cl is None:
                _pool_bad.add(key)
                logger.warning("Pool session %s failed to start — excluded from rotation",
                               key[:8])
                return None, 0
            _pool_clients[key] = cl
            logger.info("Pool MTProto client started (%s)", key[:8])
        uid = _pool_uids.get(key, 0)
        if not uid:
            uid = await _resolve_client_uid(cl)
            _pool_uids[key] = uid
        return cl, uid


async def _acquire_pool() -> tuple[Client | None, int, str]:
    """Pick the next pool account (round-robin, least-busy first) for one
    download. Returns (client, uid, key); key="" when no session is usable.
    The caller MUST _release_pool(key) when the attempt is done."""
    global _pool_rr
    n = len(_pool_sessions)
    if n == 0:
        return None, 0, ""
    for i in range(n):
        s = _pool_sessions[(_pool_rr + i) % n]
        key = _session_key(s)
        cl, uid = await _ensure_pool_client(s)
        if cl is None or not uid:
            continue
        _pool_rr = (_pool_rr + i + 1) % n
        _pool_inflight[key] = _pool_inflight.get(key, 0) + 1
        logger.info("⚡ pool pick %s (in-flight=%d, pool=%d)",
                    key[:8], _pool_inflight[key], n)
        return cl, uid, key
    return None, 0, ""


def _release_pool(key: str) -> None:
    if key:
        _pool_inflight[key] = max(0, _pool_inflight.get(key, 1) - 1)


async def _get_bot_client() -> Client:
    global _bot_client
    async with _bot_lock:
        if _bot_client is None or not _bot_client.is_connected:
            kwargs = dict(
                **_COMMON,
                name=":memory:",
                bot_token=_BOT_TOKEN,
                in_memory=True,
                workers=526,
            )
            try:
                _bot_client = Client(**kwargs, max_concurrent_transmissions=128)
            except TypeError:
                _bot_client = Client(**kwargs)
            await _bot_client.start()
            logger.info("Bot MTProto client started")
    return _bot_client


async def download_tg_file(
    file_id: str,
    dest_path: str,
    progress_cb=None,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
    fwd_chat_id: int | None = None,
    fwd_message_id: int | None = None,
    mode_cb=None,
    session_string: str | None = None,
) -> str:
    """
    Download a Telegram file using MTProto.

    Priority:
    1. User client via bot-forwarded message  ← fast path
       Bot forwards the original message to user session account inbox.
       User session downloads from its own received message (full DC speed).
    2. User client via original channel message (fwd_chat_id + fwd_message_id)
    3. Bot client via get_messages (fresh file_reference)
    4. Bot client via raw file_id fallback
    """
    async def _prog(current: int, total: int):
        if progress_cb:
            try:
                await progress_cb(current, total)
            except Exception:
                pass

    async def _notify_mode(label: str):
        if mode_cb:
            try:
                await mode_cb(label)
            except Exception:
                pass

    dest_dir = os.path.dirname(dest_path)
    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)

    release_key = ""
    if session_string:
        # per-user /login session: use it directly, not the shared pool
        user_cl, dl_uid = await _get_user_client(session_string)
    else:
        user_cl, dl_uid, release_key = await _acquire_pool()
    logger.info("Download: user_cl=%s dl_uid=%s key=%s fwd=%s/%s msg=%s chat=%s",
                "set" if user_cl else "None",
                dl_uid or "?",
                release_key[:8] if release_key else "-",
                fwd_chat_id, fwd_message_id, message_id, chat_id)

    fast_fail = None   # why the fast path failed — surfaced in the mode label
    if user_cl and dl_uid:
        # ── Attempt A: bot forwards message → user session downloads ───────
        # Bot sends the message to the user session account's inbox.
        # The user session then downloads from its own received copy —
        # which uses full user-session DC bandwidth.
        if chat_id and message_id:
            try:
                bot_cl_tmp = await _get_bot_client()
                logger.info("Forwarding msg=%d from chat=%s to downloader uid=%d",
                            message_id, chat_id, dl_uid)
                fwd = await bot_cl_tmp.forward_messages(
                    chat_id=dl_uid,
                    from_chat_id=chat_id,
                    message_ids=message_id,
                )
                # forward_messages may return a single Message or a list
                fwd_msg = fwd[0] if isinstance(fwd, (list, tuple)) else fwd
                if fwd_msg and not getattr(fwd_msg, "empty", False):
                    fwd_id = fwd_msg.id
                    logger.info("Forward OK → fwd_id=%d, re-fetching via user session ⚡", fwd_id)
                    # IMPORTANT: fwd_msg came from the BOT client — its file_reference is
                    # tied to the bot session.  We must fetch the same message from the
                    # USER CLIENT so we get a fresh file_reference valid for user-session DL.
                    # The forwarded message is now in the user session's private chat with the
                    # bot, so get_chat_history (uses GetHistory with peer) will find it.
                    # Wait for Telegram to propagate the forwarded message to the
                    # user session's private chat with the bot.
                    await asyncio.sleep(2.0)
                    # Now have the USER SESSION copy that message to its own Saved
                    # Messages.  The returned Message object carries a file_reference
                    # that is valid for the user-session client — no get_chat_history
                    # needed, no stale file_reference from the bot session.
                    user_saved_msg = None
                    bot_peer = _BOT_ID
                    for _attempt in range(3):
                        try:
                            saved = await user_cl.forward_messages(
                                chat_id=dl_uid,   # the downloader's own Saved Messages
                                from_chat_id=bot_peer,
                                message_ids=[fwd_id],
                            )
                            cand = saved[0] if isinstance(saved, (list, tuple)) else saved
                            if cand and not getattr(cand, "empty", False):
                                user_saved_msg = cand
                                break
                        except Exception as e:
                            logger.warning("User session forward-to-saved attempt %d failed: %s",
                                         _attempt + 1, e)
                        if _attempt < 2:
                            await asyncio.sleep(2.0)   # propagation / flood-wait backoff
                        logger.info("User session saved-msgs copy attempt %d: %s",
                                    _attempt + 1,
                                    "OK id=%s" % getattr(user_saved_msg, "id", "?")
                                    if user_saved_msg else "empty")

                    if user_saved_msg and not getattr(user_saved_msg, "empty", False):
                        await _notify_mode("user session ⚡")
                        tmp_fwdu = dest_path + ".ufwdu"
                        result = await user_cl.download_media(
                            user_saved_msg,
                            file_name=tmp_fwdu,
                            progress=_prog if progress_cb else None,
                        )
                        sz = os.path.getsize(result) if (result and os.path.exists(result)) else 0
                        logger.info("User session (saved-fwd) → size=%d bytes", sz)
                        # Clean up forwarded messages from user session
                        try:
                            # fwd_id is in the bot private chat
                            await user_cl.delete_messages(bot_peer, [fwd_id])
                        except Exception:
                            pass
                        try:
                            # user_saved_msg.id is in the downloader's Saved Messages
                            await user_cl.delete_messages(
                                dl_uid, [user_saved_msg.id]
                            )
                        except Exception:
                            pass
                        if result and sz > 1024:
                            os.replace(result, dest_path)
                            logger.info("Downloaded via user session ⚡ (double-forward)")
                            _release_pool(release_key)
                            return dest_path
                        if result and os.path.exists(result):
                            os.remove(result)
                        fast_fail = "saved dl empty"
                        logger.warning("User session double-forward download empty (size=%d)", sz)
                    else:
                        fast_fail = "saved copy failed"
                        logger.warning("User session saved-msgs copy failed or empty")
                else:
                    fast_fail = "fwd empty"
                    logger.warning("forward_messages returned empty/None")
            except Exception as e:
                fast_fail = f"fwd: {e}"
                logger.warning("Bot-forward fast path failed: %s", e)

        # ── Attempt B: original channel message (if forwarded from channel) ─
        if fwd_chat_id and fwd_message_id:
            try:
                fwd_msgs = await user_cl.get_messages(fwd_chat_id, fwd_message_id)
                if fwd_msgs and not getattr(fwd_msgs, "empty", False):
                    logger.info("User client fwd channel msg doc=%s",
                                type(getattr(fwd_msgs, "document", None)).__name__)
                    await _notify_mode("user session ⚡")
                    tmp_fwd = dest_path + ".ufwd"
                    result = await user_cl.download_media(
                        fwd_msgs, file_name=tmp_fwd,
                        progress=_prog if progress_cb else None,
                    )
                    sz = os.path.getsize(result) if (result and os.path.exists(result)) else 0
                    if result and sz > 1024:
                        os.replace(result, dest_path)
                        logger.info("Downloaded via user session ⚡ (fwd channel)")
                        _release_pool(release_key)
                        return dest_path
                    if result and os.path.exists(result):
                        os.remove(result)
                        fast_fail = "channel dl empty"
            except Exception as e:
                fast_fail = f"channel: {e}"
                logger.warning("User client fwd channel failed: %s", e)

    # ── Fallback: bot client ───────────────────────────────────────────────
    _release_pool(release_key)   # free the pool account before the slow path
    if not (user_cl and dl_uid):
        label = "bot client (no ⚡ session)"
    elif fast_fail:
        label = f"bot client ({fast_fail})"
    else:
        label = "bot client"
    logger.info("Downloading via bot client — %s", label)
    await _notify_mode(label)
    bot_cl = await _get_bot_client()

    if chat_id and message_id:
        try:
            msgs = await bot_cl.get_messages(chat_id, message_id)
            result = await bot_cl.download_media(
                msgs,
                file_name=dest_path,
                progress=_prog if progress_cb else None,
            )
            if result and os.path.exists(result) and os.path.getsize(result) > 0:
                logger.info("Bot client downloaded via get_messages")
                return result
            if result and os.path.exists(result):
                os.remove(result)
        except Exception as e:
            logger.warning("Bot client get_messages failed: %s — trying raw file_id", e)

    result = await bot_cl.download_media(
        file_id,
        file_name=dest_path,
        progress=_prog if progress_cb else None,
    )
    if not result:
        raise RuntimeError("Pyrogram returned no file path")
    return result


def using_user_session() -> bool:
    if _USER_SESSION and _user_client and _user_client.is_connected:
        return True
    return any(c.is_connected for c in _user_clients.values()) or \
        any(c.is_connected for c in _pool_clients.values())


async def warmup_client():
    global _USER_SESSION_UID
    try:
        if _pool_sessions:
            ok = 0
            for s in _pool_sessions:
                cl, uid = await _ensure_pool_client(s)
                if cl:
                    ok += 1
                    if s == _USER_SESSION:
                        _USER_SESSION_UID = uid
            if ok:
                logger.info("MTProto pool warmed up (fast mode ⚡) %d/%d account(s) live",
                            ok, len(_pool_sessions))
                return
        await _get_bot_client()
        logger.info("MTProto client warmed up (bot session)")
    except Exception as e:
        logger.warning("MTProto warm-up failed (non-fatal): %s", e)


async def stop_client():
    global _bot_client, _user_client
    seen: set[int] = set()
    for cl in [_bot_client, _user_client,
               *_user_clients.values(), *_pool_clients.values()]:
        if not (cl and cl.is_connected) or id(cl) in seen:
            continue
        seen.add(id(cl))
        try:
            await cl.stop()
        except Exception:
            pass
    _bot_client = _user_client = None
    _user_clients.clear()
    _client_uids.clear()
    _pool_clients.clear()
    _pool_uids.clear()
    _pool_inflight.clear()
    _pool_bad.clear()
