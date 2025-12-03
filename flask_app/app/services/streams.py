"""RTSP helpers to convert ACTIA streams to MJPEG."""

from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque
from typing import Any, Dict, Generator, List, Tuple

import cv2
import numpy as np
import requests

from app.services.detections import DetectionUnavailable, ensure_recent_detections
from app.services.tracking import registry as tracking_registry

# Paramétrage overlay via .env (fréquence et stride d'inférence)
def _env_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, default))
    except Exception:
        return default


def _env_int(key: str, default: int) -> int:
    try:
        return int(float(os.environ.get(key, default)))
    except Exception:
        return default


OVERLAY_TARGET_FPS = max(1.0, _env_float("OVERLAY_TARGET_FPS", 10.0))
OVERLAY_DETECTION_STRIDE = max(1, _env_int("OVERLAY_DETECTION_STRIDE", 2))

PLACEHOLDER_JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00H\x00H\x00\x00\xff\xe1\x00\x9a"
    b"Exif\x00\x00MM\x00*\x00\x00\x00\x08\x00\x03\x01\x12\x00\x03\x00\x00\x00\x01\x00"
    b"\x01\x00\x00\x01\x1a\x00\x05\x00\x00\x00\x01\x00\x00\x00J\x01\x1b\x00\x05\x00"
    b"\x00\x00\x01\x00\x00\x00R\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x008"
)

# Cache overlay frames pour éviter de recalculer à chaque requête HTTP.
# camera_id -> (jpeg_bytes, ts)
_OVERLAY_CACHE: Dict[str, Tuple[bytes, float]] = {}
_OVERLAY_CACHE_LOCK = threading.Lock()

# Historique des centres par (camera_id, track_id) pour dessiner des trajectoires
_TRACK_HISTORY: Dict[Tuple[str, int], deque[Tuple[int, int]]] = defaultdict(
    lambda: deque(maxlen=30)
)
_TRACK_HISTORY_LOCK = threading.Lock()

# Cache des tracks calculés récemment (réutilisé par l'API /tracking).
# camera_id -> (tracks, ts)
_TRACKS_CACHE: Dict[str, Tuple[List[Dict[str, float]], float]] = {}
_TRACKS_CACHE_LOCK = threading.Lock()

# Stats de timing tracking par caméra: camera_id -> last_duration_seconds
_TRACK_TIMING: Dict[str, float] = {}
_TRACK_TIMING_LOCK = threading.Lock()

# Workers overlay par caméra
_OVERLAY_WORKERS: Dict[str, "OverlayWorker"] = {}
_OVERLAY_WORKERS_LOCK = threading.Lock()



def build_rtsp_url(camera_id: str, params: Dict[str, Any]) -> str:
    """Return the RTSP URL for a given camera using environment parameters."""
    stream_suffix = params["rtsp_stream"]
    media = params["rtsp_media"]
    return (
        f"rtsp://{params['login']}:{params['password']}@"
        f"{params['host']}:{params['rtsp_port']}/{camera_id}/push{stream_suffix}/{media}"
    )


class RTSPStreamWorker:
    """Background worker that keeps reading frames from a RTSP source."""

    def __init__(
        self,
        camera_id: str,
        params: Dict[str, Any],
        source_url: str | None = None,
        reconnect_delay: float = 3.0,
        stale_after: float = 10.0,
    ) -> None:
        self.camera_id = camera_id
        self.params = params
        self.source_url = source_url
        self.reconnect_delay = reconnect_delay
        self.stale_after = stale_after

        self._capture: cv2.VideoCapture | None = None
        self._frame_lock = threading.Lock()
        self._last_frame: bytes | None = None
        self._last_raw_frame: np.ndarray | None = None
        self._last_ts: float = 0.0
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _open_capture(self) -> bool:
        url = self.source_url or build_rtsp_url(self.camera_id, self.params)
        capture = cv2.VideoCapture(url)
        if capture.isOpened():
            # Réduit la latence en limitant le buffer interne (si supporté par le backend).
            capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            self._capture = capture
            return True
        capture.release()
        self._capture = None
        print(f"[RTSPStreamWorker] Unable to open capture for {self.camera_id} ({url})")
        return False

    def _release_capture(self) -> None:
        if self._capture is not None:
            self._capture.release()
            self._capture = None

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self._capture is None:
                    if not self._open_capture():
                        time.sleep(self.reconnect_delay)
                        continue

                assert self._capture is not None
                success, frame = self._capture.read()
                if not success or frame is None:
                    print(f"[RTSPStreamWorker] read() failed for {self.camera_id}, reconnecting")
                    self._release_capture()
                    time.sleep(self.reconnect_delay)
                    continue

                # Ici on encode une version "sans overlay" pour le mode simple
                ret, buffer = cv2.imencode(".jpg", frame)
                if not ret:
                    print(f"[RTSPStreamWorker] imencode failed for {self.camera_id}")
                    continue
                frame_bytes = buffer.tobytes()
                now = time.time()
                with self._frame_lock:
                    self._last_raw_frame = frame  # pas besoin de .copy() ici
                    self._last_frame = frame_bytes
                    self._last_ts = now
            except Exception as exc:  # pragma: no cover - runtime guard
                print(f"[RTSPStreamWorker] FATAL error on {self.camera_id}: {exc}")
                self._release_capture()
                time.sleep(self.reconnect_delay)

    def get_latest_frame(self) -> bytes | None:
        with self._frame_lock:
            frame = self._last_frame
            ts = self._last_ts
        if frame and (time.time() - ts) <= self.stale_after:
            return frame
        return None

    def get_latest_raw_frame(self) -> np.ndarray | None:
        with self._frame_lock:
            frame = self._last_raw_frame
            ts = self._last_ts
        if frame is not None and (time.time() - ts) <= self.stale_after:
            return frame
        return None

    def stop(self) -> None:
        self._stop_event.set()
        self._release_capture()
        self._thread.join(timeout=1)


class SnapshotStreamWorker:
    """Poll a JPEG endpoint as if it were a camera feed."""

    def __init__(
        self,
        camera_id: str,
        source_url: str,
        refresh_seconds: float = 1.0,
        stale_after: float = 10.0,
    ) -> None:
        self.camera_id = camera_id
        self.source_url = source_url
        self.refresh_seconds = max(0.2, refresh_seconds)
        self.stale_after = stale_after

        self._frame_lock = threading.Lock()
        self._last_frame: bytes | None = None
        self._last_raw_frame: np.ndarray | None = None
        self._last_ts: float = 0.0
        self._last_log: float = 0.0
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _build_url(self) -> str:
        sep = "&" if "?" in self.source_url else "?"
        return f"{self.source_url}{sep}t={int(time.time())}"

    def _run(self) -> None:
        while not self._stop_event.is_set():
            start = time.time()
            try:
                url = self._build_url()
                response = requests.get(url, timeout=5)
                response.raise_for_status()
                content = response.content
                arr = np.frombuffer(content, np.uint8)
                frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if frame is None:
                    raise RuntimeError("imdecode of snapshot failed")
                ret, buffer = cv2.imencode(".jpg", frame)
                if not ret:
                    raise RuntimeError("imencode of snapshot failed")

                now = time.time()
                with self._frame_lock:
                    self._last_raw_frame = frame
                    self._last_frame = buffer.tobytes()
                    self._last_ts = now
            except Exception as exc:  # pragma: no cover - runtime guard
                now = time.time()
                if (now - self._last_log) >= 5.0:
                    print(f"[SnapshotStreamWorker] {self.camera_id} erreur: {exc}")
                    self._last_log = now
            elapsed = time.time() - start
            delay = self.refresh_seconds - elapsed
            if delay > 0:
                time.sleep(delay)

    def get_latest_frame(self) -> bytes | None:
        with self._frame_lock:
            frame = self._last_frame
            ts = self._last_ts
        if frame and (time.time() - ts) <= self.stale_after:
            return frame
        return None

    def get_latest_raw_frame(self) -> np.ndarray | None:
        with self._frame_lock:
            frame = self._last_raw_frame
            ts = self._last_ts
        if frame is not None and (time.time() - ts) <= self.stale_after:
            return frame
        return None

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=1)


class HttpMJPEGStreamWorker:
    """Stream MJPEG over HTTP (IP Webcam /video) en gardant le dernier frame frais."""

    def __init__(
        self,
        camera_id: str,
        source_url: str,
        stale_after: float = 3.0,
    ) -> None:
        self.camera_id = camera_id
        self.source_url = source_url
        self.stale_after = stale_after

        self._frame_lock = threading.Lock()
        self._last_frame: bytes | None = None
        self._last_raw_frame: np.ndarray | None = None
        self._last_ts: float = 0.0
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                resp = requests.get(self.source_url, stream=True, timeout=5)
                resp.raise_for_status()
                buffer = b""
                for chunk in resp.iter_content(chunk_size=2048):
                    if self._stop_event.is_set():
                        break
                    if not chunk:
                        continue
                    buffer += chunk

                    # Extraction simple par marqueurs JPEG pour rester robuste aux headers non standards
                    start = buffer.find(b"\xff\xd8")
                    end = buffer.find(b"\xff\xd9", start + 2)
                    if start != -1 and end != -1:
                        jpeg_bytes = buffer[start : end + 2]
                        buffer = buffer[end + 2 :]

                        arr = np.frombuffer(jpeg_bytes, np.uint8)
                        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                        if frame is None:
                            continue
                        ret, buffer_enc = cv2.imencode(".jpg", frame)
                        if not ret:
                            continue
                        now = time.time()
                        with self._frame_lock:
                            self._last_raw_frame = frame
                            self._last_frame = buffer_enc.tobytes()
                            self._last_ts = now

                    # Evite que le buffer grossisse indéfiniment si on loupe les marqueurs
                    if len(buffer) > 2_000_000:
                        buffer = buffer[-200_000:]

            except Exception as exc:  # pragma: no cover - runtime guard
                print(f"[HttpMJPEGStreamWorker] {self.camera_id} erreur: {exc}")
                time.sleep(1.0)

    def get_latest_frame(self) -> bytes | None:
        with self._frame_lock:
            frame = self._last_frame
            ts = self._last_ts
        if frame and (time.time() - ts) <= self.stale_after:
            return frame
        return None

    def get_latest_raw_frame(self) -> np.ndarray | None:
        with self._frame_lock:
            frame = self._last_raw_frame
            ts = self._last_ts
        if frame is not None and (time.time() - ts) <= self.stale_after:
            return frame
        return None

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=1)


class RTSPStreamManager:
    """Keep a cache of running workers to avoid reopening RTSP sessions."""

    def __init__(self) -> None:
        self._workers: Dict[Tuple[str, str], object] = {}
        self._lock = threading.Lock()

    def _make_key(
        self,
        camera_id: str,
        params: Dict[str, Any],
        source_url: str | None,
        camera_type: str | None,
        refresh_seconds: float | None,
        detection_stride: int | None,
    ) -> Tuple[str, str]:
        if source_url:
            key = f"{camera_type or 'direct'}|{source_url}"
            if camera_type == "snapshot" and refresh_seconds:
                key += f"|refresh={refresh_seconds}"
            if detection_stride:
                key += f"|stride={detection_stride}"
            return (camera_id, key)
        return (
            camera_id,
            "|".join(
                str(params[key])
                for key in ("host", "rtsp_port", "rtsp_stream", "rtsp_media", "login")
            ),
        )

    def get_worker(
        self,
        camera_id: str,
        params: Dict[str, Any],
        source_url: str | None = None,
        camera_type: str | None = None,
        refresh_seconds: float | None = None,
        detection_stride: int | None = None,
    ):
        key = self._make_key(
            camera_id,
            params,
            source_url,
            camera_type,
            refresh_seconds,
            detection_stride,
        )
        with self._lock:
            worker = self._workers.get(key)
            if worker is None:
                if camera_type == "snapshot":
                    if not source_url:
                        raise RuntimeError("URL snapshot manquante pour la caméra externe.")
                    worker = SnapshotStreamWorker(
                        camera_id,
                        source_url,
                        refresh_seconds=refresh_seconds or 1.0,
                    )
                elif camera_type == "http":
                    if not source_url:
                        raise RuntimeError("URL MJPEG manquante pour la caméra externe.")
                    worker = HttpMJPEGStreamWorker(camera_id, source_url)
                else:
                    worker = RTSPStreamWorker(camera_id, params, source_url=source_url)
                self._workers[key] = worker
            return worker


manager = RTSPStreamManager()


def _draw_detections(frame: np.ndarray, detections: List[Dict[str, float]]) -> np.ndarray:
    for det in detections:
        bbox = det.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        x1, y1, x2, y2 = [int(v) for v in bbox]
        label = det.get("label", "obj")
        conf = det.get("confidence")
        cx = int((x1 + x2) / 2)
        cy = int((y1 + y2) / 2)
        color = (0, 190, 255)
        cv2.circle(frame, (cx, cy), 6, color, thickness=-1)
        text = f"{label} {conf:.1f}%" if isinstance(conf, (int, float)) else str(label)
        cv2.putText(frame, text, (cx + 8, cy), cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
    return frame


def _update_track_history(camera_id: str, tracks: List[Dict[str, float]]) -> None:
    with _TRACK_HISTORY_LOCK:
        for track in tracks:
            bbox = track.get("bbox")
            track_id = track.get("id")
            if track_id is None or not bbox or len(bbox) != 4:
                continue
            x1, y1, x2, y2 = bbox
            cx = int((x1 + x2) / 2)
            cy = int((y1 + y2) / 2)
            _TRACK_HISTORY[(camera_id, int(track_id))].append((cx, cy))


def _draw_tracks(
    frame: np.ndarray,
    tracks: List[Dict[str, float]],
    camera_id: str,
    show_paths: bool = True,
) -> np.ndarray:
    for track in tracks:
        bbox = track.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        x1, y1, x2, y2 = [int(v) for v in bbox]
        label = track.get("label", "obj")
        track_id = track.get("id")
        conf = track.get("confidence")
        cx = int((x1 + x2) / 2)
        cy = int((y1 + y2) / 2)
        color = (80, 220, 100)
        if show_paths:
            key = (camera_id, int(track_id)) if track_id is not None else None
            if key:
                with _TRACK_HISTORY_LOCK:
                    pts = list(_TRACK_HISTORY.get(key, []))
                if len(pts) >= 2:
                    pts_np = np.array(pts, dtype=np.int32).reshape(-1, 1, 2)
                    cv2.polylines(frame, [pts_np], isClosed=False, color=color, thickness=2)
        cv2.circle(frame, (cx, cy), 7, color, thickness=-1)
        text = f"ID {track_id}" if track_id is not None else str(label)
        if isinstance(conf, (int, float)):
            text += f" {conf:.1f}%"
        cv2.putText(
            frame,
            text,
            (cx + 10, cy),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            color,
            2,
            cv2.LINE_AA,
        )
    return frame


def _update_tracks_cache(camera_id: str, tracks: List[Dict[str, float]]) -> None:
    """Enregistre les derniers tracks calculés pour reuse côté API."""
    with _TRACKS_CACHE_LOCK:
        _TRACKS_CACHE[camera_id] = (tracks, time.time())


def get_cached_tracks(camera_id: str, max_age: float = 0.8) -> List[Dict[str, float]]:
    """Retourne les tracks récents si disponibles."""
    with _TRACKS_CACHE_LOCK:
        entry = _TRACKS_CACHE.get(camera_id)
    if not entry:
        return []
    tracks, ts = entry
    if (time.time() - ts) <= max_age:
        return tracks
    return []


class OverlayWorker:
    """
    Thread dédié à une caméra pour calculer les overlays (tracking + boxes)
    et pousser le dernier JPEG dans _OVERLAY_CACHE.
    """

    def __init__(
        self,
        camera_id: str,
        params: Dict[str, Any],
        base_worker: RTSPStreamWorker | SnapshotStreamWorker,
        target_fps: float = OVERLAY_TARGET_FPS,
        paths_enabled: bool = False,
        detection_stride: int = OVERLAY_DETECTION_STRIDE,
    ) -> None:
        self.camera_id = camera_id
        self.params = params
        self.base_worker = base_worker
        self.target_fps = target_fps
        self.paths_enabled = paths_enabled
        self.detection_stride = max(1, detection_stride)
        self._frame_count = 0
        self._last_tracks: List[Dict[str, float]] = []

        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        frame_period = 1.0 / self.target_fps
        missing_since: float | None = None
        last_missing_log = 0.0
        while not self._stop_event.is_set():
            start = time.time()
            try:
                raw_frame = self.base_worker.get_latest_raw_frame()
                if raw_frame is None:
                    # Pas de frame récente, on attend un peu mais on loggue si ça dure
                    now = time.time()
                    if missing_since is None:
                        missing_since = now
                    if now - missing_since > 5.0 and (now - last_missing_log) > 5.0:
                        print(f"[OverlayWorker] Pas de frame récente pour {self.camera_id} depuis {now - missing_since:.1f}s")
                        last_missing_log = now
                    time.sleep(0.1)
                    continue
                missing_since = None

                frame = raw_frame.copy()
                self._frame_count += 1
                tracks: List[Dict[str, float]] = []

                # Décimer les appels au modèle pour réduire la contention multi-cam
                should_update = (self._frame_count % self.detection_stride == 0) or not self._last_tracks
                if should_update:
                    try:
                        tracker = tracking_registry.get(self.camera_id)
                        tracks = tracker.update(self.camera_id, frame)
                        self._last_tracks = tracks
                        _update_tracks_cache(self.camera_id, tracks)
                        _update_track_history(self.camera_id, tracks)
                        overlay = _draw_tracks(frame, tracks, self.camera_id, show_paths=self.paths_enabled)
                    except DetectionUnavailable:
                        # fallback sur simple détection
                        self._last_tracks = []
                        try:
                            detections = ensure_recent_detections(self.camera_id, frame)
                            overlay = _draw_detections(frame, detections)
                        except DetectionUnavailable:
                            overlay = frame
                else:
                    tracks = self._last_tracks
                    overlay = _draw_tracks(frame, tracks, self.camera_id, show_paths=self.paths_enabled)

                ret, buffer = cv2.imencode(".jpg", overlay)
                if ret:
                    encoded = buffer.tobytes()
                    now = time.time()
                    with _OVERLAY_CACHE_LOCK:
                        _OVERLAY_CACHE[self.camera_id] = (encoded, now)

            except Exception as exc:  # pragma: no cover - runtime guard
                print(f"[OverlayWorker] FATAL error on {self.camera_id}: {exc}")
                # on ne quitte PAS la boucle, on laisse une chance de repartir

            elapsed = time.time() - start
            delay = frame_period - elapsed
            if delay > 0:
                time.sleep(delay)

    def set_paths_enabled(self, enabled: bool) -> None:
        self.paths_enabled = enabled

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=1)


def ensure_overlay_worker(
    camera_id: str,
    params: Dict[str, Any],
    base_worker: RTSPStreamWorker | SnapshotStreamWorker,
    paths_enabled: bool = False,
    target_fps: float | None = None,
    detection_stride: int | None = None,
) -> OverlayWorker:
    with _OVERLAY_WORKERS_LOCK:
        worker = _OVERLAY_WORKERS.get(camera_id)
        if worker is None:
            worker = OverlayWorker(
                camera_id,
                params,
                base_worker,
                target_fps=target_fps or OVERLAY_TARGET_FPS,
                paths_enabled=paths_enabled,
                detection_stride=detection_stride or OVERLAY_DETECTION_STRIDE,
            )
            _OVERLAY_WORKERS[camera_id] = worker
        else:
            worker.set_paths_enabled(paths_enabled)
            if target_fps:
                worker.target_fps = target_fps
            if detection_stride:
                worker.detection_stride = max(1, detection_stride)
        return worker


def stop_all_workers() -> None:
    """Arrête tous les workers RTSP et overlay et vide les caches."""
    with _OVERLAY_WORKERS_LOCK:
        overlay_workers = list(_OVERLAY_WORKERS.values())
        _OVERLAY_WORKERS.clear()
    for worker in overlay_workers:
        worker.stop()

    with manager._lock:  # type: ignore[attr-defined]
        rtsp_workers = list(manager._workers.values())
        manager._workers.clear()
    for worker in rtsp_workers:
        worker.stop()

    with _OVERLAY_CACHE_LOCK:
        _OVERLAY_CACHE.clear()
    with _TRACK_HISTORY_LOCK:
        _TRACK_HISTORY.clear()
    with _TRACKS_CACHE_LOCK:
        _TRACKS_CACHE.clear()


def get_or_update_tracks(
    camera_id: str,
    frame: np.ndarray,
    cache_max_age: float = 2.0,
) -> List[Dict[str, float]]:
    """
    Retourne les tracks récents si dispo, sinon relance le tracker.
    Permet d'éviter un double passage modèle entre OverlayWorker et API /tracking.
    """
    cached = get_cached_tracks(camera_id, max_age=cache_max_age)
    if cached:
        return cached
    tracker = tracking_registry.get(camera_id)
    start = time.time()
    tracks = tracker.update(camera_id, frame)
    duration = time.time() - start
    with _TRACK_TIMING_LOCK:
        _TRACK_TIMING[camera_id] = duration
    if duration > 1.0:
        print(f"[Tracking] {camera_id} update a pris {duration:.2f}s")
    _update_tracks_cache(camera_id, tracks)
    return tracks


def get_last_tracking_duration(camera_id: str) -> float | None:
    """Retourne la durée (en secondes) du dernier tracking pour cette caméra."""
    with _TRACK_TIMING_LOCK:
        return _TRACK_TIMING.get(camera_id)


def generate_frames(
    camera_id: str,
    params: Dict[str, Any],
    overlay_boxes: bool = False,
    overlay_paths: bool = False,
    stream_fps: float = 25.0,
    source_url: str | None = None,
    camera_type: str | None = None,
    refresh_seconds: float | None = None,
    detection_stride: int | None = None,
    use_overlay_worker: bool = True,
) -> Generator[bytes, None, None]:
    """
    Yield JPEG frames converted from the RTSP stream.

    - Si overlay_boxes=False : on pousse les frames "brutes" MJPEG.
    - Si overlay_boxes=True : on lit _OVERLAY_CACHE (calculé en fond par OverlayWorker).
    """
    base_worker = manager.get_worker(
        camera_id,
        params,
        source_url=source_url,
        camera_type=camera_type,
        refresh_seconds=refresh_seconds,
        detection_stride=detection_stride,
    )
    is_snapshot = camera_type == "snapshot"
    snapshot_refresh = refresh_seconds or 1.0
    frame_period = snapshot_refresh if is_snapshot else 1.0 / stream_fps

    if overlay_boxes and use_overlay_worker:
        # On s'assure qu'un worker overlay tourne pour cette caméra
        target_fps = OVERLAY_TARGET_FPS
        if is_snapshot and snapshot_refresh:
            target_fps = max(0.2, min(OVERLAY_TARGET_FPS, 1.0 / snapshot_refresh))
        ensure_overlay_worker(
            camera_id,
            params,
            base_worker,
            paths_enabled=overlay_paths,
            target_fps=target_fps,
            detection_stride=detection_stride or OVERLAY_DETECTION_STRIDE,
        )

    while True:
        loop_start = time.time()

        if overlay_boxes and use_overlay_worker:
            # Lecture du dernier overlay prêt dans le cache
            overlay_frame = None
            with _OVERLAY_CACHE_LOCK:
                cached = _OVERLAY_CACHE.get(camera_id)
            if cached:
                encoded, ts = cached
                # Si l'overlay est trop vieux, on préfère un frame brut frais
                if (time.time() - ts) <= 0.8:
                    overlay_frame = encoded
            if overlay_frame is not None:
                encoded_frame = overlay_frame
            else:
                # Pas encore d'overlay (ou trop vieux) => fallback sur frame brute
                frame = base_worker.get_latest_frame()
                encoded_frame = frame if frame is not None else PLACEHOLDER_JPEG
        elif overlay_boxes:
            # Mode sans worker overlay : on calcule à la volée pour limiter les threads
            raw_frame = base_worker.get_latest_raw_frame()
            if raw_frame is None:
                encoded_frame = PLACEHOLDER_JPEG
            else:
                frame = raw_frame.copy()
                try:
                    tracker = tracking_registry.get(camera_id)
                    tracks = tracker.update(camera_id, frame)
                    _update_tracks_cache(camera_id, tracks)
                    _update_track_history(camera_id, tracks)
                    overlay = _draw_tracks(frame, tracks, camera_id, show_paths=overlay_paths)
                except DetectionUnavailable:
                    try:
                        detections = ensure_recent_detections(camera_id, frame)
                        overlay = _draw_detections(frame, detections)
                    except DetectionUnavailable:
                        overlay = frame

                ret, buffer = cv2.imencode(".jpg", overlay)
                encoded_frame = buffer.tobytes() if ret else PLACEHOLDER_JPEG
        else:
            frame = base_worker.get_latest_frame()
            encoded_frame = frame if frame is not None else PLACEHOLDER_JPEG

        yield (
            b"--frame\r\n"
            b"Content-Type: image/jpeg\r\n\r\n"
            + encoded_frame
            + b"\r\n"
        )

        # Cadence stable du flux MJPEG (évite de saturer le client et garde un rythme fluide)
        elapsed = time.time() - loop_start
        delay = frame_period - elapsed
        if delay > 0:
            time.sleep(delay)
