"""Environment and ACTIA configuration helpers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict

BASE_DIR = Path(__file__).resolve().parents[2]
ENV_FILE = BASE_DIR / ".env"

DEFAULT_HOST = "90.63.186.243"
DEFAULT_PORT = 8043
DEFAULT_RTSP_PORT = 5554
DEFAULT_RTSP_STREAM = "0"
DEFAULT_RTSP_MEDIA = "video"


def load_env_file(env_path: Path = ENV_FILE) -> None:
    """Load environment variables from a .env file if present."""
    if not env_path.exists():
        return

    for raw_line in env_path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def env_bool(value: str | None, default: bool = True) -> bool:
    """Parse a boolean environment variable."""
    if value is None:
        return default
    return value.lower() not in {"false", "0", "no"}


def default_actia_params() -> Dict[str, object]:
    """Return default parameters used to call the ACTIA APIs."""
    return {
        "host": os.environ.get("ACTIA_HOST", DEFAULT_HOST),
        "port": int(os.environ.get("ACTIA_PORT", DEFAULT_PORT)),
        "login": os.environ.get("ACTIA_LOGIN", ""),
        "password": os.environ.get("ACTIA_PASSWORD", ""),
        "insecure": not env_bool(os.environ.get("ACTIA_VERIFY_TLS", "true")),
        "rtsp_port": int(os.environ.get("ACTIA_RTSP_PORT", DEFAULT_RTSP_PORT)),
        "rtsp_stream": os.environ.get("ACTIA_RTSP_STREAM", DEFAULT_RTSP_STREAM),
        "rtsp_media": os.environ.get("ACTIA_RTSP_MEDIA", DEFAULT_RTSP_MEDIA),
    }
