"""Utilities to run RT-DETR detections on camera frames."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Dict, List, Tuple

import cv2
import numpy as np
import torch
import time

import importlib

try:  # Heavy dependency only needed when detections are requested.
    _ultralytics_mod = importlib.import_module("ultralytics")
    UltralyticsRTDETR = getattr(_ultralytics_mod, "RTDETR", None)
    if UltralyticsRTDETR is None:
        raise ImportError("RTDETR not found in ultralytics")
except Exception as exc:  # pragma: no cover - runtime guard
    UltralyticsRTDETR = None
    _IMPORT_ERROR = exc
else:
    _IMPORT_ERROR = None

from app.settings import BASE_DIR

custom_path = os.environ.get("RTDETR_MODEL_ID")
if custom_path:
    candidate = Path(custom_path).expanduser()
    if not candidate.is_absolute():
        candidate = BASE_DIR / candidate
else:
    candidate = BASE_DIR / "flask_app" / "models" / "rtdetr-l-kaggle.pt"
DEFAULT_MODEL_PATH = candidate

def _parse_number(key: str, default: float, caster):
    """Parse numeric env var and tolerate inline comments."""
    raw = os.environ.get(key)
    if raw is None:
        return default
    cleaned = raw.split("#", 1)[0].strip()
    if not cleaned:
        return default
    try:
        return caster(cleaned)
    except Exception:
        print(f"[Config] {key} invalide ({raw!r}), utilisation de {default}")
        return default


DEFAULT_CONFIDENCE = _parse_number("RTDETR_CONFIDENCE", 0.6, float)
MAX_DETECTIONS = _parse_number("RTDETR_MAX_DETECTIONS", 10, int)
# 0 = pas de reuse : on refait une inference à chaque appel
DEFAULT_MAX_AGE = max(0.0, _parse_number("RTDETR_MAX_AGE", 0.0, float))
DEVICE_OVERRIDE = os.environ.get("RTDETR_DEVICE")
RESIZE_DOWNSCALE = _parse_number("RTDETR_DOWNSCALE", 1.0, float)
INFER_IMGSZ = _parse_number("RTDETR_IMGSZ", 640, int)
# Intervalle mini entre inférences (0 = chaque frame si le lock est dispo)
MIN_INFER_INTERVAL = max(0.0, _parse_number("RTDETR_MIN_INTERVAL", 0.0, float))
# Restreint les classes d'intérêt pour limiter le bruit.
FOCUSED_CLASSES = {cls.lower() for cls in ("person", "truck", "car")}


class DetectionUnavailable(RuntimeError):
    """Raised when the detection model cannot be created."""


_CACHE_LOCK = threading.Lock()
_DETECTIONS_CACHE: Dict[str, Tuple[List[Dict[str, object]], float]] = {}


def _prepare_frame(frame: np.ndarray) -> Tuple[np.ndarray, float, float]:
    """Resize frame for faster inference while tracking original scale."""
    if RESIZE_DOWNSCALE >= 1.0:
        return frame, 1.0, 1.0

    h, w = frame.shape[:2]
    if h == 0 or w == 0:
        return frame, 1.0, 1.0

    scale = max(RESIZE_DOWNSCALE, 0.1)
    target_w = max(1, int(w * scale))
    target_h = max(1, int(h * scale))
    resized = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
    return resized, w / float(target_w), h / float(target_h)


class RTDetrDetector:
    """Wrapper that runs RT-DETR on demand and caches recent predictions."""

    def __init__(
        self,
        model_path: str | os.PathLike[str] | None = None,
        confidence: float = DEFAULT_CONFIDENCE,
        max_detections: int = MAX_DETECTIONS,
    ) -> None:
        if UltralyticsRTDETR is None:
            raise DetectionUnavailable(
                "RT-DETR indisponible: installez la dépendance 'ultralytics'."
            ) from _IMPORT_ERROR

        self.model_path = Path(model_path or DEFAULT_MODEL_PATH).expanduser()
        if not self.model_path.exists():
            raise DetectionUnavailable(
                f"Poids RT-DETR introuvables: {self.model_path}. "
                "Placez rtdetr-l.pt dans le dossier du projet ou définissez RTDETR_MODEL_ID."
            )

        try:
            self._model = UltralyticsRTDETR(self.model_path.as_posix())
        except Exception as exc:  # pragma: no cover - runtime guard
            raise DetectionUnavailable(f"Impossible de charger le modèle RT-DETR: {exc}") from exc

        self._device = self._select_device()

        try:
            self._model.to(self._device)
        except AttributeError:
            # Older Ultralytics versions déplacent le modèle via l'attribut .model
            underlying = getattr(self._model, "model", None)
            if underlying is not None:
                underlying.to(self._device)
        except Exception as exc:  # pragma: no cover - runtime guard
            raise DetectionUnavailable(f"Impossible de déplacer le modèle sur {self._device}: {exc}") from exc

        self.confidence = confidence
        self.max_detections = max(1, max_detections)

        self._lock = threading.Lock()
        self._timing_lock = threading.Lock()
        self._last_infer_ts: Dict[str, float] = {}

    def detect(self, camera_id: str, frame: np.ndarray) -> List[Dict[str, object]]:
        """Run detection on the current frame and return the top classes."""
        now = time.time()
        with self._timing_lock:
            last_ts = self._last_infer_ts.get(camera_id, 0.0)
        if MIN_INFER_INTERVAL > 0 and (now - last_ts) < MIN_INFER_INTERVAL:
            return get_cached_detections(camera_id)

        # Évite de bloquer toute la chaîne si le modèle est déjà en cours:
        # on retourne le cache si le lock n'est pas dispo rapidement.
        if not self._lock.acquire(timeout=0.5):
            return get_cached_detections(camera_id)
        try:
            start = time.time()
            frame_for_model, scale_x, scale_y = _prepare_frame(frame)
            predictions = self._model.predict(
                source=frame_for_model,
                conf=self.confidence,
                verbose=False,
                device=self._device,
                imgsz=INFER_IMGSZ,
            )
            duration = time.time() - start
            if duration > 1.0:
                print(f"[RTDETR] predict {camera_id} a pris {duration:.2f}s")
            with self._timing_lock:
                self._last_infer_ts[camera_id] = time.time()
        finally:
            self._lock.release()
        detections: List[Dict[str, object]] = []
        if predictions:
            result = predictions[0]
            boxes = getattr(result, "boxes", None)
            cls_tensor = getattr(boxes, "cls", None) if boxes is not None else None
            conf_tensor = getattr(boxes, "conf", None) if boxes is not None else None
            xyxy_tensor = getattr(boxes, "xyxy", None) if boxes is not None else None

            if (
                cls_tensor is not None
                and conf_tensor is not None
                and cls_tensor.numel() > 0
                and conf_tensor.numel() > 0
                and xyxy_tensor is not None
            ):
                cls_indices = cls_tensor.int().tolist()
                confidences = conf_tensor.tolist()
                boxes_xyxy = xyxy_tensor.tolist()
                names = self._model.names or {}
                paired = sorted(
                    zip(cls_indices, confidences, boxes_xyxy),
                    key=lambda item: item[1],
                    reverse=True,
                )[: self.max_detections]
                for idx, confidence, coords in paired:
                    raw_label = names.get(idx, str(idx))
                    label = str(raw_label)
                    if label.lower() not in FOCUSED_CLASSES:
                        continue
                    x1, y1, x2, y2 = coords
                    if scale_x != 1.0 or scale_y != 1.0:
                        x1 *= scale_x
                        x2 *= scale_x
                        y1 *= scale_y
                        y2 *= scale_y
                    detections.append(
                        {
                            "label": label,
                            "confidence": round(float(confidence) * 100, 1),
                            "bbox": [round(float(v), 2) for v in (x1, y1, x2, y2)],
                        }
                    )

        _update_cache(camera_id, detections)
        return detections

    def _select_device(self) -> str:
        """Pick an execution device, honoring RTDETR_DEVICE override if provided."""
        if DEVICE_OVERRIDE:
            return DEVICE_OVERRIDE
        if torch.cuda.is_available():
            return "cuda:0"
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
        return "cpu"


_DETECTOR: RTDetrDetector | None = None
_DETECTOR_LOCK = threading.Lock()


def _update_cache(camera_id: str, detections: List[Dict[str, object]]) -> None:
    with _CACHE_LOCK:
        _DETECTIONS_CACHE[camera_id] = (detections, time.time())


def get_cached_detections(camera_id: str) -> List[Dict[str, object]]:
    with _CACHE_LOCK:
        entry = _DETECTIONS_CACHE.get(camera_id)
    if not entry:
        return []
    return entry[0]


def get_detector() -> RTDetrDetector:
    """Return a singleton detector."""
    global _DETECTOR
    with _DETECTOR_LOCK:
        if _DETECTOR is None:
            _DETECTOR = RTDetrDetector()
    return _DETECTOR


def ensure_recent_detections(
    camera_id: str, frame: np.ndarray, max_age: float = DEFAULT_MAX_AGE
) -> List[Dict[str, object]]:
    """Return cached detections if fresh enough, otherwise rerun RT-DETR."""
    now = time.time()
    with _CACHE_LOCK:
        entry = _DETECTIONS_CACHE.get(camera_id)
    if entry and (now - entry[1]) <= max_age:
        return entry[0]
    detector = get_detector()
    return detector.detect(camera_id, frame)
