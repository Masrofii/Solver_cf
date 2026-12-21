"""checkers.py -- classify() + offline validators + the live probe engine.

Rules that are not negotiable:

  * 36 structural types, specific-before-generic (see db_dump._KEYS order).
  * Wallets / webhooks / SSH keys / opaque tokens are NEVER sent anywhere.
  * Live probes are read-only API calls.  No login flows, no form posts, no
    credential stuffing, no password spraying -- one GET per key, that's it.
  * A run is hard-capped at CALL_CAP outbound calls, PER_DOMAIN at a time.
  * 10 s timeout, zero retries.
  * 404 / connection error => the whole host is dead for this run; everything
    else on it reports "provider unreachable" without touching the wire.
  * Results land in the 24 h cache; a cache hit is tagged "(cached)".
  * check_one() never probes a key that the offline validator already called
    invalid.
"""

from __future__ import annotations

import base64
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import db_dump

CALL_CAP = 500
PER_DOMAIN = 8
TIMEOUT = 10.0
TTL = db_dump.CHECK_CACHE_TTL
MAX_WORKERS = 32

VALID, INVALID, UNKNOWN = "valid", "invalid", "unknown"

Transport = Callable[[str, Dict[str, str], float], Tuple[Optional[int], str]]


# --------------------------------------------------------------------------- #
# transport
# --------------------------------------------------------------------------- #

UA = "ulp-bot/1.0 (+read-only key probe)"


def default_transport(url: str, headers: Dict[str, str], timeout: float) -> Tuple[Optional[int], str]:
    """One GET, no retries, no cookies kept."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, **headers}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return int(resp.status), resp.read(4096).decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(4096).decode("utf-8", "ignore")
        except Exception:
            body = ""
        return int(exc.code), body
    except Exception:
        return None, ""


# --------------------------------------------------------------------------- #
# probes (read-only API endpoints, 23 of them)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Probe:
    kind: str
    host: str
    url: Callable[[str], str]
    headers: Callable[[str], Dict[str, str]]
    verdict: Optional[Callable[[int, str], Optional[bool]]] = None


def _bearer(value: str, **extra: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {value}", **extra}


def _body_ok(needle: str) -> Callable[[int, str], Optional[bool]]:
    def _v(status: int, body: str) -> Optional[bool]:
        if needle in body.replace(" ", ""):
            return True
        if status in (200, 201):
            return False
        return None

    return _v


_PROBES: Tuple[Probe, ...] = (
    Probe("openai", "api.openai.com", lambda v: "https://api.openai.com/v1/models",
          lambda v: _bearer(v)),
    Probe("anthropic", "api.anthropic.com", lambda v: "https://api.anthropic.com/v1/models",
          lambda v: {"x-api-key": v, "anthropic-version": "2023-06-01"}),
    Probe("deepseek", "api.deepseek.com", lambda v: "https://api.deepseek.com/models",
          lambda v: _bearer(v)),
    Probe("openrouter", "openrouter.ai", lambda v: "https://openrouter.ai/api/v1/auth/key",
          lambda v: _bearer(v)),
    Probe("groq", "api.groq.com", lambda v: "https://api.groq.com/openai/v1/models",
          lambda v: _bearer(v)),
    Probe("huggingface", "huggingface.co", lambda v: "https://huggingface.co/api/whoami-v2",
          lambda v: _bearer(v)),
    Probe("replicate", "api.replicate.com", lambda v: "https://api.replicate.com/v1/account",
          lambda v: _bearer(v)),
    Probe("mistral", "api.mistral.ai", lambda v: "https://api.mistral.ai/v1/models",
          lambda v: _bearer(v)),
    Probe("cohere", "api.cohere.com", lambda v: "https://api.cohere.com/v1/models",
          lambda v: _bearer(v)),
    Probe("postmark", "api.postmarkapp.com", lambda v: "https://api.postmarkapp.com/server",
          lambda v: {"X-Postmark-Server-Token": v, "Accept": "application/json"}),
    Probe("notion", "api.notion.com", lambda v: "https://api.notion.com/v1/users/me",
          lambda v: _bearer(v, **{"Notion-Version": "2022-06-28"})),
    Probe("github", "api.github.com", lambda v: "https://api.github.com/user",
          lambda v: {"Authorization": f"token {v}", "Accept": "application/vnd.github+json"}),
    Probe("gitlab", "gitlab.com", lambda v: "https://gitlab.com/api/v4/user",
          lambda v: {"PRIVATE-TOKEN": v}),
    Probe("slack_token", "slack.com", lambda v: "https://slack.com/api/auth.test",
          lambda v: _bearer(v), _body_ok('"ok":true')),
    Probe("discord_bot", "discord.com", lambda v: "https://discord.com/api/v10/users/@me",
          lambda v: {"Authorization": f"Bot {v}"}),
    Probe("telegram_bot", "api.telegram.org",
          lambda v: f"https://api.telegram.org/bot{v}/getMe",
          lambda v: {}, _body_ok('"ok":true')),
    Probe("sendgrid", "api.sendgrid.com", lambda v: "https://api.sendgrid.com/v3/scopes",
          lambda v: _bearer(v)),
    Probe("mailgun", "api.mailgun.net",
          lambda v: "https://api.mailgun.net/v3/domains?limit=1",
          lambda v: {"Authorization": "Basic " + base64.b64encode(f"api:{v}".encode()).decode()}),
    Probe("stripe", "api.stripe.com", lambda v: "https://api.stripe.com/v1/balance",
          lambda v: _bearer(v)),
    Probe("vercel", "api.vercel.com", lambda v: "https://api.vercel.com/v2/user",
          lambda v: _bearer(v)),
    Probe("digitalocean", "api.digitalocean.com",
          lambda v: "https://api.digitalocean.com/v2/account", lambda v: _bearer(v)),
    Probe("gemini", "generativelanguage.googleapis.com",
          lambda v: "https://generativelanguage.googleapis.com/v1beta/models",
          lambda v: {"x-goog-api-key": v}),
    Probe("google_maps", "maps.googleapis.com",
          lambda v: "https://maps.googleapis.com/maps/api/geocode/json?"
                    + urllib.parse.urlencode({"address": "1 Market St", "key": v}),
          lambda v: {}),
)

LIVE_PROBES: Dict[str, Probe] = {p.kind: p for p in _PROBES}
LIVE_TYPES: Tuple[str, ...] = tuple(p.kind for p in _PROBES)
OFFLINE_TYPES: Tuple[str, ...] = tuple(t for t in db_dump.KEY_TYPES if t not in LIVE_PROBES)

# never leaves the box, no matter what the caller asks for
NEVER_PROBED: Set[str] = {
    "slack_webhook",
    "discord_webhook",
    "evm_private_key",
    "eth_address",
    "solana_wallet",
    "tron_wallet",
    "bitcoin_wallet",
    "ssh_private_key",
    "smtp_password",
    "generic_key",
    "aws_access_key",
    "braintree",
}


# --------------------------------------------------------------------------- #
# classify
# --------------------------------------------------------------------------- #

def classify(value: str, context: str = "") -> Optional[str]:
    """Structural type of one value.  None when nothing matches."""
    v = (value or "").strip()
    if not v:
        return None
    if db_dump.IP_PORT_RE.fullmatch(v):
        return "ip_port"
    return db_dump.extract_key_type(v, context)


# --------------------------------------------------------------------------- #
# offline validators
# --------------------------------------------------------------------------- #

def _b64url(part: str) -> bytes:
    pad = "=" * (-len(part) % 4)
    return base64.urlsafe_b64decode(part + pad)


def _entropy(s: str) -> float:
    if not s:
        return 0.0
    counts: Dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


BASE58 = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")


def validate_offline(kind: str, value: str) -> Tuple[str, str]:
    """(status, detail) from structure alone.  Pure CPU, no I/O."""
    v = (value or "").strip()

    if kind == "jwt":
        parts = v.split(".")
        if len(parts) != 3:
            return INVALID, "malformed jwt (expected 3 segments)"
        try:
            payload = json.loads(_b64url(parts[1]) or b"{}")
        except Exception:
            # can't read the claims -> can't prove it dead, and JWTs are never probed
            return UNKNOWN, "payload not decodable, no exp claim"
        if not isinstance(payload, dict):
            return INVALID, "payload is not an object"
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)):
            return UNKNOWN, "no exp claim"
        if exp <= time.time():
            return INVALID, f"expired {_iso(exp)}"
        return VALID, f"expires {_iso(exp)}"

    if kind == "discord_bot":
        if v.startswith("mfa."):
            return UNKNOWN, "mfa token, uid not in token"
        uid = v.split(".")[0]
        try:
            raw = _b64url(uid).decode("ascii", "ignore")
        except Exception:
            return INVALID, "uid segment not base64"
        if not raw.isdigit():
            return INVALID, "uid segment not numeric"
        n = int(raw)
        if n < 10 ** 16:
            return INVALID, "uid below snowflake range"
        if n > 10 ** 20:
            return INVALID, "uid above snowflake range"
        return UNKNOWN, f"uid {n} (format ok, not verified)"

    if kind == "evm_private_key":
        if len(set(v[2:].lower())) == 1:
            return INVALID, "degenerate key"
        return UNKNOWN, "0x + 64 hex (format ok, not probed)"

    if kind == "eth_address":
        if len(set(v[2:].lower())) == 1:
            return INVALID, "degenerate address"
        return UNKNOWN, "0x + 40 hex (format ok, eip-55 not verified)"

    if kind == "tron_wallet":
        if len(v) != 34 or not set(v) <= BASE58 or not v.startswith("T"):
            return INVALID, "bad tron base58 length"
        return UNKNOWN, "tron base58 (format ok, not probed)"

    if kind == "bitcoin_wallet":
        if v.startswith("bc1"):
            return (UNKNOWN, "bech32 (format ok, not probed)") if 14 <= len(v) <= 74 \
                and v == v.lower() else (INVALID, "bad bech32")
        if not set(v) <= BASE58 or v[0] not in "13":
            return INVALID, "bad base58 prefix"
        return (UNKNOWN, "base58 p2pkh/p2sh (format ok)") if 26 <= len(v) <= 35 else (
            INVALID, "bad base58 length")

    if kind == "solana_wallet":
        if not set(v) <= BASE58 or len(v) not in (43, 44):
            return INVALID, "bad solana base58"
        return UNKNOWN, "solana base58 (format ok, not probed)"

    if kind == "telegram_bot":
        bot_id, _, secret = v.partition(":")
        if not bot_id.isdigit() or not 6 <= len(bot_id) <= 12:
            return INVALID, "bad bot id"
        if len(secret) != 35:
            return INVALID, "secret is not 35 chars"
        return UNKNOWN, f"bot id {bot_id} (format ok, not verified)"

    if kind == "aws_access_key":
        if v[:4] not in ("AKIA", "ASIA") or len(v) != 20:
            return INVALID, "bad aws key id"
        if not v[4:].isalnum() or v[4:] != v[4:].upper():
            return INVALID, "bad aws key body"
        return UNKNOWN, "aws key id format (secret required, not probed)"

    if kind == "ssh_private_key":
        return UNKNOWN, "pem header present (not parsed)"

    if kind in ("slack_webhook", "discord_webhook"):
        return UNKNOWN, "webhook recorded, never pinged"

    if kind == "ip_port":
        port = int(v.rsplit(":", 1)[1])
        return UNKNOWN, f"port {port} (not probed)"

    if kind in NEVER_PROBED:
        if kind == "generic_key":
            if len(v) < 32 or _entropy(v) < 3.5:
                return INVALID, "low entropy, probably not a key"
            return UNKNOWN, "opaque token, not probed"
        if kind == "smtp_password":
            return UNKNOWN, "credential pair, not probed"
        return UNKNOWN, "structural only, not probed"

    return UNKNOWN, "no offline rule"


# --------------------------------------------------------------------------- #
# results
# --------------------------------------------------------------------------- #

@dataclass
class Result:
    kind: str
    value: str
    status: str
    detail: str = ""
    cached: bool = False
    probed: bool = False

    def row(self) -> str:
        return f"{self.value}\t{self.status}\t{self.detail or self.status}"


@dataclass
class RunReport:
    results: List[Result] = field(default_factory=list)
    calls: int = 0
    cache_hits: int = 0
    offline_invalid: int = 0
    cap_hits: int = 0
    dead_hosts: Set[str] = field(default_factory=set)
    skipped_unselected: int = 0
    elapsed: float = 0.0

    @property
    def counts(self) -> Dict[str, int]:
        out = {VALID: 0, INVALID: 0, UNKNOWN: 0}
        for r in self.results:
            out[r.status] = out.get(r.status, 0) + 1
        return out

    def summary(self) -> Dict[str, object]:
        return {
            "total": len(self.results),
            "counts": self.counts,
            "calls": self.calls,
            "cache_hits": self.cache_hits,
            "offline_invalid": self.offline_invalid,
            "cap_hits": self.cap_hits,
            "dead_hosts": sorted(self.dead_hosts),
            "elapsed": round(self.elapsed, 3),
        }


class _Budget:
    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.used = 0
        self.refused = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.used >= self.cap:
                self.refused += 1
                return False
            self.used += 1
            return True


# --------------------------------------------------------------------------- #
# engine
# --------------------------------------------------------------------------- #

def _dedupe(items: Iterable[Tuple[str, str]]) -> List[Tuple[str, str]]:
    seen = set()
    out: List[Tuple[str, str]] = []
    for kind, value in items:
        if not value or not kind:
            continue
        key = (kind, value)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def run_checks(
    items: Iterable[Tuple[str, str]],
    *,
    live: bool = True,
    accept: Optional[Sequence[str]] = None,
    transport: Optional[Transport] = None,
    cap: int = CALL_CAP,
    per_domain: int = PER_DOMAIN,
    timeout: float = TIMEOUT,
    ttl: float = TTL,
    use_cache: bool = True,
    max_workers: int = MAX_WORKERS,
    now: Optional[float] = None,
    db=None,
) -> RunReport:
    """Probe a batch of (type, value) pairs under the hard limits."""
    started = time.time()
    report = RunReport()
    transport = transport or default_transport
    accept_set = set(accept) if accept else None
    pairs = _dedupe(items)

    results: List[Optional[Result]] = [None] * len(pairs)

    # pass 1 -- everything that needs no network, and what is cache-eligible
    candidates: List[int] = []
    for i, (kind, value) in enumerate(pairs):
        verdict, detail = validate_offline(kind, value)
        if verdict == INVALID:
            results[i] = Result(kind, value, INVALID, detail)
            report.offline_invalid += 1
            continue
        probe = LIVE_PROBES.get(kind)
        blocked = (
            not live
            or probe is None
            or kind in NEVER_PROBED
            or (accept_set is not None and kind not in accept_set)
        )
        if blocked:
            results[i] = Result(kind, value, verdict, detail or "offline only")
            if probe is not None and accept_set is not None and kind not in accept_set:
                report.skipped_unselected += 1
            continue
        candidates.append(i)

    # pass 2 -- one bulk cache lookup for the whole batch
    jobs: List[int] = []
    if use_cache and candidates:
        hits = db_dump.check_cache_get_many(
            [pairs[i] for i in candidates], now=now, db=db
        )
        for i in candidates:
            kind, value = pairs[i]
            hit = hits.get(db_dump.cache_key(kind, value))
            if hit:
                results[i] = Result(kind, value, hit["status"],
                                    f"{hit['detail']} (cached)", cached=True)
                report.cache_hits += 1
            else:
                jobs.append(i)
    else:
        jobs = candidates

    if not jobs:
        report.results = [r for r in results if r is not None]
        report.elapsed = time.time() - started
        return report

    # at most `cap` jobs can possibly make a call -- everything past that is
    # settled in place instead of being pushed through the pool
    to_probe, over_cap = jobs[:cap], jobs[cap:]
    for i in over_cap:
        kind, value = pairs[i]
        results[i] = Result(kind, value, UNKNOWN, "call cap reached")
    report.cap_hits += len(over_cap)

    budget = _Budget(cap)
    dead: Set[str] = set()
    dead_lock = threading.Lock()
    semaphores: Dict[str, threading.Semaphore] = {}
    sem_lock = threading.Lock()

    def _sem(host: str) -> threading.Semaphore:
        with sem_lock:
            s = semaphores.get(host)
            if s is None:
                s = threading.Semaphore(per_domain)
                semaphores[host] = s
            return s

    def _work(idx: int) -> Tuple[int, Optional[Result]]:
        kind, value = pairs[idx]
        probe = LIVE_PROBES[kind]
        with dead_lock:
            if probe.host in dead:
                return idx, Result(kind, value, UNKNOWN, "provider unreachable")
        if not budget.take():
            return idx, Result(kind, value, UNKNOWN, "call cap reached")
        with _sem(probe.host):
            with dead_lock:
                if probe.host in dead:
                    return idx, Result(kind, value, UNKNOWN, "provider unreachable")
            try:
                status, body = transport(probe.url(value), probe.headers(value), timeout)
            except Exception:
                status, body = None, ""
        if status is None:
            with dead_lock:
                dead.add(probe.host)
            return idx, Result(kind, value, UNKNOWN, "provider unreachable", probed=True)
        if status == 404:
            with dead_lock:
                dead.add(probe.host)
            return idx, Result(kind, value, UNKNOWN, "http 404, host dead this run",
                               probed=True)
        verdict: Optional[bool] = None
        if probe.verdict is not None:
            verdict = probe.verdict(status, body)
        if verdict is None:
            if status == 200:
                verdict = True
            elif status in (401, 403):
                verdict = False
            else:
                return idx, Result(kind, value, UNKNOWN, f"http {status}", probed=True)
        return idx, Result(kind, value, VALID if verdict else INVALID,
                           f"http {status}", probed=True)

    if to_probe:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(to_probe)))) as pool:
            for idx, res in pool.map(_work, to_probe):
                results[idx] = res

    # one upsert transaction for the whole run
    fresh = [
        (res.kind, res.value, res.status, res.detail)
        for res in (results[i] for i in to_probe)
        if res is not None and res.probed and not res.cached
        and res.status in (VALID, INVALID)
    ]
    if fresh:
        db_dump.check_cache_store_many(fresh, ttl=ttl, db=db, now=now)

    report.results = [r for r in results if r is not None]
    report.calls = budget.used
    report.cap_hits += budget.refused
    report.dead_hosts = dead
    report.elapsed = time.time() - started
    return report


def check_one(
    value: str,
    kind: Optional[str] = None,
    context: str = "",
    *,
    live: bool = True,
    transport: Optional[Transport] = None,
    now: Optional[float] = None,
    db=None,
) -> Result:
    """Single-key check for /checktoken.  Offline-invalid short-circuits."""
    kind = kind or classify(value, context) or "unknown"
    if kind == "unknown":
        return Result("unknown", value, UNKNOWN, "not a recognised key format")
    verdict, detail = validate_offline(kind, value)
    if verdict == INVALID:
        return Result(kind, value, INVALID, detail)
    probe = LIVE_PROBES.get(kind)
    if not live or probe is None or kind in NEVER_PROBED:
        return Result(kind, value, verdict, detail or "offline only")
    hit = db_dump.check_cache_get(kind, value, now=now, db=db)
    if hit:
        return Result(kind, value, hit["status"], f"{hit['detail']} (cached)", cached=True)
    transport = transport or default_transport
    try:
        status, body = transport(probe.url(value), probe.headers(value), TIMEOUT)
    except Exception:
        return Result(kind, value, UNKNOWN, "provider unreachable", probed=True)
    if status is None:
        return Result(kind, value, UNKNOWN, "provider unreachable", probed=True)
    ok: Optional[bool] = None
    if probe.verdict is not None:
        ok = probe.verdict(status, body)
    if ok is None:
        ok = True if status == 200 else (False if status in (401, 403) else None)
    if ok is None:
        return Result(kind, value, UNKNOWN, f"http {status}", probed=True)
    res = Result(kind, value, VALID if ok else INVALID, f"http {status}", probed=True)
    db_dump.check_cache_store(res.kind, res.value, res.status, res.detail, db=db)
    return res


def check_stats(db=None) -> Dict[str, object]:
    return db_dump.check_cache_stats(db=db)


def supported_types() -> Dict[str, object]:
    return {
        "total": len(db_dump.KEY_TYPES),
        "live": list(LIVE_TYPES),
        "offline": list(OFFLINE_TYPES),
        "never_probed": sorted(NEVER_PROBED),
    }
