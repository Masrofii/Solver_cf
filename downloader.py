"""downloader.py -- HTTP(S) link pool: 8 workers, 3 retries, resumable.

State lives next to the partial file:

    <dest>.part      bytes already on disk
    <dest>.state     {"url","etag","total","downloaded"}

Resume sends `Range: bytes=<n>-` and `If-Range: <etag>`.  A 200 means the server
ignored the range -> restart the file from zero.  A 206 means it honoured it.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

CHUNK = 1 << 16
WORKERS = int(os.environ.get("DOWNLOAD_WORKERS", "8"))
RETRIES = int(os.environ.get("DOWNLOAD_RETRIES", "3"))
TIMEOUT = 60.0
STATE_DIR = os.environ.get("DOWNLOAD_STATE_DIR", "./.dl-state")
UA = "ulp-bot/1.0"


class DownloadError(RuntimeError):
    pass


def _state_path(dest: str) -> str:
    return dest + ".state"


def load_state(dest: str) -> Dict[str, Any]:
    try:
        with open(_state_path(dest), "r", encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def save_state(dest: str, state: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(_state_path(dest))), exist_ok=True)
    tmp = _state_path(dest) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, _state_path(dest))


def fetch(url: str, dest: str, retries: int = RETRIES, timeout: float = TIMEOUT,
          progress: Optional[Any] = None) -> Dict[str, Any]:
    """Download `url` to `dest`, resuming when possible.  Returns a small report."""
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    part = dest + ".part"
    state = load_state(dest)
    attempt = 0
    last_error = "unknown"

    while attempt <= retries:
        attempt += 1
        have = os.path.getsize(part) if os.path.exists(part) else 0
        headers = {"User-Agent": UA}
        if have and state.get("url") == url:
            headers["Range"] = f"bytes={have}-"
            if state.get("etag"):
                headers["If-Range"] = state["etag"]
        else:
            have = 0
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                if have and resp.status == 200:
                    have = 0          # server ignored the range -- start over
                mode = "ab" if have else "wb"
                total = int(resp.headers.get("Content-Length") or 0) + have
                done = have
                with open(part, mode) as fh:
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                        done += len(chunk)
                        if progress is not None:
                            try:
                                progress(done, total)
                            except Exception:
                                pass
                state = {"url": url, "etag": resp.headers.get("ETag"),
                         "total": total, "downloaded": done}
                save_state(dest, state)
                if total and done < total:
                    raise DownloadError("short read")
            os.replace(part, dest)
            return {"ok": True, "path": dest, "bytes": done, "attempts": attempt}
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"[:200]
            if attempt > retries:
                break
            time.sleep(min(8.0, 0.5 * (2 ** attempt)) + random.random() * 0.3)
    return {"ok": False, "path": dest, "error": last_error, "attempts": attempt}


def fetch_many(urls: List[str], out_dir: str = "./downloads", workers: int = WORKERS,
               retries: int = RETRIES) -> List[Dict[str, Any]]:
    os.makedirs(out_dir, exist_ok=True)
    results: List[Optional[Dict[str, Any]]] = [None] * len(urls)

    def _one(i: int, url: str) -> None:
        name = os.path.basename(urllib.parse.urlparse(url).path) or f"file_{i}"
        name = "".join(c for c in name if c.isalnum() or c in "._-")[:120] or f"file_{i}"
        dest = os.path.join(out_dir, f"{i:04d}_{name}")
        results[i] = fetch(url, dest, retries=retries)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(lambda a: _one(*a), list(enumerate(urls))))
    return [r for r in results if r]


def cleanup(dest: str) -> None:
    for suffix in (".part", ".state"):
        try:
            os.remove(dest + suffix)
        except OSError:
            pass
