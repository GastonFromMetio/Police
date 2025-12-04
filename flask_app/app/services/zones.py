"""Polygonal zone configuration storage with in-memory cache for tracking."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from typing import Dict, List, Sequence, Tuple

from flask import current_app

from app.db_models import Camera, CameraZone
from app.extensions.database import db

# camera_id (external) -> [(x, y), ...] normalized 0-1
_ZONE_CACHE: Dict[str, List[Tuple[float, float]]] = {}
_CACHE_LOCK = threading.Lock()


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _ensure_camera(external_id: str) -> Camera:
    camera = Camera.query.filter_by(external_id=external_id).first()
    if camera is None:
        camera = Camera(external_id=external_id)
        db.session.add(camera)
        db.session.flush()
    return camera


def _normalize_points(
    points: Sequence[Tuple[float, float]],
    frame_size: Tuple[int, int] | None = None,
) -> List[Tuple[float, float]]:
    """Return normalized coordinates; if a frame size is provided, assume pixels."""
    norm_points: List[Tuple[float, float]] = []
    width = height = None
    if frame_size:
        width, height = frame_size
    for x, y in points:
        if width and height:
            norm_points.append((_clamp01(x / float(width)), _clamp01(y / float(height))))
        else:
            norm_points.append((_clamp01(float(x)), _clamp01(float(y))))
    return norm_points


def init_zone_cache(app) -> None:
    """Preload persisted zones into the in-memory cache."""
    with app.app_context():
        rows = CameraZone.query.all()
        with _CACHE_LOCK:
            _ZONE_CACHE.clear()
            for row in rows:
                camera = row.camera
                if camera is None:
                    continue
                try:
                    data = json.loads(row.points_json)
                    pts = [(float(p["x"]), float(p["y"])) for p in data]
                except Exception:
                    continue
                _ZONE_CACHE[camera.external_id] = pts


def get_zone(camera_id: str) -> List[Tuple[float, float]] | None:
    """Return normalized polygon points for a camera, or None."""
    with _CACHE_LOCK:
        cached = _ZONE_CACHE.get(camera_id)
    if cached:
        return list(cached)

    try:
        _ = current_app.name
    except Exception:
        return None
    row = CameraZone.query.join(Camera).filter(Camera.external_id == camera_id).first()
    if row:
        try:
            data = json.loads(row.points_json)
            pts = [(float(p["x"]), float(p["y"])) for p in data]
        except Exception:
            return None
        with _CACHE_LOCK:
            _ZONE_CACHE[camera_id] = pts
        return pts
    return None


def get_zone_for_frame(
    camera_id: str, frame_shape: Tuple[int, int, int]
) -> List[Tuple[float, float]] | None:
    """Return pixel coordinates for the stored zone given a frame shape."""
    zone = get_zone(camera_id)
    if not zone:
        return None
    height, width = frame_shape[:2]
    return [(x * width, y * height) for x, y in zone]


def set_zone(
    camera_id: str,
    points: Sequence[Tuple[float, float]],
    frame_size: Tuple[int, int] | None = None,
) -> List[Tuple[float, float]]:
    """Persist a polygon zone for a camera and update the cache."""
    if len(points) < 3 or len(points) > 8:
        raise ValueError("La zone doit contenir entre 3 et 8 points.")
    norm_points = _normalize_points(points, frame_size)
    camera = _ensure_camera(camera_id)
    row = CameraZone.query.filter_by(camera_id=camera.id).first()
    payload = json.dumps([{"x": x, "y": y} for x, y in norm_points])
    now = datetime.utcnow()
    if row is None:
        row = CameraZone(
            camera_id=camera.id,
            points_json=payload,
            created_at=now,
            updated_at=now,
        )
        db.session.add(row)
    else:
        row.points_json = payload
        row.updated_at = now
    db.session.commit()

    with _CACHE_LOCK:
        _ZONE_CACHE[camera_id] = norm_points
    return norm_points


def clear_zone(camera_id: str) -> bool:
    """Remove persisted zone for a camera; returns True if something was deleted."""
    deleted = False
    row = CameraZone.query.join(Camera).filter(Camera.external_id == camera_id).first()
    if row:
        db.session.delete(row)
        db.session.commit()
        deleted = True
    with _CACHE_LOCK:
        _ZONE_CACHE.pop(camera_id, None)
    return deleted
