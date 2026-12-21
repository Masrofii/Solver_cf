"""extractor.py -- pull ULP lines out of arbitrary text and stealer-log blobs.

Two shapes are supported:

    url:user:pass                      (already ULP)
    URL\nUSER\nPASS  /  URL: ...        (stealer dump, block form)

Everything here is pure: text in, lines out.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, Iterator, List, Optional

import combo

URL_LINE = re.compile(r"^(?:https?|ftp)://\S+$|^[a-z0-9.\-]+\.[a-z]{2,}(?::\d+)?/\S*$", re.I)
KEY_LINE = re.compile(r"^(?:url|host|site|login|user|username|pass|password|e-?mail)\s*[:=]\s*(.+)$", re.I)
SOFT_LINE = re.compile(r"^(?:software|application|browser|profile)\s*[:=]\s*(.+)$", re.I)


def _clean(raw: str) -> str:
    return raw.strip().strip("\ufeff").replace("\x00", "")


def _join_block(url: str, user: str, pw: str) -> Optional[str]:
    url, user, pw = url.strip(), user.strip(), pw.strip()
    if not (url and user and pw):
        return None
    if len(url) > 300 or len(user) > 200 or len(pw) > 400:
        return None
    if ":" in user:
        return None
    if len(url.split(":", 1)[0]) > 5 and "://" not in url:
        url = "https://" + url
    return f"{url}:{user}:{pw}"


def iter_ulp(text: str) -> Iterator[str]:
    """Yield ULP lines from mixed text, handling 3-line stealer blocks."""
    buf: List[str] = []
    for raw in text.splitlines():
        line = _clean(raw)
        if not line:
            buf.clear()
            continue
        if line.count(":") >= 2 and URL_LINE.match(line.split(":")[0] + "//x"):
            yield line
            buf.clear()
            continue
        if URL_LINE.match(line):
            buf = [line]
            continue
        if buf and len(buf) == 1:
            buf.append(line)
            continue
        if buf and len(buf) == 2:
            joined = _join_block(buf[0], buf[1], line)
            if joined:
                yield joined
            buf.clear()
            continue
        buf.clear()


def extract_text(text: str, keyword: str = "", domain: str = "", limit: int = 0) -> List[str]:
    out: List[str] = []
    seen = set()
    for line in iter_ulp(text):
        if keyword and keyword.lower() not in line.lower():
            continue
        if domain:
            host = line.split("://", 1)[-1].split("/")[0].split(":")[0].lower()
            if host != domain.lower() and not host.endswith("." + domain.lower()):
                continue
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
        if limit and len(out) >= limit:
            break
    return out


def extract_from_file(path: str, keyword: str = "", limit: int = 0) -> List[str]:
    out: List[str] = []
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
        if b"\x00" in head:
            return out
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in combo.iter_ulp_lines(fh):
                if keyword and keyword.lower() not in line.lower():
                    continue
                out.append(line)
                if limit and len(out) >= limit:
                    return out
    except OSError:
        return out
    return out


def profile_label(path: str) -> Optional[str]:
    """'.../Passwords.txt' inside a stealer tree -> the profile name."""
    parts = path.replace("\\", "/").split("/")
    if len(parts) >= 3:
        return parts[-3]
    return None


def stats(lines: Iterable[str]) -> Dict[str, int]:
    total = 0
    domains: set = set()
    for line in lines:
        total += 1
        domains.add(line.split(":", 1)[0].split("://")[-1].split("/")[0].lower())
    return {"lines": total, "domains": len(domains)}
