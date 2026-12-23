"""
Stealer log folder parser.

Handles RedLine, Vidar, Raccoon, META and generic stealers.
Password file formats:

RedLine:
  URL: https://netflix.com/
  Login: user@email.com
  Password: secret

Vidar / META:
  Url: https://netflix.com
  Username: user@email.com
  Password: secret

Generic block:
  HOST: netflix.com
  USER: user
  PASS: secret

Also handles CSV/TSV and pipe-separated formats.
"""

import os
import re
from combo import extract as combo_extract

# Files likely to contain passwords inside stealer log folders
PASSWORD_FILENAMES = {
    "passwords.txt", "password.txt",
    "all passwords.txt", "all_passwords.txt",
    "passwords.csv", "logins.txt", "login.txt",
    "autofill.txt", "auto fill.txt",
    "creds.txt", "credentials.txt",
    "saved passwords.txt",
}

# Regex patterns for multi-line block formats
_BLOCK_PATTERNS = [
    # RedLine: URL / Login / Password
    re.compile(
        r"URL\s*:\s*(.+?)\s*\n"
        r"(?:.*?\n)*?"
        r"Login\s*:\s*(.+?)\s*\n"
        r"(?:.*?\n)*?"
        r"Password\s*:\s*(.+?)\s*(?:\n|$)",
        re.I
    ),
    # Vidar/META: Url / Username / Password
    re.compile(
        r"Url\s*:\s*(.+?)\s*\n"
        r"(?:.*?\n)*?"
        r"(?:Username|User)\s*:\s*(.+?)\s*\n"
        r"(?:.*?\n)*?"
        r"Password\s*:\s*(.+?)\s*(?:\n|$)",
        re.I
    ),
    # Generic HOST / USER|Login / PASS
    re.compile(
        r"HOST\s*:\s*(.+?)\s*\n"
        r"(?:.*?\n)*?"
        r"(?:USER|Login)\s*:\s*(.+?)\s*\n"
        r"(?:.*?\n)*?"
        r"(?:PASS|Password)\s*:\s*(.+?)\s*(?:\n|$)",
        re.I
    ),
    # Raccoon: url= user= pass=
    re.compile(
        r"url\s*=\s*(.+?)\s*\n"
        r"(?:.*?\n)*?"
        r"(?:user|login|email)\s*=\s*(.+?)\s*\n"
        r"(?:.*?\n)*?"
        r"pass(?:word)?\s*=\s*(.+?)\s*(?:\n|$)",
        re.I
    ),
]


def _parse_block_file(content: str):
    """Parse a block-format stealer log. Yields (url, login, password)."""
    seen = set()
    for pat in _BLOCK_PATTERNS:
        for m in pat.finditer(content):
            url, login, pwd = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
            key = f"{login.lower()}:{pwd.lower()}"
            if key not in seen:
                seen.add(key)
                yield url, login, pwd


def _parse_csv_file(content: str):
    """Parse CSV/TSV log format. Yields (url, login, password)."""
    seen = set()
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for sep in (",", "\t", "|", ";"):
            parts = line.split(sep)
            if len(parts) >= 3:
                url, login, pwd = parts[0].strip(), parts[1].strip(), parts[2].strip()
                if login and pwd and ("." in url or url.startswith("http")):
                    key = f"{login.lower()}:{pwd.lower()}"
                    if key not in seen:
                        seen.add(key)
                        yield url, login, pwd
                break


def _find_log_files(directory: str):
    """Find all probable password files in stealer log directory tree."""
    for root, _dirs, files in os.walk(directory):
        for fname in files:
            low = fname.lower()
            if low in PASSWORD_FILENAMES or "password" in low or "cred" in low:
                yield os.path.join(root, fname)


def extract_from_logs(directory: str, target: str) -> tuple:
    """
    Parse all stealer log files, extract combos matching target.

    Returns (results: list[str], label: str)
    """
    target_low = target.strip().lower()
    log_files  = list(_find_log_files(directory))

    results = []
    seen    = set()

    for fp in log_files:
        try:
            content = open(fp, "r", encoding="utf-8", errors="replace").read()
        except Exception:
            continue

        is_block = any(
            kw in content[:2000].lower()
            for kw in ("url:", "url =", "login:", "username:", "host:")
        )

        entries = list(_parse_block_file(content)) if is_block \
                  else list(_parse_csv_file(content))

        for url, login, pwd in entries:
            if target_low in url.lower() or target_low in login.lower():
                combo = f"{login}:{pwd}"
                key   = combo.lower()
                if key not in seen:
                    seen.add(key)
                    results.append(combo)

    if not results:
        # Fallback: try combo engine on raw txt lines
        all_lines = []
        for fp in log_files:
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    all_lines.extend(f.readlines())
            except Exception:
                pass
        results, label = combo_extract(all_lines, target)
    else:
        d = target.lstrip("@")
        label = f"@{d}" if "." in target else f'"{target}"'

    return results, label
