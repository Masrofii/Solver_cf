"""Smart extraction logic for filtering lines, URLs, and email:password pairs by domain."""

import re
from urllib.parse import urlparse

EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", re.IGNORECASE
)

URL_RE = re.compile(
    r"https?://[^\s\"'<>()\[\]{}]+", re.IGNORECASE
)

DOMAIN_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?([A-Za-z0-9.\-]+\.[A-Za-z]{2,})", re.IGNORECASE
)


def normalize_domain(raw: str) -> str:
    """Clean a user-supplied domain into a bare host like 'gmail.com'."""
    raw = raw.strip().lower()
    raw = raw.lstrip("@")
    if "://" in raw:
        parsed = urlparse(raw)
        raw = parsed.netloc or parsed.path
    raw = raw.split("/")[0]
    if raw.startswith("www."):
        raw = raw[4:]
    return raw.strip()


def _host_matches(host: str, domain: str) -> bool:
    host = host.lower()
    if host.startswith("www."):
        host = host[4:]
    return host == domain or host.endswith("." + domain)


def extract_emails(lines, domain):
    """Return full lines that contain an email whose host matches the domain.

    Keeps the whole line (so email:password pairs stay intact).
    """
    results = []
    for line in lines:
        matched = False
        for m in EMAIL_RE.finditer(line):
            host = m.group(0).split("@", 1)[1]
            if _host_matches(host, domain):
                matched = True
                break
        if matched:
            results.append(line.strip())
    return results


def extract_urls(lines, domain):
    """Return individual URLs whose host matches the domain."""
    results = []
    for line in lines:
        for m in URL_RE.finditer(line):
            url = m.group(0).rstrip(".,;)\u201d\"'")
            host = urlparse(url).netloc
            if host and _host_matches(host, domain):
                results.append(url)
    return results


def extract_lines(lines, domain):
    """Return full lines that mention the domain anywhere."""
    needle = domain.lower()
    results = []
    for line in lines:
        if needle in line.lower():
            results.append(line.strip())
    return results


def dedupe(items):
    """Remove duplicates while preserving order, dropping empties."""
    seen = set()
    out = []
    for it in items:
        it = it.strip()
        if not it:
            continue
        key = it.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def detect_domains(text, limit=8):
    """Find the most common email/url domains in the text for smart suggestions."""
    counts = {}
    for m in EMAIL_RE.finditer(text):
        host = m.group(0).split("@", 1)[1].lower()
        if host.startswith("www."):
            host = host[4:]
        counts[host] = counts.get(host, 0) + 1
    for m in URL_RE.finditer(text):
        host = urlparse(m.group(0)).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if host:
            counts[host] = counts.get(host, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    return ranked[:limit]


def extract(text, domain, mode="auto"):
    """Main entry. mode: 'emails' | 'urls' | 'lines' | 'auto'.

    'auto' picks the richest result among emails/urls/lines.
    Returns (results_list, used_mode).
    """
    domain = normalize_domain(domain)
    lines = text.splitlines()

    if mode == "emails":
        return dedupe(extract_emails(lines, domain)), "emails"
    if mode == "urls":
        return dedupe(extract_urls(lines, domain)), "urls"
    if mode == "lines":
        return dedupe(extract_lines(lines, domain)), "lines"

    emails = dedupe(extract_emails(lines, domain))
    urls = dedupe(extract_urls(lines, domain))
    if emails:
        return emails, "emails"
    if urls:
        return urls, "urls"
    return dedupe(extract_lines(lines, domain)), "lines"
