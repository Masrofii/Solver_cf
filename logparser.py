"""logparser.py -- walk an extracted stealer-log tree and yield ULP lines per source.

Typical tree:

    <root>/<profile>/Browser/<Chromium profile>/Passwords.txt
    <root>/<profile>/FileZilla/sftp.xml
    <root>/<profile>/FTP/*.txt
    <root>/<profile>/VPN/*.txt

We do not care about the vendor.  We care about which bucket a line came from,
because /logs_ulp reports per-bucket counts.
"""

from __future__ import annotations

import os
import re
from typing import Dict, Iterator, List, Optional, Tuple

import extractor

BUCKETS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("browser", re.compile(r"(passwords|logins|cookies|autofill|web ?data|history)", re.I)),
    ("ftp", re.compile(r"(ftp|sftp|filezilla|winscp|coreftp)", re.I)),
    ("vpn", re.compile(r"(vpn|openvpn|wireguard|nordvpn|protonvpn)", re.I)),
    ("mail", re.compile(r"(mail|outlook|thunderbird|smtp)", re.I)),
    ("wallet", re.compile(r"(wallet|metamask|exodus|electrum|keplr)", re.I)),
    ("rdp", re.compile(r"(rdp|remote ?desktop|anydesk|teamviewer)", re.I)),
    ("db", re.compile(r"(\.sql|\.db|\.sqlite|mysql|postgres)", re.I)),
)

MAX_FILE_BYTES = 512 * 1024 * 1024


def bucket_for(path: str) -> str:
    for name, rx in BUCKETS:
        if rx.search(path):
            return name
    return "other"


def iter_log_files(root: str) -> Iterator[Tuple[str, str]]:
    """(bucket, path) for every readable text file under root."""
    for base, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(base, name)
            try:
                if os.path.getsize(p) > MAX_FILE_BYTES:
                    continue
                with open(p, "rb") as fh:
                    if b"\x00" in fh.read(2048):
                        continue
            except OSError:
                continue
            yield bucket_for(p), p


def parse_tree(root: str, keyword: str = "", limit_per_file: int = 0) -> Dict[str, List[str]]:
    """bucket -> deduped ULP lines."""
    out: Dict[str, List[str]] = {}
    seen: set = set()
    for bucket, path in iter_log_files(root):
        lines = extractor.extract_from_file(path, keyword=keyword, limit=limit_per_file)
        if not lines:
            continue
        target = out.setdefault(bucket, [])
        for line in lines:
            if line in seen:
                continue
            seen.add(line)
            target.append(line)
    return out


def profile_of(path: str) -> Optional[str]:
    return extractor.profile_label(path)


def summary(root: str) -> Dict[str, int]:
    return {k: len(v) for k, v in parse_tree(root).items()}
