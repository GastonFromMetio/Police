"""Line configuration storage with in-memory cache for tracking."""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Dict, Optional, Tuple

from flask import current_app

from app.db_models import Camera, CameraLine
from app.extensions.database import db

# camera_id (external) -> (x1, y1, x2, y2) normalized 0-1
_LINE_CACHE: Dict[str, Tuple[float, float, float, float]] = {}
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
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    frame_size: Tuple[int, int] | None = None,
) -> Tuple[float, float, float, float]:
    """Return normalized coordinates. If a frame size is provided, assume pixels."""
    if frame_size:
        width, height = frame_size
        if width > 0 and height > 0:
            return (
                _clamp01(x1 / float(width)),
                _clamp01(y1 / float(height)),
                _clamp01(x2 / float(width)),
                _clamp01(y2 / float(height)),
            )
    # If caller already passed normalized coords, clamp them.
    return tuple(_clamp01(v) for v in (x1, y1, x2, y2))  # type: ignore[return-value]


def init_line_cache(app) -> None:
    """Preload persisted lines into the in-memory cache."""
    with app.app_context():
        rows = CameraLine.query.all()
        with _CACHE_LOCK:
            _LINE_CACHE.clear()
            for row in rows:
                camera = row.camera
                if camera is None:
                    continue
                _LINE_CACHE[camera.external_id] = (row.x1, row.y1, row.x2, row.y2)


def get_line(camera_id: str) -> Tuple[float, float, float, float] | None:
    """Return normalized line endpoints for a camera, or None."""
    with _CACHE_LOCK:
        cached = _LINE_CACHE.get(camera_id)
    if cached:
        return cached

    # Lazy load from DB if not already cached (requires app context).
    try:
        _ = current_app.name  # triggers RuntimeError if no context
    except Exception:
        return None
    row = (
        CameraLine.query.join(Camera)
        .filter(Camera.external_id == camera_id)
        .first()
    )
    if row:
        with _CACHE_LOCK:
            _LINE_CACHE[camera_id] = (row.x1, row.y1, row.x2, row.y2)
        return row.x1, row.y1, row.x2, row.y2
    return None


def get_line_for_frame(
    camera_id: str, frame_shape: Tuple[int, int, int]
) -> Optional[Tuple[Tuple[float, float], Tuple[float, float]]]:
    """
    Return absolute pixel coordinates for the stored line given a frame shape.
    """
    line = get_line(camera_id)
    if not line:
        return None
    x1, y1, x2, y2 = line
    height, width = frame_shape[:2]
    return (x1 * width, y1 * height), (x2 * width, y2 * height)


def set_line(
    camera_id: str,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    frame_size: Tuple[int, int] | None = None,
) -> Dict[str, float]:
    """Persist a line for a camera and update the cache."""
    norm_x1, norm_y1, norm_x2, norm_y2 = _normalize_points(x1, y1, x2, y2, frame_size)
    camera = _ensure_camera(camera_id)
    row = CameraLine.query.filter_by(camera_id=camera.id).first()
    now = datetime.utcnow()
    if row is None:
        row = CameraLine(
            camera_id=camera.id,
            x1=norm_x1,
            y1=norm_y1,
            x2=norm_x2,
            y2=norm_y2,
            created_at=now,
            updated_at=now,
        )
        db.session.add(row)
    else:
        row.x1 = norm_x1
        row.y1 = norm_y1
        row.x2 = norm_x2
        row.y2 = norm_y2
        row.updated_at = now
    db.session.commit()

    with _CACHE_LOCK:
        _LINE_CACHE[camera_id] = (norm_x1, norm_y1, norm_x2, norm_y2)
    return {"x1": norm_x1, "y1": norm_y1, "x2": norm_x2, "y2": norm_y2}


def clear_line(camera_id: str) -> bool:
    """Remove persisted line for a camera; returns True if something was deleted."""
    deleted = False
    row = (
        CameraLine.query.join(Camera)
        .filter(Camera.external_id == camera_id)
        .first()
    )
    if row:
        db.session.delete(row)
        db.session.commit()
        deleted = True
    with _CACHE_LOCK:
        _LINE_CACHE.pop(camera_id, None)
    return deleted
