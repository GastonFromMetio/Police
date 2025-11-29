"""Static/custom cameras that are not provided by the ACTIA API."""

from __future__ import annotations

from typing import Dict, List, Optional


AMIENS_HLS_URL = (
    "https://visionenvironnement.quanteec.com/contents/encodings/live/"
    "8632de0f-fe1a-45cb-746c-7561-6665-64-9fde-93648b7e713fd/media_0.m3u8"
)

# Ajoutez ici les caméras « bonus » (flux publics, démos internes, etc.)
_EXTRA_CAMERAS: List[Dict[str, str]] = [
    {
        "id": "amiens_webcam",
        "name": "Amiens – Webcam publique",
        "type": "hls",
        "url": AMIENS_HLS_URL,
        # Affichage uniquement : le flux est HLS, pas une IP ACTIA classique.
        "ip": "webcam.amiens.fr",
        "source": "external",
    },
    {
        "id": "phone_ip_webcam",
        "name": "Caméra Smartphone (IP Webcam)",
        # Flux MJPEG continu pour plus de fluidité (IP Webcam -> /video)
        "type": "http",
        "url": "http://192.168.0.94:8080/video",
        # Détection plus fréquente pour réduire la latence des boxes
        "detection_stride": 1,
        "ip": "10.20.0.54",
        "source": "external",
    },
]


def list_extra_cameras() -> List[Dict[str, str]]:
    """Return a shallow copy of custom cameras to merge with the ACTIA list."""
    return [cam.copy() for cam in _EXTRA_CAMERAS]


def get_extra_camera(camera_id: str) -> Optional[Dict[str, str]]:
    """Get a custom camera by id, if it exists."""
    for cam in _EXTRA_CAMERAS:
        if cam.get("id") == camera_id:
            return cam
    return None
