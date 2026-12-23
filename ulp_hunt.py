"""
ULP hunt — scan the owner's own Telegram account (his user-session MTProto
client) for ULP-named document files across his chats, then fetch selected
hits into durable ULP storage.

pyrogram is imported lazily inside scan() — and only when the caller does
not pass an explicit doc_filter — so this module imports cleanly in the
offline test process, where `import pyrogram` would need an event loop.

Caps (env, flood safety):
  HUNT_MAX_CHATS          max dialogs scanned     (default 100)
  HUNT_MAX_DOCS_PER_CHAT  max docs per chat       (default 50)
"""

import asyncio
import logging
import os
import re
import time
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _cap_chats() -> int:
    return int(os.environ.get("HUNT_MAX_CHATS", "100"))


def _cap_docs() -> int:
    return int(os.environ.get("HUNT_MAX_DOCS_PER_CHAT", "50"))


def match_name(name: str, pattern: str = "ulp") -> bool:
    """Case-insensitive substring match on a document file name."""
    return pattern.lower() in (name or "").lower()


async def scan(client, pattern: str = "ulp",
               limit_chats: Optional[int] = None,
               limit_docs: Optional[int] = None,
               progress: Optional[Callable[[int, str], Awaitable[None]]] = None,
               doc_filter=None) -> list[dict]:
    """Scan the account's dialogs (newest-first, as Telegram returns them)
    for document files whose name matches `pattern`.

    Returns hit dicts:
      {chat_id, chat_title, msg_id, name, size, date_ts}

    A chat whose document search fails (flood, restricted, …) is skipped
    without aborting the run.
    """
    if doc_filter is None:
        from pyrogram import enums
        doc_filter = enums.MessagesFilter.DOCUMENT

    cap_chats = limit_chats if limit_chats is not None else _cap_chats()
    cap_docs = limit_docs if limit_docs is not None else _cap_docs()

    hits: list[dict] = []
    seen = 0
    async for dlg in client.get_dialogs(limit=cap_chats):
        seen += 1
        chat = dlg.chat
        cid = chat.id
        title = (getattr(chat, "title", None)
                 or getattr(chat, "username", None)
                 or str(cid))
        try:
            async for m in client.search_messages(cid, filter=doc_filter,
                                                  limit=cap_docs):
                doc = getattr(m, "document", None)
                if doc is None:
                    continue
                if not match_name(getattr(doc, "file_name", ""), pattern):
                    continue
                d = m.date
                date_ts = d.timestamp() if hasattr(d, "timestamp") else d
                hits.append({
                    "chat_id": cid,
                    "chat_title": title,
                    "msg_id": m.id,
                    "name": getattr(doc, "file_name", ""),
                    "size": int(getattr(doc, "file_size", 0) or 0),
                    "date_ts": date_ts,
                })
        except Exception as exc:
            logger.debug("hunt: chat %s (%s) skipped: %s", cid, title, exc)
        if progress:
            await progress(seen, title)
        await asyncio.sleep(0.2)
    return hits


async def fetch(client, hit: dict, dest_dir: str) -> str:
    """Download one hit's document via the user client into dest_dir.

    Returns the local file path; raises RuntimeError on any failure.
    """
    os.makedirs(dest_dir, exist_ok=True)
    try:
        msg = await client.get_messages(hit["chat_id"], hit["msg_id"])
    except Exception as exc:
        raise RuntimeError(
            f"message not found ({hit['chat_id']}:{hit['msg_id']}): {exc}"
        ) from exc

    base = _SAFE.sub("_", os.path.basename(hit.get("name") or "ulp"))[:80] or "ulp"
    ts = time.strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(dest_dir, f"{ts}_{base}")
    i = 1
    while os.path.exists(dest):
        dest = os.path.join(dest_dir, f"{ts}_{base}-{i}")
        i += 1

    try:
        path = await client.download_media(msg, file_name=dest)
    except Exception as exc:
        raise RuntimeError(f"download failed ({hit.get('name')}): {exc}") from exc
    if not path or not os.path.isfile(path):
        raise RuntimeError(f"download returned no file ({hit.get('name')})")
    return path


def _local_date_str(v) -> str:
    """MM-DD from either a unix timestamp or a datetime (legacy pickled
    hit lists may still hold datetimes)."""
    ts = getattr(v, "timestamp", None)
    if callable(ts):
        v = ts()
    return time.strftime("%m-%d", time.localtime(v))


def format_hits(hits: list[dict], limit: int = 15) -> list[str]:
    """Numbered plain-text lines for the /hunt reply (display capped)."""
    lines = []
    for i, h in enumerate(hits[:limit], 1):
        ts = _local_date_str(h["date_ts"])
        lines.append(
            f"#{i}  {h['chat_title']} · {h['name']} · "
            f"{h['size'] / 1_048_576:,.0f} MB · {ts}"
        )
    return lines
