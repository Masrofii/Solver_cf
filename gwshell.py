#!/usr/bin/env python3
"""SSH Gateway shell wrapper: resource limits, MOTD, and restricted cleanup shell."""
from __future__ import annotations

import argparse
import glob
import os
import pwd
import resource
import shlex
import shutil
import subprocess
import sys
import time

import gwcommon as C
import gwweb

CLEANUP_ALLOWED = {
    "ls": "/bin/ls", "du": "/usr/bin/du", "df": "/bin/df", "rm": "/bin/rm",
    "rmdir": "/bin/rmdir", "pwd": "/bin/pwd", "cat": "/bin/cat",
    "head": "/usr/bin/head", "tail": "/usr/bin/tail", "wc": "/usr/bin/wc",
    "stat": "/usr/bin/stat",
}


def _user_context():
    uid = os.getuid()
    pw = pwd.getpwuid(uid)
    username = pw.pw_name
    home = pw.pw_dir or C.user_home(username)
    quota_mb = C.quota_for_user(username)
    return uid, username, home, quota_mb


def _set_limits(quota_mb: int) -> None:
    quota_bytes = max(1, quota_mb) * 1024 * 1024
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (quota_bytes, quota_bytes))
    except (ValueError, OSError):
        pass
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ValueError, OSError):
        pass


def _which(name: str) -> str | None:
    return shutil.which(name, path="/usr/bin:/bin:/usr/sbin:/sbin")


def _validate_path(cwd: str, home: str, arg: str) -> None:
    candidate = arg if os.path.isabs(arg) else os.path.join(cwd, arg)
    home_real = os.path.realpath(home)
    real = os.path.realpath(candidate)
    if real != home_real and not real.startswith(home_real + os.sep):
        raise PermissionError(f"path outside your folder is not allowed: {arg}")


def _expand_arg(cwd: str, home: str, arg: str) -> list[str]:
    if not arg:
        return [arg]
    if any(ch in arg for ch in "*?["):
        pattern = arg if os.path.isabs(arg) else os.path.join(cwd, arg)
        matches = sorted(glob.glob(pattern))
        if not matches:
            _validate_path(cwd, home, arg)
            return [arg]
        out = []
        for match in matches:
            _validate_path(cwd, home, match)
            out.append(match)
        return out
    _validate_path(cwd, home, arg)
    return [arg]


def _cleanup_loop(username: str, home: str, quota_mb: int) -> int:
    quota_bytes = quota_mb * 1024 * 1024
    try:
        os.chdir(home)
    except OSError:
        pass
    cwd = os.getcwd()
    used = C.directory_usage(home)
    print("=" * 78)
    print("  DISK QUOTA EXCEEDED — RESTRICTED CLEANUP MODE")
    print(f"  User: {username}   Used: {C.format_bytes(used)} / Quota: {quota_mb} MB")
    print("  Write access is blocked. Delete files to get back under quota.")
    print("  Allowed: ls, du, df, rm, rmdir, pwd, cd, cat, head, tail, wc, stat, exit")
    print("  Example:  ls -la   then   rm -rf bigfile   then   exit")
    print("=" * 78)
    while True:
        try:
            sys.stdout.write("gw-quota> ")
            sys.stdout.flush()
            line = sys.stdin.readline()
        except KeyboardInterrupt:
            print()
            continue
        if not line:
            print()
            break
        line = line.strip()
        if not line:
            continue
        try:
            argv = shlex.split(line)
        except ValueError as exc:
            print(f"parse error: {exc}")
            continue
        if not argv:
            continue
        cmd = argv[0]
        args = argv[1:]
        if cmd in ("exit", "quit", "logout"):
            break
        if cmd == "help":
            print("Allowed commands: " + ", ".join(sorted(CLEANUP_ALLOWED)) + ", cd, exit")
            print("All file paths must stay inside " + home)
            continue
        if cmd == "cd":
            target = args[0] if args else home
            try:
                candidate = target if os.path.isabs(target) else os.path.join(cwd, target)
                real = os.path.realpath(candidate)
                home_real = os.path.realpath(home)
                if real != home_real and not real.startswith(home_real + os.sep):
                    raise PermissionError("outside your folder")
                if not os.path.isdir(real):
                    print(f"cd: not a directory: {target}")
                    continue
                cwd = real
            except PermissionError as exc:
                print(f"cd: denied: {exc}")
            continue
        if cmd not in CLEANUP_ALLOWED:
            print(f"denied: '{cmd}' is not available in cleanup mode")
            continue
        exe = _which(cmd) or CLEANUP_ALLOWED[cmd]
        try:
            final_args: list[str] = []
            skip_next = False
            for arg in args:
                if skip_next:
                    skip_next = False
                    final_args.append(arg)
                    continue
                if arg.startswith("-"):
                    if arg.startswith("--files0-from"):
                        raise PermissionError("option not allowed in cleanup mode")
                    if arg in ("-n", "-c") and cmd in ("head", "tail"):
                        skip_next = True
                    final_args.append(arg)
                    continue
                final_args.extend(_expand_arg(cwd, home, arg))
        except PermissionError as exc:
            print(f"denied: {exc}")
            continue
        try:
            subprocess.run([exe] + final_args, cwd=cwd, timeout=300)
        except subprocess.TimeoutExpired:
            print("command timed out")
        except OSError as exc:
            print(f"error: {exc}")
        used = C.directory_usage(home)
        over = used > quota_bytes
        state = "OVER QUOTA" if over else "quota OK"
        print(f"[{state}] used {C.format_bytes(used)} / {quota_mb} MB")
        if not over:
            print("You are back under quota. Type `exit`, then reconnect for a normal shell.")
    print("Leaving cleanup mode.")
    return 0


def run_interactive() -> int:
    uid, username, home, quota_mb = _user_context()
    quota_bytes = quota_mb * 1024 * 1024
    try:
        os.chdir(home)
    except OSError:
        pass
    used = C.directory_usage(home)
    if used > quota_bytes:
        script = os.path.realpath(__file__)
        os.execv(sys.executable, [sys.executable, script, "--cleanup-session"])
    _set_limits(quota_mb)
    try:
        status = C.collect_status_offline(username=username)
        color = bool(sys.stdout.isatty() and not os.environ.get("NO_COLOR"))
        sys.stdout.write(gwweb.render_motd(status, color=color, user=username))
        sys.stdout.flush()
    except Exception as exc:  # never block login because of MOTD issues
        sys.stdout.write(f"SSH Gateway · {C.ssh_hostname()} · {username} (MOTD error: {exc})\n")
        sys.stdout.flush()
    env = os.environ.copy()
    env["GW_QUOTA_MB"] = str(quota_mb)
    env.setdefault("PS1", "\\u@gw:\\w\\$ ")
    if sys.stdin.isatty() and sys.stdout.isatty():
        os.execvpe("/bin/bash", ["/bin/bash", "-i"], env)
    else:
        os.execvpe("/bin/bash", ["/bin/bash"], env)
    return 0


def run_command(command: str) -> int:
    uid, username, home, quota_mb = _user_context()
    quota_bytes = quota_mb * 1024 * 1024
    try:
        os.chdir(home)
    except OSError:
        pass
    used = C.directory_usage(home)
    if used > quota_bytes:
        sys.stderr.write(
            f"Disk quota exceeded: {C.format_bytes(used)} / {quota_mb} MB for {username}.\n"
            f"Open an interactive session (ssh -t {username}@<host>) to use the cleanup shell.\n"
        )
        return 1
    _set_limits(quota_mb)
    env = os.environ.copy()
    env["GW_QUOTA_MB"] = str(quota_mb)
    os.execvpe("/bin/bash", ["/bin/bash", "-c", command], env)
    return 0


def run_cleanup() -> int:
    uid, username, home, quota_mb = _user_context()
    return _cleanup_loop(username, home, quota_mb)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--interactive", action="store_true")
    parser.add_argument("--command", default=None)
    parser.add_argument("--cleanup-session", action="store_true")
    args, _unknown = parser.parse_known_args(argv)
    if args.cleanup_session:
        return run_cleanup()
    if args.command is not None:
        return run_command(args.command)
    if args.interactive:
        return run_interactive()
    sys.stderr.write("gwshell: this program is a login shell wrapper\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
