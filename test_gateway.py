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
    # cleanup session detection on non-Linux is False
    if not os.path.isdir("/proc"):
        check("cleanup_session_active false without /proc", C.cleanup_session_active(12345) is False)

    print(f"\n{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    raise SystemExit(rc)
