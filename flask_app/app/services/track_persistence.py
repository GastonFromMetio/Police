"""Async persistence of camera metadata and track entry/exit timestamps.

This keeps database writes off the hot path of inference threads by buffering
events in a background worker.
"""

from __future__ import annotations

import atexit
import os
import threading
from datetime import datetime
from queue import Empty, Full, Queue
from typing import Dict, Tuple

from flask import Flask

from app.db_models import Camera, LineCrossingEvent, TrackEvent, ZonePresenceEvent
from app.extensions.database import db


class TrackPersistence:
    """Non-blocking writer for track lifecycle events."""

    def __init__(self) -> None:
        self._queue: Queue[Tuple[str, Dict[str, object]]] = Queue(maxsize=5000)
        self._worker: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._enabled = os.environ.get("DISABLE_TRACK_DB", "").lower() not in {"1", "true", "yes"}
        self._app: Flask | None = None

    def init_app(self, app: Flask) -> None:
        """Starts the background worker once the Flask app is ready."""
        if not self._enabled:
            app.logger.info("Track persistence disabled via DISABLE_TRACK_DB")
            return
        self._app = app
        if self._worker is None:
            self._worker = threading.Thread(target=self._run, daemon=True)
            self._worker.start()
            atexit.register(self.stop)

    def stop(self) -> None:
        """Stops the background worker (best effort)."""
        self._stop_event.set()
        if self._worker:
            self._worker.join(timeout=1.5)
            self._worker = None

    def record_camera(self, camera_id: str, name: str | None = None, url: str | None = None) -> None:
        """Ensure the camera row exists; no-op if disabled/queue full."""
        if not self._enabled:
            return
        payload = {
            "camera_id": camera_id,
            "name": name,
            "url": url,
        }
        self._enqueue("camera", payload)

    def record_start(self, camera_id: str, track_id: int, started_at: float, label: str, confidence: float) -> None:
        """Push a track start event in the queue."""
        if not self._enabled:
            return
        payload = {
            "camera_id": camera_id,
            "track_id": track_id,
            "ts": started_at,
            "label": label,
            "confidence": confidence,
        }
        self._enqueue("start", payload)

    def record_end(self, camera_id: str, track_id: int, ended_at: float) -> None:
        """Push a track end event in the queue."""
        if not self._enabled:
            return
        payload = {
            "camera_id": camera_id,
            "track_id": track_id,
            "ts": ended_at,
        }
        self._enqueue("end", payload)

    def record_line_crossing(
        self,
        camera_id: str,
        track_id: int,
        crossed_at: float,
        direction: str,
        label: str | None = None,
        confidence: float | None = None,
    ) -> None:
        """Persist line crossing direction asynchronously."""
        if not self._enabled:
            return
        payload = {
            "camera_id": camera_id,
            "track_id": track_id,
            "ts": crossed_at,
            "direction": direction,
            "label": label,
            "confidence": confidence,
        }
        self._enqueue("cross", payload)

    def record_zone_event(
        self,
        camera_id: str,
        track_id: int,
        entered_at: float,
        action: str,
        label: str | None = None,
        confidence: float | None = None,
    ) -> None:
        """Persist the moment a track enters or exits a configured zone."""
        if not self._enabled:
            return
        payload = {
            "camera_id": camera_id,
            "track_id": track_id,
            "ts": entered_at,
            "action": action,
            "label": label,
            "confidence": confidence,
        }
        self._enqueue("zone", payload)

    def _enqueue(self, kind: str, payload: Dict[str, object]) -> None:
        try:
            self._queue.put_nowait((kind, payload))
        except Full:
            # If the queue is full we silently drop to avoid blocking inference threads.
            pass

    def _run(self) -> None:
        """Worker loop consuming events and writing them to the DB."""
        assert self._app is not None
        while not self._stop_event.is_set():
            try:
                kind, payload = self._queue.get(timeout=0.5)
            except Empty:
                continue
            try:
                with self._app.app_context():
                    if kind == "camera":
                        self._persist_camera(payload)
                    elif kind == "start":
                        self._persist_start(payload)
                    elif kind == "end":
                        self._persist_end(payload)
                    elif kind == "cross":
                        self._persist_cross(payload)
                    elif kind == "zone":
                        self._persist_zone(payload)
                    db.session.commit()
            except Exception as exc:  # pragma: no cover - runtime guard
                db.session.rollback()
                print(f"[TrackPersistence] Failed to persist {kind}: {exc}")

    def _persist_camera(self, payload: Dict[str, object]) -> None:
        camera_id = str(payload.get("camera_id"))
        name = payload.get("name")
        url = payload.get("url")
        camera = Camera.query.filter_by(external_id=camera_id).first()
        if camera is None:
            camera = Camera(external_id=camera_id, name=name, stream_url=url)
            db.session.add(camera)
        else:
            # Light touch update to keep info fresh
            if name and camera.name != name:
                camera.name = name
            if url and camera.stream_url != url:
                camera.stream_url = url

    def _persist_start(self, payload: Dict[str, object]) -> None:
        camera = self._ensure_camera(str(payload.get("camera_id")))
        track_key = self._build_track_key(camera.external_id, int(payload.get("track_id", 0)))
        event = TrackEvent(
            camera_id=camera.id,
            track_key=track_key,
            label=str(payload.get("label")),
            confidence=float(payload.get("confidence", 0.0)),
            started_at=datetime.fromtimestamp(float(payload.get("ts", 0.0))),
        )
        db.session.add(event)

    def _persist_end(self, payload: Dict[str, object]) -> None:
        camera = self._ensure_camera(str(payload.get("camera_id")))
        track_key = self._build_track_key(camera.external_id, int(payload.get("track_id", 0)))
        event = (
            TrackEvent.query.filter_by(camera_id=camera.id, track_key=track_key, ended_at=None)
            .order_by(TrackEvent.started_at.desc())
            .first()
        )
        if event:
            event.ended_at = datetime.fromtimestamp(float(payload.get("ts", 0.0)))

    def _persist_cross(self, payload: Dict[str, object]) -> None:
        camera = self._ensure_camera(str(payload.get("camera_id")))
        track_key = self._build_track_key(camera.external_id, int(payload.get("track_id", 0)))
        event = LineCrossingEvent(
            camera_id=camera.id,
            track_key=track_key,
            direction=str(payload.get("direction", ""))[:16],
            label=str(payload.get("label")) if payload.get("label") else None,
            confidence=float(payload.get("confidence", 0.0))
            if payload.get("confidence") is not None
            else None,
            crossed_at=datetime.fromtimestamp(float(payload.get("ts", 0.0))),
        )
        db.session.add(event)

    def _persist_zone(self, payload: Dict[str, object]) -> None:
        camera = self._ensure_camera(str(payload.get("camera_id")))
        track_key = self._build_track_key(camera.external_id, int(payload.get("track_id", 0)))
        event = ZonePresenceEvent(
            camera_id=camera.id,
            track_key=track_key,
            action=str(payload.get("action", "enter"))[:16],
            label=str(payload.get("label")) if payload.get("label") else None,
            confidence=float(payload.get("confidence", 0.0))
            if payload.get("confidence") is not None
            else None,
            entered_at=datetime.fromtimestamp(float(payload.get("ts", 0.0))),
        )
        db.session.add(event)

    def _ensure_camera(self, external_id: str) -> Camera:
        camera = Camera.query.filter_by(external_id=external_id).first()
        if camera is None:
            camera = Camera(external_id=external_id)
            db.session.add(camera)
            db.session.flush()  # to get PK
        return camera

    @staticmethod
    def _build_track_key(camera_id: str, track_id: int) -> str:
        return f"{camera_id}-{track_id}"


# Global singleton used by tracking/streams
track_store = TrackPersistence()
