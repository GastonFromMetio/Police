"""HTTP helpers to talk with the ACTIA API."""

from __future__ import annotations

import json
from typing import Any, Dict, List

import requests
from requests.auth import HTTPDigestAuth
from requests.exceptions import RequestException

from app.settings import DEFAULT_HOST, DEFAULT_PORT


def fetch_camera_list(
    login: str,
    password: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    verify_tls: bool = True,
) -> List[Dict[str, Any]]:
    """Call the ACTIA API and return the list of cameras."""
    url = f"https://{host}:{port}/api/v1/cameras_list"
    try:
        response = requests.get(
            url,
            auth=HTTPDigestAuth(login, password),
            timeout=30,
            verify=verify_tls,
        )
    except RequestException as exc:  # pragma: no cover - network call
        raise RuntimeError(f"Unable to reach {url}: {exc}") from exc

    if response.status_code == 401:
        raise RuntimeError("Authentication failed: verify login/password pair.")

    try:
        response.raise_for_status()
    except RequestException as exc:
        raise RuntimeError(f"ACTIA API error ({response.status_code}): {exc}") from exc

    try:
        payload = response.json()
    except json.JSONDecodeError as exc:
        raise RuntimeError("Response was not valid JSON.") from exc

    cameras = payload.get("cameraslist")
    if cameras is None:
        raise RuntimeError("JSON payload does not contain 'cameraslist'.")
    if not isinstance(cameras, list):
        raise RuntimeError("'cameraslist' is not a list.")

    return cameras
