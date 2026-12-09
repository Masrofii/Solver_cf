#!/usr/bin/env python3
"""Snapshot a VPS worker's Docker volume onto the master PC.

The worker is disposable: this pulls /data/storage (accounts, proxies, bases)
into storage/worker_snapshots/ on the PC, so a lost VPS never loses history.

Examples:
  python deploy/vps/snapshot.py --host 206.189.153.216 --user admin \
      --key ~/.ssh/gologin_farm_ed25519 --node-id vps1
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import paramiko

REPO_ROOT = Path(__file__).resolve().parents[2]


def log(message: str) -> None:
    print(f"[snapshot] {message}", flush=True)


def drain(stream, sink: list[bytes]) -> None:
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            sink.append(chunk)
    except Exception:
        pass


def snapshot(args: argparse.Namespace) -> Path:
    key = str(Path(args.key).expanduser()) if args.key else None
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    log(f"connecting to {args.user}@{args.host}:{args.port}")
    client.connect(
        args.host,
        port=args.port,
        username=args.user,
        password=args.password or None,
        key_filename=key,
        timeout=20,
        banner_timeout=20,
        auth_timeout=20,
        look_for_keys=False,
        allow_agent=False,
    )

    cmd = (
        "sudo -n docker run --rm --entrypoint tar "
        f"-v {args.volume}:/data {args.image} "
        "-czf - -C /data ."
    )
    log(f"streaming volume '{args.volume}'")
    stdin, stdout, stderr = client.exec_command(cmd, timeout=1800)
    stdout.channel.settimeout(60)

    errors: list[bytes] = []
    err_thread = threading.Thread(target=drain, args=(stderr, errors), daemon=True)
    err_thread.start()

    out_dir = Path(args.output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    final = out_dir / f"{args.node_id}-{stamp}.tar.gz"
    tmp = final.with_suffix(".part")

    written = 0
    next_report = 5 * 1024 * 1024
    try:
        with open(tmp, "wb") as fh:
            while True:
                chunk = stdout.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
                if written >= next_report:
                    log(f"{written / 1048576:.1f} MiB received")
                    next_report += 5 * 1024 * 1024
        status = stdout.channel.recv_exit_status()
    finally:
        err_thread.join(timeout=5)
        client.close()

    message = b"".join(errors).decode("utf-8", "replace").strip()
    if status != 0 or written == 0:
        tmp.unlink(missing_ok=True)
        raise SystemExit(
            f"[snapshot] failed (exit {status}, {written} bytes)\n{message[-2000:]}"
        )

    with open(tmp, "rb") as fh:
        magic = fh.read(2)
    if magic != b"\x1f\x8b":
        tmp.unlink(missing_ok=True)
        raise SystemExit(f"[snapshot] unexpected payload (magic {magic!r})\n{message[-2000:]}")

    import tarfile

    try:
        with tarfile.open(tmp, "r:gz") as archive:
            names = archive.getnames()
        if not any(name.endswith("accounts.json") for name in names):
            raise tarfile.TarError("accounts.json missing from archive")
    except (tarfile.TarError, OSError) as exc:
        tmp.unlink(missing_ok=True)
        raise SystemExit(f"[snapshot] corrupt archive: {exc}") from exc

    os.replace(tmp, final)
    log(f"saved {final} ({written / 1048576:.2f} MiB)")
    if message:
        log(f"docker stderr: {message[-500:]}")

    keep = max(1, int(args.keep))
    old = sorted(out_dir.glob(f"{args.node_id}-*.tar.gz"), reverse=True)[keep:]
    for path in old:
        path.unlink(missing_ok=True)
        log(f"pruned {path.name}")
    return final


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--user", default="admin")
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--key", default="")
    parser.add_argument("--password", default="")
    parser.add_argument("--node-id", default="")
    parser.add_argument("--volume", default="gologin-storage")
    parser.add_argument("--image", default="gologin-worker:local")
    parser.add_argument(
        "--output-dir", default=str(REPO_ROOT / "storage" / "worker_snapshots")
    )
    parser.add_argument("--keep", type=int, default=10)
    args = parser.parse_args()
    args.node_id = args.node_id or args.host.replace(".", "-")
    try:
        snapshot(args)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
