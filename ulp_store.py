"""
ULP storage — archive users' source ULP files to the durable /data disk as soon
as a download completes, so they survive temp-dir cleanup and redeploys.

Root resolution (same pattern as smartdb.db_path):
  env ULP_STORE_PATH, else <dirname(smartdb.db_path())>/ulp_store
  → /data/ulp_store on Render (KEYS_DB_PATH=/data/keys.db),
    data/ulp_store locally.

Caps (env, both optional):
  ULP_STORE_MAX_MB        per-file cap   (default 4096 MB = 4 GB)
  ULP_STORE_TOTAL_MAX_MB  total cap      (default 102400 MB = 100 GB)
When the total cap is exceeded, the OLDEST archived files are evicted first
(FIFO) until back under the cap.

Owner retrieval: /dumps lists the index, /getdump <id> sends a file (≤20 MB)
or prints its on-disk path for shell/SSH retrieval.
"""

import os
import re
import shutil
import time

import smartdb

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")

_FREE_HEADROOM = 64 * 1024 * 1024   # require 64 MB free beyond the file itself


def store_root() -> str:
    root = (os.environ.get("ULP_STORE_PATH") or "").strip()
    if not root:
        root = os.path.join(os.path.dirname(smartdb.db_path()), "ulp_store")
    return root


def _max_file_bytes() -> int:
    return int(os.environ.get("ULP_STORE_MAX_MB", "4096")) * 1024 * 1024


def _total_max_bytes() -> int:
    return int(os.environ.get("ULP_STORE_TOTAL_MAX_MB", str(100 * 1024))) * 1024 * 1024


def store_ulp(user_id: int, src_path: str, name: str,
              origin: str | None = None) -> dict:
    """Copy one fully-downloaded source ULP file into durable storage and
    record it in the smartdb index.

    NEVER deletes src_path (the extraction flow still needs it until its
    session's _reset() wipes the temp dir).

    Returns:
      {"stored": True,  "id": <row>, "path": <dest>, "size": <bytes>}
      {"stored": False, "reason": "missing" | "empty" | "over_cap" |
                                  "disk_full" | "db_error"}
    """
    if not os.path.isfile(src_path):
        return {"stored": False, "reason": "missing"}
    size = os.path.getsize(src_path)
    if size <= 0:
        return {"stored": False, "reason": "empty"}
    if size > _max_file_bytes():
        return {"stored": False, "reason": "over_cap"}

    udir = os.path.join(store_root(), str(int(user_id)))
    os.makedirs(udir, exist_ok=True)

    try:
        if shutil.disk_usage(udir).free < size + _FREE_HEADROOM:
            return {"stored": False, "reason": "disk_full"}
    except OSError:
        pass

    ts = time.strftime("%Y%m%d-%H%M%S")
    base = _SAFE.sub("_", os.path.basename(name or "ulp"))[:80] or "ulp"
    dest = os.path.join(udir, f"{ts}_{base}")
    i = 1
    while os.path.exists(dest):
        dest = os.path.join(udir, f"{ts}_{base}-{i}")
        i += 1

    try:
        shutil.copy2(src_path, dest)
        row_id = smartdb.ulp_store_add(int(user_id), name, size, dest,
                                       origin=origin)
    except Exception:
        # Roll back the copy if the index insert failed — no orphan files.
        try:
            os.remove(dest)
        except OSError:
            pass
        return {"stored": False, "reason": "db_error"}

    if origin:
        try:
            smartdb.hunt_seen_add(origin)   # best-effort dedupe ledger
        except Exception:
            pass
    _enforce_total_cap()
    return {"stored": True, "id": row_id, "path": dest, "size": size}


def _enforce_total_cap() -> None:
    """FIFO-evict oldest archived files until total size is under the cap."""
    cap = _total_max_bytes()
    while True:
        _count, total = smartdb.ulp_store_total()
        if total <= cap:
            return
        oldest = smartdb.ulp_store_oldest()
        if not oldest:
            return
        try:
            if os.path.isfile(oldest["path"]):
                os.remove(oldest["path"])
        except OSError:
            pass
        smartdb.ulp_store_delete(oldest["id"])


def list_recent(limit: int = 15) -> list:
    return smartdb.ulp_store_list(limit)


def get_row(row_id: int) -> dict | None:
    return smartdb.ulp_store_get(row_id)


def totals() -> tuple[int, int]:
    return smartdb.ulp_store_total()


def known_origins() -> set:
    """Origin keys (tg:<chat>:<msg>) already handled: archived in
    stored_ulp, or seen before and FIFO-evicted (hunt_seen ledger).
    The auto-hunt skips every hit in this set."""
    return smartdb.ulp_store_known_origins() | smartdb.hunt_seen_all()
