#!/usr/bin/env python3
"""Local unit tests for the SSH gateway pure helpers (run on any OS)."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="sshgw-test-")
os.environ["GATEWAY_DATA_DIR"] = TMP

import gwcommon as C  # noqa: E402
import gwweb  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"PASS  {name}")
    else:
        FAIL += 1
        print(f"FAIL  {name}  {detail}")


def main() -> int:
    key1 = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBmfr3m9iWCf4pyhrJXRSyxabSjBDSk24NwB+/Pst+fF "
            "termius-calm-bird")
    key2 = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIK26PJQbvKUUvlWU2//NJcVxnTanOdTZASec2ouss4dd "
            "termius-calm-bird")

    # validation / keys
    check("valid username", C.valid_username("admin") and C.valid_username("user_1-x"))
    check("reject bad usernames", not C.valid_username("root")
          and not C.valid_username("Bad Name") and not C.valid_username("../x"))
    keys = C.normalize_pubkeys(key1 + "\n" + key1 + "\n" + key2 + "\nnot-a-key\ngarbage")
    check("normalize pubkeys dedup/validate", len(keys) == 2, str(keys))
    check("reject invalid base64 key", C.normalize_pubkeys("ssh-ed25519 !!!bad!!! x") == [])

    # config merge: file + env override
    os.makedirs(C.config_dir(), exist_ok=True)
    C.write_users_file({"admin": {"pubkeys": [key1], "quota_mb": 128}})
    os.environ["GATEWAY_USERS"] = json.dumps({"admin": {"quota_mb": 64}, "nobody2": {"pubkeys": [key2], "quota_mb": 10}})
    merged = C.merged_users_config()
    check("merge keeps file key when env only quota", merged["admin"]["pubkeys"] == [key1])
    check("merge applies env quota", merged["admin"]["quota_mb"] == 64)
    check("merge adds env user", merged["nobody2"]["quota_mb"] == 10 and merged["nobody2"]["pubkeys"] == [key2])
    C.write_users_file(merged)
    check("persisted users.json roundtrip", C.read_users_file()["admin"]["quota_mb"] == 64)
    check("quota_for_user", C.quota_for_user("admin") == 64)

    # formatting
    check("format_bytes", C.format_bytes(0) == "0 B" and C.format_bytes(1536) == "1.5 KB"
          and C.format_bytes(5 * 1024 ** 3) == "5.0 GB")
    check("format_duration", C.format_duration(65) == "1m 5s" and C.format_duration(90061) == "1d 1h 1m")

    # directory usage
    home = os.path.join(TMP, "users", "admin")
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, "data.bin"), "wb") as f:
        f.write(b"x" * 4096)
    used = C.directory_usage(home)
    check("directory_usage counts bytes", used >= 4096, str(used))

    # offline status + renderers
    C.ensure_layout()
    usage = {"admin": {"used_bytes": 2048, "quota_mb": 64, "quota_bytes": 64 * 1048576,
                       "percent": 0.0, "over_quota": False, "cleanup_active": False,
                       "home": home, "updated_at": C.iso_time()}}
    C.atomic_write_json(C.usage_file(), {"updated_at": time.time(), "users": usage}, mode=0o644)
    health = {
        "ok": True, "interval_sec": 60, "checks": 3, "repairs": 1,
        "last_check": time.time(), "last_check_iso": "2026-12-18T12:00:00Z",
        "next_check_iso": "2026-12-18T12:01:00Z",
        "last_repair": {"at": "2026-12-18T11:59:00Z", "component": "cloudflared", "reason": "test"},
        "components": {"sshd": {"alive": True, "pid": 10}, "cloudflared": {"alive": True, "pid": 11, "tunnel_ready": True}},
        "host_key_fingerprint": "SHA256:testfingerprint",
    }
    C.atomic_write_json(C.health_file(), health, mode=0o644)
    net = {
        "ssh_host": "ssh.commandor.my.id", "web_host": "gateway.commandor.my.id",
        "edge_ipv6": ["2606:4700:3031::ac43:9dc4"], "edge_ipv4": ["104.21.89.96"],
        "container_ipv6": [], "egress_ip": "203.0.113.10", "egress_family": "ipv4",
        "updated_at": time.time(),
    }
    C.atomic_write_json(C.net_cache_file(), net, mode=0o644)
    status = C.collect_status_offline(username="admin")
    status["gateway"]["version"] = C.VERSION
    check("offline status has ipv6", status["network"]["edge_ipv6"][0] == "2606:4700:3031::ac43:9dc4")
    check("offline status uses cached usage", status["users"][0]["used_bytes"] == 2048)
    check("offline status health", status["health"]["repairs"] == 1)
    motd = gwweb.render_motd(status, color=False, user="admin")
    for needle in ("SSH GATEWAY", "ssh.commandor.my.id", "2606:4700:3031::ac43:9dc4",
                   "Memory", "Disk", "HEALTHY", "checks=3 repairs=1", "quota"):
        check(f"motd contains {needle!r}", needle in motd)
    color_motd = gwweb.render_motd(status, color=True, user="admin")
    check("motd color has ansi", "\033[" in color_motd)
    page = gwweb.render_html(status)
    for needle in ("SSH Gateway", "ssh.commandor.my.id", "2606:4700:3031::ac43:9dc4",
                   "HEALTHY", "gateway.commandor.my.id", "admin", "64 MB", "cloudflared"):
        check(f"html contains {needle!r}", needle in page)
    # HTML escaping
    bad = json.loads(json.dumps(status))
    bad["gateway"]["ssh_host"] = "<script>alert(1)</script>"
    escaped = gwweb.render_html(bad)
    check("html escapes injected host", "<script>alert(1)</script>" not in escaped
          and "&lt;script&gt;alert(1)&lt;/script&gt;" in escaped)
    # degraded status renders
    bad_health = json.loads(json.dumps(status))
    bad_health["health"]["ok"] = False
    bad_health["health"]["last_repair"] = None
    bad_health["users"][0]["over_quota"] = True
    check("html degraded renders", "DEGRADED" in gwweb.render_html(bad_health))
    check("motd degraded renders", "DEGRADED" in gwweb.render_motd(bad_health))

    # process scanning: fake /proc tree skips other uids and ppid-0 host processes
    fake_proc = os.path.join(TMP, "proc")
    def _mkpid(pid: int, uid: int, ppid: int) -> None:
        pdir = os.path.join(fake_proc, str(pid))
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "status"), "w", encoding="utf-8") as fh:
            fh.write(f"Name:\ttest\nPPid:\t{ppid}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    _mkpid(100, 1000, 50)
    _mkpid(101, 1000, 0)   # host-injected (e.g. /portdetectorv2)
    _mkpid(102, 0, 50)
    _mkpid(103, 1000, 1)
    os.makedirs(os.path.join(fake_proc, "self"), exist_ok=True)
    found = sorted(C.user_process_pids(1000, fake_proc))
    check("user_process_pids filters uid and ppid 0", found == [100, 103], str(found))
    check("user_process_pids missing proc dir", C.user_process_pids(1000, os.path.join(TMP, "none")) == [])

    # kill_user_processes: EPERM falls back to uid-drop helper (no CAP_KILL case)
    orig_scan = C.user_process_pids
    orig_kill = os.kill
    orig_run = C.subprocess.run
    had_setuid = hasattr(os, "setuid")
    orig_setuid = getattr(os, "setuid", None)
    had_sigkill = hasattr(C.signal, "SIGKILL")
    seen_args: list = []

    class _FakeRes:
        stdout = "1\n"

    def _fake_run(args, **kw):
        seen_args.append(list(args))
        return _FakeRes()

    def _deny_kill(pid, sig):
        raise PermissionError("no CAP_KILL")

    C.user_process_pids = lambda uid, proc="/proc": [4242]
    os.kill = _deny_kill
    C.subprocess.run = _fake_run
    if not had_setuid:
        os.setuid = lambda uid: None  # type: ignore[attr-defined]
    if not had_sigkill:
        C.signal.SIGKILL = 9  # type: ignore[attr-defined]
    try:
        nk = C.kill_user_processes(1000)
    finally:
        C.user_process_pids = orig_scan
        os.kill = orig_kill
        C.subprocess.run = orig_run
        if not had_setuid:
            delattr(os, "setuid")
        else:
            os.setuid = orig_setuid  # type: ignore[attr-defined]
        if not had_sigkill:
            delattr(C.signal, "SIGKILL")
    check("kill_user_processes falls back to helper on EPERM",
          nk == 1 and seen_args and seen_args[0][-2:] == ["1000", "4242"],
          f"n={nk} args={seen_args}")

    # cleanup_session_active: genuine privsep chain accepted, user decoy rejected
    clean_cmd = b"python3\x00/usr/local/bin/gwshell.py\x00--cleanup-session\x00"

    def _mkproc(root: str, pid: int, name: str, ruid: int, euid: int, ppid: int, cmdline: bytes = b"") -> None:
        pdir = os.path.join(root, str(pid))
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "status"), "w", encoding="utf-8") as fh:
            fh.write(f"Name:\t{name}\nPPid:\t{ppid}\nUid:\t{ruid}\t{euid}\t{euid}\t{euid}\n")
        if cmdline:
            with open(os.path.join(pdir, "cmdline"), "wb") as fh:
                fh.write(cmdline)

    fproc_ok = os.path.join(TMP, "proc-ok")
    _mkproc(fproc_ok, 300, "sshd", 0, 0, 1, b"sshd: /usr/sbin/sshd -D\x00")
    _mkproc(fproc_ok, 400, "sshd", 1000, 1000, 300, b"sshd: admin@pts/0\x00")
    _mkproc(fproc_ok, 500, "python3", 1000, 1000, 400, clean_cmd)
    check("cleanup_session_active accepts privsep chain",
          C.cleanup_session_active(1000, fproc_ok) is True)

    fproc_decoy = os.path.join(TMP, "proc-decoy")
    _mkproc(fproc_decoy, 300, "sshd", 0, 0, 1, b"sshd: /usr/sbin/sshd -D\x00")
    _mkproc(fproc_decoy, 400, "sshd", 1000, 1000, 300, b"sshd: admin@pts/0\x00")
    _mkproc(fproc_decoy, 401, "bash", 1000, 1000, 400, b"bash\x00")
    _mkproc(fproc_decoy, 510, "python3", 1000, 1000, 401, clean_cmd)
    check("cleanup_session_active rejects shell-spawned decoy",
          C.cleanup_session_active(1000, fproc_decoy) is False)

    fproc_other = os.path.join(TMP, "proc-other")
    _mkproc(fproc_other, 300, "sshd", 0, 0, 1, b"sshd: /usr/sbin/sshd -D\x00")
    _mkproc(fproc_other, 400, "sshd", 1000, 1000, 300, b"sshd: admin@pts/0\x00")
    _mkproc(fproc_other, 500, "python3", 1000, 1000, 400, clean_cmd)
    check("cleanup_session_active scoped to uid", C.cleanup_session_active(2000, fproc_other) is False)

    # cleanup session detection on non-Linux is False
    if not os.path.isdir("/proc"):
        check("cleanup_session_active false without /proc", C.cleanup_session_active(12345) is False)

    # admin guards (user-manager API validation, pure helpers)
    saved_env_users = os.environ.get("GATEWAY_USERS")
    os.environ["GATEWAY_USERS"] = json.dumps({"boss": {"pubkeys": [key2], "quota_mb": 32}})
    env_names = C.env_user_names()
    check("env_user_names parses GATEWAY_USERS", env_names == ["boss"], str(env_names))
    os.environ["GATEWAY_USERS"] = "{not json"
    check("env_user_names ignores invalid JSON", C.env_user_names() == [])
    os.environ["GATEWAY_USERS"] = json.dumps({"boss": {"pubkeys": [key2], "quota_mb": 32}})
    file_users = C.read_users_file()
    check("upsert: reserved username rejected",
          C.admin_upsert_error("root", [key1], 64, env_names, file_users)[1] == 400)
    check("upsert: env user rejected (409)",
          C.admin_upsert_error("boss", [key1], 64, env_names, file_users)[1] == 409)
    check("upsert: invalid keys rejected",
          C.admin_upsert_error("newbie", "!!!bad!!! x", 64, env_names, file_users)[1] == 400)
    check("upsert: quota out of range rejected",
          C.admin_upsert_error("newbie", [key1], 99999, env_names, file_users)[1] == 400
          and C.admin_upsert_error("newbie", [key1], 0, env_names, file_users) is not None)
    check("upsert: quota-only update of missing user -> 404",
          C.admin_upsert_error("ghost", None, 64, env_names, file_users)[1] == 404)
    check("upsert: new user with keys+quota accepted",
          C.admin_upsert_error("newbie", [key1], 64, env_names, file_users) is None)
    check("upsert: keys-only update of existing user accepted",
          C.admin_upsert_error("admin", [key2], None, env_names, file_users) is None)
    check("delete: env user rejected (409)",
          C.admin_delete_error("boss", env_names, file_users, 3)[1] == 409)
    check("delete: unknown file user -> 404",
          C.admin_delete_error("ghost", env_names, file_users, 3)[1] == 404)
    check("delete: last user rejected (409)",
          C.admin_delete_error("admin", env_names, {"admin": {"pubkeys": [key1]}}, 1)[1] == 409)
    check("delete: valid removal accepted",
          C.admin_delete_error("nobody2", env_names, file_users, 3) is None)
    if saved_env_users is None:
        os.environ.pop("GATEWAY_USERS", None)
    else:
        os.environ["GATEWAY_USERS"] = saved_env_users

    # admin manager page
    admin_status = json.loads(json.dumps(status))
    admin_status["relay"] = {"tailscale": {"configured": True, "alive": True,
                                           "address": "gw.example.ts.net", "funnel": True,
                                           "funnel_port": 22, "bootstrapping": False}}
    page2 = gwweb.render_admin(admin_status)
    for needle in ("SSH Gateway Manager", "GATEWAY_ADMIN_TOKEN", "gw.example.ts.net",
                   "Tailscale direct", "127.0.0.1:2222", "cloudflared access tcp"):
        check(f"admin page contains {needle!r}", needle in page2)
    evil = json.loads(json.dumps(status))
    evil["gateway"]["ssh_host"] = "x</script><script>bad</script>"
    evil_page = gwweb.render_admin(evil)
    check("admin page escapes embedded status", "</script><script>bad" not in evil_page)
    check("admin page renders without relay block",
          "SSH Gateway Manager" in gwweb.render_admin(status))

    print(f"\n{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    raise SystemExit(rc)
