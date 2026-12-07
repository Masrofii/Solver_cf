"""
Remote Node & SSH Deployment Manager.
Allows deploying and managing remote GoLogin Farm worker nodes over SSH.
Format supported:
  host:port:user:pass
  user:pass@host:port
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import pathlib
import re
import socket
import tarfile
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from loguru import logger

_NODES_LOCK = threading.RLock()


def _nodes_file(cfg: dict) -> pathlib.Path:
    storage_dir = pathlib.Path(cfg.get("paths", {}).get("storage_dir", "storage"))
    return storage_dir / "nodes.json"


def load_nodes(cfg: dict) -> list[dict[str, Any]]:
    with _NODES_LOCK:
        p = _nodes_file(cfg)
        if not p.exists():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
            return []
        except Exception as exc:
            logger.warning(f"Error reading nodes.json: {exc}")
            return []


def save_nodes(cfg: dict, nodes: list[dict[str, Any]]) -> None:
    with _NODES_LOCK:
        p = _nodes_file(cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.parent / f".nodes_{os.getpid()}_{threading.get_ident()}.tmp"
        try:
            tmp.write_text(json.dumps(nodes, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)
        except Exception as exc:
            logger.error(f"Failed to save nodes.json: {exc}")
            if tmp.exists():
                tmp.unlink(missing_ok=True)


def get_node_by_id(cfg: dict, node_id: str) -> dict[str, Any] | None:
    for node in load_nodes(cfg):
        if node.get("id") == node_id or node.get("host") == node_id:
            return node
    return None


def upsert_node(cfg: dict, node_data: dict[str, Any]) -> None:
    with _NODES_LOCK:
        nodes = load_nodes(cfg)
        node_id = node_data.get("id")
        found = False
        for i, n in enumerate(nodes):
            if n.get("id") == node_id:
                nodes[i] = {**n, **node_data}
                found = True
                break
        if not found:
            nodes.append(node_data)
        save_nodes(cfg, nodes)


def delete_node(cfg: dict, node_id: str) -> bool:
    with _NODES_LOCK:
        nodes = load_nodes(cfg)
        new_nodes = [n for n in nodes if n.get("id") != node_id and n.get("host") != node_id]
        if len(new_nodes) < len(nodes):
            save_nodes(cfg, new_nodes)
            return True
        return False


def parse_ssh_credentials(cred_str: str) -> dict[str, Any] | None:
    """
    Parse SSH credential string in multiple formats:
      1) host:port:user:pass  (e.g., 1.2.3.4:22:root:MyPass123 or with '@' in password)
      2) host:user:pass (default port 22)
      3) user:pass@host:port (e.g. root:pass@1.2.3.4:22)
      4) user:pass@host (default port 22)
    """
    s = cred_str.strip()
    if not s:
        return None

    # Priority 1: Check host:port:user:pass where first token is a hostname or IP and second token is numeric port
    parts = s.split(":")
    if len(parts) >= 4 and parts[1].isdigit():
        host = parts[0]
        port = int(parts[1])
        user = parts[2]
        password = ":".join(parts[3:])
        return {
            "id": f"{host}:{port}",
            "host": host,
            "port": port,
            "user": user,
            "pass": password,
        }

    # Priority 2: Standard user:pass@host:port or user:pass@host
    if "@" in s:
        # Use rsplit on '@' to split credentials from target host:port
        user_pass, host_port = s.rsplit("@", 1)
        up_parts = user_pass.split(":", 1)
        user = up_parts[0]
        password = up_parts[1] if len(up_parts) > 1 else ""

        hp_parts = host_port.split(":", 1)
        host = hp_parts[0]
        port = int(hp_parts[1]) if len(hp_parts) > 1 and hp_parts[1].isdigit() else 22
        return {
            "id": f"{host}:{port}",
            "host": host,
            "port": port,
            "user": user,
            "pass": password,
        }

    # Priority 3: host:user:pass (default port 22)
    if len(parts) == 3:
        host = parts[0]
        port = 22
        user = parts[1]
        password = parts[2]
        return {
            "id": f"{host}:{port}",
            "host": host,
            "port": port,
            "user": user,
            "pass": password,
        }

    # Priority 4: host:user:pass:something where password has colons
    if len(parts) >= 3:
        host = parts[0]
        port = 22
        user = parts[1]
        password = ":".join(parts[2:])
        return {
            "id": f"{host}:{port}",
            "host": host,
            "port": port,
            "user": user,
            "pass": password,
        }

    return None


def _create_project_tarball(base_dir: pathlib.Path) -> io.BytesIO:
    """Create in-memory compressed tarball of the current farm project code."""
    buf = io.BytesIO()
    # Exclude files that are local or heavy
    excludes = {
        ".venv",
        ".git",
        ".pytest_cache",
        "__pycache__",
        "data",
        "storage",
        "diagnose_out",
    }

    def _filter(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
        p = pathlib.Path(tarinfo.name)
        for part in p.parts:
            if part in excludes or part.endswith(".pyc") or part.endswith(".png"):
                return None
        return tarinfo

    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for item in base_dir.iterdir():
            if item.name in excludes or item.name.startswith("."):
                continue
            tar.add(item, arcname=item.name, filter=_filter)

    buf.seek(0)
    return buf


class RemoteNodeManager:
    """Manages connecting, installing, deploying, and checking remote farm nodes."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.base_dir = pathlib.Path(__file__).resolve().parent.parent

    def _get_ssh_client(self, node: dict[str, Any]):
        try:
            import paramiko
        except ImportError:
            raise RuntimeError("paramiko is not installed. Run 'pip install paramiko'")

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        # Check if master private key exists for key-based authentication
        master_key_file = pathlib.Path.home() / ".ssh" / "id_ed25519"
        pkey = None
        if master_key_file.exists():
            try:
                pkey = paramiko.Ed25519Key.from_private_key_file(str(master_key_file))
            except Exception:
                pass

        connect_kwargs: dict[str, Any] = {
            "hostname": node["host"],
            "port": int(node.get("port", 22)),
            "username": node.get("user", "root"),
            "timeout": 15,
            "banner_timeout": 30,
            "auth_timeout": 15,
        }

        # Try key auth first, or password if provided
        if node.get("pass"):
            connect_kwargs["password"] = node["pass"]
        elif pkey:
            connect_kwargs["pkey"] = pkey

        try:
            client.connect(**connect_kwargs)
        except Exception:
            # Fallback to key if password failed or vice-versa
            if pkey and "pkey" not in connect_kwargs:
                connect_kwargs.pop("password", None)
                connect_kwargs["pkey"] = pkey
                client.connect(**connect_kwargs)
            else:
                raise

        return client

    def exec_command_sync(self, client: Any, cmd: str, timeout: int = 120) -> tuple[int, str]:
        stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        exit_code = stdout.channel.recv_exit_status()
        combined = f"{out}\n{err}".strip() if err else out.strip()
        return exit_code, combined

    async def deploy_node(
        self,
        node: dict[str, Any],
        progress_cb: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        """
        Connects via SSH, uploads farm code, installs system packages + python venv,
        installs patchright chromium, sets up systemd service, and starts the farm!
        """
        async def _log(msg: str):
            logger.info(f"[{node['host']}] {msg}")
            if progress_cb:
                try:
                    res = progress_cb(msg)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass

        node_id = node.get("id") or f"{node['host']}:{node.get('port', 22)}"
        upsert_node(
            self.cfg,
            {
                **node,
                "id": node_id,
                "status": "deploying",
                "last_deploy": datetime.now(timezone.utc).isoformat(),
            },
        )

        def _run_sync_deploy():
            import paramiko

            step_messages = []
            client = self._get_ssh_client(node)
            try:
                # 1. Test connection & check OS and permissions
                exit_code, os_info = self.exec_command_sync(client, "uname -srm", timeout=15)
                if exit_code != 0:
                    raise RuntimeError(f"Connection failed: {os_info}")

                # Check if current user is root or non-root
                exit_code, whoami_out = self.exec_command_sync(client, "whoami", timeout=10)
                current_user = whoami_out.strip() or node.get("user", "root")

                if current_user == "root":
                    remote_dir = "/opt/gologin-farm"
                else:
                    remote_dir = f"/home/{current_user}/gologin-farm"

                # 2. Upload codebase
                tar_stream = _create_project_tarball(self.base_dir)
                tar_bytes = tar_stream.getvalue()

                sftp = client.open_sftp()
                try:
                    # Make sure remote dir exists
                    self.exec_command_sync(client, f"mkdir -p {remote_dir} /tmp/farm_upload")
                    remote_tar = f"/tmp/farm_upload/farm_{int(datetime.now().timestamp())}.tar.gz"
                    with sftp.file(remote_tar, "wb") as f:
                        f.write(tar_bytes)
                finally:
                    sftp.close()

                # 3. Extract codebase into target remote_dir
                extract_cmd = f"mkdir -p {remote_dir} && tar -xzf {remote_tar} -C {remote_dir} && rm -f {remote_tar}"
                exit_code, out = self.exec_command_sync(client, extract_cmd, timeout=30)
                if exit_code != 0:
                    raise RuntimeError(f"Failed to extract project: {out}")

                # 4. Write config.yaml to remote if not already present or synchronize config
                # We upload a clean working config with current solver/gologin settings
                clean_cfg = dict(self.cfg)
                # Configure master sync endpoint so worker pushes all accounts and proxies back
                panel_cfg = self.cfg.get("panel", {}) or {}
                master_url = panel_cfg.get("public_url")
                if not master_url:
                    master_ip = "74.248.38.38"
                    master_port = int(panel_cfg.get("port", 8080))
                    master_url = f"http://{master_ip}:{master_port}"
                    logger.warning(
                        "panel.public_url is not set; workers will report to "
                        f"{master_url}. Set PANEL_PUBLIC_URL (or "
                        "panel.public_url) to the panel's public/tunnel URL."
                    )
                clean_cfg["master"] = {
                    "url": master_url,
                    "token": panel_cfg.get("admin_pass", "CommandorAdmin2026!"),
                    "node_id": node_id,
                }
                # Keep storage paths standard
                clean_cfg.setdefault("paths", {})
                clean_cfg["paths"]["accounts_file"] = "storage/accounts.json"
                clean_cfg["paths"]["extracted_proxies"] = "storage/extracted_proxies.txt"
                clean_cfg["paths"]["proxy_file"] = "storage/proxies.txt"
                
                import yaml
                cfg_yaml = yaml.dump(clean_cfg)
                sftp = client.open_sftp()
                try:
                    self.exec_command_sync(client, f"mkdir -p {remote_dir}/storage {remote_dir}/data")
                    with sftp.file(f"{remote_dir}/config.yaml", "w") as f:
                        f.write(cfg_yaml)

                    # Also auto-sync proxies.txt so workers have the full proxy pool immediately
                    local_proxies = self.base_dir / "storage" / "proxies.txt"
                    if local_proxies.exists():
                        with open(local_proxies, "rb") as pf:
                            sftp.putfo(pf, f"{remote_dir}/storage/proxies.txt")
                finally:
                    sftp.close()

                # Automatically authorize master SSH key on remote node for passwordless control
                master_pub = pathlib.Path.home() / ".ssh" / "id_ed25519.pub"
                if master_pub.exists():
                    pub_content = master_pub.read_text().strip()
                    key_cmd = (
                        f'mkdir -p ~/.ssh && chmod 700 ~/.ssh && '
                        f'echo "{pub_content}" >> ~/.ssh/authorized_keys && '
                        f'sort -u ~/.ssh/authorized_keys -o ~/.ssh/authorized_keys && '
                        f'chmod 600 ~/.ssh/authorized_keys'
                    )
                    self.exec_command_sync(client, key_cmd, timeout=10)

                # 5. Run setup script: install Python 3 venv, pip requirements, and patchright chromium
                install_script = f"""#!/bin/bash
set -e
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a

# Install system dependencies if debian/ubuntu
if command -v apt-get >/dev/null 2>&1; then
    apt-get update -y
    apt-get install -y python3 python3-pip python3-venv tar curl
    apt-get install -y libglib2.0-0 libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libdbus-1-3 libxcb1 libxkbcommon0 libx11-6 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 libcairo2 || true
    # Ubuntu 24.04 (Noble) renamed libasound2 to libasound2t64
    apt-get install -y libasound2t64 || apt-get install -y libasound2 || true
elif command -v yum >/dev/null 2>&1; then
    yum install -y python3 python3-pip tar curl
fi

cd {remote_dir}
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install -r requirements.txt
./.venv/bin/patchright install chromium
./.venv/bin/patchright install-deps chromium || true

# Systemd setup
cat << 'EOF' > /etc/systemd/system/gologin-farm.service
[Unit]
Description=GoLogin Trial Farm Node Service
After=network.target

[Service]
Type=simple
User={current_user}
WorkingDirectory={remote_dir}
ExecStart={remote_dir}/.venv/bin/python run.py worker 2
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

chown -R {current_user}:{current_user} {remote_dir} || true
systemctl daemon-reload
systemctl enable gologin-farm
systemctl restart gologin-farm
sleep 3
systemctl is-active gologin-farm
"""
                # 5. Upload setup script as a file and execute it directly
                setup_script_path = f"/tmp/farm_upload/setup_farm_{int(datetime.now().timestamp())}.sh"
                sftp = client.open_sftp()
                try:
                    with sftp.file(setup_script_path, "w") as f:
                        f.write(install_script)
                finally:
                    sftp.close()

                self.exec_command_sync(client, f"chmod +x {setup_script_path}")
                sudo_prefix = "sudo " if current_user != "root" else ""
                exit_code, out = self.exec_command_sync(client, f"{sudo_prefix}bash {setup_script_path}", timeout=600)
                # Cleanup setup script
                self.exec_command_sync(client, f"rm -f {setup_script_path}")
                if exit_code != 0:
                    raise RuntimeError(f"Setup script failed (code {exit_code}):\n{out[-1000:]}")

                return True, out
            finally:
                client.close()

        await _log("Connecting via SSH & uploading farm codebase...")
        try:
            ok, details = await asyncio.to_thread(_run_sync_deploy)
            await _log("✅ Remote farm installed, service started & running!")
            res = {
                "id": node_id,
                "status": "online",
                "last_deploy": datetime.now(timezone.utc).isoformat(),
                "details": "Active and running via systemd",
            }
            upsert_node(self.cfg, {**node, **res})
            return {"status": "ok", "node_id": node_id, "output": details}
        except Exception as exc:
            err_msg = str(exc)
            await _log(f"❌ Deploy failed: {err_msg[:200]}")
            upsert_node(
                self.cfg,
                {
                    **node,
                    "id": node_id,
                    "status": "error",
                    "error": err_msg,
                },
            )
            return {"status": "error", "error": err_msg}

    async def get_node_status(self, node: dict[str, Any]) -> dict[str, Any]:
        """Check remote systemd service status and farm processes."""
        def _check_sync():
            client = self._get_ssh_client(node)
            try:
                code, active_status = self.exec_command_sync(client, "systemctl is-active gologin-farm", timeout=10)
                is_active = active_status.strip() == "active"

                code, service_cat = self.exec_command_sync(client, "cat /etc/systemd/system/gologin-farm.service", timeout=10)
                is_autofarm = "run.py worker" in service_cat

                code, mem_info = self.exec_command_sync(client, "free -m | awk 'NR==2{printf \"Memory: %s/%sMB (%.2f%%)\", $3,$2,$3*100/$2 }'", timeout=10)
                code, uptime_info = self.exec_command_sync(client, "uptime -p || uptime", timeout=10)
                code, log_tail = self.exec_command_sync(client, "journalctl -u gologin-farm -n 15 --no-pager", timeout=15)

                return {
                    "online": True,
                    "service_active": is_active,
                    "autofarm": is_autofarm,
                    "memory": mem_info.strip(),
                    "uptime": uptime_info.strip(),
                    "logs": log_tail.strip(),
                }
            finally:
                client.close()

        try:
            res = await asyncio.to_thread(_check_sync)
            upsert_node(
                self.cfg,
                {
                    **node,
                    "status": "online" if res.get("service_active") else "stopped",
                    "last_checked": datetime.now(timezone.utc).isoformat(),
                },
            )
            return {"status": "ok", **res}
        except Exception as exc:
            upsert_node(
                self.cfg,
                {
                    **node,
                    "status": "offline",
                    "error": str(exc),
                    "last_checked": datetime.now(timezone.utc).isoformat(),
                },
            )
            return {"status": "error", "error": str(exc)}

    async def remote_action(self, node: dict[str, Any], action: str) -> tuple[bool, str]:
        """Trigger start, stop, restart, or pull logs on remote node."""
        actions = {
            "start": "systemctl start gologin-farm",
            "stop": "systemctl stop gologin-farm",
            "restart": "systemctl restart gologin-farm",
            "status": "systemctl status gologin-farm --no-pager",
            "logs": "journalctl -u gologin-farm -n 30 --no-pager",
            "autofarm_on": "sed -i 's/run.py panel/run.py worker 2/' /etc/systemd/system/gologin-farm.service && systemctl daemon-reload && systemctl restart gologin-farm",
            "autofarm_off": "sed -i 's/run.py worker .*/run.py panel/' /etc/systemd/system/gologin-farm.service && systemctl daemon-reload && systemctl restart gologin-farm",
        }
        cmd = actions.get(action)
        if not cmd:
            return False, f"Unknown action: {action}"

        def _exec():
            client = self._get_ssh_client(node)
            try:
                code, out = self.exec_command_sync(client, cmd, timeout=20)
                return code == 0, out
            finally:
                client.close()

        try:
            return await asyncio.to_thread(_exec)
        except Exception as exc:
            return False, str(exc)

    def sync_node_data(self, node: dict[str, Any]) -> dict[str, Any]:
        """
        Pulls newly mined accounts and extracted proxies from a remote node via SFTP,
        merges them into master storage/inventory, and updates node telemetry.
        """
        import paramiko
        from gologin_farm.storage import append_accounts, append_extracted_proxies
        from gologin_farm.panel_service import sync_inventory_from_extracted

        client = self._get_ssh_client(node)
        added_accs = 0
        added_px = 0
        telem: dict[str, Any] = {}

        try:
            sftp = client.open_sftp()
            
            # Possible paths on remote node
            user = node.get("user", "root")
            candidate_dirs = [
                "/opt/gologin-farm/storage",
                f"/home/{user}/gologin-farm/storage",
                "gologin-farm/storage",
            ]
            
            storage_path = None
            for cd in candidate_dirs:
                try:
                    sftp.stat(f"{cd}/accounts.json")
                    storage_path = cd
                    break
                except Exception:
                    continue

            if not storage_path:
                for cd in candidate_dirs:
                    try:
                        sftp.stat(f"{cd}/extracted_proxies.txt")
                        storage_path = cd
                        break
                    except Exception:
                        continue

            if storage_path:
                # 1. Accounts
                try:
                    with sftp.file(f"{storage_path}/accounts.json", "r") as f:
                        accs_raw = f.read().decode("utf-8", errors="replace")
                        accs = json.loads(accs_raw) if accs_raw.strip() else []
                        if isinstance(accs, list):
                            ok_accs = [a for a in accs if a.get("status") == "ok"]
                            added_accs = append_accounts(self.cfg, ok_accs)
                except Exception:
                    pass

                # 2. Extracted proxies
                try:
                    with sftp.file(f"{storage_path}/extracted_proxies.txt", "r") as f:
                        pxs_raw = f.read().decode("utf-8", errors="replace").strip().splitlines()
                        lines = [line.strip() for line in pxs_raw if line.strip()]
                        if lines:
                            added_px = len(lines)
                            append_extracted_proxies(self.cfg, lines)
                            sync_inventory_from_extracted(self.cfg)
                except Exception:
                    pass

            sftp.close()

            # Check live processes on remote node
            code, ps_out = self.exec_command_sync(
                client,
                "ps aux | grep -E 'run.py|run_loop.py|chrome-headless-shell' | grep -v grep | wc -l",
                timeout=10,
            )
            procs = int(ps_out.strip()) if ps_out.strip().isdigit() else 0
            is_active = procs > 0

            telem = {
                "autofarm": is_active,
                "threads": 2,
                "active_workers": procs,
                "total_proxies": added_px,
                "total_accounts": added_accs,
                "last_error": "",
            }

            node_update = {
                "id": node.get("id"),
                "status": "online" if is_active else "idle",
                "last_sync": datetime.now(timezone.utc).isoformat(),
                "telemetry": telem,
            }
            if added_accs > 0:
                node_update["total_accounts_synced"] = added_accs
            if added_px > 0:
                node_update["total_proxies_synced"] = added_px

            upsert_node(self.cfg, node_update)

            return {
                "status": "ok",
                "node_id": node.get("id"),
                "online": is_active,
                "accounts_synced": added_accs,
                "proxies_synced": added_px,
            }

        except Exception as exc:
            logger.warning(f"Failed to sync node {node.get('id')}: {exc}")
            upsert_node(
                self.cfg,
                {
                    "id": node.get("id"),
                    "status": "offline" if "Authentication" in str(exc) or "timeout" in str(exc) else node.get("status", "unknown"),
                    "last_sync": datetime.now(timezone.utc).isoformat(),
                    "error": str(exc),
                },
            )
            return {"status": "error", "node_id": node.get("id"), "error": str(exc)}
        finally:
            client.close()

    async def sync_all_nodes(self) -> list[dict[str, Any]]:
        """Syncs all online/saved nodes concurrently."""
        nodes = load_nodes(self.cfg)
        active_candidates = [n for n in nodes if n.get("status") in ("online", "saved", "idle")]
        
        tasks = [asyncio.to_thread(self.sync_node_data, n) for n in active_candidates]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        output = []
        for r in results:
            if isinstance(r, dict):
                output.append(r)
            elif isinstance(r, Exception):
                output.append({"status": "error", "error": str(r)})
        return output

