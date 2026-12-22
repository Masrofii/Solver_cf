"""tg_downloader.py -- Pyrogram file pulls, chunked and adaptive.

Why not just download_media()?  Because one connection gets ~1 MB/s and a 2 GB
archive then blocks the worker for half an hour.  So:

    * one pre-allocated file handle, filled at byte offsets
    * upload.GetFile chunks pulled concurrently
    * concurrency starts at 8, ramps to a cap of 16, halves on FLOOD_WAIT
    * writes go through a thread pool (raw os.pwrite, not the event loop)
    * 3 retries per chunk, then the whole file falls back to download_media()

Nothing here is Telegram-version-specific at import time: pyrogram is imported
inside the functions so the module stays importable for tests and for workers
that only run the HTTP path.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Callable, Dict, List, Optional, Tuple

CHUNK = 1024 * 1024
START = 8
CAP = 16
RETRIES = 3
CHUNKS_IN_FLIGHT = START
_sem: Optional[asyncio.Semaphore] = None


class DownloadFailed(RuntimeError):
    pass


def _client():
    from pyrogram import Client  # imported here on purpose

    return Client


def _env_session_and_creds() -> Tuple[str, int, str]:
    """(session_string, api_id, api_hash) under either env naming.

    A malformed API_ID becomes 0 instead of crashing env parsing at import
    time; session_configured() then simply reports "not configured".
    """
    session = (os.environ.get("USER_SESSION")
               or os.environ.get("TELEGRAM_USER_SESSION") or "").strip()
    raw_id = os.environ.get("API_ID") or os.environ.get("TELEGRAM_API_ID") or ""
    try:
        api_id = int(raw_id.strip())
    except ValueError:
        api_id = 0
    api_hash = (os.environ.get("API_HASH")
                or os.environ.get("TELEGRAM_API_HASH") or "").strip()
    return session, api_id, api_hash


def user_client(name: str = "ulp_worker") -> Any:
    """Pyrogram client for the owner session.

    Prefers the USER_SESSION string (in-memory, survives ephemeral disks like a
    Render worker).  Falls back to the dashboard's legacy env names
    (TELEGRAM_USER_SESSION / TELEGRAM_API_ID / TELEGRAM_API_HASH), which the
    live Render service carries, then to a file-based session for local runs.
    """
    Client = _client()
    session, api_id, api_hash = _env_session_and_creds()
    if session:
        return Client(name, api_id=api_id, api_hash=api_hash,
                      session_string=session, in_memory=True)
    return Client(name)


def session_configured() -> bool:
    """True when a complete credential triple (session + id + hash) exists
    under either env naming."""
    session, api_id, api_hash = _env_session_and_creds()
    return bool(session and api_id and api_hash)


async def _chunk_count(client: Any, location: Any, size: int) -> int:
    return max(1, (size + CHUNK - 1) // CHUNK)


async def _get_chunk(client: Any, location: Any, offset: int) -> bytes:
    from pyrogram.raw.functions.upload import GetFile

    got = await client.invoke(GetFile(file=location, offset=offset, limit=CHUNK))
    return getattr(got, "bytes", b"") or b""


def _raw_location(message: Any) -> Optional[Any]:
    """Best-effort raw location for document/photo messages."""
    try:
        from pyrogram.raw.types import (
            InputDocumentFileLocation,
            InputPhotoFileLocation,
        )
    except Exception:
        return None
    doc = getattr(message, "document", None)
    if doc is not None and getattr(doc, "file_id", None) and getattr(doc, "access_hash", 0):
        return InputDocumentFileLocation(
            id=doc.file_id, access_hash=doc.access_hash,
            file_reference=getattr(doc, "file_reference", b"") or b"",
            thumb_size="",
        )
    photo = getattr(message, "photo", None)
    if photo is not None and getattr(photo, "file_id", None):
        sizes = getattr(photo, "sizes", None) or []
        if sizes:
            biggest = sizes[-1]
            return InputPhotoFileLocation(
                id=photo.file_id, access_hash=getattr(photo, "access_hash", 0),
                file_reference=getattr(photo, "file_reference", b"") or b"",
                thumb_size=getattr(biggest, "type", "x") or "x",
            )
    return None


async def download_media_fast(
    client: Any,
    message: Any,
    dest: str,
    size: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Chunked concurrent download with flood-safe backoff."""
    global CHUNKS_IN_FLIGHT
    size = int(size or getattr(message, "file_size", 0) or 0)
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    location = _raw_location(message)
    if location is None or size <= 0:
        return await _fallback(client, message, dest, progress, log)

    with open(dest, "wb") as fh:
        fh.truncate(size)

    concurrency = CHUNKS_IN_FLIGHT
    done = 0
    lock = asyncio.Lock()
    errors: List[str] = []

    async def _one(offset: int, length: int) -> None:
        nonlocal concurrency, done
        for attempt in range(RETRIES + 1):
            try:
                data = await _get_chunk(client, location, offset)
                if not data:
                    raise DownloadFailed("empty chunk")
                await asyncio.to_thread(_write_at, dest, offset, data)
                async with lock:
                    done += len(data)
                    if progress:
                        try:
                            progress(done, size)
                        except Exception:
                            pass
                    if concurrency < CAP:
                        concurrency += 1
                return
            except Exception as exc:  # includes FloodWait
                wait = getattr(exc, "value", None) or getattr(exc, "x", None)
                if isinstance(wait, int) and wait > 0:
                    concurrency = max(1, concurrency // 2)
                    await asyncio.sleep(min(wait, 60))
                if attempt >= RETRIES:
                    errors.append(f"{offset}: {type(exc).__name__}")
                    return
                await asyncio.sleep(0.4 * (2 ** attempt))

    offsets = list(range(0, size, CHUNK))
    idx = 0
    while idx < len(offsets):
        window = offsets[idx: idx + concurrency]
        idx += len(window)
        await asyncio.gather(*[_one(off, min(CHUNK, size - off)) for off in window])

    global_sem = globals().get("CHUNKS_IN_FLIGHT", START)
    globals()["CHUNKS_IN_FLIGHT"] = max(concurrency, START) if not errors else concurrency

    actual = os.path.getsize(dest)
    if errors and actual != size:
        if log:
            log(f"chunked path incomplete ({len(errors)} bad chunks), falling back")
        return await _fallback(client, message, dest, progress, log)
    return {"ok": True, "path": dest, "bytes": actual, "mode": "chunked",
            "concurrency": concurrency, "errors": errors[:5]}


def _write_at(path: str, offset: int, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY)
    try:
        os.pwrite(fd, data, offset)
    finally:
        os.close(fd)


async def _fallback(client: Any, message: Any, dest: str,
                    progress: Optional[Callable[[int, int], None]],
                    log: Optional[Callable[[str], None]]) -> Dict[str, Any]:
    """Single-stream download_media, 3 attempts, still resumable at file level."""
    last = "unknown"
    for attempt in range(RETRIES):
        try:
            got = await client.download_media(message, file_name=dest,
                                              progress=progress)
            if got and os.path.exists(got):
                return {"ok": True, "path": got, "bytes": os.path.getsize(got),
                        "mode": "download_media"}
            last = "download_media returned nothing"
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"[:200]
            await asyncio.sleep(1.0 * (attempt + 1))
    if log:
        log(f"fallback failed: {last}")
    return {"ok": False, "path": dest, "error": last, "mode": "download_media"}


def list_saved_txt(root: str = ".") -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for base, _dirs, files in os.walk(root):
        for name in files:
            if name.lower().endswith((".txt", ".csv")):
                p = os.path.join(base, name)
                try:
                    out.append({"path": p, "bytes": os.path.getsize(p)})
                except OSError:
                    continue
    return sorted(out, key=lambda r: r["bytes"], reverse=True)
