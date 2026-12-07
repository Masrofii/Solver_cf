"""
accounts.json state manager.
Thread-safe with atomic writes and reentrant locking for multi-threaded workers.
Corrupt JSON resets silently — never crashes the farm.
Schema: list of {email, password, proxy, status, created_at, error?}
"""
from __future__ import annotations

import json
import os
import pathlib
import threading
from datetime import datetime, timezone
from typing import Any

from loguru import logger

_STORAGE_LOCK = threading.RLock()


def _path(cfg: dict) -> pathlib.Path:
    return pathlib.Path(cfg.get("paths", {}).get("accounts_file", "storage/accounts.json"))


def load_accounts(cfg: dict) -> list[dict[str, Any]]:
    with _STORAGE_LOCK:
        p = _path(cfg)
        if not p.exists():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("root must be a list")
            return data
        except Exception as exc:
            logger.warning(f"Corrupt accounts.json, resetting: {exc}")
            return []


def save_accounts(cfg: dict, accounts: list[dict[str, Any]]) -> None:
    with _STORAGE_LOCK:
        p = _path(cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write via temporary file + atomic rename (os.replace)
        tmp_file = p.parent / f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp_file.write_text(
                json.dumps(accounts, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(tmp_file, p)
        finally:
            if tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass


def append_account(cfg: dict, record: dict[str, Any]) -> None:
    append_accounts(cfg, [record])


def append_accounts(cfg: dict, records: list[dict[str, Any]]) -> int:
    """Appends records deduplicating by email. Thread-safe and batched."""
    if not records:
        return 0
    with _STORAGE_LOCK:
        accounts = load_accounts(cfg)
        existing_emails = {a.get("email") for a in accounts if a.get("email")}
        now_iso = datetime.now(timezone.utc).isoformat()
        added = 0
        for record in records:
            em = record.get("email")
            if em and em in existing_emails:
                continue
            record.setdefault("created_at", now_iso)
            accounts.append(record)
            if em:
                existing_emails.add(em)
            added += 1
        if added > 0:
            save_accounts(cfg, accounts)
        return added


def count_ok(cfg: dict) -> int:
    with _STORAGE_LOCK:
        return sum(1 for a in load_accounts(cfg) if a.get("status") == "ok")


def count_failed(cfg: dict) -> int:
    with _STORAGE_LOCK:
        return sum(1 for a in load_accounts(cfg) if a.get("status") == "failed")


def _extracted_path(cfg: dict) -> pathlib.Path:
    return pathlib.Path(
        cfg.get("paths", {}).get("extracted_proxies_file", "storage/extracted_proxies.txt")
    )


def load_extracted_proxies(cfg: dict) -> list[str]:
    with _STORAGE_LOCK:
        p = _extracted_path(cfg)
        if not p.exists():
            return []
        lines = [line.strip() for line in p.read_text(encoding="utf-8").splitlines()]
        return [l for l in lines if l and not l.startswith("#")]


def count_extracted_proxies(cfg: dict) -> int:
    with _STORAGE_LOCK:
        return len(load_extracted_proxies(cfg))


def append_extracted_proxies(
    cfg: dict, lines: list[str], replenish_pool: bool = True
) -> int:
    """
    Append new unique extracted proxies to storage/extracted_proxies.txt.
    If replenish_pool is True, also appends them to storage/proxies.txt.
    Returns number of newly added proxies. Thread-safe.
    """
    if not lines:
        return 0

    with _STORAGE_LOCK:
        ext_path = _extracted_path(cfg)
        ext_path.parent.mkdir(parents=True, exist_ok=True)

        existing = set(load_extracted_proxies(cfg))
        to_add = [l.strip() for l in lines if l.strip() and l.strip() not in existing]

        if to_add:
            with ext_path.open("a", encoding="utf-8") as f:
                for l in to_add:
                    f.write(f"{l}\n")

        if replenish_pool and to_add:
            pool_file = pathlib.Path(cfg.get("proxy", {}).get("file", "storage/proxies.txt"))
            pool_existing = set()
            if pool_file.exists():
                pool_existing = {
                    l.strip()
                    for l in pool_file.read_text(encoding="utf-8").splitlines()
                    if l.strip() and not l.startswith("#")
                }
            pool_to_add = [l for l in to_add if l not in pool_existing]
            if pool_to_add:
                pool_file.parent.mkdir(parents=True, exist_ok=True)
                with pool_file.open("a", encoding="utf-8") as f:
                    for l in pool_to_add:
                        f.write(f"{l}\n")
                logger.info(f"Replenished proxy pool with {len(pool_to_add)} new proxies")

        return len(to_add)


def export_csv(cfg: dict) -> str:
    """Return accounts as CSV string. Thread-safe."""
    with _STORAGE_LOCK:
        accounts = load_accounts(cfg)
        if not accounts:
            return "email,password,proxy,status,created_at,extracted_count,error\n"
        lines = ["email,password,proxy,status,created_at,extracted_count,error"]
        for a in accounts:
            extracted = a.get("extracted_proxies", [])
            ext_count = len(extracted) if isinstance(extracted, list) else 0
            row = [
                a.get("email", ""),
                a.get("password", ""),
                a.get("proxy", ""),
                a.get("status", ""),
                a.get("created_at", ""),
                str(ext_count),
                (a.get("error", "") or "").replace(",", ";").replace("\n", " "),
            ]
            lines.append(",".join(f'"{v}"' for v in row))
        return "\n".join(lines)
