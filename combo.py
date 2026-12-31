"""
ULP → Combo extraction engine.

Given a list of raw lines and a target (domain, email-domain, or keyword),
returns clean login:password combos.

Target matching logic:
  - "gmail.com"  → email host must match gmail.com
  - "netflix"    → line must contain "netflix" (URL keyword)
  - "user@x.com" → exact email match in login field

Output is always login:pass (ULP URLs stripped), deduped, no empties.
"""

import ipaddress
import re
import time
from urllib.parse import urlparse

EMAIL_RE  = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", re.I)
URL_RE    = re.compile(r"^https?://", re.I)
NUMBER_RE = re.compile(r"^\+?\d{7,15}$")

# Passwords that mean "no valid credential"
_BAD_PASSWORDS: set = {
    "[fail]", "*none*", "none", "[error]", "[bad]", "[blocked]",
    "old or unknown version.", "old or unknown version",
    "bad credentials", "invalid", "incorrect",
    "null", "undefined", "n/a", "na",
}

def _is_valid_login(login: str) -> bool:
    """Return True if login looks like a real credential identifier."""
    if not login or len(login) < 3:
        return False
    # No spaces allowed in a login
    if " " in login:
        return False
    # Must not be a URL or link
    if URL_RE.match(login) or "://" in login:
        return False
    # Must not contain slashes (URLs that failed proto-strip)
    if login.startswith("//"):
        return False
    return True


def _is_valid_password(pw: str) -> bool:
    """Return True if password looks like a real password."""
    if not pw or len(pw) < 3:
        return False
    pw_lower = pw.strip().lower()
    if pw_lower in _BAD_PASSWORDS:
        return False
    # Password that IS a URL → junk
    if URL_RE.match(pw) or "://" in pw:
        return False
    # Password containing spaces usually means it's descriptive text
    # (allow spaces only if short — e.g. "my pass" could be real but very rare)
    # Be strict: no spaces at all
    if " " in pw:
        return False
    return True


# ── ULP parser ────────────────────────────────────────────────────────────────

_GARBAGE = {"http", "https", "ftp", "ftps", ""}

def _parse_ulp(line: str):
    """
    Parse URL:Login:Password line → (login, password) or None.

    Handles both:
      - Simple ULP:  site.com:login:pass
      - Android ULP: [CC] http://android://BASE64@pkg.name/:login:pass
    """
    if not line:
        return None

    # ── Android nested-URL pattern (e.g. "IN http://android://.../:login:pass") ──
    # The credentials live after the last /: separator
    if "://" in line:
        # Find "/:login:pass" — the slash-colon boundary after the android URL
        slash_colon = line.rfind("/:")
        if slash_colon != -1:
            cred_part = line[slash_colon + 2:]   # everything after /: 
            if ":" in cred_part:
                cred_parts = cred_part.split(":")
                login    = cred_parts[0]
                password = ":".join(cred_parts[1:])
                if login and password and not login.startswith("//"):
                    return (login, password)

        # Fallback: strip first protocol and parse as simple ULP
        without_proto = line.split("://", 1)[1]
        parts = without_proto.split(":")
        if len(parts) < 3:
            return None
        login    = parts[1]
        password = ":".join(parts[2:])
        if login.lower() in _GARBAGE or login.startswith("//"):
            return None
        if "://" in password:
            return None
        return (login, password) if login and password else None

    # ── Simple ULP: site.com:login:pass ───────────────────────────────────────
    parts = line.split(":")
    if len(parts) < 3:
        return None
    login    = parts[1]
    password = ":".join(parts[2:])
    if login.lower() in _GARBAGE or login.startswith("//"):
        return None
    if "://" in password:
        return None
    return (login, password) if login and password else None


def _to_combo(line: str):
    """Convert any supported line to clean login:pass string, or None."""
    line = line.strip()
    if not line:
        return None

    # ── ULP / Android-URL lines (contain "://") — try parser first ────────────
    if "://" in line:
        parsed = _parse_ulp(line)
        if parsed:
            login, pw = parsed
            if _is_valid_login(login) and _is_valid_password(pw):
                return f"{login}:{pw}"
        return None   # URL line that didn't yield a clean credential → discard

    # ── Skip lines where the login field contains spaces (garbage headers) ────
    # e.g. "Extra Link - https://t.me/...:token"  (already caught above)
    # e.g. "Daily Data - text:token"
    first_field = line.split(":", 1)[0]
    if " " in first_field and not line.startswith("+"):
        return None

    # ── Try simple ULP parse (site.com:login:pass) ────────────────────────────
    parsed = _parse_ulp(line)
    if parsed:
        login, pw = parsed
        if _is_valid_login(login) and _is_valid_password(pw):
            return f"{login}:{pw}"
        return None

    # ── Raw combo fallback: login:pass (email / phone / username) ─────────────
    if ":" not in line:
        return None
    first, rest = line.split(":", 1)
    # Bare domain that failed ULP parse → discard (e.g. "site.com:orphan")
    if "." in first and "@" not in first and " " not in first:
        return None
    if not _is_valid_login(first) or not _is_valid_password(rest):
        return None
    return line


# ── domain helpers ────────────────────────────────────────────────────────────

def clean_domain(raw: str) -> str:
    raw = raw.strip().lower().lstrip("@")
    if "://" in raw:
        raw = urlparse(raw).netloc or raw
    raw = raw.split("/")[0]
    if raw.startswith("www."):
        raw = raw[4:]
    return raw


def _host_matches(host: str, domain: str) -> bool:
    host = host.lower()
    if host.startswith("www."):
        host = host[4:]
    return host == domain or host.endswith("." + domain)


# ── format detection ─────────────────────────────────────────────────────────

def detect_format(lines) -> str:
    ulp = combo = 0
    for line in lines[:300]:
        line = line.strip()
        if URL_RE.match(line):
            ulp += 1
        elif "." in line.split(":")[0] and "@" not in line.split(":")[0] and len(line.split(":")) >= 3:
            ulp += 1
        elif ":" in line:
            login = line.split(":", 1)[0]
            if EMAIL_RE.fullmatch(login):
                combo += 1
            elif NUMBER_RE.match(login):
                combo += 1
            else:
                combo += 1
    total = ulp + combo or 1
    if ulp / total > 0.6:
        return "ULP"
    if combo / total > 0.6:
        # check email vs user
        email_cnt = sum(1 for l in lines[:300]
                        if ":" in l and EMAIL_RE.fullmatch(l.split(":", 1)[0]))
        return "Email:Pass" if email_cnt / max(combo, 1) > 0.6 else "User:Pass"
    return "Mixed"


# ── main extraction ───────────────────────────────────────────────────────────

class _ProgressTicker:
    """Cheap cadence helper for extraction progress callbacks.

    Reports early (first ~2,000 lines) and then roughly 400 times across the
    input, throttled to <=10 reports/second, always reporting the final line.
    The live board gets a meaningful speed/ETA within the first second instead
    of a single-line sample (which produced absurd multi-year ETAs).
    """
    __slots__ = ("cb", "total", "step", "next_mark", "last_t")

    def __init__(self, progress, total: int):
        self.cb = progress if (progress and total) else None
        self.total = total or 0
        self.step = max(1, self.total // 400) if self.total else 1
        self.next_mark = min(self.total, 2000) if self.cb else self.total + 1
        self.last_t = 0.0

    def report(self, done: int, hits: int) -> int:
        """Invoke the callback if due; return the next due line number."""
        if self.cb is None:
            return self.total + 1
        now = time.monotonic()
        if done != self.total and now - self.last_t < 0.1:
            return self.next_mark
        self.last_t = now
        self.next_mark = min(self.total, done + self.step)
        try:
            self.cb(done, self.total, hits)
        except Exception:
            pass
        return self.next_mark


def extract(lines: list, target: str, full_line: bool = False, progress=None) -> tuple:
    """
    Extract combos matching target.

    full_line=False (default): returns login:pass strings (ULP URLs stripped).
    full_line=True:  returns original matching line as-is (url:login:pass for ULP).

    Returns (results: list[str], label: str)
    """
    target = target.strip()
    if not target:
        return [], "nothing"

    is_domain  = "." in target and " " not in target
    needle_low = target.lower().lstrip("@")
    domain     = clean_domain(target) if is_domain else None

    results = []
    seen    = set()

    total = len(lines) if lines is not None else 0
    done = 0
    tick = _ProgressTicker(progress, total)
    next_mark = tick.next_mark
    for line in lines or []:
        done += 1
        if done >= next_mark:
            next_mark = tick.report(done, len(results))
        line = line.strip()
        if not line:
            continue

        # ── match check ──────────────────────────────────────────────────────
        if domain:
            parsed = _parse_ulp(line)
            login  = parsed[0] if parsed else line.split(":", 1)[0]
            m      = EMAIL_RE.search(login)
            matched = False
            if m:
                host    = m.group(0).split("@", 1)[1]
                matched = _host_matches(host, domain)
            if not matched:
                matched = needle_low in line.lower()
            if not matched:
                continue
        else:
            if needle_low not in line.lower():
                continue

        # ── build output ──────────────────────────────────────────────────────
        if full_line:
            parsed = _parse_ulp(line)
            if parsed:
                # Rebuild as clean domain:login:pass (no path cruft)
                raw_domain = line.split("://", 1)[1] if "://" in line else line
                base       = raw_domain.split(":")[0].rstrip("/")
                out_line   = f"{base}:{parsed[0]}:{parsed[1]}"
            else:
                out_line = _to_combo(line) or line
            key = out_line.lower()
            if key not in seen:
                seen.add(key)
                results.append(out_line)
        else:
            combo = _to_combo(line)
            if not combo:
                continue
            key = combo.lower()
            if key not in seen:
                seen.add(key)
                results.append(combo)

    label = f"@{domain}" if domain else f'"{target}"'
    return results, label


def extract_all(lines: list, full_line: bool = False, progress=None) -> tuple:
    """Return ALL valid combos from the file — no domain/keyword filter.
    progress(done, total, hits) optional callback every ~2%.
    """
    results = []
    seen: set = set()
    total = len(lines) if lines is not None else 0
    done = 0
    tick = _ProgressTicker(progress, total)
    next_mark = tick.next_mark
    for line in lines or []:
        done += 1
        if done >= next_mark:
            next_mark = tick.report(done, len(results))
        line = line.strip()
        if line:
            if full_line:
                parsed = _parse_ulp(line)
                if parsed:
                    raw = line.split("://", 1)[1] if "://" in line else line
                    base = raw.split(":")[0].rstrip("/")
                    out = f"{base}:{parsed[0]}:{parsed[1]}"
                else:
                    out = _to_combo(line) or line
                key = out.lower()
                if key not in seen:
                    seen.add(key)
                    results.append(out)
            else:
                combo = _to_combo(line)
                if combo:
                    key = combo.lower()
                    if key not in seen:
                        seen.add(key)
                        results.append(combo)
    return results, "All"


def _url_domain(line: str) -> str | None:
    """Extract the service/URL domain from a ULP line (e.g. netflix.com)."""
    line = line.strip()
    if not line:
        return None
    rest = line.split("://", 1)[1] if "://" in line else line
    part = rest.split(":")[0].rstrip("/").split("/")[0].lower()
    if part.startswith("www."):
        part = part[4:]
    if "." in part and " " not in part and len(part) >= 4 and "@" not in part:
        return part
    return None


def extract_from_file(fpath: str, target: str, full_line: bool = False) -> tuple:
    """Stream-extract from a file path without loading all lines into RAM."""
    BATCH = 100_000
    batch, results, seen = [], [], set()
    with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            batch.append(line)
            if len(batch) >= BATCH:
                for r, _ in [extract(batch, target, full_line)]:
                    for item in r:
                        k = item.lower()
                        if k not in seen:
                            seen.add(k); results.append(item)
                batch = []
    if batch:
        for item in extract(batch, target, full_line)[0]:
            k = item.lower()
            if k not in seen:
                seen.add(k); results.append(item)
    label = f"@{clean_domain(target)}" if "." in target and " " not in target else f'"{target}"'
    return results, label


def extract_all_from_file(fpath: str, full_line: bool = False) -> tuple:
    """Stream-extract ALL combos from a file path without loading all lines into RAM."""
    BATCH = 100_000
    batch, results, seen = [], [], set()
    with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            batch.append(line)
            if len(batch) >= BATCH:
                for item in extract_all(batch, full_line)[0]:
                    k = item.lower()
                    if k not in seen:
                        seen.add(k); results.append(item)
                batch = []
    if batch:
        for item in extract_all(batch, full_line)[0]:
            k = item.lower()
            if k not in seen:
                seen.add(k); results.append(item)
    return results, "All"


_STATS_SAMPLE = 200_000


def get_stats(lines: list) -> dict:
    non_empty = [l.strip() for l in lines if l.strip()]
    total     = len(non_empty)
    # Huge dumps (10M+ lines): exact per-line stats took ~1 min and gigabytes
    # of RAM for the unique-lowercase set. Sample evenly and scale estimates.
    if total > _STATS_SAMPLE:
        stride  = max(1, total // _STATS_SAMPLE)
        sample  = non_empty[::stride]
        scale   = total / len(sample)
        sampled = True
    else:
        sample  = non_empty
        scale   = 1.0
        sampled = False

    unique   = min(total, round(len({l.lower() for l in sample}) * scale))
    fmt      = detect_format(sample)
    combos   = min(total, round(sum(1 for l in sample if _to_combo(l) is not None) * scale))

    from collections import Counter
    url_dc:   Counter = Counter()
    email_dc: Counter = Counter()

    for line in sample:
        # URL / service domain
        ud = _url_domain(line)
        if ud:
            url_dc[ud] += 1
        # email domain in login field
        parsed = _parse_ulp(line)
        login  = parsed[0] if parsed else line.split(":", 1)[0]
        m = EMAIL_RE.search(login)
        if m:
            host = m.group(0).split("@", 1)[1].lower()
            if host.startswith("www."):
                host = host[4:]
            email_dc[host] += 1

    # Merge: URL domains (services) first, then email domains not already listed
    merged: dict = dict(url_dc.most_common(20))
    for d, c in email_dc.most_common(20):
        if d not in merged:
            merged[d] = c

    top = sorted(merged.items(), key=lambda x: x[1], reverse=True)[:20]

    return {
        "total":       total,
        "unique":      unique,
        "duplicates":  total - unique,
        "combos":      combos,
        "format":      fmt,
        "top_domains": top,
        "sampled":     sampled,
    }


# ── Output formatters ─────────────────────────────────────────────────────────

def _looks_phone(s: str) -> bool:
    s = s.strip()
    if NUMBER_RE.match(s):
        return True
    digits = re.sub(r"\D", "", s)
    return 7 <= len(digits) <= 15 and (s.startswith("+") or digits == s)


def _looks_id(s: str) -> bool:
    s = s.strip()
    if not s or "@" in s:
        return False
    if _looks_phone(s):
        return False
    # pure numeric id or alphanumeric short id
    if s.isdigit() and 4 <= len(s) <= 18:
        return True
    if re.match(r"^[A-Za-z0-9_\-\.]{3,32}$", s) and "@" not in s:
        return True
    return False


def format_line(login: str, password: str, url: str = "", mode: str = "combo") -> str | None:
    """mode: combo|full|user_pass|id_pass|phone_pass|all"""
    if not _is_valid_login(login) or not _is_valid_password(password):
        return None
    mode = (mode or "combo").lower()
    if mode in ("full", "ulp", "url_user_pass"):
        if url:
            return f"{url}:{login}:{password}"
        return f"{login}:{password}"
    if mode in ("phone_pass", "phone"):
        if not _looks_phone(login):
            return None
        return f"{login}:{password}"
    if mode in ("id_pass", "id"):
        if not _looks_id(login):
            return None
        return f"{login}:{password}"
    if mode in ("user_pass", "user", "combo"):
        return f"{login}:{password}"
    # all — always emit user:pass
    return f"{login}:{password}"





def _looks_phone(s: str) -> bool:
    s = (s or "").strip()
    if re.match(r"^\+?\d{7,15}$", s):
        return True
    digits = re.sub(r"\D", "", s)
    return 7 <= len(digits) <= 15 and (s.startswith("+") or digits == s)


def _looks_email(s: str) -> bool:
    return bool(EMAIL_RE.fullmatch((s or "").strip()))


def _looks_id(s: str) -> bool:
    s = (s or "").strip()
    if not s or "@" in s or _looks_phone(s):
        return False
    if s.isdigit() and 4 <= len(s) <= 18:
        return True
    return bool(re.match(r"^[A-Za-z0-9_\-\.]{3,32}$", s))


def _looks_user(s: str) -> bool:
    """Username only — no @, not email, not pure phone."""
    s = (s or "").strip()
    if not s or "@" in s or _looks_email(s) or _looks_phone(s):
        return False
    if " " in s or "://" in s:
        return False
    return len(s) >= 3


def _split_cred(item: str):
    """Return (url, login, password) from url:login:pass or login:pass."""
    item = (item or "").strip()
    if not item:
        return "", "", ""
    parts = item.split(":")
    if len(parts) >= 3 and (parts[0].startswith("http") or "." in parts[0] and "/" not in parts[0].split("@")[-1]):
        # heuristic: first field is host/url if has dot and no @
        if "@" not in parts[0] and (parts[0].startswith("http") or re.match(r"^[\w.\-]+\.[a-z]{2,}$", parts[0], re.I)):
            return parts[0], parts[1], ":".join(parts[2:])
    if len(parts) >= 2:
        return "", parts[0], ":".join(parts[1:])
    return "", item, ""


def extract_combos_formatted(lines, target: str = "", mode: str = "combo") -> list[str]:
    """
    Modes (NO url unless mode is full/ulp):
      mail_pass   -> email:password
      user_pass   -> username:password  (no @)
      id_pass     -> id:password
      phone_pass  -> phone:password
      combo       -> login:password (any login)
      full / ulp  -> url:login:password when url exists else login:pass
      all         -> emit mail:pass + user:pass + phone:pass + id:pass lines
    """
    mode = (mode or "combo").lower().replace("-", "_")
    aliases = {
        "user": "user_pass", "userpass": "user_pass",
        "mail": "mail_pass", "email": "mail_pass", "email_pass": "mail_pass", "mailpass": "mail_pass",
        "id": "id_pass", "idpass": "id_pass",
        "phone": "phone_pass", "phonepass": "phone_pass",
        "ulp": "full", "url_user_pass": "full",
    }
    mode = aliases.get(mode, mode)

    full = mode in ("full", "all")
    if not target or target.lower() in ("all", "*", ""):
        results, _ = extract_all(lines, full_line=True)
        if not results:
            results, _ = extract_all(lines, full_line=False)
    else:
        results, _ = extract(lines, target, full_line=True)
        if not results:
            results, _ = extract(lines, target, full_line=False)

    out, seen = [], set()

    def add(s: str):
        s = (s or "").strip()
        if not s:
            return
        k = s.lower()
        if k not in seen:
            seen.add(k)
            out.append(s)

    for item in results:
        url, login, password = _split_cred(item)
        if not login or not password:
            continue
        if not _is_valid_password(password):
            continue

        if mode == "mail_pass":
            if _looks_email(login):
                add(f"{login}:{password}")
        elif mode == "user_pass":
            if _looks_user(login):
                add(f"{login}:{password}")
        elif mode == "id_pass":
            if _looks_id(login) and not _looks_email(login):
                add(f"{login}:{password}")
        elif mode == "phone_pass":
            if _looks_phone(login):
                add(f"{login}:{password}")
        elif mode == "full":
            if url:
                add(f"{url}:{login}:{password}")
            else:
                add(f"{login}:{password}")
        elif mode == "all":
            if _looks_email(login):
                add(f"{login}:{password}")
            elif _looks_phone(login):
                add(f"{login}:{password}")
            elif _looks_id(login):
                add(f"{login}:{password}")
            elif _looks_user(login):
                add(f"{login}:{password}")
            else:
                add(f"{login}:{password}")
        else:  # combo — any login:pass, never url
            add(f"{login}:{password}")

    return out


COUPON_RE = re.compile(
    r"\b(?:coupon|promo|voucher|discount|code)[:\s#\-]*([A-Z0-9][A-Z0-9\-_]{3,30})\b",
    re.I,
)
COUPON_CODE_RE = re.compile(r"\b([A-Z0-9]{4,8}(?:-[A-Z0-9]{3,8}){1,3})\b")


def extract_coupons(lines) -> list:
    found, seen = [], set()
    for line in lines or []:
        line = (line or "").strip()
        if not line:
            continue
        for m in COUPON_RE.findall(line):
            c = m.strip().upper()
            if c not in seen and len(c) >= 4:
                seen.add(c)
                found.append(c)
        low = line.lower()
        if "coupon" in low or "promo" in low or "voucher" in low:
            for m in COUPON_CODE_RE.findall(line.upper()):
                if m not in seen and not m.isdigit():
                    seen.add(m)
                    found.append(m)
    return found


# ── Special extractors: IP:PORT (+ SSH creds) and API keys / tokens ──────────

# One simple regex per line finds candidate host:port pairs; credentials are
# read from the surrounding text and octets/ports are validated in Python.
# (A complex alternation of all forms took ~20 µs/line → ~4 min for 12.8M lines.)
_IPPORT_FULL_RE = re.compile(
    r"(?:(?<![\d.])(?P<v4>\d{1,3}(?:\.\d{1,3}){3})(?![\d.])"
    r"|(?P<v6>\[[0-9A-Fa-f:]{2,39}\]))"
    r":(?P<port>\d{1,5})(?!\d)"
)
# Credentials before the host: [scheme://]user:pass@  (must end right at host)
_CRED_BEFORE_RE = re.compile(
    r"(?:(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://)?"
    r"(?P<user>[^\s:@/\\]+):(?P<pw>[^\s@/\\]+)@$"
)
# Credentials after host:port → :user:pass  (used with .match at m.end())
_CRED_AFTER_RE = re.compile(r":([^\s:]+):([^\s]+)")
# A host:port colon is always preceded by a digit (IPv4) or ']' (IPv6).
# Cheap gate — skips ~all URL/credential lines before the heavier scan.
_IPPORT_HINT_RE = re.compile(r"[\d\]]:")


def _port_ok(port: str) -> bool:
    try:
        n = int(port)
    except (TypeError, ValueError):
        return False
    return 1 <= n <= 65535


def _valid_v4(host: str) -> bool:
    for part in host.split("."):
        if (len(part) > 1 and part[0] == "0") or int(part) > 255:
            return False
    return True


def _valid_v6_bracket(host: str) -> bool:
    try:
        ipaddress.IPv6Address(host[1:-1])
        return True
    except ValueError:
        return False


def _norm_port_filter(port_filter) -> set | None:
    if port_filter is None:
        return None
    if isinstance(port_filter, int):
        return {port_filter}
    return {int(p) for p in port_filter}


def extract_ip_ports(lines, port_filter=None, progress=None) -> tuple:
    """Extract IP:PORT endpoints (plus credentials when present).

    Recognised forms:
      - scheme://user:pass@ip:port  →  scheme://user:pass@ip:port
      - user:pass@ip:port           →  user:pass@ip:port
      - ip:port:user:pass           →  user:pass@ip:port
      - ip:port                     →  ip:port
    IPv4 octets and ports are validated; IPv6 is supported in [brackets].
    """
    pf = _norm_port_filter(port_filter)
    results, seen = [], set()
    total = len(lines) if lines is not None else 0
    tick = _ProgressTicker(progress, total)
    next_mark = tick.next_mark

    def add(out: str):
        k = out.lower()
        if k not in seen:
            seen.add(k)
            results.append(out)

    for i, raw in enumerate(lines or [], 1):
        if i >= next_mark:
            next_mark = tick.report(i, len(results))
        line = (raw or "").strip()
        if not line or ":" not in line or not _IPPORT_HINT_RE.search(line):
            continue
        for m in _IPPORT_FULL_RE.finditer(line):
            v4 = m.group("v4")
            if v4 is not None:
                if not _valid_v4(v4):
                    continue
                host = v4
            else:
                v6 = m.group("v6")
                if not _valid_v6_bracket(v6):
                    continue
                host = v6
            port = m.group("port")
            if not _port_ok(port) or (pf is not None and int(port) not in pf):
                continue
            pre = _CRED_BEFORE_RE.search(line, 0, m.start())
            if pre:
                scheme = pre.group("scheme")
                cred = f"{pre.group('user')}:{pre.group('pw')}@{host}:{port}"
                add(f"{scheme}://{cred}" if scheme else cred)
                continue
            post = _CRED_AFTER_RE.match(line, m.end())
            if post:
                add(f"{post.group(1)}:{post.group(2)}@{host}:{port}")
            else:
                add(f"{host}:{port}")

    label = "IP:22" if pf == {22} else "IP:PORT"
    return results, label


def extract_ip_ports_from_file(fpath: str, port_filter=None) -> tuple:
    """Stream-extract IP:PORT endpoints from a file path."""
    results, seen = [], set()
    batch: list = []
    with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            batch.append(raw.rstrip("\r\n"))
            if len(batch) >= 50_000:
                for item in extract_ip_ports(batch, port_filter=port_filter)[0]:
                    k = item.lower()
                    if k not in seen:
                        seen.add(k)
                        results.append(item)
                batch = []
    if batch:
        for item in extract_ip_ports(batch, port_filter=port_filter)[0]:
            k = item.lower()
            if k not in seen:
                seen.add(k)
                results.append(item)
    label = "IP:22" if _norm_port_filter(port_filter) == {22} else "IP:PORT"
    return results, label


# Known API key / token shapes (high confidence, low false positives).
# One combined scan per line — far faster than one regex per provider.
_KNOWN_KEY_RE = re.compile(
    r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b"                                        # anthropic
    r"|\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}\b"                # openai
    r"|\b(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[0-9A-Z]{16}\b"         # aws
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"    # github
    r"|\bAIza[0-9A-Za-z_\-]{30,}\b"                                         # google
    r"|\b\d{6,12}:[A-Za-z0-9_\-]{30,}\b"                                    # telegram
    r"|\b(?:sk|pk|rk)_(?:live|test)_[0-9A-Za-z]{16,}\b"                     # stripe
    r"|\bxox[baprs]-[0-9A-Za-z-]{10,}\b"                                    # slack
    r"|\bSG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}\b"                    # sendgrid
    r"|\bSK[0-9a-fA-F]{32}\b"                                               # twilio
    r"|\bdop_v1_[a-f0-9]{64}\b"                                             # digitalocean
    r"|\bglpat-[A-Za-z0-9_\-]{20,}\b"                                       # gitlab
    r"|\b(?:mfa\.[\w\-]{80,}|[MN][A-Za-z\d]{23,25}\.[\w\-]{6}\.[\w\-]{27,})\b"  # discord
    r"|\bkey-[0-9a-zA-Z]{32}\b"                                             # mailgun
    r"|\bsq0(?:atp|csp)-[0-9A-Za-z_\-]{20,}\b"                              # square
)

_BEARER_RE = re.compile(r"\bBearer\s+([A-Za-z0-9._\-+/=]{16,})", re.I)

_GENERIC_SECRET_RE = re.compile(
    r"""(?ix)
    \b(api[_-]?key|apikey|api[_-]?secret|access[_-]?key|access[_-]?token|
       auth[_-]?token|secret[_-]?key|client[_-]?secret|private[_-]?key|
       bearer[_-]?token|refresh[_-]?token|token)\b
    ["']?\s*[:=]\s*["']?
    ([A-Za-z0-9_\-\.\+/=%]{8,})
    """
)

_PLACEHOLDER_HINTS = (
    "example", "your_", "your-", "changeme", "placeholder", "xxxx",
    "dummy", "sample", "insert_", "<", ">", "****",
)


def _looks_placeholder_secret(value: str) -> bool:
    low = value.lower()
    if any(h in low for h in _PLACEHOLDER_HINTS):
        return True
    if len(low) >= 12 and len(set(low)) <= 2:
        return True
    return False


def extract_api_keys(lines, progress=None) -> tuple:
    """Extract API keys / tokens (known provider shapes + generic key=value)."""
    results, seen = [], set()
    total = len(lines) if lines is not None else 0
    tick = _ProgressTicker(progress, total)
    next_mark = tick.next_mark

    def add(value: str):
        value = (value or "").strip().strip("'\"")
        if not value or _looks_placeholder_secret(value):
            return
        k = value.lower()
        if k not in seen:
            seen.add(k)
            results.append(value)

    for i, raw in enumerate(lines or [], 1):
        if i >= next_mark:
            next_mark = tick.report(i, len(results))
        line = (raw or "").strip()
        if not line:
            continue
        known_vals = set()
        for m in _KNOWN_KEY_RE.finditer(line):
            val = m.group(0).strip()
            known_vals.add(val.lower())
            add(val)
        low = line.lower()
        if "bearer" in low:
            for m in _BEARER_RE.finditer(line):
                add(m.group(1))
        if (":" in line or "=" in line) and (
                "key" in low or "token" in low or "secret" in low
                or "private" in low or "bearer" in low):
            for m in _GENERIC_SECRET_RE.finditer(line):
                name, val = m.group(1), m.group(2)
                if val.lower() in known_vals:
                    continue
                add(f"{name}={val}")

    return results, "API Keys"


def extract_api_keys_from_file(fpath: str) -> tuple:
    """Stream-extract API keys / tokens from a file path."""
    results, seen = [], set()
    batch: list = []
    with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            batch.append(raw.rstrip("\r\n"))
            if len(batch) >= 50_000:
                for item in extract_api_keys(batch)[0]:
                    k = item.lower()
                    if k not in seen:
                        seen.add(k)
                        results.append(item)
                batch = []
    if batch:
        for item in extract_api_keys(batch)[0]:
            k = item.lower()
            if k not in seen:
                seen.add(k)
                results.append(item)
    return results, "API Keys"


# Keyword aliases that trigger a special extractor instead of a text filter
_SPECIAL_KEYWORDS = {
    "ip": "ip", "ips": "ip", "ip:port": "ip", "ip_port": "ip",
    "ipport": "ip", "ip-port": "ip", "ip ports": "ip", "ip_ports": "ip",
    "ssh": "ssh", "ssh:22": "ssh", "ssh22": "ssh", "ip:22": "ssh",
    "port22": "ssh", "port:22": "ssh", "port 22": "ssh",
    "api": "api", "apis": "api", "apikey": "api", "apikeys": "api",
    "api_key": "api", "api_keys": "api", "api-key": "api", "api-keys": "api",
    "api keys": "api", "tokens": "api",
}


def special_kind(keyword: str) -> str | None:
    """Return 'ip' | 'ssh' | 'api' if the keyword is a built-in special extract."""
    return _SPECIAL_KEYWORDS.get((keyword or "").strip().lower())


def extract_special(lines, kind: str, progress=None) -> tuple:
    """Run a special extractor ('ip', 'ssh' or 'api') over in-memory lines."""
    k = special_kind(kind) or (kind if kind in ("ip", "ssh", "api") else None)
    if k == "api":
        return extract_api_keys(lines, progress=progress)
    if k == "ssh":
        return extract_ip_ports(lines, port_filter={22}, progress=progress)
    if k == "ip":
        return extract_ip_ports(lines, progress=progress)
    return [], "nothing"


def extract_special_from_file(fpath: str, kind: str) -> tuple:
    """Run a special extractor ('ip', 'ssh' or 'api') streaming from a file."""
    k = special_kind(kind) or (kind if kind in ("ip", "ssh", "api") else None)
    if k == "api":
        return extract_api_keys_from_file(fpath)
    if k == "ssh":
        return extract_ip_ports_from_file(fpath, port_filter={22})
    if k == "ip":
        return extract_ip_ports_from_file(fpath)
    return [], "nothing"
