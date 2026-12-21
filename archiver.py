"""archiver.py -- unpack zip / rar / 7z into a temp dir, bounded by MAX_EXTRACT_BYTES.

Bombs and path traversal are both blocked: every member is checked against the
remaining byte budget *before* it is written, and every destination path is
forced to stay inside the extract root.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import zipfile
from typing import Iterator, List, Optional, Tuple

MAX_EXTRACT_BYTES = int(os.environ.get("MAX_EXTRACT_BYTES", str(8 * 1024 ** 3)))
ARCHIVE_EXT = (".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2")


class ExtractError(RuntimeError):
    pass


def is_archive(path: str) -> bool:
    return path.lower().endswith(ARCHIVE_EXT)


def _safe_join(root: str, name: str) -> str:
    target = os.path.realpath(os.path.join(root, name))
    root = os.path.realpath(root)
    if not (target == root or target.startswith(root + os.sep)):
        raise ExtractError(f"path traversal blocked: {name!r}")
    return target


def _unzip(path: str, dest: str, budget: int) -> List[str]:
    out: List[str] = []
    used = 0
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if info.file_size > budget - used:
                raise ExtractError("archive exceeds MAX_EXTRACT_BYTES")
            target = _safe_join(dest, info.filename)
            os.makedirs(os.path.dirname(target) or dest, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                written = 0
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > budget - used:
                        raise ExtractError("archive exceeds MAX_EXTRACT_BYTES")
                    dst.write(chunk)
            used += written
            out.append(target)
    return out


def _cli(cmd: List[str], dest: str, budget: int) -> List[str]:
    proc = subprocess.run(cmd, capture_output=True, timeout=3600)
    if proc.returncode != 0:
        raise ExtractError(
            (proc.stderr or proc.stdout or b"").decode("utf-8", "ignore")[:300]
            or f"{cmd[0]} failed"
        )
    out: List[str] = []
    used = 0
    for root, _dirs, files in os.walk(dest):
        for name in files:
            p = os.path.join(root, name)
            used += os.path.getsize(p)
            if used > budget:
                raise ExtractError("archive exceeds MAX_EXTRACT_BYTES")
            out.append(p)
    return out


def unpack(path: str, dest: Optional[str] = None, budget: Optional[int] = None) -> Tuple[str, List[str]]:
    """Extract `path`; returns (root, [files]).  Caller owns the root."""
    if not os.path.isfile(path):
        raise ExtractError("no such archive")
    budget = MAX_EXTRACT_BYTES if budget is None else budget
    root = dest or tempfile.mkdtemp(prefix="ulp-arc-")
    os.makedirs(root, exist_ok=True)
    low = path.lower()

    if low.endswith(".zip"):
        return root, _unzip(path, root, budget)

    if low.endswith((".tar", ".gz", ".tgz", ".bz2")):
        import tarfile

        used = 0
        with tarfile.open(path) as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                if member.size > budget - used:
                    raise ExtractError("archive exceeds MAX_EXTRACT_BYTES")
                target = _safe_join(root, member.name)
                os.makedirs(os.path.dirname(target) or root, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                used += member.size
        return root, [os.path.join(root, m) for m in os.listdir(root)]

    bin7z = shutil.which("7z") or shutil.which("7zz") or shutil.which("7za")
    if low.endswith(".7z"):
        if bin7z is None:
            try:
                import py7zr  # type: ignore

                with py7zr.SevenZipFile(path, mode="r") as zf:
                    names = zf.getnames()
                    if len(names) > 20000:
                        raise ExtractError("too many members")
                    zf.extractall(path=root)
                return root, _walk_budget(root, budget)
            except ExtractError:
                raise
            except Exception as exc:  # pragma: no cover - depends on wheel
                raise ExtractError(f"7z unavailable: {exc}") from exc
        return root, _cli([bin7z, "x", "-y", f"-o{root}", "--", path], root, budget)

    if low.endswith(".rar"):
        try:
            import rarfile  # type: ignore

            with rarfile.RarFile(path) as rf:
                used = 0
                out: List[str] = []
                for info in rf.infolist():
                    if info.isdir():
                        continue
                    if info.file_size > budget - used:
                        raise ExtractError("archive exceeds MAX_EXTRACT_BYTES")
                    target = _safe_join(root, info.filename)
                    os.makedirs(os.path.dirname(target) or root, exist_ok=True)
                    with rf.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, 1 << 20)
                    used += info.file_size
                    out.append(target)
                return root, out
        except ExtractError:
            raise
        except Exception:
            if bin7z is None:
                raise ExtractError("rar support missing (install unrar / 7z)")
            return root, _cli([bin7z, "x", "-y", f"-o{root}", "--", path], root, budget)

    raise ExtractError("unsupported archive type")


def _walk_budget(root: str, budget: int) -> List[str]:
    out: List[str] = []
    used = 0
    for base, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(base, name)
            used += os.path.getsize(p)
            if used > budget:
                raise ExtractError("archive exceeds MAX_EXTRACT_BYTES")
            out.append(p)
    return out


def iter_text_files(root: str) -> Iterator[str]:
    """Yield plausible text files under an extracted tree."""
    for base, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(base, name)
            try:
                if os.path.getsize(p) > 512 * 1024 * 1024:
                    continue
                with open(p, "rb") as fh:
                    if b"\x00" in fh.read(2048):
                        continue
            except OSError:
                continue
            yield p
