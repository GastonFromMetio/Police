"""Public-facing dashboard routes."""

from __future__ import annotations

from ipaddress import ip_address
from time import time
from typing import Any, List

from sqlalchemy import text

from flask import (
    Blueprint,
    Response,
    jsonify,
    render_template,
    request,
    stream_with_context,
)

from app.services.actia import fetch_camera_list
from app.services.custom_cameras import get_extra_camera, list_extra_cameras
from app.db_models import DbPing
from app.extensions.database import db
from app.services.detections import DetectionUnavailable, ensure_recent_detections
from app.services.streams import (
    generate_frames,
    get_cached_tracks,
    get_or_update_tracks,
    get_last_tracking_duration,
    manager,
    stop_all_workers,
)
from app.settings import default_actia_params
from app.services.lines import clear_line, get_line, set_line
from app.services.zones import clear_zone, get_zone, set_zone

bp = Blueprint("main", __name__)


def _extract_ip(camera: dict[str, Any]) -> str:
    """Return a normalized IP string or an empty string."""
    for key in ("ip", "ip_address", "address", "addr"):
        value = camera.get(key)
        if value:
            return str(value).strip()
    return ""


def _filter_cameras_with_ip(cameras: List[dict[str, Any]]) -> tuple[List[dict[str, Any]], int]:
    """Keep only cameras with a valid IP address."""
    valid: List[dict[str, Any]] = []
    for cam in cameras:
        # Les caméras externes (HLS/HTTP) peuvent ne pas exposer d'IP brute.
        if cam.get("type") in {"hls", "http", "udp", "snapshot"} or cam.get("url"):
            valid.append(cam)
            continue
        ip_value = _extract_ip(cam)
        if not ip_value:
            continue
        try:
            ip_address(ip_value)
        except ValueError:
            continue
        cam["ip"] = ip_value
        valid.append(cam)
    return valid, max(0, len(cameras) - len(valid))


def _resolve_custom_camera(
    camera_id: str,
) -> tuple[dict[str, Any] | None, str | None, str | None, float | None, int | None]:
    """Return custom camera metadata + URL if the id targets an external source."""
    cam = get_extra_camera(camera_id)
    if cam:
        return (
            cam,
            cam.get("url"),
            cam.get("type"),
            cam.get("refresh_seconds"),
            cam.get("detection_stride"),
        )
    return None, None, None, None, None


@bp.route("/", methods=["GET"])
def home():
    params = default_actia_params()
    error = None
    cameras: List[dict[str, Any]] = []
    filtered_out = 0

    missing = [key for key in ("login", "password") if not params[key]]
    if missing:
        formatted = ", ".join(f"ACTIA_{name.upper()}" for name in missing)
        error = f"Variables manquantes: {formatted} dans .env ou l'environnement."
    else:
        try:
            cameras = fetch_camera_list(
                login=params["login"],
                password=params["password"],
                host=params["host"],
                port=params["port"],
                verify_tls=not params["insecure"],
            )
        except RuntimeError as exc:
            error = str(exc)

    # Ajout des caméras externes (flux publics/de démo)
    cameras = list_extra_cameras() + cameras
    cameras, filtered_out = _filter_cameras_with_ip(cameras)

    selected_ids = request.args.getlist("camera_id")
    selected_cameras: List[dict[str, Any]] = []
    if cameras:
        if not selected_ids:
            first_id = cameras[0].get("id")
            if first_id:
                selected_ids = [first_id]
        seen = set()
        for cam_id in selected_ids:
            if cam_id in seen:
                continue
            camera = next((cam for cam in cameras if cam.get("id") == cam_id), None)
            if camera:
                selected_cameras.append(camera)
                seen.add(cam_id)

    return render_template(
        "main/dashboard.html",
        cameras=cameras,
        filtered_out=filtered_out,
        params=params,
        error=error,
        selected_cameras=selected_cameras,
        selected_ids=selected_ids,
        single_camera_mode=len(selected_cameras) == 1,
        time=time,
    )


def _bool_param(value: str | None) -> bool:
    if value is None:
        return False
    return value.lower() in {"1", "true", "yes", "on"}


@bp.route("/stream/<camera_id>")
def video_feed(camera_id: str):
    params = default_actia_params()
    (
        custom_camera,
        source_url,
        camera_type,
        refresh_seconds,
        detection_stride,
    ) = _resolve_custom_camera(camera_id)
    missing = [key for key in ("login", "password") if not params[key]]
    if not custom_camera and missing:
        return Response("Identifiants ACTIA manquants.", status=400)
    if custom_camera and not source_url:
        return Response("URL de caméra externe manquante.", status=400)
    overlay = _bool_param(request.args.get("overlay"))
    overlay_paths = _bool_param(request.args.get("trajectories"))
    use_overlay_worker = _bool_param(request.args.get("overlay_worker")) or not overlay
    try:
        generator = generate_frames(
            camera_id,
            params,
            overlay_boxes=overlay,
            overlay_paths=overlay_paths,
            source_url=source_url,
            camera_type=camera_type,
            refresh_seconds=refresh_seconds,
            detection_stride=detection_stride,
            use_overlay_worker=use_overlay_worker,
        )
        response = Response(
            stream_with_context(generator),
            mimetype="multipart/x-mixed-replace; boundary=frame",
        )
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    except RuntimeError as exc:
        return Response(str(exc), status=500)


@bp.route("/detections/<camera_id>")
def camera_detections(camera_id: str):
    params = default_actia_params()
    (
        custom_camera,
        source_url,
        camera_type,
        refresh_seconds,
        detection_stride,
    ) = _resolve_custom_camera(camera_id)
    missing = [key for key in ("login", "password") if not params[key]]
    if not custom_camera and missing:
        return jsonify({"error": "Identifiants ACTIA manquants."}), 400
    if custom_camera and not source_url:
        return jsonify({"error": "URL de caméra externe manquante."}), 400

    worker = None
    frame = None
    try:
        worker = manager.get_worker(
            camera_id,
            params,
            source_url=source_url,
            camera_type=camera_type,
            refresh_seconds=refresh_seconds,
            detection_stride=detection_stride,
        )
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 500
    frame = worker.get_latest_raw_frame()
    if frame is None:
        return jsonify({"detections": [], "stale": True})

    try:
        detections = ensure_recent_detections(camera_id, frame, max_age=0.4)
    except DetectionUnavailable as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception as exc:  # pragma: no cover - runtime safety
        return jsonify({"error": f"RT-DETR erreur: {exc}"}), 500

    return jsonify({"detections": detections, "stale": False})


@bp.route("/cameras/<camera_id>/line", methods=["GET", "PUT", "DELETE"])
def camera_line(camera_id: str):
    if request.method == "GET":
        line = get_line(camera_id)
        if not line:
            return jsonify({"camera_id": camera_id, "line": None}), 404
        x1, y1, x2, y2 = line
        return jsonify(
            {
                "camera_id": camera_id,
                "line": {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "normalized": True},
            }
        )

    if request.method == "DELETE":
        removed = clear_line(camera_id)
        status = 200 if removed else 404
        return jsonify({"camera_id": camera_id, "removed": removed}), status

    payload = request.get_json(silent=True) or {}
    try:
        x1 = float(payload["x1"])
        y1 = float(payload["y1"])
        x2 = float(payload["x2"])
        y2 = float(payload["y2"])
    except Exception:
        return jsonify({"error": "Payload invalide: x1,y1,x2,y2 requis."}), 400
    frame_width = payload.get("frame_width")
    frame_height = payload.get("frame_height")
    frame_size = None
    if isinstance(frame_width, (int, float)) and isinstance(frame_height, (int, float)):
        frame_size = (int(frame_width), int(frame_height))
    if (x1 == x2) and (y1 == y2):
        return jsonify({"error": "Les deux points de la ligne doivent être distincts."}), 400

    line = set_line(camera_id, x1, y1, x2, y2, frame_size=frame_size)
    return jsonify({"camera_id": camera_id, "line": {**line, "normalized": True}})


@bp.route("/cameras/<camera_id>/zone", methods=["GET", "PUT", "DELETE"])
def camera_zone(camera_id: str):
    if request.method == "GET":
        zone = get_zone(camera_id)
        if not zone:
            return jsonify({"camera_id": camera_id, "zone": None}), 404
        return jsonify(
            {
                "camera_id": camera_id,
                "zone": {"points": [{"x": x, "y": y} for x, y in zone], "normalized": True},
            }
        )

    if request.method == "DELETE":
        removed = clear_zone(camera_id)
        status = 200 if removed else 404
        return jsonify({"camera_id": camera_id, "removed": removed}), status

    payload = request.get_json(silent=True) or {}
    points = payload.get("points")
    if not isinstance(points, list):
        return jsonify({"error": "Payload invalide: points requis."}), 400
    parsed_points = []
    try:
        for item in points:
            parsed_points.append((float(item["x"]), float(item["y"])))
    except Exception:
        return jsonify({"error": "Chaque point doit contenir x et y numériques."}), 400
    frame_width = payload.get("frame_width")
    frame_height = payload.get("frame_height")
    frame_size = None
    if isinstance(frame_width, (int, float)) and isinstance(frame_height, (int, float)):
        frame_size = (int(frame_width), int(frame_height))
    try:
        saved = set_zone(camera_id, parsed_points, frame_size=frame_size)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(
        {
            "camera_id": camera_id,
            "zone": {"points": [{"x": x, "y": y} for x, y in saved], "normalized": True},
        }
    )


@bp.route("/tracking/<camera_id>")
def camera_tracking(camera_id: str):
    params = default_actia_params()
    (
        custom_camera,
        source_url,
        camera_type,
        refresh_seconds,
        detection_stride,
    ) = _resolve_custom_camera(camera_id)
    missing = [key for key in ("login", "password") if not params[key]]
    if not custom_camera and missing:
        return jsonify({"error": "Identifiants ACTIA manquants."}), 400
    if custom_camera and not source_url:
        return jsonify({"error": "URL de caméra externe manquante."}), 400

    worker = None
    frame = None
    try:
        worker = manager.get_worker(
            camera_id,
            params,
            source_url=source_url,
            camera_type=camera_type,
            refresh_seconds=refresh_seconds,
            detection_stride=detection_stride,
        )
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 500
    frame = worker.get_latest_raw_frame()
    if frame is None:
        cached = get_cached_tracks(camera_id, max_age=5.0)
        if cached:
            print(f"[TrackingAPI] {camera_id} : frame manquante, retour cache (stale)")
            return jsonify({"tracks": cached, "stale": True})
        print(f"[TrackingAPI] {camera_id} : frame manquante et pas de cache")
        return jsonify({"tracks": [], "stale": True})

    try:
        tracks = get_or_update_tracks(camera_id, frame)
    except DetectionUnavailable as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception as exc:  # pragma: no cover - runtime safety
        return jsonify({"error": f"Tracking erreur: {exc}"}), 500

    duration = get_last_tracking_duration(camera_id)
    return jsonify(
        {
            "tracks": tracks,
            "stale": False,
            "duration_ms": round(duration * 1000, 2) if duration is not None else None,
        }
    )


@bp.route("/db/health", methods=["GET"])
def db_health():
    """Quick probe to check DB connectivity from the container."""
    try:
        db.session.execute(text("SELECT 1"))
        return jsonify({"status": "ok"})
    except Exception as exc:  # pragma: no cover - runtime safety
        return jsonify({"status": "error", "error": str(exc)}), 500


@bp.route("/db/pings", methods=["GET", "POST"])
def db_pings():
    """Store and list simple ping rows to validate persistence."""
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        note = "" if payload is None else str(payload.get("note", "")).strip()
        entry = DbPing(note=note[:255] if note else None)
        db.session.add(entry)
        db.session.commit()
        return (
            jsonify(
                {
                    "id": entry.id,
                    "note": entry.note,
                    "created_at": entry.created_at.isoformat(),
                }
            ),
            201,
        )

    items = (
        DbPing.query.order_by(DbPing.created_at.desc())
        .limit(10)
        .all()
    )
    return jsonify(
        [
            {"id": item.id, "note": item.note, "created_at": item.created_at.isoformat()}
            for item in items
        ]
    )


@bp.route("/admin/stop_all", methods=["POST"])
def stop_all():
    stop_all_workers()
    return jsonify({"status": "ok"})


@bp.route("/admin/restart_all", methods=["POST"])
def restart_all():
    stop_all_workers()
    return jsonify({"status": "restarted"})
