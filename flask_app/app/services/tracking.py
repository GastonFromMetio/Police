"""Lightweight ByteTrack-style multi-object tracker (no extra deps)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Tuple

import numpy as np

from app.services.detections import _parse_number
from app.services.detections import ensure_recent_detections
from app.services.lines import get_line_for_frame
from app.services.track_persistence import track_store
from app.services.zones import get_zone_for_frame


@dataclass
class Track:
    track_id: int
    bbox: List[float]
    label: str
    confidence: float
    last_seen: float
    started_at: float


def _center(bbox: List[float]) -> Tuple[float, float]:
    x1, y1, x2, y2 = bbox
    return (x1 + x2) / 2.0, (y1 + y2) / 2.0


def _point_side(
    line: Tuple[Tuple[float, float], Tuple[float, float]],
    point: Tuple[float, float],
) -> int:
    """Return the side of point relative to the oriented line AB (-1, 0, 1)."""
    (ax, ay), (bx, by) = line
    px, py = point
    cross = (bx - ax) * (py - ay) - (by - ay) * (px - ax)
    if abs(cross) < 1e-3:
        return 0
    return 1 if cross > 0 else -1


def _point_in_polygon(
    point: Tuple[float, float],
    polygon: List[Tuple[float, float]],
) -> bool:
    """Return True if point lies inside the polygon using ray casting."""
    if len(polygon) < 3:
        return False
    x, y = point
    inside = False
    n = len(polygon)
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        cond = ((y1 > y) != (y2 > y)) and (x < (x2 - x1) * (y - y1) / ((y2 - y1) or 1e-9) + x1)
        if cond:
            inside = not inside
    return inside


def _iou(box_a: List[float], box_b: List[float]) -> float:
    """Compute IoU between two [x1, y1, x2, y2] boxes."""
    xa1, ya1, xa2, ya2 = box_a
    xb1, yb1, xb2, yb2 = box_b

    inter_x1 = max(xa1, xb1)
    inter_y1 = max(ya1, yb1)
    inter_x2 = min(xa2, xb2)
    inter_y2 = min(ya2, yb2)

    inter_w = max(0.0, inter_x2 - inter_x1)
    inter_h = max(0.0, inter_y2 - inter_y1)
    inter_area = inter_w * inter_h
    if inter_area == 0.0:
        return 0.0

    area_a = max(0.0, xa2 - xa1) * max(0.0, ya2 - ya1)
    area_b = max(0.0, xb2 - xb1) * max(0.0, yb2 - yb1)
    union = area_a + area_b - inter_area
    if union == 0.0:
        return 0.0
    return inter_area / union


class ByteTracker:
    """ByteTrack-like tracker built on RT-DETR detections (high/low score passes)."""

    def __init__(
        self,
        match_thresh: float = 0.2,
        high_conf_thresh: float = 0.45,
        low_conf_thresh: float = 0.1,
        max_age: float = 2,
        detection_max_age: float = 1.0,
    ) -> None:
        self.match_thresh = match_thresh
        self.high_conf_thresh = high_conf_thresh
        self.low_conf_thresh = low_conf_thresh
        self.max_age = max_age
        self.detection_max_age = _parse_number("RTDETR_TRACK_MAX_AGE", detection_max_age, float)
        self._tracks: List[Track] = []
        self._next_id = 1
        self._lock = threading.Lock()
        # track_id -> last side of the line (-1/1)
        self._line_sides: Dict[int, int] = {}
        # track_id -> whether the track is currently inside the zone
        self._zone_states: Dict[int, bool] = {}

    def _match(self, tracks: List[Track], detections: List[Dict[str, object]]) -> Tuple[List[Tuple[Track, Dict[str, object]]], List[Track], List[Dict[str, object]]]:
        """Greedy IoU matching between tracks and detections."""
        matches: List[Tuple[Track, Dict[str, object]]] = []
        unmatched_tracks: List[Track] = []
        unmatched_dets = detections.copy()

        for track in tracks:
            best_idx = None
            best_iou = 0.0
            for idx, det in enumerate(unmatched_dets):
                bbox = det.get("bbox")
                if not bbox or len(bbox) != 4:
                    continue
                iou = _iou(track.bbox, bbox)
                if iou > best_iou:
                    best_iou = iou
                    best_idx = idx
            if best_idx is not None and best_iou >= self.match_thresh:
                matches.append((track, unmatched_dets.pop(best_idx)))
            else:
                unmatched_tracks.append(track)
        return matches, unmatched_tracks, unmatched_dets

    def _spawn_tracks(self, detections: List[Dict[str, object]], now: float) -> None:
        for det in detections:
            bbox = det.get("bbox")
            if not bbox or len(bbox) != 4:
                continue
            self._tracks.append(
                Track(
                    track_id=self._next_id,
                    bbox=bbox,
                    label=str(det.get("label", "obj")),
                    confidence=float(det.get("confidence", 0)),
                    last_seen=now,
                    started_at=now,
                )
            )
            self._next_id += 1

    def update(self, camera_id: str, frame: np.ndarray) -> List[Dict[str, object]]:
        """Run detection->tracking and return active tracks with IDs."""
        detections = ensure_recent_detections(camera_id, frame, max_age=self.detection_max_age)
        now = time.time()
        track_store.record_camera(camera_id)
        new_tracks: List[Track] = []
        ended_tracks: List[Track] = []
        crossing_events: List[Tuple[int, str, str | None, float | None]] = []
        zone_events: List[Tuple[int, str | None, float | None, str]] = []
        line_points = get_line_for_frame(camera_id, frame.shape)
        zone_points = get_zone_for_frame(camera_id, frame.shape)
        zone_inside_map: Dict[int, bool] = {}

        if not self._lock.acquire(timeout=0.5):
            # Évite de bloquer /tracking : on retourne l'état courant
            return [
                {
                    "id": track.track_id,
                    "bbox": track.bbox,
                    "label": track.label,
                    "confidence": track.confidence,
                    "age_sec": round(now - track.last_seen, 3),
                }
                for track in self._tracks
            ]

        try:
            # Split detections high vs low confidence
            high = [d for d in detections if d.get("confidence", 0) >= self.high_conf_thresh * 100]
            low = [
                d
                for d in detections
                if self.low_conf_thresh * 100 <= d.get("confidence", 0) < self.high_conf_thresh * 100
            ]

            previous_tracks = list(self._tracks)

            # First pass: match existing tracks with high-conf dets
            matches, unmatched_tracks, unmatched_dets = self._match(self._tracks, high)

            updated_tracks: List[Track] = []
            for track, det in matches:
                updated_tracks.append(
                    Track(
                        track_id=track.track_id,
                        bbox=det["bbox"],
                        label=str(det.get("label", "obj")),
                        confidence=float(det.get("confidence", 0)),
                        last_seen=now,
                        started_at=track.started_at,
                    )
                )

            # Second pass: try to rescue unmatched tracks with low-conf detections
            if unmatched_tracks and low:
                rescue_matches, rescue_unmatched_tracks, rescue_unmatched_dets = self._match(unmatched_tracks, low)
                for track, det in rescue_matches:
                    updated_tracks.append(
                        Track(
                            track_id=track.track_id,
                            bbox=det["bbox"],
                            label=str(det.get("label", "obj")),
                            confidence=float(det.get("confidence", 0)),
                            last_seen=now,
                            started_at=track.started_at,
                        )
                    )
                unmatched_tracks = rescue_unmatched_tracks
                unmatched_dets.extend(rescue_unmatched_dets)

            # Age out stale tracks
            for track in unmatched_tracks:
                if (now - track.last_seen) <= self.max_age:
                    updated_tracks.append(track)

            # Spawn new tracks from remaining unmatched high + low detections
            self._tracks = updated_tracks
            self._spawn_tracks(unmatched_dets, now)
            tracks = list(self._tracks)
            previous_ids = {t.track_id for t in previous_tracks}
            current_ids = {t.track_id for t in self._tracks}
            new_tracks = [t for t in self._tracks if t.track_id not in previous_ids]
            ended_tracks = [t for t in previous_tracks if t.track_id not in current_ids]

            if line_points:
                for track in tracks:
                    side = _point_side(line_points, _center(track.bbox))
                    prev_side = self._line_sides.get(track.track_id)
                    # Si on est "sur" la ligne (side=0), on conserve la dernière info utile
                    effective_prev = prev_side
                    if side == 0 and prev_side is not None:
                        side = prev_side
                    if side != 0:
                        if effective_prev is not None and effective_prev != 0 and effective_prev != side:
                            direction = "A->B" if effective_prev < side else "B->A"
                            crossing_events.append(
                                (track.track_id, direction, track.label, track.confidence)
                            )
                        self._line_sides[track.track_id] = side

            if zone_points:
                for track in tracks:
                    inside = _point_in_polygon(_center(track.bbox), zone_points)
                    prev_inside = self._zone_states.get(track.track_id, False)
                    zone_inside_map[track.track_id] = inside
                    if inside and not prev_inside:
                        zone_events.append((track.track_id, track.label, track.confidence, "enter"))
                    elif not inside and prev_inside:
                        zone_events.append((track.track_id, track.label, track.confidence, "exit"))
                    self._zone_states[track.track_id] = inside
            else:
                for track in tracks:
                    zone_inside_map[track.track_id] = False

            for track in ended_tracks:
                self._line_sides.pop(track.track_id, None)
                prev_inside = self._zone_states.pop(track.track_id, None)
                if prev_inside:
                    zone_events.append((track.track_id, track.label, track.confidence, "exit"))
        finally:
            self._lock.release()

        for track in new_tracks:
            track_store.record_start(
                camera_id,
                track.track_id,
                track.started_at,
                track.label,
                track.confidence,
            )
        for track in ended_tracks:
            track_store.record_end(camera_id, track.track_id, now)
        for track_id, direction, label, confidence in crossing_events:
            track_store.record_line_crossing(camera_id, track_id, now, direction, label, confidence)
        for track_id, label, confidence, action in zone_events:
            track_store.record_zone_event(camera_id, track_id, now, action, label, confidence)

        crossing_by_id = {tid: direction for tid, direction, _, _ in crossing_events}
        return [
            {
                "id": track.track_id,
                "bbox": track.bbox,
                "label": track.label,
                "confidence": track.confidence,
                "age_sec": round(now - track.last_seen, 3),
                "line_crossing": crossing_by_id.get(track.track_id),
                "in_zone": zone_inside_map.get(track.track_id, False),
            }
            for track in tracks
        ]


class TrackingRegistry:
    """Singleton-like registry: one tracker per camera."""

    def __init__(self) -> None:
        self._trackers: Dict[str, ByteTracker] = {}
        self._lock = threading.Lock()

    def get(self, camera_id: str) -> ByteTracker:
        with self._lock:
            tracker = self._trackers.get(camera_id)
            if tracker is None:
                tracker = ByteTracker()
                self._trackers[camera_id] = tracker
            return tracker


registry = TrackingRegistry()
