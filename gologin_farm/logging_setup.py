"""Loguru configuration. No print() in library code — ever."""
from __future__ import annotations

import sys
from typing import Any

from loguru import logger


def configure_logging(cfg: dict[str, Any]) -> None:
    log_cfg = cfg.get("logging", {})
    paths_cfg = cfg.get("paths", {})

    level: str = log_cfg.get("level", "INFO")
    rotation: str = log_cfg.get("rotation", "10 MB")
    retention: str = log_cfg.get("retention", "7 days")
    log_file: str = paths_cfg.get("log_file", "storage/farm.log")

    logger.remove()
    logger.add(
        sys.stderr,
        level=level,
        colorize=True,
        format="<green>{time:HH:mm:ss}</green> | <level>{level:<7}</level> | {message}",
    )
    logger.add(
        log_file,
        level=level,
        rotation=rotation,
        retention=retention,
        encoding="utf-8",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level:<7} | {name}:{line} | {message}",
    )
