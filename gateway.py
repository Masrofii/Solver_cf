#!/usr/bin/env python3
"""SSH Gateway orchestrator.

Runs inside a Render Docker web service:
  * sshd listening on 0.0.0.0:22, reachable only through the Cloudflare Tunnel
  * cloudflared using TUNNEL_TOKEN from the environment (never argv)
  * HTTP status/login page on $PORT and 8080 (tunnel ingress -> localhost:8080)
  * 60-second deep health checks + ~1s crash supervisor auto-repair
  * 2-second per-user quota monitor with cleanup shell on next login
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import pwd
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import gwcommon as C
import gwweb

SSH_PORT = 22
LOCAL_HTTP_PORT = int(os.environ.get("GATEWAY_HTTP_TUNNEL_PORT", "8080"))
METRICS_PORT = 20241
GW_SHELL = "/usr/local/bin/gw-shell"
SSHD_BIN = "/usr/sbin/sshd"
CLOUDFLARED_BIN = "/usr/local/bin/cloudflared"


# --------------------------------------------------------------------------- small utils
def check_tcp(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def tunnel_state(timeout: float = 0.6) -> tuple[bool, int | None]:
    ready = False
    connections = None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{METRICS_PORT}/ready",
                                    timeout=timeout) as resp:
            ready = 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        ready = 200 <= exc.code < 300
    except Exception:
        ready = False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{METRICS_PORT}/metrics",
                                    timeout=timeout) as resp:
            text = resp.read(200000).decode("utf-8", "replace")
        for line in text.splitlines():
            if line.startswith("cloudflared_tunnel_ha_connections"):
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        connections = int(float(parts[-1]))
                    except ValueError:
                        pass
                break
    except Exception:
        pass
    return ready, connections


def _rotate_log(path: str) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > 2 * 1024 * 1024:
            os.replace(path, path + ".1")
    except OSError:
        pass


# --------------------------------------------------------------------------- users / ssh
def _run_cmd(cmd: list[str], runtime=None) -> subprocess.CompletedProcess:
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 and runtime is not None:
        runtime.log(f"command failed rc={res.returncode}: {' '.join(cmd)} :: {(res.stderr or res.stdout).strip()[:400]}")
    return res


def ensure_gw_motd_helper() -> None:
    path = "/usr/local/bin/gw-motd"
    content = "#!/bin/sh\nexec python3 /usr/local/bin/gwweb.py --motd \"$@\"\n"
    try:
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(path, 0o755)
    except OSError:
        pass


def sync_linux_users(users: dict, runtime: "GatewayRuntime") -> None:
    ensure_gw_motd_helper()
    runtime.log(f"syncing {len(users)} user account(s): {', '.join(users) or '(none)'}")
    for name, entry in users.items():
        if not C.valid_username(name):
            runtime.log(f"skip invalid username: {name!r}")
            continue
        home = C.user_home(name)
        try:
            pw = pwd.getpwnam(name)
            if pw.pw_dir != home or pw.pw_shell != GW_SHELL:
                _run_cmd(["usermod", "-d", home, "-s", GW_SHELL, name], runtime)
        except KeyError:
            res = _run_cmd(["useradd", "-M", "-U", "-d", home, "-s", GW_SHELL,
                            "-c", "SSH Gateway user", name])
            if res.returncode != 0:
                runtime.log(f"useradd failed for {name}: {(res.stderr or res.stdout).strip()[:300]}")
                continue
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            runtime.log(f"user {name} missing after creation")
            continue
        # OpenSSH with UsePAM=no denies login when the shadow password starts
        # with "!": "User X not allowed because account is locked". Replace the
        # useradd placeholder with "*" (no password can ever match, key-only).
        try:
            res = subprocess.run(["getent", "shadow", name], capture_output=True,
                                 text=True, timeout=10)
            if res.returncode == 0 and res.stdout:
                fields = res.stdout.strip().split(":")
                if len(fields) >= 2 and (fields[1].startswith("!") or fields[1] == ""):
                    un = _run_cmd(["usermod", "-p", "*", name], runtime)
                    if un.returncode == 0:
                        runtime.log(f"account unlocked for key-only SSH: {name}")
        except Exception as exc:
            runtime.log(f"shadow lock check failed for {name}: {exc}")
        uid, gid = pw.pw_uid, pw.pw_gid
        os.makedirs(home, exist_ok=True)
        os.chown(home, uid, gid)
        os.chmod(home, 0o700)
        ssh_dir_u = os.path.join(home, ".ssh")
        os.makedirs(ssh_dir_u, exist_ok=True)
        os.chown(ssh_dir_u, uid, gid)
        os.chmod(ssh_dir_u, 0o700)
        key_lines = []
        for key in entry.get("pubkeys", []):
            key_lines.append("no-port-forwarding,no-agent-forwarding,no-X11-forwarding " + key)
        auth_path = os.path.join(ssh_dir_u, "authorized_keys")
        tmp = auth_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(key_lines) + "\n")
        os.chown(tmp, uid, gid)
        os.chmod(tmp, 0o600)
        os.replace(tmp, auth_path)
        bashrc = os.path.join(home, ".bashrc")
        if not os.path.exists(bashrc):
            with open(bashrc, "w", encoding="utf-8") as f:
                f.write(
                    "# ~/.bashrc - SSH Gateway\n"
                    "export PS1='\\[\\e[1;32m\\]\\u@gw\\[\\e[0m\\]:\\[\\e[1;34m\\]\\w\\[\\e[0m\\]\\$ '\n"
                    "export HISTSIZE=2000\n"
                    "export HISTFILESIZE=2000\n"
                    "alias ll='ls -alF'\nalias la='ls -A'\nalias l='ls -CF'\n"
                    "alias gw-status='gw-motd'\n"
                    "[ -f \"$HOME/.bash_aliases\" ] && . \"$HOME/.bash_aliases\"\n"
                )
            os.chown(bashrc, uid, gid)
            os.chmod(bashrc, 0o644)
        runtime.log(f"user ready: {name} (uid={uid}, home={home}, quota={entry['quota_mb']}MB, keys={len(key_lines)})")


def ensure_host_keys(runtime: "GatewayRuntime") -> str:
    os.makedirs(C.ssh_dir(), exist_ok=True)
    try:
        os.chmod(C.ssh_dir(), 0o700)
    except OSError:
        pass
    key_path = os.path.join(C.ssh_dir(), "ssh_host_ed25519_key")
    if not os.path.isfile(key_path):
        runtime.log("generating sshd ed25519 host key")
        res = _run_cmd(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ssh-gateway", "-f", key_path], runtime)
        if res.returncode != 0:
            raise RuntimeError("ssh-keygen failed: " + (res.stderr or res.stdout))
    try:
        os.chmod(key_path, 0o600)
        os.chmod(key_path + ".pub", 0o644)
    except OSError:
        pass
    fp = ""
    try:
        res = _run_cmd(["ssh-keygen", "-lf", key_path + ".pub"], runtime)
        if res.returncode == 0:
            parts = res.stdout.strip().split()
            if len(parts) >= 2:
                fp = parts[1]
    except Exception:
        pass
    os.makedirs(C.state_dir(), exist_ok=True)
    try:
        with open(C.fingerprint_file(), "w", encoding="utf-8") as f:
            f.write(fp + "\n")
        os.chmod(C.fingerprint_file(), 0o644)
    except OSError:
        pass
    return fp


def write_sshd_config(users: dict) -> str:
    os.makedirs("/run/sshd", exist_ok=True)
    try:
        os.chmod("/run/sshd", 0o755)
    except OSError:
        pass
    key_path = os.path.join(C.ssh_dir(), "ssh_host_ed25519_key")
    allow_line = ("AllowUsers " + " ".join(sorted(users))) if users else "DenyUsers *"
    lines = [
        "# Managed by gateway.py - do not edit in the container (changes are overwritten).",
        f"Port {SSH_PORT}",
        "ListenAddress 0.0.0.0",
        "PidFile /run/sshd.pid",
        f"HostKey {key_path}",
        "PermitRootLogin no",
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
        "PubkeyAuthentication yes",
        "AuthorizedKeysFile .ssh/authorized_keys",
        "StrictModes yes",
        "UsePAM no",
        "UseDNS no",
        "LogLevel DEBUG1",
        allow_line,
        "AllowTcpForwarding no",
        "AllowStreamLocalForwarding no",
        "AllowAgentForwarding no",
        "X11Forwarding no",
        "PermitTunnel no",
        "GatewayPorts no",
        "PermitUserEnvironment no",
        "PermitEmptyPasswords no",
        "PrintMotd no",
        "PrintLastLog no",
        "Banner none",
        "MaxAuthTries 3",
        "MaxSessions 4",
        "LoginGraceTime 30",
        "ClientAliveInterval 30",
        "ClientAliveCountMax 3",
        "TCPKeepAlive yes",
        "AcceptEnv LANG LC_*",
        "Subsystem sftp internal-sftp",
        "",
    ]
    cfg_path = os.path.join(C.ssh_dir(), "sshd_config")
    tmp = cfg_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.chmod(tmp, 0o600)
    os.replace(tmp, cfg_path)
    return cfg_path


# --------------------------------------------------------------------------- runtime
class GatewayRuntime:
    def __init__(self):
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.procs: dict[str, subprocess.Popen | None] = {"sshd": None, "cloudflared": None}
        self.log_handles: dict[str, object] = {}
        self.pending_repairs: dict[str, str] = {}
        self.next_retry: dict[str, float] = {}
        self.started_mono: dict[str, float] = {}
        self.users: dict = {}
        self.usage: dict = {}
        self.net: dict = {}
        self.host_fingerprint = ""
        self.tunnel_configured = bool(os.environ.get("TUNNEL_TOKEN", "").strip())
        self.http_servers: list = []
        self.http_threads: list[threading.Thread] = []
        self.ssh_config_path = os.path.join(C.ssh_dir(), "sshd_config")
        self.health: dict = {
            "ok": False,
            "updated_at": C.iso_time(),
            "updated_at_iso": C.iso_time(),
            "last_check": None,
            "last_check_iso": None,
            "next_check": None,
            "next_check_iso": None,
            "interval_sec": C.health_interval_sec(),
            "checks": 0,
            "repairs": 0,
            "last_repair": None,
            "host_key_fingerprint": "",
            "components": {
                "sshd": {"alive": False, "pid": None, "port_open": False,
                         "restarts": 0, "last_restart": None},
                "cloudflared": {"alive": False, "pid": None, "tunnel_ready": False,
                                "connections": None, "restarts": 0, "last_restart": None},
                "http": {"alive": False, "ports": [], "restarts": 0, "last_restart": None},
            },
            "quota": {"interval_sec": C.quota_interval_sec(), "over_quota": [], "last_kill": None},
        }

    # ------------------------------------------------------------------ logging / state
    def log(self, msg: str, file_name: str = "gateway.log") -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        with self.lock:
            try:
                print(line, flush=True)
            except Exception:
                pass
            try:
                os.makedirs(C.log_dir(), exist_ok=True)
                with open(os.path.join(C.log_dir(), file_name), "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass

    def write_health_locked(self) -> None:
        try:
            self.health["updated_at"] = time.time()
            self.health["updated_at_iso"] = C.iso_time()
            self.health["host_key_fingerprint"] = self.host_fingerprint
            C.atomic_write_json(C.health_file(), self.health, mode=0o644)
        except OSError as exc:
            self.log(f"health file write error: {exc}")

    def update_usage(self, usage: dict, over_list: list, write: bool = True) -> None:
        with self.lock:
            self.usage = usage
            if "quota" not in self.health:
                self.health["quota"] = {}
            self.health["quota"]["interval_sec"] = C.quota_interval_sec()
            self.health["quota"]["over_quota"] = sorted(over_list)
            changed = over_list or bool(self.health["quota"].get("last_kill"))
        if write:
            doc = {"updated_at": time.time(), "updated_at_iso": C.iso_time(), "users": usage}
            try:
                C.atomic_write_json(C.usage_file(), doc, mode=0o644)
            except OSError:
                pass

    def record_quota_kill(self, name: str, used: int, quota_bytes: int, killed: int) -> None:
        now_iso = C.iso_time()
        with self.lock:
            self.health.setdefault("quota", {})
            self.health["quota"]["last_kill"] = {
                "at": now_iso, "user": name, "used_bytes": used,
                "quota_bytes": quota_bytes, "killed_processes": killed,
            }
            self.write_health_locked()
        self.log(f"QUOTA EXCEEDED user={name} used={C.format_bytes(used)} quota={C.format_bytes(quota_bytes)} killed={killed} process(es)")

    # ------------------------------------------------------------------ components
    def _close_log_handle_locked(self, name: str) -> None:
        handle = self.log_handles.pop(name, None)
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    def _open_component_log_locked(self, name: str):
        path = os.path.join(C.log_dir(), name + ".log")
        _rotate_log(path)
        return open(path, "ab", buffering=0)

    def _spawn_component_locked(self, name: str) -> bool:
        self._close_log_handle_locked(name)
        try:
            os.makedirs(C.log_dir(), exist_ok=True)
            os.chmod(C.log_dir(), 0o700)
        except OSError:
            pass
        try:
            handle = self._open_component_log_locked(name)
            self.log_handles[name] = handle
            stamp = f"\n===== starting {name} at {C.iso_time()} =====\n".encode()
            handle.write(stamp)
            if name == "sshd":
                os.makedirs("/run/sshd", exist_ok=True)
                cmd = [SSHD_BIN, "-D", "-e", "-f", self.ssh_config_path]
                env = os.environ.copy()
                shim = "/usr/local/lib/libnoaudit.so"
                if os.path.isfile(shim):
                    existing = env.get("LD_PRELOAD", "").strip()
                    env["LD_PRELOAD"] = (existing + ":" + shim) if existing else shim
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=handle,
                                        stderr=subprocess.STDOUT, env=env,
                                        start_new_session=True)
            elif name == "cloudflared":
                token = os.environ.get("TUNNEL_TOKEN", "").strip()
                if not token:
                    self.log("TUNNEL_TOKEN is not set; cloudflared cannot start")
                    self.health["components"]["cloudflared"]["alive"] = False
                    return False
                exe = CLOUDFLARED_BIN if os.path.isfile(CLOUDFLARED_BIN) else (shutil_which("cloudflared") or CLOUDFLARED_BIN)
                cmd = [exe, "tunnel", "--no-autoupdate", "--metrics", f"127.0.0.1:{METRICS_PORT}", "run"]
                env = os.environ.copy()
                env["TUNNEL_TOKEN"] = token
                env["TUNNEL_LOGFILE"] = ""  # logs go to stdout/stderr -> component log
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=handle,
                                        stderr=subprocess.STDOUT, env=env, start_new_session=True)
            else:
                return False
            self.procs[name] = proc
            self.started_mono[name] = time.time()
            comp = self.health["components"][name]
            comp["alive"] = True
            comp["pid"] = proc.pid
            comp["started_at"] = C.iso_time()
            self.log(f"started {name} pid={proc.pid}")
            return True
        except Exception as exc:
            self.log(f"failed to start {name}: {exc}")
            self.health["components"][name]["alive"] = False
            return False

    def _record_repair_locked(self, name: str, reason: str) -> None:
        now_iso = C.iso_time()
        comp = self.health["components"][name]
        comp["restarts"] = int(comp.get("restarts", 0)) + 1
        comp["last_restart"] = now_iso
        self.health["repairs"] = int(self.health.get("repairs", 0)) + 1
        self.health["last_repair"] = {
            "at": now_iso, "component": name, "reason": reason, "via": "auto-repair",
        }
        self.health["updated_at_iso"] = now_iso
        self.log(f"AUTO-REPAIR component={name} reason={reason} restarts={comp['restarts']} total_repairs={self.health['repairs']}")

    def ensure_component(self, name: str, initial: bool = False, reason: str | None = None) -> bool:
        with self.lock:
            proc = self.procs.get(name)
            if proc is not None and proc.poll() is None:
                return True
            now = time.time()
            if now < self.next_retry.get(name, 0):
                return False
            if not initial:
                self._record_repair_locked(name, reason or "component was not running")
            ok = self._spawn_component_locked(name)
            self.health["components"][name]["attempted"] = True
            if ok:
                self.next_retry.pop(name, None)
            else:
                self.next_retry[name] = time.time() + 10
            self.write_health_locked()
            return ok

    def request_repair(self, name: str, reason: str) -> None:
        with self.lock:
            proc = self.procs.get(name)
            if proc is None or proc.poll() is not None:
                return
            self.pending_repairs[name] = reason
            self.log(f"repair requested for {name}: {reason}")
            try:
                proc.kill()
            except OSError:
                pass

    def supervise_children(self) -> None:
        with self.lock:
            names = ["sshd"]
            if self.tunnel_configured:
                names.append("cloudflared")
            for name in names:
                proc = self.procs.get(name)
                alive = proc is not None and proc.poll() is None
                comp = self.health["components"][name]
                if alive:
                    comp["alive"] = True
                    comp["pid"] = proc.pid
                    continue
                reason = None
                if proc is not None:
                    reason = self.pending_repairs.pop(name, f"process exited rc={proc.returncode}")
                elif comp.get("attempted"):
                    reason = self.pending_repairs.pop(name, "process not running")
                initial = not comp.get("attempted")
                if not initial and not reason:
                    reason = "component down"
                if time.time() < self.next_retry.get(name, 0):
                    continue
                self.ensure_component(name, initial=initial, reason=reason)

    def admin_repair(self, component: str) -> tuple[bool, str]:
        with self.lock:
            if component not in ("sshd", "cloudflared"):
                return False, "unknown component"
            prob = self.procs.get(component)
            if component == "cloudflared" and not self.tunnel_configured:
                return False, "cloudflared is not configured"
            if prob is None or prob.poll() is not None:
                return False, "component is not running"
            self.pending_repairs[component] = "admin-requested repair test"
            self.log(f"admin repair test requested for {component} pid={prob.pid}")
            # Kill shortly after returning so this HTTP response can flush;
            # killing cloudflared synchronously would cut the tunnel carrying it.
            def _delayed_kill(p=prob, c=component) -> None:
                time.sleep(0.5)
                try:
                    p.kill()
                    self.log(f"admin repair test: killed {c} pid={p.pid}")
                except OSError as exc:
                    self.log(f"admin repair test: kill {c} failed: {exc}")
            threading.Thread(target=_delayed_kill, daemon=True,
                             name=f"repair-{component}").start()
            return True, f"killing {component} pid={prob.pid} in 0.5s; auto-repair will restart it"

    def diagnostics(self) -> dict:
        """Protected debug snapshot: permissions, key fingerprints, sshd logs (no secrets)."""
        import base64
        with self.lock:
            users_cfg = dict(self.users)
        users = []
        for name, entry in users_cfg.items():
            info: dict = {"name": name, "configured_quota_mb": entry.get("quota_mb")}
            try:
                pw = pwd.getpwnam(name)
                info.update({"uid": pw.pw_uid, "gid": pw.pw_gid, "home": pw.pw_dir,
                             "shell": pw.pw_shell, "gecos": pw.pw_gecos})
            except KeyError:
                info["passwd_entry"] = "MISSING"
            home = C.user_home(name)
            auth = os.path.join(home, ".ssh", "authorized_keys")
            key_info: dict = {"path": auth}
            try:
                st = os.stat(auth)
                key_info.update({"exists": True, "mode": oct(st.st_mode & 0o777),
                                 "uid": st.st_uid, "gid": st.st_gid, "size": st.st_size})
                fingerprints = []
                with open(auth, "r", encoding="utf-8", errors="replace") as f:
                    lines = [ln.strip() for ln in f if ln.strip()]
                for line in lines:
                    parts = line.split()
                    # authorized_keys may start with options (comma list);
                    # the key type token is the first ssh-/ecdsa-/sk- token.
                    kidx = None
                    for i, tok in enumerate(parts[:2]):
                        if tok.startswith(("ssh-", "ecdsa-", "sk-")):
                            kidx = i
                            break
                    if kidx is None or kidx + 1 >= len(parts):
                        fingerprints.append("INVALID_LINE")
                        continue
                    try:
                        blob = base64.b64decode(parts[kidx + 1], validate=True)
                        digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
                        fingerprints.append("SHA256:" + digest)
                    except Exception:
                        fingerprints.append("INVALID_BLOB")
                key_info.update({"lines": len(lines), "fingerprints": fingerprints})
            except OSError as exc:
                key_info.update({"exists": False, "error": str(exc)})
            info["authorized_keys"] = key_info
            try:
                st = os.stat(home)
                info["home_stat"] = {"mode": oct(st.st_mode & 0o777), "uid": st.st_uid, "gid": st.st_gid}
            except OSError as exc:
                info["home_stat"] = {"error": str(exc)}
            try:
                res = subprocess.run(["passwd", "-S", name], capture_output=True, text=True, timeout=10)
                info["passwd_status"] = (res.stdout or res.stderr).strip()
            except Exception as exc:
                info["passwd_status"] = f"error: {exc}"
            try:
                res = subprocess.run(["namei", "-l", auth], capture_output=True, text=True, timeout=10)
                info["namei"] = (res.stdout or res.stderr).strip().splitlines()
            except Exception as exc:
                info["namei"] = [f"error: {exc}"]
            users.append(info)

        def tail(path: str, n: int = 140) -> list[str]:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    return [ln.rstrip("\n") for ln in f.readlines()[-n:]]
            except OSError:
                return []

        sshd_test = ""
        sshd_effective = ""
        try:
            res = subprocess.run([SSHD_BIN, "-t", "-f", self.ssh_config_path],
                                 capture_output=True, text=True, timeout=10)
            sshd_test = (res.stdout + res.stderr).strip() or f"rc={res.returncode}"
        except Exception as exc:
            sshd_test = f"error: {exc}"
        try:
            res = subprocess.run([SSHD_BIN, "-T", "-f", self.ssh_config_path],
                                 capture_output=True, text=True, timeout=10)
            wanted = ("port ", "listenaddress ", "hostkey ", "authorizedkeysfile ",
                      "allowusers ", "denyusers ", "permitrootlogin ", "passwordauthentication ",
                      "pubkeyauthentication ", "usepam ", "strictmodes ", "loglevel ",
                      "subsystem ", "allowtcpforwarding ", "permittunnel ")
            sshd_effective = "\n".join(
                ln for ln in res.stdout.splitlines() if ln.lower().startswith(wanted)
            )
        except Exception as exc:
            sshd_effective = f"error: {exc}"
        config_text = ""
        try:
            with open(self.ssh_config_path, "r", encoding="utf-8") as f:
                config_text = f.read()
        except OSError as exc:
            config_text = f"error: {exc}"
        sshd_raw = tail(os.path.join(C.log_dir(), "sshd.log"), 4000)
        sshd_filtered = []
        for ln in sshd_raw:
            low = ln.lower()
            if "kex_exchange_identification: connection closed by remote host" in low:
                continue
            if low.startswith("connection closed by 127.0.0.1 port"):
                continue
            if "connection from 127.0.0.1 port" in low and "rdomain" in low:
                continue
            sshd_filtered.append(ln)
        sshd_version = ""
        try:
            res = subprocess.run([SSHD_BIN, "-V"], capture_output=True, text=True, timeout=10)
            sshd_version = (res.stderr or res.stdout).strip()
        except Exception as exc:
            sshd_version = f"error: {exc}"
        return {
            "sshd_version": sshd_version,
            "users": users,
            "sshd_test": sshd_test,
            "sshd_effective": sshd_effective,
            "sshd_config": config_text,
            "logs": {
                "sshd": sshd_filtered[-400:],
                "sshd_raw_lines": len(sshd_raw),
                "cloudflared": tail(os.path.join(C.log_dir(), "cloudflared.log"), 40),
                "gateway": tail(os.path.join(C.log_dir(), "gateway.log"), 80),
            },
            "host_key_fingerprint": self.host_fingerprint,
        }

    # ------------------------------------------------------------------ quota monitor
    def quota_scan_once(self) -> None:
        with self.lock:
            users = dict(self.users)
        usage: dict = {}
        over_list: list[str] = []
        for name, entry in users.items():
            home = C.user_home(name)
            quota_mb = int(entry.get("quota_mb", C.default_quota_mb()))
            quota_bytes = quota_mb * 1024 * 1024
            used = C.directory_usage(home)
            try:
                uid = pwd.getpwnam(name).pw_uid
            except KeyError:
                continue
            cleanup_active = C.cleanup_session_active(uid)
            over = used > quota_bytes
            if over:
                over_list.append(name)
                if not cleanup_active:
                    killed = C.kill_user_processes(uid)
                    if killed:
                        self.record_quota_kill(name, used, quota_bytes, killed)
            usage[name] = {
                "used_bytes": used,
                "quota_mb": quota_mb,
                "quota_bytes": quota_bytes,
                "percent": round(used * 100.0 / quota_bytes, 1) if quota_bytes else 0.0,
                "over_quota": over,
                "cleanup_active": cleanup_active,
                "home": home,
                "updated_at": C.iso_time(),
            }
        self.update_usage(usage, over_list, write=True)

    # ------------------------------------------------------------------ health checks
    def live_health(self) -> dict:
        with self.lock:
            sshd_proc = self.procs.get("sshd")
            cf_proc = self.procs.get("cloudflared")
            sshd_alive = sshd_proc is not None and sshd_proc.poll() is None
            cf_alive = cf_proc is not None and cf_proc.poll() is None
            http_alive = bool(self.http_threads) and all(t.is_alive() for t in self.http_threads)
            last_check = self.health.get("last_check_iso")
            checks = int(self.health.get("checks", 0))
            repairs = int(self.health.get("repairs", 0))
            interval = int(self.health.get("interval_sec", C.health_interval_sec()))
        port_open = check_tcp("127.0.0.1", SSH_PORT, 0.5) if sshd_alive else False
        t_ready, conns = tunnel_state(0.5) if cf_alive else (False, None)
        ok = bool(sshd_alive and port_open and cf_alive and t_ready and http_alive)
        return {
            "ok": ok,
            "sshd": {"alive": sshd_alive, "port_open": port_open},
            "cloudflared": {"alive": cf_alive, "tunnel_ready": t_ready, "connections": conns},
            "http": {"alive": http_alive},
            "interval_sec": interval,
            "checks": checks,
            "repairs": repairs,
            "last_deep_check": last_check,
        }

    def run_deep_health_check(self) -> None:
        interval = C.health_interval_sec()
        with self.lock:
            checks = int(self.health.get("checks", 0)) + 1
            self.health["checks"] = checks
        net = C.refresh_net_cache(timeout=0.8, write=True)
        with self.lock:
            sshd_proc = self.procs.get("sshd")
            cf_proc = self.procs.get("cloudflared")
            sshd_alive = sshd_proc is not None and sshd_proc.poll() is None
            cf_alive = cf_proc is not None and cf_proc.poll() is None
            started_cf = self.started_mono.get("cloudflared", 0.0)
        port_open = check_tcp("127.0.0.1", SSH_PORT, 0.6) if sshd_alive else False
        t_ready, conns = tunnel_state(0.7) if cf_alive else (False, None)
        with self.lock:
            http_alive = bool(self.http_threads) and all(t.is_alive() for t in self.http_threads)
        ok = bool(sshd_alive and port_open and cf_alive and t_ready and http_alive and self.tunnel_configured)
        now = time.time()
        iso = C.iso_time(now)
        next_iso = C.iso_time(now + interval)
        with self.lock:
            h = self.health
            h["ok"] = ok
            h["last_check"] = now
            h["last_check_iso"] = iso
            h["next_check"] = now + interval
            h["next_check_iso"] = next_iso
            h["interval_sec"] = interval
            h["updated_at_iso"] = iso
            comps = h["components"]
            comps["sshd"].update({
                "alive": sshd_alive,
                "pid": sshd_proc.pid if sshd_alive and sshd_proc else None,
                "port_open": port_open,
            })
            comps["cloudflared"].update({
                "alive": cf_alive,
                "pid": cf_proc.pid if cf_alive and cf_proc else None,
                "tunnel_ready": t_ready,
                "connections": conns,
            })
            ports = []
            for srv in self.http_servers:
                try:
                    ports.append(int(srv.server_address[1]))
                except Exception:
                    pass
            comps["http"].update({"alive": http_alive, "ports": ports})
            self.net = net
            self.write_health_locked()
            repairs = h.get("repairs", 0)
        self.log(f"healthcheck #{checks} ok={ok} sshd={sshd_alive}/{port_open} cloudflared={cf_alive}/{t_ready} http={http_alive} repairs={repairs}")
        if sshd_alive and not port_open:
            self.request_repair("sshd", "deep health check: sshd alive but port 22 is closed")
        if cf_alive and not t_ready and started_cf and (time.time() - started_cf) > 15:
            self.request_repair("cloudflared", "deep health check: tunnel not ready")

    def build_status(self) -> dict:
        resources = C.collect_resources()
        with self.lock:
            users = dict(self.users)
            usage = {k: dict(v) for k, v in self.usage.items()}
            health = copy.deepcopy(self.health)
            net = copy.deepcopy(self.net)
            fp = self.host_fingerprint
            for name in ("sshd", "cloudflared"):
                proc = self.procs.get(name)
                alive = proc is not None and proc.poll() is None
                comp = health.get("components", {}).get(name, {})
                comp["alive"] = alive
                comp["pid"] = proc.pid if alive and proc is not None else None
            http_alive = bool(self.http_threads) and all(t.is_alive() for t in self.http_threads)
            health.setdefault("components", {}).setdefault("http", {})["alive"] = http_alive
        user_stats = []
        for name, entry in users.items():
            quota_mb = int(entry.get("quota_mb", C.default_quota_mb()))
            quota_bytes = quota_mb * 1024 * 1024
            u = usage.get(name, {})
            used = int(u.get("used_bytes", 0))
            percent = round(used * 100.0 / quota_bytes, 1) if quota_bytes else 0.0
            user_stats.append({
                "name": name,
                "home": C.user_home(name),
                "quota_mb": quota_mb,
                "quota_bytes": quota_bytes,
                "used_bytes": used,
                "percent": percent,
                "over_quota": used > quota_bytes,
                "cleanup_active": bool(u.get("cleanup_active")),
            })
        health.setdefault("interval_sec", C.health_interval_sec())
        health.setdefault("quota", {"interval_sec": C.quota_interval_sec(), "over_quota": []})
        return {
            "gateway": {
                "version": C.VERSION,
                "ssh_host": C.ssh_hostname(),
                "web_host": C.web_hostname(),
                "ssh_port": SSH_PORT,
                "mode": "ssh-over-cloudflare-tunnel",
                "generated_at": C.iso_time(),
            },
            "network": net,
            "resources": resources,
            "users": user_stats,
            "health": health,
            "host_key_fingerprint": fp,
            "current_user": None,
        }

    # ------------------------------------------------------------------ HTTP servers
    def start_http_servers(self) -> None:
        ports: list[int] = []
        env_port = os.environ.get("PORT", "").strip()
        for candidate in (int(env_port) if env_port.isdigit() else 0, LOCAL_HTTP_PORT):
            if candidate and candidate not in ports:
                ports.append(candidate)
        bound: list[int] = []
        for port in ports:
            try:
                srv = GatewayHTTPServer(("0.0.0.0", port), GatewayHandler)
                srv.runtime = self
                thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.4},
                                          daemon=True, name=f"http-{port}")
                thread.start()
                self.http_servers.append(srv)
                self.http_threads.append(thread)
                bound.append(port)
            except OSError as exc:
                self.log(f"HTTP bind failed on port {port}: {exc}")
        with self.lock:
            self.health["components"]["http"].update({"alive": bool(bound), "ports": bound})
        self.log(f"HTTP status/login server listening on port(s): {bound}")

    def shutdown(self) -> None:
        self.stop_event.set()
        for srv in list(self.http_servers):
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        with self.lock:
            for name, proc in list(self.procs.items()):
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            deadline = time.time() + 4
            for name, proc in list(self.procs.items()):
                if proc is None:
                    continue
                left = max(0.0, deadline - time.time())
                try:
                    proc.wait(timeout=left)
                except Exception:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            for name in list(self.log_handles):
                self._close_log_handle_locked(name)
        self.log("gateway stopped")


def shutil_which(name: str) -> str | None:
    import shutil
    return shutil.which(name)


# --------------------------------------------------------------------------- HTTP handler
class GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SSHGateway/1.0"
    server: GatewayHTTPServer

    def log_message(self, fmt, *args):  # silence default request logging (health checks are frequent)
        return

    def _send(self, code: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, indent=2).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        runtime: GatewayRuntime = self.server.runtime
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path == "/health":
                live = runtime.live_health()
                self._json(200 if live.get("ok") else 503, live)
                return
            if path == "/api/status":
                self._json(200, runtime.build_status())
                return
            if path in ("/", "/index.html"):
                page = gwweb.render_html(runtime.build_status())
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8",
                           extra={"Content-Security-Policy":
                                  "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src data:"})
                return
            if path == "/motd":
                text = gwweb.render_motd(runtime.build_status(), color=False, user=None)
                self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8")
                return
            if path == "/admin/diagnostics":
                expected = os.environ.get("GATEWAY_ADMIN_TOKEN", "")
                if not expected:
                    self._json(404, {"error": "not found"})
                    return
                got = self.headers.get("X-Admin-Token", "")
                if not hmac.compare_digest(got.encode("utf-8"), expected.encode("utf-8")):
                    self._json(403, {"error": "forbidden"})
                    return
                self._json(200, runtime.diagnostics())
                return
            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return
            self._json(404, {"error": "not found"})
        except Exception as exc:
            runtime.log(f"HTTP GET error path={path}: {exc}")
            self._json(500, {"error": "internal error"})

    def do_POST(self):
        runtime: GatewayRuntime = self.server.runtime
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != "/admin/repair":
            self._json(404, {"error": "not found"})
            return
        expected = os.environ.get("GATEWAY_ADMIN_TOKEN", "")
        if not expected:
            self._json(404, {"error": "not found"})
            return
        got = self.headers.get("X-Admin-Token", "")
        if not hmac.compare_digest(got.encode("utf-8"), expected.encode("utf-8")):
            self._json(403, {"error": "forbidden"})
            return
        qs = urllib.parse.parse_qs(parsed.query)
        component = (qs.get("component") or [""])[0]
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length > 0 and length <= 4096:
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if isinstance(body, dict) and body.get("component"):
                    component = str(body["component"])
            except Exception:
                pass
        ok, message = runtime.admin_repair(component)
        self._json(200 if ok else 409, {"ok": ok, "component": component, "message": message})
        if ok:
            runtime.log(f"admin repair endpoint: {message}")


# --------------------------------------------------------------------------- loops
def quota_loop(runtime: GatewayRuntime) -> None:
    while not runtime.stop_event.is_set():
        try:
            runtime.quota_scan_once()
        except Exception as exc:
            runtime.log(f"quota monitor error: {exc}")
        if runtime.stop_event.wait(C.quota_interval_sec()):
            break


def deep_health_loop(runtime: GatewayRuntime) -> None:
    interval = C.health_interval_sec()
    with runtime.lock:
        runtime.health["next_check"] = time.time() + 8
        runtime.health["next_check_iso"] = C.iso_time(time.time() + 8)
        runtime.write_health_locked()
    if runtime.stop_event.wait(8.0):
        return
    while not runtime.stop_event.is_set():
        try:
            runtime.run_deep_health_check()
        except Exception as exc:
            runtime.log(f"deep health check error: {exc}")
        nxt = time.time() + interval
        with runtime.lock:
            runtime.health["next_check"] = nxt
            runtime.health["next_check_iso"] = C.iso_time(nxt)
            runtime.write_health_locked()
        if runtime.stop_event.wait(max(0.1, nxt - time.time())):
            break


# --------------------------------------------------------------------------- main
def main() -> int:
    runtime = GatewayRuntime()
    C.ensure_layout()
    try:
        os.chmod(C.log_dir(), 0o700)
    except OSError:
        pass
    runtime.log(f"SSH Gateway v{C.VERSION} starting (data={C.data_dir()}, ssh_host={C.ssh_hostname()})")
    if os.geteuid() != 0:
        runtime.log("WARNING: not running as root; cannot manage sshd users or bind port 22")
    users = C.merged_users_config()
    if not users:
        runtime.log("WARNING: no valid users configured (set GATEWAY_USERS JSON with at least one pubkey)")
    C.write_users_file(users)
    runtime.users = users
    try:
        sync_linux_users(users, runtime)
    except Exception as exc:
        runtime.log(f"user sync error: {exc}")
    try:
        runtime.host_fingerprint = ensure_host_keys(runtime)
        runtime.health["host_key_fingerprint"] = runtime.host_fingerprint
    except Exception as exc:
        runtime.log(f"host key error: {exc}")
    try:
        runtime.ssh_config_path = write_sshd_config(users)
    except Exception as exc:
        runtime.log(f"sshd config error: {exc}")
    try:
        runtime.net = C.refresh_net_cache(timeout=0.8, write=True)
    except Exception as exc:
        runtime.log(f"network info error: {exc}")
    runtime.start_http_servers()
    runtime.ensure_component("sshd", initial=True)
    if runtime.tunnel_configured:
        runtime.ensure_component("cloudflared", initial=True)
    else:
        runtime.log("TUNNEL_TOKEN not set; cloudflared will not start")
    try:
        runtime.quota_scan_once()
    except Exception as exc:
        runtime.log(f"initial quota scan error: {exc}")

    def _on_signal(signum, _frame):
        runtime.log(f"received signal {signum}; stopping")
        runtime.stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    quota_thread = threading.Thread(target=quota_loop, args=(runtime,), daemon=True, name="quota-monitor")
    health_thread = threading.Thread(target=deep_health_loop, args=(runtime,), daemon=True, name="deep-health")
    quota_thread.start()
    health_thread.start()
    runtime.log(f"watchdog active: deep health check every {C.health_interval_sec()}s, quota monitor every {C.quota_interval_sec():g}s, crash supervisor 1s")
    try:
        while not runtime.stop_event.wait(1.0):
            try:
                runtime.supervise_children()
            except Exception as exc:
                runtime.log(f"supervisor error: {exc}")
    finally:
        runtime.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
