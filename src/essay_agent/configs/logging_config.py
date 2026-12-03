import logging
from logging.config import dictConfig
import os
from pathlib import Path

import yaml


def init_logging(level: int = logging.INFO) -> dict | None:
    """Initialize logging from logger.yaml if configured, else use basicConfig."""
    package_dir = Path(__file__).resolve().parent.parent
    logger_path = package_dir / "logger.yaml"
    env = os.getenv("ENV_FOR_DYNACONF")

    if logger_path.exists() and env:
        with open(logger_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
        if env in config:
            dictConfig(config[env])
            return config[env]

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    return None
