"""YAML config loader. All settings live in config.yaml — never hardcoded."""
from __future__ import annotations

import os
import pathlib
from typing import Any

import yaml


_DEFAULT_PATH = pathlib.Path("config.yaml")


def load_config(path: pathlib.Path = _DEFAULT_PATH) -> dict[str, Any]:
    """Load and return config dict. Raises clearly on missing file."""
    if not path.exists():
        raise FileNotFoundError(
            f"config.yaml not found at {path.resolve()}. "
            "Copy config.yaml and fill in your keys."
        )
    with path.open("r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    return apply_env_overrides(cfg)


def get(cfg: dict, *keys: str, default: Any = None) -> Any:
    """Safe nested get: get(cfg, 'telegram', 'bot_token')."""
    node = cfg
    for k in keys:
        if not isinstance(node, dict):
            return default
        node = node.get(k, default)
    return node


# ── Container / PaaS overrides (Railway, Fly, Docker, ...) ────────────────
#
# Everything here is opt-in: with no environment variables set the YAML file
# is used verbatim, so local Windows behaviour is unchanged.

def _env(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    raw = raw.strip()
    return raw or None


def _env_bool(name: str) -> bool | None:
    raw = _env(name)
    if raw is None:
        return None
    return raw.lower() in ("1", "true", "yes", "on", "y")


def _env_int(name: str) -> int | None:
    raw = _env(name)
    if raw is None:
        return None
    try:
        return int(float(raw))
    except ValueError:
        return None


def _env_float(name: str) -> float | None:
    raw = _env(name)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _rewrite_storage(node: Any, root: str) -> Any:
    """Point every ``storage/...`` path at the mounted volume."""
    if isinstance(node, dict):
        return {k: _rewrite_storage(v, root) for k, v in node.items()}
    if isinstance(node, list):
        return [_rewrite_storage(v, root) for v in node]
    if isinstance(node, str):
        normalised = node.replace("\\", "/")
        if normalised == "storage" or normalised.startswith("storage/"):
            rest = normalised[len("storage"):].lstrip("/")
            return str(pathlib.Path(root) / rest) if rest else root
    return node


def apply_env_overrides(cfg: dict[str, Any]) -> dict[str, Any]:
    """Overlay environment variables onto a loaded config (in place)."""
    # ── storage: STORAGE_DIR wins, then a Railway volume mount path ──────
    storage_root = _env("STORAGE_DIR")
    if not storage_root:
        mount = _env("RAILWAY_VOLUME_MOUNT_PATH")
        if mount:
            storage_root = str(pathlib.Path(mount) / "storage")
    if storage_root:
        cfg = _rewrite_storage(cfg, storage_root)
        cfg.setdefault("paths", {})["storage_dir"] = storage_root

    # ── panel / HTTP ────────────────────────────────────────────────────
    panel = cfg.setdefault("panel", {})
    # Railway (and most PaaS) inject PORT for the public HTTP service.
    for env_name in ("PORT", "PANEL_PORT"):
        port = _env_int(env_name)
        if port is not None:
            panel["port"] = port
            break
    if (host := _env("PANEL_HOST")) is not None:
        panel["host"] = host
    if (user := _env("PANEL_ADMIN_USER")) is not None:
        panel["admin_user"] = user
    if (password := _env("PANEL_ADMIN_PASS")) is not None:
        panel["admin_pass"] = password
    if (totp := _env("PANEL_ADMIN_TOTP")) is not None:
        panel["admin_totp_secret"] = totp
    if (admin_path := _env("PANEL_ADMIN_PATH")) is not None:
        panel["admin_path"] = admin_path if admin_path.startswith("/") else f"/{admin_path}"
    # Public address of this panel, handed to remote/SSH workers so they know
    # where to push telemetry (behind a tunnel this is the tunnel URL).
    if (public_url := _env("PANEL_PUBLIC_URL")) is not None:
        panel["public_url"] = public_url.rstrip("/")

    # ── gateway (public address can differ from the bind port) ──────────
    gateway = cfg.setdefault("gateway", {})
    if (gw_port := _env_int("GATEWAY_PORT")) is not None:
        gateway["port"] = gw_port
    if (gw_host := _env("GATEWAY_HOST")) is not None:
        gateway["host"] = gw_host
    if (gw_domain := _env("GATEWAY_DOMAIN")) is not None:
        gateway["domain"] = gw_domain
    if (gw_socks := _env_int("GATEWAY_SOCKS_PORT")) is not None:
        gateway["socks_port"] = gw_socks
    # Railway TCP proxy: public host/port differ from the internal bind port.
    if (pub_host := _env("GATEWAY_PUBLIC_HOST")) is not None:
        gateway["public_host"] = pub_host
    if (pub_port := _env_int("GATEWAY_PUBLIC_PORT")) is not None:
        gateway["public_port"] = pub_port
    if (pub_socks := _env_int("GATEWAY_PUBLIC_SOCKS_PORT")) is not None:
        gateway["public_socks_port"] = pub_socks
    # Railway gives every TCP proxy its own edge host, so SOCKS5 can live on a
    # different name (e.g. socks.commandor.my.id) than HTTP.
    if (pub_socks_host := _env("GATEWAY_PUBLIC_SOCKS_HOST")) is not None:
        gateway["public_socks_host"] = pub_socks_host
    if (gw_enabled := _env_bool("GATEWAY_ENABLED")) is not None:
        gateway["enabled"] = gw_enabled

    # ── turnstile solver ────────────────────────────────────────────────
    turnstile = cfg.setdefault("turnstile", {})
    if (solver := _env("SOLVER_URL")) is not None:
        turnstile["solver_base"] = solver.rstrip("/")
    elif (solver_host := _env("SOLVER_HOST")) is not None:
        # Render private services get a generated hostname, so the blueprint
        # passes host + port separately instead of a full URL.
        solver_port = _env_int("SOLVER_PORT") or 6767
        turnstile["solver_base"] = f"http://{solver_host}:{solver_port}"
    if (solver_key := _env("SOLVER_API_KEY")) is not None:
        turnstile["solver_api_key"] = solver_key
    if (solve_timeout := _env_int("SOLVER_TIMEOUT")) is not None:
        turnstile["solve_timeout"] = solve_timeout
    if (fallbacks := _env("SOLVER_FALLBACKS")) is not None:
        turnstile["fallback_endpoints"] = [
            part.strip().rstrip("/") for part in fallbacks.split(",") if part.strip()
        ]

    # ── telegram ────────────────────────────────────────────────────────
    telegram = cfg.setdefault("telegram", {})
    if (token := _env("TELEGRAM_BOT_TOKEN")) is not None:
        telegram["bot_token"] = token
    if (token := _env("TELEGRAM_BUYER_BOT_TOKEN")) is not None:
        telegram["buyer_bot_token"] = token
    if (token := _env("TELEGRAM_PROXY_BOT_TOKEN")) is not None:
        telegram["proxy_bot_token"] = token
    if (chat := _env_int("TELEGRAM_CHAT_ID")) is not None:
        telegram["notification_chat_id"] = chat
    if (allowed := _env("TELEGRAM_ALLOWED_IDS")) is not None:
        ids: list[int] = []
        for part in allowed.split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                ids.append(int(part))
        if ids:
            telegram["allowed_user_ids"] = ids

    # ── email providers ─────────────────────────────────────────────────
    email = cfg.setdefault("email", {})
    if (base := _env("EMAIL_API_BASE")) is not None:
        email["api_base"] = base.rstrip("/")
    if (key := _env("EMAIL_API_KEY")) is not None:
        email["api_key"] = key
    if (domain := _env("EMAIL_DOMAIN")) is not None:
        email["domain"] = domain
    if (provider := _env("EMAIL_PROVIDER")) is not None:
        email["provider"] = provider

    # ── proxy pool ──────────────────────────────────────────────────────
    proxy = cfg.setdefault("proxy", {})
    if (min_pool := _env_int("MIN_POOL_SIZE")) is not None:
        proxy["min_pool_size"] = min_pool
    if (max_pool := _env_int("MAX_POOL_SIZE")) is not None:
        proxy["max_pool_size"] = max_pool
    if (ban := _env_int("BAN_SECONDS")) is not None:
        proxy["ban_seconds"] = ban
    if (target := _env("TARGET_COUNTRY")) is not None:
        proxy["target_country"] = None if target.upper() in ("", "RANDOM", "NONE", "ANY") else target.upper()
    a_shape = proxy.setdefault("a_shape", {})
    if (enabled := _env_bool("A_SHAPE_ENABLED")) is not None:
        a_shape["enabled"] = enabled
    if (fallback := _env_bool("A_SHAPE_FALLBACK_TO_STOCK")) is not None:
        a_shape["fallback_to_stock"] = fallback

    # ── farming ─────────────────────────────────────────────────────────
    solver = cfg.setdefault("solver", {})
    if (threads := _env_int("THREADS")) is not None:
        solver["threads"] = threads
        solver["concurrency"] = threads
    if (per_run := _env_int("PER_RUN_LIMIT")) is not None:
        solver["per_run_limit"] = per_run
    if (auto := _env_bool("AUTO_FARM_ON_BOOT")) is not None:
        solver["auto_farm_on_boot"] = auto
    if (headless := _env_bool("HEADLESS")) is not None:
        solver["headless"] = headless
    if (cooldown := _env_int("BATCH_COOLDOWN_SEC")) is not None:
        solver["batch_cooldown_sec"] = cooldown
    if (min_threads := _env_int("MIN_THREADS")) is not None:
        solver["min_threads"] = min_threads
    if (max_threads := _env_int("MAX_THREADS")) is not None:
        solver["max_threads"] = max_threads

    # ── master panel: worker mode pushes mined data back to the main farm ─
    master = cfg.setdefault("master", {})
    if (url := _env("MASTER_URL")) is not None:
        master["url"] = url.rstrip("/")
    if (token := _env("MASTER_TOKEN")) is not None:
        master["token"] = token
    if (node_id := _env("MASTER_NODE_ID")) is not None:
        master["node_id"] = node_id

    if (level := _env("LOG_LEVEL")) is not None:
        cfg.setdefault("logging", {})["level"] = level.upper()

    return cfg
