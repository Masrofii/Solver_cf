#!/usr/bin/env python3
"""Keep an SSH reverse tunnel from a VPS worker to the local master panel.

The worker container uses host networking and talks to MASTER_URL
(http://127.0.0.1:<remote-port>) on its own loopback. sshd forwards that port
back to the panel running on this PC, so no public tunnel or Render service is
needed.

Example:
  python deploy/vps/tunnel.py --host 206.189.153.216 --user admin \
      --key ~/.ssh/gologin_farm_ed25519 --remote-port 18081 --local-port 8081
"""
from __future__ import annotations

import argparse
import select
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import paramiko


def log(message: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def pump(channel: paramiko.Channel, local_host: str, local_port: int) -> None:
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection((local_host, local_port), timeout=10)
        while True:
            readable, _, _ = select.select([channel, sock], [], [], 1.0)
            if channel in readable:
                data = channel.recv(65536)
                if not data:
                    break
                sock.sendall(data)
            if sock in readable:
                data = sock.recv(65536)
                if not data:
                    break
                channel.sendall(data)
    except Exception as exc:  # noqa: BLE001 - a dead browser request must not kill the tunnel
        log(f"channel error: {type(exc).__name__}: {exc}")
    finally:
        try:
            channel.close()
        except Exception:
            pass
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def serve(args: argparse.Namespace) -> None:
    key = str(Path(args.key).expanduser()) if args.key else None
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    log(f"connecting to {args.user}@{args.host}:{args.port}")
    client.connect(
        args.host,
        port=args.port,
        username=args.user,
        password=args.password,
        key_filename=key,
        timeout=20,
        banner_timeout=20,
        auth_timeout=20,
        look_for_keys=False,
        allow_agent=False,
    )
    transport = client.get_transport()
    if transport is None:
        raise RuntimeError("SSH transport is not available")
    transport.set_keepalive(30)
    transport.request_port_forward("127.0.0.1", args.remote_port)
    log(
        f"tunnel up: vps 127.0.0.1:{args.remote_port} -> "
        f"pc {args.local_host}:{args.local_port}"
    )
    try:
        while True:
            channel = transport.accept(1.0)
            if channel is None:
                if not transport.is_active():
                    raise ConnectionError("SSH transport closed")
                continue
            threading.Thread(
                target=pump,
                args=(channel, args.local_host, args.local_port),
                daemon=True,
            ).start()
    finally:
        try:
            transport.cancel_port_forward("127.0.0.1", args.remote_port)
        except Exception:
            pass
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--user", default="root")
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--key", default="")
    parser.add_argument("--password", default="")
    parser.add_argument("--remote-port", type=int, default=18081)
    parser.add_argument("--local-host", default="127.0.0.1")
    parser.add_argument("--local-port", type=int, default=8081)
    parser.add_argument("--retry-sec", type=float, default=5.0)
    args = parser.parse_args()

    while True:
        try:
            serve(args)
        except KeyboardInterrupt:
            log("stopped")
            return
        except Exception as exc:  # noqa: BLE001 - reconnect forever
            log(f"tunnel lost: {type(exc).__name__}: {exc}; retrying in {args.retry_sec:.0f}s")
            time.sleep(args.retry_sec)


if __name__ == "__main__":
    main()
