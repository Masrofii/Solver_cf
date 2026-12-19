#!/usr/bin/env python3
"""Shared helpers for the SSH Gateway: config, quotas, stats, network, status."""
from __future__ import annotations

import ipaddress
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

VERSION = "1.0.0"
START_TIME = time.time()

DEFAULT_SSH_HOST = "ssh.commandor.my.id"
DEFAULT_WEB_HOST = "gateway.commandor.my.id"
USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
RESERVED_USERS = {
    "root", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail",
    "news", "uucp", "proxy", "www-data", "backup", "list", "irc", "nobody",
    "sshd", "messagebus", "systemd-network", "systemd-resolve", "_apt",
    "tss", "uuidd", "tcpdump", "sshd", "operator", "adm",
}


# --------------------------------------------------------------------------- paths
def data_dir() -> str:
    return os.environ.get("GATEWAY_DATA_DIR", "/data")


def config_dir() -> str:
    return os.path.join(data_dir(), "config")


def users_dir() -> str:
    return os.path.join(data_dir(), "users")


def state_dir() -> str:
    return os.path.join(data_dir(), "state")


def log_dir() -> str:
    return os.path.join(data_dir(), "logs")


def ssh_dir() -> str:
    return os.path.join(data_dir(), "ssh")


def user_home(name: str) -> str:
    return os.path.join(users_dir(), name)


def users_config_path() -> str:
    return os.path.join(config_dir(), "users.json")


def health_file() -> str:
    return os.path.join(state_dir(), "health.json")


def usage_file() -> str:
    return os.path.join(state_dir(), "usage.json")


def net_cache_file() -> str:
    return os.path.join(state_dir(), "net_cache.json")


def fingerprint_file() -> str:
    return os.path.join(state_dir(), "host_fingerprint.txt")


def ssh_hostname() -> str:
    return os.environ.get("GATEWAY_SSH_HOSTNAME", DEFAULT_SSH_HOST)


def web_hostname() -> str:
    return os.environ.get("GATEWAY_WEB_HOSTNAME", DEFAULT_WEB_HOST)


def default_quota_mb() -> int:
    try:
        return max(1, int(os.environ.get("GATEWAY_DEFAULT_QUOTA_MB", "256")))
    except ValueError:
        return 256


def health_interval_sec() -> int:
    try:
        return max(5, int(os.environ.get("HEALTH_INTERVAL_SEC", "60")))
    except ValueError:
        return 60


def quota_interval_sec() -> float:
    try:
        return max(0.5, float(os.environ.get("GATEWAY_QUOTA_CHECK_INTERVAL_SEC", "2")))
    except ValueError:
        return 2.0


# --------------------------------------------------------------------------- io
def iso_time(ts: float | None = None) -> str:
    if ts is None:
        ts = time.time()
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path: str, data, mode: int | None = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp." + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


def read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def ensure_layout() -> None:
    """Create persistent directories with safe permissions."""
    os.makedirs(data_dir(), exist_ok=True)
    os.makedirs(users_dir(), exist_ok=True)
    os.makedirs(config_dir(), exist_ok=True)
    os.makedirs(state_dir(), exist_ok=True)
    os.makedirs(log_dir(), exist_ok=True)
    os.makedirs(ssh_dir(), exist_ok=True)
    for path, mode in (
        (data_dir(), 0o711), (users_dir(), 0o711), (config_dir(), 0o755),
        (state_dir(), 0o755), (log_dir(), 0o700), (ssh_dir(), 0o700),
    ):
        try:
            os.chmod(path, mode)
        except OSError:
            pass


# --------------------------------------------------------------------------- users
def valid_username(name) -> bool:
    return (isinstance(name, str) and bool(USERNAME_RE.match(name))
            and name not in RESERVED_USERS)


def normalize_pubkeys(value) -> list[str]:
    """Return a de-duplicated list of valid single-line OpenSSH public keys."""
    if value is None:
        return []
    raw: list[str] = []
    if isinstance(value, str):
        raw = value.replace("\r", "").split("\n")
    elif isinstance(value, (list, tuple)):
        for item in value:
            raw.extend(normalize_pubkeys(item))
    out: list[str] = []
    seen: set[str] = set()
    for line in raw:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        key_type, blob = parts[0], parts[1]
        if not (key_type.startswith("ssh-") or key_type.startswith("ecdsa-")
                or key_type.startswith("sk-ssh-") or key_type.startswith("sk-ecdsa-")):
            continue
        if any(ord(c) < 32 or ord(c) == 127 for c in line):
            continue
        try:
            decoded = __import__("base64").b64decode(blob, validate=True)
        except Exception:
            continue
        if not decoded:
            continue
        fingerprint = key_type + ":" + blob
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        out.append(line)
    return out


def parse_user_entry(value, default_quota: int | None = None) -> dict:
    if default_quota is None:
        default_quota = default_quota_mb()
    quota = default_quota
    raw_keys = None
    if isinstance(value, dict):
        for qk in ("quota_mb", "quota", "quotaMB"):
            if qk in value and value[qk] is not None:
                try:
                    quota = max(1, int(value[qk]))
                except (TypeError, ValueError):
                    quota = default_quota
                break
        for kk in ("pubkeys", "pubkey", "keys", "key"):
            if kk in value:
                raw_keys = value[kk]
                break
    else:
        raw_keys = value
    return {"pubkeys": normalize_pubkeys(raw_keys), "quota_mb": quota}


def read_users_file() -> dict:
    raw = read_json(users_config_path(), {})
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for name, value in raw.items():
        if not valid_username(name):
            continue
        entry = parse_user_entry(value)
        if entry["pubkeys"]:
            out[name] = entry
    return out


def merged_users_config() -> dict:
    """Merge persisted users.json with env GATEWAY_USERS (env entry overrides/adds)."""
    default_q = default_quota_mb()
    merged: dict = {}
    if os.path.isfile(users_config_path()):
        raw = read_json(users_config_path(), {})
        if isinstance(raw, dict):
            for name, value in raw.items():
                if not valid_username(name):
                    continue
                entry = parse_user_entry(value, default_q)
                if entry["pubkeys"]:
                    merged[name] = entry
    raw_env = os.environ.get("GATEWAY_USERS", "").strip()
    if raw_env:
        try:
            env_parsed = json.loads(raw_env)
        except ValueError:
            env_parsed = None
        if isinstance(env_parsed, dict):
            for name, value in env_parsed.items():
                if not valid_username(name):
                    continue
                entry = parse_user_entry(value, default_q)
                if not entry["pubkeys"] and name in merged:
                    entry["pubkeys"] = list(merged[name]["pubkeys"])
                    if isinstance(value, dict) and not any(
                            qk in value for qk in ("quota_mb", "quota", "quotaMB")):
                        entry["quota_mb"] = merged[name]["quota_mb"]
                if entry["pubkeys"]:
                    merged[name] = entry
    return dict(sorted(merged.items()))


def write_users_file(users: dict) -> None:
    normalized = {}
    for name, entry in users.items():
        if not valid_username(name):
            continue
        if entry.get("pubkeys"):
            normalized[name] = {
                "pubkeys": normalize_pubkeys(entry["pubkeys"]),
                "quota_mb": max(1, int(entry.get("quota_mb", default_quota_mb()))),
            }
    os.makedirs(config_dir(), exist_ok=True)
    atomic_write_json(users_config_path(), normalized, mode=0o644)
    try:
        os.chmod(config_dir(), 0o755)
    except OSError:
        pass


def env_user_names() -> list[str]:
    """Usernames defined in the GATEWAY_USERS env (managed outside the data file)."""
    raw = os.environ.get("GATEWAY_USERS", "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    return sorted(n for n in parsed if valid_username(n))


ADMIN_MAX_QUOTA_MB = 4096


def admin_upsert_error(name, pubkeys, quota_mb, env_names, file_users) -> tuple[str, int] | None:
    """Validate an admin user create/update. Returns (message, http_code) or None when ok.

    pubkeys=None means "leave existing keys unchanged" (update-only edit).
    """
    if not valid_username(name):
        return ("invalid username (lowercase a-z0-9_- , no reserved names)", 400)
    if name in (env_names or []):
        return ("user is defined in the GATEWAY_USERS env; change the Render env instead", 409)
    if pubkeys is not None:
        keys = normalize_pubkeys(pubkeys)
        if not keys:
            return ("at least one valid SSH public key is required", 400)
    if pubkeys is None and name not in file_users:
        return ("user does not exist", 404)
    if quota_mb is not None:
        try:
            q = int(quota_mb)
        except (TypeError, ValueError):
            return ("quota_mb must be an integer", 400)
        if not (1 <= q <= ADMIN_MAX_QUOTA_MB):
            return (f"quota_mb must be between 1 and {ADMIN_MAX_QUOTA_MB}", 400)
    return None


def admin_delete_error(name, env_names, file_users, merged_count: int) -> tuple[str, int] | None:
    """Validate an admin user removal. Returns (message, http_code) or None when ok.

    merged_count = number of distinct users after merging file + env config;
    removing the last one is refused so the gateway always has at least one account.
    """
    if not valid_username(name):
        return ("invalid username", 400)
    if name in (env_names or []):
        return ("user is defined in the GATEWAY_USERS env and cannot be removed", 409)
    if name not in file_users:
        return ("user not found in the file config", 404)
    if merged_count <= 1:
        return ("cannot remove the last configured user", 409)
    return None


def quota_for_user(username: str) -> int:
    users = read_users_file()
    if username in users:
        return int(users[username]["quota_mb"])
    return default_quota_mb()


# --------------------------------------------------------------------------- usage / quota
def directory_usage(path: str) -> int:
    """Allocated disk usage of a directory tree in bytes (falls back to size)."""
    total = 0
    if not os.path.isdir(path):
        return 0
    for root, dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                st = os.lstat(os.path.join(root, name))
                blocks = getattr(st, "st_blocks", 0) or 0
                total += blocks * 512 if blocks > 0 else st.st_size
            except OSError:
                pass
        for name in dirs:
            try:
                st = os.lstat(os.path.join(root, name))
                blocks = getattr(st, "st_blocks", 0) or 0
                total += blocks * 512 if blocks > 0 else 0
            except OSError:
                pass
    return total


def list_processes(proc: str = "/proc") -> list[dict]:
    """Snapshot of processes visible in a /proc-like directory (no secrets).

    Returns per-pid: pid, comm, cmdline (truncated), state, ppid, uid,
    cpu_seconds (utime+stime), rss_mb, age_seconds (or None when /proc/uptime
    is unavailable, e.g. in fake test trees).
    """
    try:
        pids = [n for n in os.listdir(proc) if n.isdigit()]
    except OSError:
        return []
    hz = 100
    try:
        hz = int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        pass
    now_ticks = None
    try:
        with open(os.path.join(proc, "uptime"), "r", encoding="ascii") as fh:
            now_ticks = int(float(fh.read().split()[0]) * hz)
    except (OSError, ValueError, IndexError):
        pass
    out: list[dict] = []
    for pid in pids:
        try:
            with open(os.path.join(proc, pid, "stat"), "r", encoding="ascii", errors="replace") as fh:
                stat = fh.read()
            l, r = stat.find("("), stat.rfind(")")
            if l < 0 or r <= l:
                continue
            name = stat[l + 1:r]
            fields = stat[r + 2:].split()
            if len(fields) < 22:
                continue
            state = fields[0]
            ppid = int(fields[1])
            cpu_ticks = int(fields[11]) + int(fields[12])
            rss_pages = int(fields[21])
            starttime = int(fields[19])
            uid = None
            with open(os.path.join(proc, pid, "status"), "r", encoding="ascii", errors="replace") as fh:
                for line in fh:
                    if line.startswith("Uid:"):
                        uid = int(line.split()[1])
                        break
            try:
                with open(os.path.join(proc, pid, "cmdline"), "r", encoding="utf-8", errors="replace") as fh:
                    cmdline = " ".join(fh.read().split("\0")).strip()
            except OSError:
                cmdline = ""
            age = None
            if now_ticks is not None and now_ticks >= starttime:
                age = round((now_ticks - starttime) / hz, 1)
            out.append({
                "pid": int(pid),
                "comm": name,
                "cmdline": cmdline[:160] or name,
                "state": state,
                "ppid": ppid,
                "uid": uid,
                "cpu_seconds": round(cpu_ticks / hz, 2),
                "rss_mb": round(rss_pages * 4096 / 1048576, 2),
                "age_seconds": age,
            })
        except (OSError, ValueError, IndexError):
            continue
    return sorted(out, key=lambda p: p["pid"])


def proc_status_fields(proc: str, pid: int) -> dict:
    """Read Name/Uid/PPid from /proc/<pid>/status (readable for any uid)."""
    info: dict = {}
    try:
        with open(os.path.join(proc, str(pid), "status"), "r", encoding="utf-8",
                  errors="replace") as fh:
            for line in fh:
                try:
                    if line.startswith("Name:"):
                        info["comm"] = line.split(":", 1)[1].strip()
                    elif line.startswith("Uid:"):
                        parts = line.split()
                        info["ruid"] = int(parts[1])
                        info["euid"] = int(parts[2]) if len(parts) > 2 else int(parts[1])
                    elif line.startswith("PPid:"):
                        info["ppid"] = int(line.split()[1])
                except (IndexError, ValueError):
                    continue
    except OSError:
        return {}
    return info


def cleanup_session_active(uid: int, proc: str = "/proc") -> bool:
    """True if a root-anchored sshd session runs our restricted cleanup shell for uid.

    OpenSSH privsep hierarchy on Debian:
        root sshd [priv] (uid 0) -> session sshd (user@pts/N, uid=user) -> login shell
    The cleanup shell is the login process itself (gwshell.py --cleanup-session,
    execed in place), so its parent is the session sshd and its grandparent is
    the root priv sshd.  We also allow a direct root sshd parent for non-privsep
    layouts.  A normal user-spawned decoy has a shell (not sshd) as parent or
    lacks the root sshd ancestor, so it cannot suppress quota kills.
    """
    proc = proc or "/proc"
    if not os.path.isdir(proc):
        return False
    try:
        entries = os.listdir(proc)
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(os.path.join(proc, entry, "cmdline"), "rb") as fh:
                cmdline = fh.read()
        except OSError:
            continue
        if b"gwshell.py" not in cmdline or b"--cleanup-session" not in cmdline:
            continue
        me = proc_status_fields(proc, pid)
        if me.get("ruid") != uid and me.get("euid") != uid:
            continue
        ppid = me.get("ppid")
        if not ppid or ppid <= 1:
            continue
        parent = proc_status_fields(proc, ppid)
        if parent.get("comm") != "sshd":
            continue
        if parent.get("ruid") == 0 or parent.get("euid") == 0:
            return True
        if parent.get("ruid") == uid or parent.get("euid") == uid:
            gppid = parent.get("ppid")
            if not gppid or gppid <= 1:
                continue
            gp = proc_status_fields(proc, gppid)
            if gp.get("comm") == "sshd" and (gp.get("ruid") == 0 or gp.get("euid") == 0):
                return True
    return False


def user_process_pids(uid: int, proc: str = "/proc") -> list[int]:
    """Return pids whose real uid is uid, skipping host-injected ppid-0 processes.

    Render injects helper processes (e.g. /portdetectorv2) into the container
    namespace with ppid 0; they must not be touched by quota enforcement.
    User processes, even daemonized ones, are children of tini (ppid 1).
    """
    pids: list[int] = []
    if not os.path.isdir(proc):
        return pids
    try:
        entries = os.listdir(proc)
    except OSError:
        return pids
    mypid = os.getpid()
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == mypid:
            continue
        try:
            with open(os.path.join(proc, entry, "status"), "r", encoding="utf-8",
                      errors="replace") as fh:
                status = fh.read()
        except OSError:
            continue
        real_uid = None
        ppid = None
        for line in status.splitlines():
            if line.startswith("Uid:"):
                try:
                    real_uid = int(line.split()[1])
                except (IndexError, ValueError):
                    real_uid = -1
            elif line.startswith("PPid:"):
                try:
                    ppid = int(line.split()[1])
                except (IndexError, ValueError):
                    ppid = None
        if real_uid == uid and ppid != 0:
            pids.append(pid)
    return pids


# Runs as root, drops to the target uid (container root lacks CAP_KILL but has
# CAP_SETUID/CAP_SETGID), and SIGKILLs the given pids as that uid.
_SIGNAL_AS_USER = r"""
import os, signal, sys
uid = int(sys.argv[1])
try:
    os.setgid(uid)
except Exception:
    pass
os.setuid(uid)
killed = 0
for arg in sys.argv[2:]:
    try:
        os.kill(int(arg), signal.SIGKILL)
        killed += 1
    except (OSError, ValueError):
        pass
print(killed)
"""


def kill_user_processes(uid: int) -> int:
    """SIGKILL all processes whose real uid is uid; returns number signalled."""
    pids = user_process_pids(uid)
    if not pids:
        return 0
    killed = 0
    denied: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except ProcessLookupError:
            continue
        except OSError:
            denied.append(pid)
    if denied and hasattr(os, "setuid"):
        # Root without CAP_KILL gets EPERM for uid-1000 targets; signal them
        # from a tiny helper that switches to the target uid first.
        try:
            res = subprocess.run(
                [sys.executable, "-c", _SIGNAL_AS_USER, str(uid)] + [str(p) for p in denied],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=8)
            out = (res.stdout or "").strip().splitlines()
            if out:
                killed += max(0, int(out[-1]))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return killed


# --------------------------------------------------------------------------- network / stats
def _doh_query(name: str, rtype: str, timeout: float = 0.9) -> list[str]:
    url = "https://cloudflare-dns.com/dns-query?" + urllib.parse.urlencode(
        {"name": name, "type": rtype})
    req = urllib.request.Request(url, headers={"accept": "application/dns-json",
                                               "user-agent": "ssh-gateway/1.0"})
    out: list[str] = []
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        want = 28 if rtype == "AAAA" else 1
        for ans in data.get("Answer", []):
            if ans.get("type") != want:
                continue
            try:
                ip = str(ipaddress.ip_address(str(ans.get("data", "")).strip()))
            except ValueError:
                continue
            if ip not in out:
                out.append(ip)
    except Exception:
        return []
    return out


def _egress_ip(timeout: float = 0.9) -> tuple[str, str | None]:
    req = urllib.request.Request("https://api64.ipify.org?format=json",
                                 headers={"user-agent": "ssh-gateway/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        ip = str(ipaddress.ip_address(str(data.get("ip", "")).strip()))
        return ip, ("ipv6" if ":" in ip else "ipv4")
    except Exception:
        return "", None


def local_ipv6_addresses() -> list[str]:
    out: list[str] = []
    try:
        with open("/proc/net/if_inet6", "r", encoding="ascii") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 6:
                    continue
                addr_hex, _idx, _plen, scope, _flags, dev = parts[:6]
                if dev == "lo":
                    continue
                if int(scope, 16) != 0:  # only global scope
                    continue
                try:
                    ip = str(ipaddress.IPv6Address(int(addr_hex, 16)))
                except ValueError:
                    continue
                if ip.startswith("fe80") or ip == "::1":
                    continue
                if ip not in out:
                    out.append(ip)
    except OSError:
        pass
    return out


def collect_network_info(timeout: float = 0.9) -> dict:
    ssh_host = ssh_hostname()
    web_host = web_hostname()
    edge_v6: list[str] = []
    edge_v4: list[str] = []
    for host in (ssh_host, web_host):
        for ip in _doh_query(host, "AAAA", timeout):
            if ip not in edge_v6:
                edge_v6.append(ip)
        for ip in _doh_query(host, "A", timeout):
            if ip not in edge_v4:
                edge_v4.append(ip)
    egress_ip, egress_family = _egress_ip(timeout)
    return {
        "ssh_host": ssh_host,
        "web_host": web_host,
        "edge_ipv6": edge_v6[:4],
        "edge_ipv4": edge_v4[:4],
        "container_ipv6": local_ipv6_addresses()[:4],
        "egress_ip": egress_ip,
        "egress_family": egress_family,
        "updated_at": time.time(),
        "updated_at_iso": iso_time(),
    }


def refresh_net_cache(timeout: float = 0.9, write: bool = True) -> dict:
    net = collect_network_info(timeout)
    if write:
        try:
            os.makedirs(state_dir(), exist_ok=True)
            atomic_write_json(net_cache_file(), net, mode=0o644)
        except OSError:
            pass
    return net


def read_net_cache(max_age: float = 180.0, timeout: float = 0.8) -> dict:
    cached = read_json(net_cache_file(), None)
    if isinstance(cached, dict) and cached.get("edge_ipv6") is not None:
        try:
            age = time.time() - float(cached.get("updated_at", 0))
        except (TypeError, ValueError):
            age = 999999
        if age <= max_age:
            return cached
    try:
        return refresh_net_cache(timeout=timeout, write=True)
    except Exception:
        return cached if isinstance(cached, dict) else {
            "ssh_host": ssh_hostname(), "web_host": web_hostname(),
            "edge_ipv6": [], "edge_ipv4": [], "container_ipv6": [],
            "egress_ip": "", "egress_family": None,
        }


def read_pid_fingerprint() -> str:
    try:
        with open(fingerprint_file(), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _meminfo() -> dict:
    info: dict = {}
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as f:
            for line in f:
                if ":" not in line:
                    continue
                key, rest = line.split(":", 1)
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    info[key] = int(parts[0]) * 1024  # kB -> bytes
    except OSError:
        pass
    return info


def _cpu_model() -> str:
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.lower().startswith("model name") and ":" in line:
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def _uptime_seconds() -> float:
    try:
        with open("/proc/uptime", "r", encoding="ascii") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return time.time() - START_TIME


def format_bytes(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        n = 0.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def format_duration(seconds) -> str:
    try:
        seconds = int(max(0, float(seconds)))
    except (TypeError, ValueError):
        seconds = 0
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {mins}m"
    if hours:
        return f"{hours}h {mins}m"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def collect_resources() -> dict:
    mem = _meminfo()
    mem_total = mem.get("MemTotal", 0)
    mem_avail = mem.get("MemAvailable", mem.get("MemFree", 0) + mem.get("Cached", 0) + mem.get("Buffers", 0))
    mem_used = max(0, mem_total - mem_avail)
    mem_pct = round(mem_used * 100.0 / mem_total, 1) if mem_total else 0.0
    load = [0.0, 0.0, 0.0]
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except (OSError, AttributeError):
        pass
    disk_total = disk_used = 0
    target = data_dir()
    try:
        du = shutil.disk_usage(target)
        disk_total, disk_used = du.total, du.used
    except OSError:
        try:
            du = shutil.disk_usage("/")
            disk_total, disk_used = du.total, du.used
        except OSError:
            pass
    disk_pct = round(disk_used * 100.0 / disk_total, 1) if disk_total else 0.0
    return {
        "hostname": socket.gethostname(),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
        "cpu_model": _cpu_model(),
        "load": load,
        "memory": {
            "total_bytes": mem_total,
            "used_bytes": mem_used,
            "available_bytes": max(0, mem_avail),
            "total_mb": round(mem_total / 1048576.0, 0),
            "used_mb": round(mem_used / 1048576.0, 0),
            "available_mb": round(max(0, mem_avail) / 1048576.0, 0),
            "percent": mem_pct,
        },
        "disk": {
            "mount": target,
            "total_bytes": disk_total,
            "used_bytes": disk_used,
            "free_bytes": max(0, disk_total - disk_used),
            "total_gb": round(disk_total / 1073741824.0, 1),
            "used_gb": round(disk_used / 1073741824.0, 1),
            "free_gb": round(max(0, disk_total - disk_used) / 1073741824.0, 1),
            "percent": disk_pct,
        },
        "uptime_seconds": round(_uptime_seconds(), 1),
    }


def collect_status_offline(username: str | None = None) -> dict:
    """Build a status payload from persisted state files (used by MOTD / CLI).

    The orchestrator builds its own live payload; this reads /data/state/*.
    """
    users = merged_users_config() if os.environ.get("GATEWAY_USERS") else read_users_file()
    if not users and os.path.isfile(users_config_path()):
        users = read_users_file()
    health = read_json(health_file(), {}) or {}
    usage_doc = read_json(usage_file(), {}) or {}
    usage_map = usage_doc.get("users", {}) if isinstance(usage_doc.get("users"), dict) else {}
    net = read_net_cache()
    resources = collect_resources()
    user_stats = []
    for name, entry in users.items():
        home = user_home(name)
        quota_mb = int(entry.get("quota_mb", default_quota_mb()))
        quota_bytes = quota_mb * 1024 * 1024
        used = None
        cached = usage_map.get(name)
        if isinstance(cached, dict) and isinstance(cached.get("used_bytes"), int):
            used = cached["used_bytes"]
            if cached.get("quota_mb") == quota_mb:
                pass
        if used is None:
            used = directory_usage(home)
        pct = round(used * 100.0 / quota_bytes, 1) if quota_bytes else 0.0
        user_stats.append({
            "name": name,
            "home": home,
            "quota_mb": quota_mb,
            "quota_bytes": quota_bytes,
            "used_bytes": used,
            "percent": pct,
            "over_quota": used > quota_bytes,
        })
    health.setdefault("interval_sec", health_interval_sec())
    return {
        "gateway": {
            "version": VERSION,
            "ssh_host": ssh_hostname(),
            "web_host": web_hostname(),
            "ssh_port": 22,
            "mode": "ssh-over-cloudflare-tunnel",
            "generated_at": iso_time(),
        },
        "network": net,
        "resources": resources,
        "users": user_stats,
        "health": health,
        "host_key_fingerprint": health.get("host_key_fingerprint") or read_pid_fingerprint(),
        "current_user": username,
    }
