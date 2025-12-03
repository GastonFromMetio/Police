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
