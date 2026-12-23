"""
Direct link downloader — no hosting services, just plain HTTP/HTTPS URLs.

Supports parallel multi-part downloads for servers that advertise
Accept-Ranges: bytes. Falls back to single-stream for servers that don't,
or when a server advertises range support but fails to honour it at runtime.

Parallel mode writes each chunk directly into the pre-allocated output file
at the correct offset (sparse file, 1× peak disk usage — no temp files).

Crash-resume: each parallel download writes a small JSON state file into a
persistent registry (DL_STATE_DIR, outside /tmp) recording per-chunk byte
positions.  On a bot restart — including after a host reboot that wiped /tmp —
the state file is still present and _parallel_download resumes from exactly
where each worker left off.  Call find_orphaned_states() at startup to
discover pending downloads.
"""

import aiohttp
import asyncio
import hashlib
import json
import logging
import os
import re
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

CHUNK_SIZE = 4 * 1024 * 1024                             # 4 MB — balances progress granularity and speed
TIMEOUT    = aiohttp.ClientTimeout(total=None, connect=30, sock_read=300)  # 5 min read idle

DOWNLOAD_WORKERS  = int(os.environ.get("DOWNLOAD_WORKERS", 8))
DOWNLOAD_RETRIES  = int(os.environ.get("DOWNLOAD_RETRIES", 3))

_MB = 1024 * 1024

def _effective_workers(total_bytes: int) -> int:
    """
    Scale worker count to file size so small files don't waste connections.

    Thresholds:
      < 5 MB  → 1 worker  (single-stream is plenty; no benefit from splitting)
      < 50 MB → 4 workers (moderate parallelism)
      else    → DOWNLOAD_WORKERS (full configured parallelism)

    DOWNLOAD_WORKERS always acts as a cap so operators can throttle via env.
    """
    if total_bytes < 5 * _MB:
        workers = 1
    elif total_bytes < 50 * _MB:
        workers = 4
    else:
        workers = DOWNLOAD_WORKERS
    return min(workers, DOWNLOAD_WORKERS)

_CONNECTOR_KWARGS = dict(
    ssl=False,
    limit=0,
    ttl_dns_cache=300,
    keepalive_timeout=60,
    enable_cleanup_closed=True,
)

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept-Encoding": "identity",  # disable compression → raw bytes, faster for binaries
}

_MAX_RETRIES   = 5
_RETRY_DELAY   = 3.0    # seconds between retries on connection errors
_5XX_BACKOFF   = 10.0   # seconds between retries on 5xx (CDN overload)

# ── State-file helpers ─────────────────────────────────────────────────────────

_STATE_PREFIX        = "__dl_state_"
_STATE_FLUSH_INTERVAL = 5.0   # seconds between reporter→state-file flushes

# Persistent registry directory: survives /tmp cleanup and host reboots.
# Override via DL_STATE_DIR env var; defaults to a sibling of this file.
DL_STATE_DIR = os.environ.get(
    "DL_STATE_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dl_state"),
)


def _state_path(fpath: str) -> str:
    """Return the persistent registry path for a given output file path.

    Uses a short SHA-1 prefix of the full fpath as a disambiguator so that
    two files with the same basename in different directories never collide.
    """
    key = hashlib.sha1(fpath.encode()).hexdigest()[:12]
    return os.path.join(DL_STATE_DIR, f"{_STATE_PREFIX}{key}_{os.path.basename(fpath)}.json")


def _write_state(
    path: str,
    url: str,
    fpath: str,
    total: int,
    ranges: list,
    chunk_positions: list,
    user_id: int | None = None,
    chat_id: int | None = None,
) -> None:
    """
    Atomically write a download state file into the persistent registry.

    chunk_positions[i] is the absolute file offset that worker i has reached
    so far (i.e. start_of_range_i + bytes_written_by_worker_i).  On resume
    each worker seeks to chunk_positions[i] and continues from there.

    user_id / chat_id, when provided, are stored so the bot can notify the
    user on startup if the download was interrupted.
    """
    state = {
        "url": url,
        "fpath": fpath,
        "total": total,
        "ranges": [list(r) for r in ranges],
        "chunk_positions": list(chunk_positions),
    }
    if user_id is not None:
        state["user_id"] = user_id
    if chat_id is not None:
        state["chat_id"] = chat_id
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except Exception as exc:
        logger.warning("Could not write download state file %s: %s", path, exc)


def _delete_state(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def find_orphaned_states(dirs: list = ()) -> list:
    """
    Scan the persistent DL_STATE_DIR registry for leftover parallel-download
    state files and return a list of state dicts (each containing 'url',
    'fpath', 'total', 'ranges', 'chunk_positions', and '_state_path').

    The *dirs* parameter is accepted for backward compatibility but ignored;
    the registry is always DL_STATE_DIR (set at module load time or via the
    DL_STATE_DIR env var).

    Useful at bot startup to discover downloads that were interrupted by a
    crash or restart — including after a host reboot that wiped /tmp.
    """
    states = []
    if not os.path.isdir(DL_STATE_DIR):
        return states
    try:
        entries = os.listdir(DL_STATE_DIR)
    except OSError as exc:
        logger.warning("Could not list DL_STATE_DIR %s: %s", DL_STATE_DIR, exc)
        return states
    for fname in entries:
        if not (fname.startswith(_STATE_PREFIX) and fname.endswith(".json")):
            continue
        full = os.path.join(DL_STATE_DIR, fname)
        try:
            with open(full) as f:
                state = json.load(f)
            if {"url", "fpath", "total", "ranges", "chunk_positions"} <= state.keys():
                state["_state_path"] = full
                states.append(state)
        except Exception as exc:
            logger.warning("Skipping unreadable state file %s: %s", full, exc)
    return states


# ── Core helpers ───────────────────────────────────────────────────────────────

class _RangeNotHonored(Exception):
    """
    Raised when a server returns a non-206 response (or mismatched
    Content-Range) to a ranged request, signalling that parallel mode
    should be abandoned and single-stream used instead.
    """


def _filename_from(url: str, headers: dict) -> str:
    cd = headers.get("Content-Disposition", "")
    # RFC 5987 / quoted form
    m = re.search(r'filename\*?="([^"]+)"', cd)
    if m:
        return m.group(1).strip()
    # Unquoted (no spaces): filename=somefile.txt
    m = re.search(r'filename\*?=([^\s;,\n"\']+)', cd)
    if m:
        return m.group(1).strip()
    path = urlparse(url).path.rstrip("/")
    name = path.split("/")[-1]
    if name and "." in name:
        return name
    return "download.bin"


async def _probe(session: aiohttp.ClientSession, url: str):
    """
    Return (total_bytes, fname, supports_ranges).
    Tries HEAD first; falls back to GET with Range: bytes=0-0.
    supports_ranges is True only when the server confirms 206 + Content-Range.
    """
    try:
        async with session.head(url, timeout=TIMEOUT, allow_redirects=True) as resp:
            if resp.status < 400:
                total   = int(resp.headers.get("Content-Length", 0))
                ranges  = resp.headers.get("Accept-Ranges", "none").lower() == "bytes"
                fname   = _filename_from(url, resp.headers)
                if total > 0:
                    return total, fname, ranges
    except Exception:
        pass

    # Fallback: tiny range request — the only definitive proof of range support
    hdrs = {**_HEADERS, "Range": "bytes=0-0"}
    async with session.get(url, headers=hdrs, timeout=TIMEOUT, allow_redirects=True) as resp:
        resp.raise_for_status()
        total  = 0
        ranges = False
        if resp.status == 206:
            cr = resp.headers.get("Content-Range", "")
            m  = re.search(r"bytes\s+0-0/(\d+)", cr)
            if m:
                total  = int(m.group(1))
                ranges = True
        else:
            total = int(resp.headers.get("Content-Length", 0))
        fname = _filename_from(url, resp.headers)
        return total, fname, ranges


async def _download_chunk(
    session: aiohttp.ClientSession,
    url: str,
    start: int,
    end: int,
    fpath: str,            # write directly into the pre-allocated output file
    progress: list,        # progress[chunk_index] = bytes written so far (including resume_bytes)
    chunk_index: int,
    retries: int,
    worker_status: list,   # worker_status[chunk_index] = "active" | "retrying" | "done"
    resume_bytes: int = 0,
) -> None:
    """
    Download bytes [start, end] inclusive, writing directly into fpath at the
    correct offset.  fpath must already exist (pre-allocated by _parallel_download).

    Uses its own file descriptor (each worker opens fpath independently), so
    there is no cross-worker seek/write conflict even though they share the file.

    resume_bytes: bytes already received for this chunk from a previous
    interrupted run.  current_pos starts at start + resume_bytes so only the
    missing tail of the range is fetched.  Pass 0 (default) for a fresh chunk.

    On network/timeout errors resumes from current_pos (no restart from zero)
    and retries up to `retries` times with exponential back-off (2s, 4s, 8s).

    Updates progress[chunk_index] (bytes written since this call started) and
    worker_status[chunk_index] ("active" while downloading, "retrying" during
    back-off sleep, "done" on success).
    """
    worker_status[chunk_index] = "active"
    current_pos = start + resume_bytes

    # Chunk already fully present on disk — nothing to fetch
    if current_pos > end:
        worker_status[chunk_index] = "done"
        return

    for attempt in range(retries + 1):
        if attempt > 0:
            worker_status[chunk_index] = "retrying"
            backoff = 2 ** attempt      # 2s, 4s, 8s …
            await asyncio.sleep(backoff)
            worker_status[chunk_index] = "active"

        try:
            req_start = current_pos
            req_end   = end
            hdrs = {**_HEADERS, "Range": f"bytes={req_start}-{req_end}"}
            async with session.get(
                url, headers=hdrs, timeout=TIMEOUT, allow_redirects=True
            ) as resp:
                # ── Validate range semantics ───────────────────────────────
                if resp.status != 206:
                    raise _RangeNotHonored(
                        f"Expected 206 for chunk {chunk_index}, got {resp.status}"
                    )

                cr = resp.headers.get("Content-Range", "")
                m  = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", cr)
                if not m:
                    raise _RangeNotHonored(
                        f"Missing or malformed Content-Range for chunk {chunk_index}: {cr!r}"
                    )
                cr_start, cr_end = int(m.group(1)), int(m.group(2))
                if cr_start != req_start or cr_end != req_end:
                    raise _RangeNotHonored(
                        f"Content-Range mismatch for chunk {chunk_index}: "
                        f"requested {req_start}-{req_end}, got {cr_start}-{cr_end}"
                    )

                # ── Write directly into fpath at the correct offset ────────
                with open(fpath, "r+b") as f:
                    f.seek(current_pos)
                    async for data in resp.content.iter_chunked(CHUNK_SIZE):
                        f.write(data)
                        current_pos           += len(data)
                        progress[chunk_index] += len(data)

            worker_status[chunk_index] = "done"
            return  # success

        except asyncio.CancelledError:
            raise
        except _RangeNotHonored:
            raise   # propagate immediately; do not retry
        except Exception:
            if attempt == retries:
                raise
            # next iteration will resume from current_pos


async def _parallel_download(
    session: aiohttp.ClientSession,
    url: str,
    total: int,
    fpath: str,
    workers: int,
    retries: int,
    progress_cb,
    user_id: int | None = None,
    chat_id: int | None = None,
) -> None:
    """
    Split total bytes into `workers` ranges and download them in parallel,
    writing each range directly into fpath at the correct offset.

    Pre-allocates fpath as a sparse file (no physical disk space until written),
    so peak disk usage is 1× the file size — not 2× as with chunk-then-assemble.

    If a state file already exists for this fpath (left by a previous run that
    was interrupted), the existing partial file is reused and only the missing
    bytes are downloaded — giving transparent crash-resume with no wasted I/O.

    Raises _RangeNotHonored if any chunk finds the server doesn't honour ranges.
    """
    sf_path  = _state_path(fpath)

    # ── Try to restore from a previous interrupted download ───────────────
    resume_bytes_list = None
    saved_state       = None
    if os.path.exists(sf_path):
        try:
            with open(sf_path) as f:
                saved = json.load(f)
            if (
                saved.get("url") == url
                and saved.get("fpath") == fpath
                and saved.get("total") == total
                and saved.get("ranges")
                and saved.get("chunk_positions")
                and os.path.exists(fpath)
            ):
                saved_state = saved
        except Exception as exc:
            logger.warning("Ignoring unreadable state file %s: %s", sf_path, exc)

    if saved_state:
        ranges            = [tuple(r) for r in saved_state["ranges"]]
        chunk_positions   = list(saved_state["chunk_positions"])
        actual_workers    = len(ranges)
        # resume_bytes[i] = how many bytes worker i already wrote
        resume_bytes_list = [
            chunk_positions[i] - ranges[i][0]
            for i in range(actual_workers)
        ]
        already = sum(resume_bytes_list)
        logger.info(
            "Resuming parallel download of %s — %d/%d bytes already on disk",
            os.path.basename(fpath), already, total,
        )
        # fpath already exists from the previous run; do not re-truncate
    else:
        # Fresh download — compute chunk layout and pre-allocate output file
        chunk_size = (total + workers - 1) // workers
        ranges: list = []
        for i in range(workers):
            s = i * chunk_size
            e = min(s + chunk_size - 1, total - 1)
            if s > total - 1:
                break
            ranges.append((s, e))

        actual_workers    = len(ranges)
        resume_bytes_list = [0] * actual_workers
        chunk_positions   = [ranges[i][0] for i in range(actual_workers)]

        # Pre-allocate fpath as a sparse file — workers write directly into it
        with open(fpath, "wb") as f:
            f.truncate(total)

    # progress[i] starts at already-written bytes so the progress bar is accurate
    progress      = list(resume_bytes_list)
    worker_status = ["active"] * actual_workers   # "active" | "retrying" | "slow" | "done"

    # ── Persist state so a restart can resume ─────────────────────────────
    _write_state(sf_path, url, fpath, total, ranges, chunk_positions,
                 user_id=user_id, chat_id=chat_id)

    async def _report_progress():
        import time as _t
        prev_progress      = [0] * actual_workers
        prev_time          = _t.monotonic()
        last_state_flush   = prev_time
        chunk_sizes        = [ranges[i][1] - ranges[i][0] + 1 for i in range(actual_workers)]
        while True:
            if progress_cb:
                now = _t.monotonic()
                dt  = max(now - prev_time, 0.001)
                speeds = [
                    (progress[i] - prev_progress[i]) / dt
                    for i in range(actual_workers)
                ]
                prev_progress = list(progress)
                prev_time     = now

                # ── Slow-worker detection ──────────────────────────────────
                non_done_fracs = [
                    progress[i] / chunk_sizes[i]
                    for i in range(actual_workers)
                    if worker_status[i] != "done" and chunk_sizes[i] > 0
                ]
                if non_done_fracs:
                    avg_frac = sum(non_done_fracs) / len(non_done_fracs)
                    if avg_frac > 0.05:
                        for i in range(actual_workers):
                            if worker_status[i] in ("active", "slow"):
                                frac = (
                                    progress[i] / chunk_sizes[i]
                                    if chunk_sizes[i] > 0 else 0
                                )
                                if frac < 0.5 * avg_frac:
                                    worker_status[i] = "slow"
                                else:
                                    worker_status[i] = "active"

                await progress_cb(sum(progress), total, speeds, list(worker_status))

            # ── Periodically flush chunk positions to state file ───────────
            now = _t.monotonic()
            if now - last_state_flush >= _STATE_FLUSH_INTERVAL:
                positions = [ranges[i][0] + progress[i] for i in range(actual_workers)]
                _write_state(sf_path, url, fpath, total, ranges, positions,
                             user_id=user_id, chat_id=chat_id)
                last_state_flush = now

            await asyncio.sleep(0.5)

    reporter = asyncio.create_task(_report_progress())
    tasks    = [
        asyncio.create_task(
            _download_chunk(
                session, url,
                start, end,
                fpath,          # write directly into the output file
                progress, i,
                retries,
                worker_status,
                resume_bytes=resume_bytes_list[i],
            )
        )
        for i, (start, end) in enumerate(ranges)
    ]

    try:
        await asyncio.gather(*tasks)
    except _RangeNotHonored:
        # Cancel remaining tasks, clean up state + partial file, re-raise for fallback
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        _delete_state(sf_path)
        try:
            os.remove(fpath)
        except OSError:
            pass
        raise
    except asyncio.CancelledError:
        # Explicit user cancel — cancel workers and remove the registry entry so
        # the download does not reappear as a resumable orphan on next startup.
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        _delete_state(sf_path)
        raise
    except Exception:
        # Network/server error — cancel remaining tasks but keep the state file
        # and partial fpath so a subsequent retry can resume.
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        reporter.cancel()
        try:
            await reporter
        except asyncio.CancelledError:
            pass

    # State file is no longer needed — download complete
    _delete_state(sf_path)

    # Final accurate progress tick
    if progress_cb:
        await progress_cb(total, total, [0.0] * actual_workers, ["done"] * actual_workers)


async def _single_stream_download(
    session: aiohttp.ClientSession,
    url: str,
    fpath: str,
    progress_cb,
) -> None:
    """Original single-stream path for servers without Range support."""
    async with session.get(url, timeout=TIMEOUT, allow_redirects=True) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("Content-Length", 0))
        done  = 0
        with open(fpath, "wb", buffering=8 * 1024 * 1024) as f:
            async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                f.write(chunk)
                done += len(chunk)
                if progress_cb:
                    await progress_cb(done, total)


def _mode_label(workers: int, parallel: bool) -> str:
    """
    Return a short human-readable label for the chosen download mode.

    Examples:
      "single-stream"          — 1 worker (small file or no range support)
      "4 workers (parallel)"   — moderate parallelism
      "8 workers (parallel)"   — full configured parallelism
    """
    if not parallel or workers <= 1:
        return "single-stream"
    return f"{workers} workers (parallel)"


async def download(
    url: str,
    dest_dir: str,
    progress_cb=None,
    mode_cb=None,
    user_id: int | None = None,
    chat_id: int | None = None,
) -> str:
    """
    Download file from a direct HTTP/HTTPS URL into dest_dir.
    Retries up to _MAX_RETRIES times on 5xx / connection errors.
    progress_cb(downloaded_bytes, total_bytes) called periodically.
    mode_cb(label: str) called once, as soon as the download mode is chosen,
      so the caller can surface it to the user (e.g. update a Telegram message).
    Returns local file path.

    user_id / chat_id are stored in the crash-resume state file so the bot
    can notify the user on restart if the download is interrupted mid-way.

    Uses parallel multi-part download (DOWNLOAD_WORKERS chunks) when the
    server supports Range requests and Content-Length is known.
    Falls back to single-stream if:
    - the server does not advertise Accept-Ranges: bytes, or
    - DOWNLOAD_WORKERS is 1, or
    - the server advertises range support but fails to honour it at runtime
      (e.g. returns 200 instead of 206, or sends wrong Content-Range).

    If a previous parallel download of the same file was interrupted (e.g. by
    a bot restart), the existing partial file is automatically reused so only
    the missing bytes are fetched.
    """
    url = url.strip()
    last_exc: Exception | None = None

    for attempt in range(1, _MAX_RETRIES + 1):
        if attempt > 1:
            logger.info("Download retry %d/%d for %s", attempt, _MAX_RETRIES, url)
            await asyncio.sleep(_RETRY_DELAY)

        os.makedirs(dest_dir, exist_ok=True)   # re-create if OS cleaned up /tmp
        connector = aiohttp.TCPConnector(**_CONNECTOR_KWARGS)
        try:
            async with aiohttp.ClientSession(
                connector=connector,
                headers=_HEADERS,
                read_bufsize=4 * 1024 * 1024,
            ) as session:
                total, fname, supports_ranges = await _probe(session, url)
                fpath = os.path.join(dest_dir, fname)

                workers = _effective_workers(total)
                use_parallel = supports_ranges and total > 0 and workers > 1
                label = _mode_label(workers, use_parallel)
                logger.info(
                    "File size %.1f MB → mode: %s (cap: %d)",
                    total / _MB if total else 0, label, DOWNLOAD_WORKERS,
                )
                if mode_cb:
                    try:
                        await mode_cb(label)
                    except Exception:
                        pass

                if use_parallel:
                    try:
                        await _parallel_download(
                            session, url, total, fpath,
                            workers=workers,
                            retries=DOWNLOAD_RETRIES,
                            progress_cb=progress_cb,
                            user_id=user_id,
                            chat_id=chat_id,
                        )
                        return fpath
                    except _RangeNotHonored as exc:
                        logger.warning(
                            "Server did not honour Range requests (%s); "
                            "falling back to single-stream download.",
                            exc,
                        )
                        # Remove partial destination file if written during failed parallel attempt
                        try:
                            os.remove(fpath)
                        except OSError:
                            pass

                await _single_stream_download(session, url, fpath, progress_cb)

                return fpath

        except aiohttp.ClientResponseError as e:
            if e.status < 500:
                raise   # 4xx — don't retry
            last_exc = e
            logger.warning("Download HTTP %d on attempt %d, retrying in %.0fs: %s", e.status, attempt, _5XX_BACKOFF, url)
            if attempt >= _MAX_RETRIES:
                raise
            await asyncio.sleep(_5XX_BACKOFF)
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as e:
            last_exc = e
            logger.warning("Download connection error on attempt %d: %s", attempt, e)
        except Exception as e:
            last_exc = e
            logger.warning("Download error on attempt %d: %s", attempt, e)
            if attempt >= _MAX_RETRIES:
                raise

    raise last_exc or RuntimeError(f"Download failed after {_MAX_RETRIES} retries")
