"""Database models (health checks + cameras + tracking history)."""

from __future__ import annotations

from datetime import datetime

from app.extensions.database import db


class DbPing(db.Model):
    """Simple table to validate the MySQL connection."""

    __tablename__ = "db_pings"

    id = db.Column(db.Integer, primary_key=True)
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class Camera(db.Model):
    """Registered camera metadata (id/URL) to link track events."""

    __tablename__ = "cameras"
    __table_args__ = (db.Index("ix_camera_external_id", "external_id"),)

    id = db.Column(db.BigInteger, primary_key=True)
    # Identifiant logique (ex: ID ACTIA ou nom de caméra custom)
    external_id = db.Column(db.String(128), unique=True, nullable=False)
    name = db.Column(db.String(255), nullable=True)
    stream_url = db.Column(db.String(512), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class TrackEvent(db.Model):
    """Track history with entry/exit timestamps."""

    __tablename__ = "track_events"
    __table_args__ = (
        db.Index("ix_track_camera_started", "camera_id", "started_at"),
        db.Index("ix_track_camera_track_key", "camera_id", "track_key"),
    )

    id = db.Column(db.BigInteger, primary_key=True)
    camera_id = db.Column(db.BigInteger, db.ForeignKey("cameras.id", ondelete="CASCADE"), nullable=False, index=True)
    track_key = db.Column(db.String(128), nullable=False)
    label = db.Column(db.String(64), nullable=True)
    confidence = db.Column(db.Float, nullable=True)
    started_at = db.Column(db.DateTime, nullable=False)
    ended_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    camera = db.relationship("Camera", backref=db.backref("track_events", lazy=True))


class CameraLine(db.Model):
    """Single line (two points) configured per camera for crossing detection."""

    __tablename__ = "camera_lines"
    __table_args__ = (db.Index("ix_line_camera_id", "camera_id"),)

    id = db.Column(db.BigInteger, primary_key=True)
    camera_id = db.Column(
        db.BigInteger, db.ForeignKey("cameras.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    # Normalized coordinates (0-1) relative to frame width/height
    x1 = db.Column(db.Float, nullable=False)
    y1 = db.Column(db.Float, nullable=False)
    x2 = db.Column(db.Float, nullable=False)
    y2 = db.Column(db.Float, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    camera = db.relationship("Camera", backref=db.backref("line", uselist=False, lazy=True))


class LineCrossingEvent(db.Model):
    """History of line crossings per track to analyze flow direction."""

    __tablename__ = "line_crossings"
    __table_args__ = (db.Index("ix_cross_camera_time", "camera_id", "crossed_at"),)

    id = db.Column(db.BigInteger, primary_key=True)
    camera_id = db.Column(
        db.BigInteger, db.ForeignKey("cameras.id", ondelete="CASCADE"), nullable=False, index=True
    )
    track_key = db.Column(db.String(128), nullable=False)
    direction = db.Column(db.String(16), nullable=False)
    label = db.Column(db.String(64), nullable=True)
    confidence = db.Column(db.Float, nullable=True)
    crossed_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    camera = db.relationship("Camera", backref=db.backref("line_crossings", lazy=True))


class CameraZone(db.Model):
    """Polygonal zone configured per camera (stored as normalized points JSON)."""

    __tablename__ = "camera_zones"
    __table_args__ = (db.Index("ix_zone_camera_id", "camera_id"),)

    id = db.Column(db.BigInteger, primary_key=True)
    camera_id = db.Column(
        db.BigInteger,
        db.ForeignKey("cameras.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    points_json = db.Column(db.Text, nullable=False)  # [{"x":0.1,"y":0.2}, ...]
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    camera = db.relationship("Camera", backref=db.backref("zone", uselist=False, lazy=True))


class ZonePresenceEvent(db.Model):
    """Log of tracks entering/leaving a configured zone."""

    __tablename__ = "zone_events"
    __table_args__ = (db.Index("ix_zone_camera_time", "camera_id", "entered_at"),)

    id = db.Column(db.BigInteger, primary_key=True)
    camera_id = db.Column(
        db.BigInteger, db.ForeignKey("cameras.id", ondelete="CASCADE"), nullable=False, index=True
    )
    track_key = db.Column(db.String(128), nullable=False)
    action = db.Column(db.String(16), nullable=False, default="enter")  # enter | exit
    label = db.Column(db.String(64), nullable=True)
    confidence = db.Column(db.Float, nullable=True)
    entered_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    camera = db.relationship("Camera", backref=db.backref("zone_events", lazy=True))
