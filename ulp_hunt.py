"""
ULP hunt — scan the owner's own Telegram account (his user-session MTProto
client) for ULP-named document files across his chats, then fetch selected
hits into durable ULP storage.

pyrogram is imported lazily inside scan() — and only when the caller does
not pass an explicit doc_filter — so this module imports cleanly in the
offline test process, where `import pyrogram` would need an event loop.

Caps (env, flood safety):
  HUNT_MAX_CHATS          max dialogs scanned        (default 100)
  HUNT_MAX_DOCS_PER_CHAT  max docs per chat          (default 50)
  HUNT_SCAN_BATCH         chats searched in parallel (default 8)
  HUNT_EXTRA_CHATS        comma-separated chat refs always included
                          (default: owner's main ULP channel)
  HUNT_AUTO_MSGS          last-N-messages window for the hourly auto-hunt
                          (default 30 — the cheap 'lazy' mode)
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


def _cap_batch() -> int:
    return int(os.environ.get("HUNT_SCAN_BATCH", "8"))


def _cap_auto_msgs() -> int:
    return int(os.environ.get("HUNT_AUTO_MSGS", "30"))


def extra_chats() -> list[str]:
    """Extra chat refs (id / -100 id / @username / t.me/c link) that are
    ALWAYS included in hunts, on top of the dialogs list — quiet channels
    the dialogs view has dropped stay reachable.

    Comma-separated HUNT_EXTRA_CHATS env; default = the owner's main ULP
    channel (his own private bot, so a hardcoded default is acceptable and
    keeps the setup lazy-friendly)."""
    raw = os.environ.get("HUNT_EXTRA_CHATS", "4363569216")
    seen: set[str] = set()
    out: list[str] = []
    for ref in raw.split(","):
        ref = ref.strip()
        if ref and ref not in seen:
            seen.add(ref)
            out.append(ref)
    return out


def match_name(name: str, pattern: str = "ulp") -> bool:
    """Case-insensitive substring match on a document file name.
    `pattern` may be a comma-separated list ('ulp,stealer,logs');
    a hit matches ANY of the listed patterns."""
    low = (name or "").lower()
    parts = [p.strip().lower() for p in (pattern or "").split(",") if p.strip()]
    if not parts:
        return False
    return any(p in low for p in parts)


def is_excluded_chat(chat) -> bool:
    """Dialog-scan exclusion ("the bot must not search itself"):
    - 1:1 BOT chats are skipped by default (HUNT_EXCLUDE_BOTS=0 to keep
      them) — their DM files are usually the bot's own output;
    - ids in HUNT_EXCLUDE_CHATS (comma-separated) are always skipped.
    Direct scans (HUNT_EXTRA_CHATS /huntc) are unaffected — that is an
    explicit owner request.
    Handles both raw string types (fakes/tests) and pyrogram's
    ChatType enum (live clients, where chat.type is ChatType.BOT)."""
    if os.environ.get("HUNT_EXCLUDE_BOTS", "1") != "0":
        ctype = getattr(chat, "type", None)
        if ctype is not None:
            if isinstance(ctype, str):
                is_bot = ctype.lower() == "bot"
            else:
                is_bot = getattr(ctype, "name", None) == "BOT"
            if is_bot:
                return True
    ids = {s.strip() for s in
           os.environ.get("HUNT_EXCLUDE_CHATS", "").split(",") if s.strip()}
    return str(getattr(chat, "id", "")) in ids


def filter_min_size(hits: list[dict], min_mb: float) -> list[dict]:
    """Drop stub/placeholder files below min_mb (default 0.1 = 100 KB) —
    0-byte 'ULP' stubs are noise, not files worth archiving."""
    if min_mb <= 0:
        return list(hits)
    floor = min_mb * 1_048_576
    return [h for h in hits if h.get("size", 0) >= floor]


async def scan(client, pattern: str = "ulp",
               limit_chats: Optional[int] = None,
               limit_docs: Optional[int] = None,
               progress: Optional[Callable[[int, str], Awaitable[None]]] = None,
               doc_filter=None,
               batch: Optional[int] = None) -> list[dict]:
    """Scan the account's dialogs (newest-first, as Telegram returns them)
    for document files whose name matches `pattern`.

    Chats are searched in parallel batches (default 8; the user client runs
    with 64 workers), so a full 100-chat scan takes ~20-40 s instead of
    minutes. Hit order stays dialog-order (newest-first).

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
    cap_batch = batch if batch is not None else _cap_batch()
    cap_batch = max(1, cap_batch)

    dialogs = [d async for d in client.get_dialogs(limit=cap_chats)]
    dialogs = [d for d in dialogs if not is_excluded_chat(d.chat)]
    n = len(dialogs)

    async def _one(dlg) -> list[dict]:
        cid = dlg.chat.id
        title = _chat_title(dlg)
        out: list[dict] = []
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
                out.append({
                    "chat_id": cid,
                    "chat_title": title,
                    "msg_id": m.id,
                    "name": getattr(doc, "file_name", ""),
                    "size": int(getattr(doc, "file_size", 0) or 0),
                    "date_ts": date_ts,
                })
        except Exception as exc:
            logger.debug("hunt: chat %s (%s) skipped: %s", cid, title, exc)
        return out

    per_chat: list[Optional[list]] = [None] * n
    for start in range(0, n, cap_batch):
        group = dialogs[start:start + cap_batch]
        results = await asyncio.gather(*[_one(d) for d in group])
        per_chat[start:start + len(group)] = results
        done = start + len(group)
        if progress:
            await progress(done, _chat_title(dialogs[done - 1]))

    hits: list[dict] = []
    for res in per_chat:
        hits.extend(res or [])
    return hits


def _chat_title(dlg) -> str:
    chat = dlg.chat
    return (getattr(chat, "title", None)
            or getattr(chat, "username", None)
            or str(chat.id))


_C_LINK = re.compile(r"(?:https?://)?t\.me/c/(\d+)")


def resolve_chat_arg(ref: str) -> list[str]:
    """Turn an owner-typed chat reference into candidate peer refs,
    most-likely first:
      '4363569216'                  → ['-1004363569216', '4363569216']
      'https://t.me/c/4363569216'  → ['-1004363569216', '4363569216']
      '-1004363569216' / '@user'  → as-is
    (A positive 32-bit id that is really a channel resolves under its
    -100… form first; plain user/chat ids fall through to the raw form.)"""
    s = (ref or "").strip()
    if not s:
        return []
    m = _C_LINK.search(s)
    if m:
        cid = m.group(1)
        return [f"-100{cid}", cid]
    if re.fullmatch(r"\d+", s):
        return [f"-100{s}", s]
    return [s]


async def resolve_ref(client, ref: str):
    """Resolve an owner-typed ref (id / -100 id / @username / t.me/c link)
    to a pyrogram chat object via get_chat, trying candidates
    most-likely first. Raises RuntimeError if none resolve."""
    last_exc: Exception | None = None
    for cand in resolve_chat_arg(ref):
        try:
            return await client.get_chat(cand)
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"chat not found ({ref!r}): {last_exc}")


async def scan_chat(client, ref: str, pattern: str = "ulp",
                    limit_docs: Optional[int] = None,
                    doc_filter=None) -> list[dict]:
    """Scan ONE chat/channel directly (by id, -100 id, @username or
    t.me/c/<id> link) — bypasses the dialog list, so quiet channels the
    dialogs view has dropped are still reachable.

    Returns the same hit dicts as scan(). Raises RuntimeError if the
    chat cannot be resolved.
    """
    if doc_filter is None:
        from pyrogram import enums
        doc_filter = enums.MessagesFilter.DOCUMENT

    cap_docs = limit_docs if limit_docs is not None else _cap_docs()
    chat = await resolve_ref(client, ref)
    title = (getattr(chat, "title", None)
             or getattr(chat, "username", None)
             or str(chat.id))
    hits: list[dict] = []
    async for m in client.search_messages(chat.id, filter=doc_filter,
                                           limit=cap_docs):
        doc = getattr(m, "document", None)
        if doc is None:
            continue
        if not match_name(getattr(doc, "file_name", ""), pattern):
            continue
        d = m.date
        date_ts = d.timestamp() if hasattr(d, "timestamp") else d
        hits.append({
            "chat_id": chat.id,
            "chat_title": title,
            "msg_id": m.id,
            "name": getattr(doc, "file_name", ""),
            "size": int(getattr(doc, "file_size", 0) or 0),
            "date_ts": date_ts,
        })
    return hits


def origin_of(hit: dict) -> str:
    """Stable dedupe key for a hit: tg:<chat_id>:<msg_id>."""
    return f"tg:{hit['chat_id']}:{hit['msg_id']}"


def select_new_hits(hits: list[dict], known_origins: set,
                    max_files: Optional[int], max_mb: int,
                    min_mb: float = 0.0) -> list[dict]:
    """Pure selection for the auto-hunt: drop already-archived origins,
    skip files outside [min_mb, max_mb], dedupe same-name same-size
    reposts within the pass, cap the run. Order preserved.
    max_files=0/None → no cap (process everything new)."""
    out: list[dict] = []
    seen_ns: set = set()
    floor = min_mb * 1_048_576
    for h in hits:
        o = origin_of(h)
        if o in known_origins:
            continue
        size = h.get("size", 0)
        if size > max_mb * 1_048_576:
            logger.info("hunt: skip %s (%.0f MB > cap %d MB)",
                        h.get("name"), size / 1_048_576, max_mb)
            continue
        if size < floor:
            continue
        ns = (h.get("name", "").lower(), size)
        if ns in seen_ns:
            continue
        seen_ns.add(ns)
        out.append(h)
        if max_files and len(out) >= max_files:
            break
    return out


async def scan_extras(client, refs: list[str], pattern: str = "ulp",
                      limit_docs: Optional[int] = None,
                      doc_filter=None) -> list[dict]:
    """Scan each extra chat ref directly (see extra_chats()); a ref that
    cannot be resolved or searched is skipped, never aborts the run."""
    hits: list[dict] = []
    for ref in refs:
        try:
            hits.extend(await scan_chat(client, ref, pattern, limit_docs,
                                        doc_filter))
        except Exception as exc:
            logger.debug("hunt: extra chat %s skipped: %s", ref, exc)
    return hits


def merge_hits(*groups: list[dict]) -> list[dict]:
    """Concatenate hit groups, dropping duplicate origins, order kept."""
    out: list[dict] = []
    seen: set[str] = set()
    for g in groups:
        for h in g:
            o = origin_of(h)
            if o not in seen:
                seen.add(o)
                out.append(h)
    return out


async def scan_all(client, pattern: str = "ulp",
                   limit_chats: Optional[int] = None,
                   limit_docs: Optional[int] = None,
                   progress: Optional[Callable[[int, str], Awaitable[None]]] = None,
                   doc_filter=None,
                   batch: Optional[int] = None,
                   extras: Optional[list[str]] = None) -> list[dict]:
    """Dialog scan + extra-channel scan, deduped by origin. The full
    'hunt everything reachable' pass used by /hunt and the auto-hunt."""
    groups: list[list[dict]] = [
        await scan(client, pattern, limit_chats, limit_docs, progress,
                   doc_filter, batch)
    ]
    refs = extras if extras is not None else extra_chats()
    if refs:
        groups.append(await scan_extras(client, refs, pattern, limit_docs,
                                        doc_filter))
    return merge_hits(*groups)


async def _recent_hits(client, cid, title: str, msgs: int,
                       pattern: str) -> list[dict]:
    """Last-N-messages check for ONE chat id (get_chat_history + local
    filter — cheaper than a full document search; the lazy hourly mode)."""
    try:
        ms = await client.get_chat_history(cid, limit=msgs)
    except Exception as exc:
        logger.debug("hunt: recent chat %s (%s) skipped: %s", cid, title, exc)
        return []
    out: list[dict] = []
    for m in ms:
        doc = getattr(m, "document", None)
        if doc is None:
            continue
        if not match_name(getattr(doc, "file_name", ""), pattern):
            continue
        d = m.date
        date_ts = d.timestamp() if hasattr(d, "timestamp") else d
        out.append({
            "chat_id": cid,
            "chat_title": title,
            "msg_id": m.id,
            "name": getattr(doc, "file_name", ""),
            "size": int(getattr(doc, "file_size", 0) or 0),
            "date_ts": date_ts,
        })
    return out


async def _recent_hits_ref(client, ref: str, msgs: int, pattern: str):
    """Last-N-messages check for a pinned extra channel ref."""
    last_exc: Exception | None = None
    for cand in resolve_chat_arg(ref):
        try:
            chat = await client.get_chat(cand)
        except Exception as exc:
            last_exc = exc
            continue
        title = (getattr(chat, "title", None)
                 or getattr(chat, "username", None)
                 or str(chat.id))
        return await _recent_hits(client, chat.id, title, msgs, pattern)
    raise RuntimeError(f"chat not found ({ref!r}): {last_exc}")


async def scan_recent(client, limit_chats: Optional[int] = None,
                     limit_msgs: Optional[int] = None,
                     pattern: str = "ulp",
                     progress: Optional[Callable[[int, str], Awaitable[None]]] = None,
                     batch: Optional[int] = None,
                     extras: Optional[list[str]] = None) -> list[dict]:
    """The cheap 'lazy' pass: check only the LAST `limit_msgs` messages of
    each of the newest dialogs (plus pinned extras, default
    HUNT_AUTO_MSGS=30) instead of a full document search. Batches of
    `limit_chats` run in parallel; per-chat failures are isolated.

    Returns the same hit dicts as scan(). The hourly auto-hunt uses this,
    so an ULP file that was posted within the window gets archived
    automatically without the owner doing anything."""
    cap_chats = limit_chats if limit_chats is not None else _cap_chats()
    cap_msgs = limit_msgs if limit_msgs is not None else _cap_auto_msgs()
    cap_batch = max(1, batch if batch is not None else _cap_batch())

    dialogs = [d async for d in client.get_dialogs(limit=cap_chats)]
    dialogs = [d for d in dialogs if not is_excluded_chat(d.chat)]
    n = len(dialogs)

    async def _one(dlg) -> list[dict]:
        return await _recent_hits(client, dlg.chat.id, _chat_title(dlg),
                                  cap_msgs, pattern)

    per_chat: list[Optional[list]] = [None] * n
    for start in range(0, n, cap_batch):
        group = dialogs[start:start + cap_batch]
        results = await asyncio.gather(*[_one(d) for d in group])
        per_chat[start:start + len(group)] = results
        done = start + len(group)
        if progress:
            await progress(done, _chat_title(dialogs[done - 1]))

    hits: list[dict] = []
    for res in per_chat:
        hits.extend(res or [])

    refs = extras if extras is not None else extra_chats()
    for ref in refs:
        try:
            hits.extend(await _recent_hits_ref(client, ref, cap_msgs, pattern))
        except Exception as exc:
            logger.debug("hunt: recent extra %s skipped: %s", ref, exc)
    return merge_hits(hits)


def select_unchecked(dialogs, checked_ts: dict, limit: int) -> list:
    """Rotation picker: the `limit` dialogs checked least recently
    (never-checked first). `checked_ts` = {chat_id: epoch}; a missing
    key means never checked. Dialog order (newest-first) breaks ties,
    so two never-checked chats keep their recency order."""
    def key(dlg):
        return float(checked_ts.get(dlg.chat.id, 0.0))
    return sorted(dialogs, key=key)[:max(0, limit)]


def msg_window(since_ts: float, cap: int, seed: int) -> int:
    """Message-window picker for the auto-hunt: a NEVER-checked chat gets
    the bigger seed window (HUNT_AUTO_SEED_MSGS, default 200) so backlog
    files are caught once; already-checked chats get the cheap
    incremental cap (HUNT_AUTO_MSGS, default 30)."""
    return cap if since_ts else max(cap, seed)


def next_window(win: int, msgs_fetched: int, since_ts: float,
                cap: int, seed: int) -> int:
    """Adaptive per-chat window for the auto-hunt: if an incremental pass's
    window returned at least `win` messages (busy chat), double the window
    for the next pass so no ULP falls out of the window; otherwise reset to
    the cheap cap. The seed is the hard ceiling; first-ever checks (since=0)
    already receive the seed."""
    if since_ts and msgs_fetched >= win:
        return min(win * 2, seed)
    return cap if since_ts else max(cap, seed)


def _msg_date_ts(m):
    d = m.date
    return d.timestamp() if hasattr(d, "timestamp") else d


async def scan_since(client, cid, title: str, since_ts: float,
                     limit_msgs: int, pattern: str = "ulp",
                     count_box: Optional[list[int]] = None) -> list[dict]:
    """Last-N-messages check for ONE known chat id, but only messages
    POSTED AFTER `since_ts` (0 = all N). The incremental pass: a quiet
    chat costs the same as before, a busy one never re-reads old
    messages. Same hit dicts as scan()."""
    try:
        ms = await client.get_chat_history(cid, limit=limit_msgs)
    except Exception as exc:
        logger.debug("hunt: since chat %s (%s) skipped: %s", cid, title, exc)
        return []
    out: list[dict] = []
    for m in ms:
        ts = _msg_date_ts(m)
        if since_ts and ts <= since_ts:
            continue
        doc = getattr(m, "document", None)
        if doc is None:
            continue
        if not match_name(getattr(doc, "file_name", ""), pattern):
            continue
        out.append({
            "chat_id": cid,
            "chat_title": title,
            "msg_id": m.id,
            "name": getattr(doc, "file_name", ""),
            "size": int(getattr(doc, "file_size", 0) or 0),
            "date_ts": ts,
        })
    if count_box is not None:
        count_box[0] = len(ms)
    return out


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
    # origin tag: parallel fetches of same-named files never collide
    tag = f"{hit.get('chat_id')}x{hit.get('msg_id')}"
    dest = os.path.join(dest_dir, f"{ts}_{base}_{tag}")
    i = 1
    while os.path.exists(dest):
        dest = os.path.join(dest_dir, f"{ts}_{base}_{tag}-{i}")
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
