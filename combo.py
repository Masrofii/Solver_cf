"""combo.py -- pure parse engine.  Zero SQLite, zero network, zero globals.

Input is always "some iterable of text lines".  Where those lines came from
(Telegram file, extracted archive, URL body) is somebody else's problem.
"""

from __future__ import annotations

import io
import re
import zipfile
from typing import Iterable, Iterator, List, Optional, Sequence, Tuple

CHUNK = 1 << 16

_URL_USER_PASS = re.compile(
    r"^(?P<url>[^\s:]+://[^\s:/]+(?::\d+)?|(?:[a-z0-9\-]+\.)+[a-z]{2,}(?::\d+)?)"
    r":(?P<user>[^:\s]{1,128}):(?P<pw>\S.*)$",
    re.IGNORECASE,
)

SKIP_PREFIXES = ("#", "//", "-", "=", "*")


def iter_ulp_lines(lines: Iterable[str]) -> Iterator[str]:
    """Normalise a raw stream into candidate ULP lines.

    Strips BOM/whitespace, drops comments and headers, keeps everything with at
    least two ':' (url:user:pass) -- the caller does the strict parse.
    """
    for raw in lines:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "ignore")
        line = raw.strip().lstrip("\ufeff")
        if not line or len(line) > 4096:
            continue
        if line.startswith(SKIP_PREFIXES):
            continue
        if line.count(":") >= 2:
            yield line


def iter_all_from_file(path: str, encoding: str = "utf-8") -> Iterator[str]:
    """Open a *plain text* dump and yield ULP lines.

    Archives are handled by archiver.unpack() -> temp dir -> this function.
    Binary files are sniffed and skipped instead of blowing up the worker.
    """
    with open(path, "rb") as fh:
        head = fh.read(4096)
    if b"\x00" in head:
        return
    with io.open(path, "r", encoding=encoding, errors="ignore") as fh:
        for line in iter_ulp_lines(fh):
            yield line


def iter_all_from_zip(path: str) -> Iterator[str]:
    """Cheap path for .zip (no extraction to disk)."""
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir() or info.file_size > 512 * 1024 * 1024:
                continue
            with zf.open(info) as fh:
                yield from iter_ulp_lines(io.TextIOWrapper(fh, encoding="utf-8", errors="ignore"))


def parse_line(line: str) -> Optional[Tuple[str, str, str]]:
    m = _URL_USER_PASS.match((line or "").strip())
    if not m:
        return None
    return m.group("url"), m.group("user"), m.group("pw")


def matches_keyword(line: str, keyword: str) -> bool:
    if not keyword:
        return True
    return keyword.lower() in line.lower()


def filter_domain(line: str, domain: str) -> bool:
    if not domain:
        return True
    parsed = parse_line(line)
    host = (parsed[0] if parsed else line).lower()
    domain = domain.lower()
    return host == domain or host.endswith("." + domain) or domain in host


def unique(lines: Iterable[str]) -> List[str]:
    seen = set()
    out = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out


def extract_combos_formatted(
    lines: Iterable[str],
    keyword: str = "",
    domain: str = "",
    out_format: str = "line",
    limit: int = 0,
) -> List[str]:
    """The one formatting entry point used by every command that dumps combos.

    out_format: line | combo (user:pass) | user | pass | url | url:user:pass
    """
    out: List[str] = []
    seen = set()
    for line in iter_ulp_lines(lines):
        if keyword and not matches_keyword(line, keyword):
            continue
        if domain and not filter_domain(line, domain):
            continue
        parsed = parse_line(line)
        if parsed is None:
            continue
        url, user, pw = parsed
        row = {
            "line": line,
            "combo": f"{user}:{pw}",
            "user": user,
            "pass": pw,
            "url": url,
            "ulp": f"{url}:{user}:{pw}",
        }.get(out_format, line)
        if row in seen:
            continue
        seen.add(row)
        out.append(row)
        if limit and len(out) >= limit:
            break
    return out


def count_combos(lines: Iterable[str]) -> int:
    return sum(1 for _ in extract_combos_formatted(lines))


def split_batch_arg(arg: str) -> List[str]:
    """/batch url1 ; url2 ; url3  ->  ['url1','url2','url3']"""
    parts = re.split(r"\s*;\s*|\s*\n\s*", (arg or "").strip())
    return [p for p in (x.strip() for x in parts) if p]
