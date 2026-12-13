"""
Archive extraction: ZIP, RAR, 7z.
Returns list of extracted .txt file paths.
"""

import os
import zipfile

MAX_EXTRACT  = int(os.environ.get("MAX_EXTRACT_BYTES", 8 * 1024 * 1024 * 1024))  # default 8 GB


def _walk_txts(directory: str):
    for root, _dirs, files in os.walk(directory):
        for fname in files:
            if fname.lower().endswith(".txt"):
                yield os.path.join(root, fname)


# ── ZIP ───────────────────────────────────────────────────────────────────────

def extract_zip(archive_path: str, dest_dir: str, password: str | None = None) -> list:
    pwd = password.encode() if password else None
    with zipfile.ZipFile(archive_path, "r") as zf:
        total = sum(i.file_size for i in zf.infolist())
        if total > MAX_EXTRACT:
            raise ValueError(
                f"Archive unpacked size too large ({total // 1_048_576} MB)"
            )
        for info in zf.infolist():
            try:
                zf.extract(info, dest_dir, pwd=pwd)
            except Exception:
                pass
    return list(_walk_txts(dest_dir))


# ── RAR ───────────────────────────────────────────────────────────────────────

def extract_rar(archive_path: str, dest_dir: str, password: str | None = None) -> list:
    try:
        import rarfile
        import shutil
        rarfile.UNRAR_TOOL = shutil.which("unrar") or shutil.which("unrar-free") or "unrar"
    except ImportError:
        raise ValueError("rarfile module not installed")

    with rarfile.RarFile(archive_path) as rf:
        if password:
            rf.setpassword(password)
        rf.extractall(dest_dir)
    return list(_walk_txts(dest_dir))


# ── 7z ────────────────────────────────────────────────────────────────────────

def extract_7z(archive_path: str, dest_dir: str, password: str | None = None) -> list:
    try:
        import py7zr
    except ImportError:
        raise ValueError("py7zr module not installed")

    with py7zr.SevenZipFile(archive_path, mode="r", password=password) as z:
        z.extractall(path=dest_dir)
    return list(_walk_txts(dest_dir))


# ── dispatcher ────────────────────────────────────────────────────────────────

def extract(archive_path: str, dest_dir: str, password: str | None = None) -> list:
    """Extract archive to dest_dir. Returns list of .txt file paths found."""
    name = archive_path.lower()
    if name.endswith(".zip"):
        return extract_zip(archive_path, dest_dir, password)
    if name.endswith(".rar"):
        return extract_rar(archive_path, dest_dir, password)
    if name.endswith((".7z", ".7zip")):
        return extract_7z(archive_path, dest_dir, password)
    raise ValueError(f"Unsupported archive format: {os.path.basename(archive_path)}")


def read_txt_lines(txt_paths: list, max_bytes: int = MAX_EXTRACT) -> list:
    """Read lines from all txt files. Stops at max_bytes."""
    lines  = []
    total  = 0
    for fp in txt_paths:
        if total >= max_bytes:
            break
        try:
            size = os.path.getsize(fp)
            total += size
            with open(fp, "r", encoding="utf-8-sig", errors="replace") as f:
                lines.extend(f.readlines())
        except Exception:
            pass
    return lines


def is_archive(filename: str) -> bool:
    return filename.lower().endswith((".zip", ".rar", ".7z", ".7zip"))
