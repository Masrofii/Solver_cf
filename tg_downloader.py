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

# Pyrogram 2.x calls asyncio.get_event_loop() at import; Python 3.14 has none.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client, enums

logger = logging.getLogger(__name__)

_API_ID       = int(os.getenv("TELEGRAM_API_ID",  "2040"))
_API_HASH     = os.getenv("TELEGRAM_API_HASH",     "b18441a1ff607e10a989891a5462e627")
_BOT_TOKEN    = os.environ["TELEGRAM_BOT_TOKEN"]
_USER_SESSION = os.getenv("TELEGRAM_USER_SESSION", "")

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


async def _get_user_client() -> Client | None:
    global _user_client
    if not _USER_SESSION:
        return None
    async with _user_lock:
        if _user_client is None or not _user_client.is_connected:
            try:
                kwargs = dict(
                    **_COMMON,
                    name=":memory:",
                    session_string=_USER_SESSION,
                    in_memory=True,
                    workers=64,
                )
                try:
                    _user_client = Client(**kwargs, max_concurrent_transmissions=50)
                except TypeError:
                    _user_client = Client(**kwargs)
                await _user_client.start()
                logger.info("User MTProto client started (fast mode)")
            except Exception as e:
                logger.warning("User client failed to start: %s", e)
                _user_client = None
    return _user_client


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
                _bot_client = Client(**kwargs, max_concurrent_transmissions=50)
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

    user_cl = await _get_user_client()
    logger.info("Download: user_cl=%s uid=%s fwd=%s/%s msg=%s chat=%s",
                "set" if user_cl else "None",
                _USER_SESSION_UID or "?",
                fwd_chat_id, fwd_message_id, message_id, chat_id)

    if user_cl and _USER_SESSION_UID:
        # ── Attempt A: bot forwards message → user session downloads ───────
        # Bot sends the message to the user session account's inbox.
        # The user session then downloads from its own received copy —
        # which uses full user-session DC bandwidth.
        if chat_id and message_id:
            try:
                bot_cl_tmp = await _get_bot_client()
                logger.info("Forwarding msg=%d from chat=%s to user_session uid=%d",
                            message_id, chat_id, _USER_SESSION_UID)
                fwd = await bot_cl_tmp.forward_messages(
                    chat_id=_USER_SESSION_UID,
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
                    try:
                        saved = await user_cl.forward_messages(
                            chat_id=_USER_SESSION_UID,   # Saved Messages
                            from_chat_id=bot_peer,
                            message_ids=[fwd_id],
                        )
                        user_saved_msg = saved[0] if isinstance(saved, (list, tuple)) else saved
                        logger.info("User session saved-msgs copy: id=%s doc=%s",
                                    getattr(user_saved_msg, "id", None),
                                    type(getattr(user_saved_msg, "document", None)).__name__)
                    except Exception as e:
                        logger.warning("User session forward-to-saved failed: %s", e)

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
                            # user_saved_msg.id is in Saved Messages
                            await user_cl.delete_messages(
                                _USER_SESSION_UID, [user_saved_msg.id]
                            )
                        except Exception:
                            pass
                        if result and sz > 1024:
                            os.replace(result, dest_path)
                            logger.info("Downloaded via user session ⚡ (double-forward)")
                            return dest_path
                        if result and os.path.exists(result):
                            os.remove(result)
                        logger.warning("User session double-forward download empty (size=%d)", sz)
                    else:
                        logger.warning("User session saved-msgs copy failed or empty")
                else:
                    logger.warning("forward_messages returned empty/None")
            except Exception as e:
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
                        return dest_path
                    if result and os.path.exists(result):
                        os.remove(result)
            except Exception as e:
                logger.warning("User client fwd channel failed: %s", e)

    # ── Fallback: bot client ───────────────────────────────────────────────
    logger.info("Downloading via bot client")
    await _notify_mode("bot client")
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
    return bool(_USER_SESSION and _user_client and _user_client.is_connected)


async def session_user_id() -> int:
    """Return the Telegram user id of the configured user session (0 if none)."""
    global _USER_SESSION_UID
    if not _USER_SESSION_UID:
        cl = await _get_user_client()
        if cl:
            try:
                me = await cl.get_me()
                _USER_SESSION_UID = me.id
            except Exception:
                pass
    return _USER_SESSION_UID


async def list_saved_txt(max_items: int = 15, scan_limit: int = 500) -> list[dict]:
    """Newest .txt documents in Saved Messages, newest first."""
    cl = await _get_user_client()
    if not cl:
        return []
    out: list[dict] = []
    async for msg in cl.get_chat_history("me", limit=scan_limit):
        doc = getattr(msg, "document", None)
        if not doc:
            continue
        name = doc.file_name or ""
        if not name.lower().endswith(".txt"):
            continue
        out.append({
            "name": name,
            "size": int(doc.file_size or 0),
            "message_id": msg.id,
            "date": msg.date,
        })
        if len(out) >= max_items:
            break
    return out


async def fetch_saved_txt(match: str, dest_path: str, scan_limit: int = 1000,
                          max_bytes: int = 0) -> dict | None:
    """Find and download a .txt from Saved Messages.

    match == "" -> newest file named ALL.txt uploaded by the dump job,
    otherwise the newest .txt whose name contains `match` (case-insensitive).
    max_bytes > 0 -> refuse files bigger than that (returns {"too_large": ...}).
    """
    cl = await _get_user_client()
    if not cl:
        return None
    needle = (match or "").strip().lower()
    chosen = None
    fallback = None

    async for msg in cl.get_chat_history("me", limit=scan_limit):
        doc = getattr(msg, "document", None)
        if not doc:
            continue
        name = doc.file_name or ""
        if not name.lower().endswith(".txt"):
            continue
        if needle:
            if needle in name.lower():
                chosen = (msg, doc)
                break
            continue
        caption = (msg.caption or "")
        if name.lower() == "all.txt" and caption.startswith("ULP dump"):
            chosen = (msg, doc)
            break
        if fallback is None:
            fallback = (msg, doc)

    if chosen is None:
        chosen = fallback
    if chosen is None:
        return None

    msg, doc = chosen
    size = int(doc.file_size or 0)
    if max_bytes and size > max_bytes:
        return {"too_large": True, "size": size, "name": doc.file_name or ""}
    result = await cl.download_media(msg, file_name=dest_path)
    if not result or not os.path.exists(result):
        return None
    return {
        "name": doc.file_name or os.path.basename(result),
        "size": int(doc.file_size or os.path.getsize(result)),
        "path": result,
        "message_id": msg.id,
        "caption": msg.caption or "",
    }


def _chat_label(chat) -> str:
    title = getattr(chat, "title", None) or getattr(chat, "first_name", None)
    if title:
        return str(title)
    username = getattr(chat, "username", None)
    return f"@{username}" if username else str(chat.id)


async def search_ulp_txt(max_dialogs: int = 400, per_chat: int = 30,
                         max_results: int = 100, progress=None) -> list[dict]:
    """Search every chat (channels, groups, DMs, Saved Messages) for .txt
    documents whose name (or caption) mentions ULP. Deduplicated.

    progress(scanned_chats, found) is awaited every 20 chats if provided.
    """
    cl = await _get_user_client()
    if not cl:
        return []

    found: dict[str, dict] = {}
    scanned = 0
    async for dialog in cl.get_dialogs(limit=max_dialogs):
        chat = dialog.chat
        if chat.type == enums.ChatType.BOT:
            continue
        scanned += 1
        if progress and scanned % 20 == 0:
            try:
                await progress(scanned, len(found))
            except Exception:
                pass
        hits = 0
        _found_before = len(found)
        try:
            async for msg in cl.search_messages(
                    chat.id, query="ulp",
                    filter=enums.MessagesFilter.DOCUMENT,
                    limit=max(per_chat * 3, per_chat)):
                doc = getattr(msg, "document", None)
                if not doc:
                    continue
                name = doc.file_name or ""
                if not name.lower().endswith(".txt"):
                    continue
                caption = msg.caption or ""
                if "ulp" not in name.lower() and "ulp" not in caption.lower():
                    continue
                key = doc.file_unique_id or f"{name.lower()}|{doc.file_size}"
                if key in found:
                    continue
                try:
                    chat_id = msg.chat.id
                except Exception:
                    chat_id = chat.id
                found[key] = {
                    "name": name,
                    "size": int(doc.file_size or 0),
                    "chat_id": chat_id,
                    "message_id": msg.id,
                    "chat": _chat_label(chat),
                    "date": msg.date,
                    "caption": caption,
                    "unique_id": key,
                }
                hits += 1
                if hits >= per_chat:
                    break
        except Exception as exc:
            logger.debug("search %s failed: %s", chat.id, exc)
        try:
            import db_dump as _db
            _db.record_channel(chat.id, _chat_label(chat),
                               getattr(chat, "username", "") or "",
                               len(found) - _found_before)
        except Exception:
            pass

    rows = list(found.values())
    rows.sort(key=lambda r: r["date"].timestamp() if r.get("date") else 0,
              reverse=True)
    return rows[:max_results]


_PRIMED_PEERS: set[str] = set()


async def _prime_peer(cl, chat_id) -> None:
    """Make sure Pyrogram knows this peer (access hash cached).

    Fresh in-memory clients start with an empty peer cache, so plain numeric
    chat ids fail with PEER_ID_INVALID until the chat is resolved — prime it
    via resolve/get_chat, falling back to one full dialog scan.
    """
    key = str(chat_id)
    if key in _PRIMED_PEERS:
        return
    try:
        await cl.resolve_peer(chat_id)
        _PRIMED_PEERS.add(key)
        return
    except Exception:
        pass
    try:
        await cl.get_chat(chat_id)
        _PRIMED_PEERS.add(key)
        return
    except Exception:
        pass
    try:
        async for d in cl.get_dialogs(limit=0):
            try:
                _PRIMED_PEERS.add(str(d.chat.id))
            except Exception:
                pass
    except Exception:
        pass


async def download_dump(row: dict, dest_path: str,
                        max_bytes: int = 0) -> dict | None:
    """Download one row produced by search_ulp_txt / list_saved_txt."""
    cl = await _get_user_client()
    if not cl:
        return None
    size = int(row.get("size") or 0)
    if max_bytes and size > max_bytes:
        return {"too_large": True, "size": size, "name": row.get("name", "")}
    await _prime_peer(cl, row.get("chat_id"))
    try:
        msg = await cl.get_messages(row["chat_id"], row["message_id"])
    except Exception:
        msg = None
    if msg is None:
        await _prime_peer(cl, row.get("chat_id"))
        try:
            msg = await cl.get_messages(row["chat_id"], row["message_id"])
        except Exception:
            return None
    if not msg or not getattr(msg, "document", None):
        return None
    result = await cl.download_media(msg, file_name=dest_path)
    if not result or not os.path.exists(result):
        return None
    doc = msg.document
    return {
        "name": doc.file_name or os.path.basename(result),
        "size": int(doc.file_size or os.path.getsize(result)),
        "path": result,
        "message_id": msg.id,
        "caption": msg.caption or "",
    }


async def fetch_and_ingest(client, msg, tag: str = "forward") -> int:
    """Download a document message with `client` into the DB (deduped).
    Returns number of rows added (0 on failure). Used by the forward bot."""
    doc = getattr(msg, "document", None)
    if not doc:
        return 0
    import tempfile as _tf
    base = "/data" if os.path.isdir("/data") else _tf.gettempdir()
    fd, dest = _tf.mkstemp(prefix="fwd_", suffix=".txt", dir=base)
    os.close(fd)
    try:
        result = await client.download_media(msg, file_name=dest)
        if not result or not os.path.exists(result):
            return 0
        import db_dump
        r = await asyncio.to_thread(db_dump.insert_files, [result], tag=tag)
        uid = getattr(doc, "file_unique_id", "") or ""
        if uid:
            db_dump.mark_ingested(uid, doc.file_name or "", int(doc.file_size or 0))
            db_dump.mark_queue_done(uid)
        return int(r.get("added", 0))
    except Exception as exc:
        logger.warning("fetch_and_ingest failed: %s", exc)
        return 0
    finally:
        try:
            if os.path.exists(dest):
                os.remove(dest)
        except OSError:
            pass


async def warmup_client():
    global _USER_SESSION_UID
    try:
        if _USER_SESSION:
            cl = await _get_user_client()
            if cl:
                try:
                    me = await cl.get_me()
                    _USER_SESSION_UID = me.id
                    logger.info("User session account: id=%d name=%s %s",
                                me.id,
                                me.first_name or "",
                                f"@{me.username}" if me.username else "")
                except Exception as e:
                    logger.warning("Could not get user session account info: %s", e)
                logger.info("MTProto client warmed up (user session — fast mode ⚡)")
                return
        await _get_bot_client()
        logger.info("MTProto client warmed up (bot session)")
    except Exception as e:
        logger.warning("MTProto warm-up failed (non-fatal): %s", e)


async def stop_client():
    global _bot_client, _user_client
    for cl in (_bot_client, _user_client):
        if cl and cl.is_connected:
            try:
                await cl.stop()
            except Exception:
                pass
    _bot_client = _user_client = None
