"""ulp_dump.py -- dump ULP paths into the DB (no Telegram, no network)."""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import archiver
import db_dump
import extractor


def dump_file(path: str, source: Optional[str] = None) -> Dict[str, Any]:
    lines = extractor.extract_from_file(path)
    if archiver.is_archive(path):
        root, files = archiver.unpack(path)
        try:
            for p in files:
                lines.extend(extractor.extract_from_file(p))
        finally:
            import shutil

            shutil.rmtree(root, ignore_errors=True)
    inserted = db_dump.insert_combos(lines, source=source or path)
    return {"path": path, "lines": len(lines), "inserted": inserted}


def dump_paths(paths: List[str], source: Optional[str] = None) -> Dict[str, Any]:
    total_lines = 0
    total_new = 0
    per: List[Dict[str, Any]] = []
    for p in paths:
        if os.path.isdir(p):
            for base, _dirs, files in os.walk(p):
                for name in files:
                    item = dump_file(os.path.join(base, name), source=source)
                    per.append(item)
                    total_lines += item["lines"]
                    total_new += item["inserted"]
        elif os.path.isfile(p):
            item = dump_file(p, source=source)
            per.append(item)
            total_lines += item["lines"]
            total_new += item["inserted"]
    return {"files": len(per), "lines": total_lines, "inserted": total_new,
            "detail": per[:20], "total": db_dump.count_combos()}
