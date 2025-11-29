"""Minimal database models used for health checks."""

from __future__ import annotations

from datetime import datetime

from app.extensions.database import db


class DbPing(db.Model):
    """Simple table to validate the MySQL connection."""

    __tablename__ = "db_pings"

    id = db.Column(db.Integer, primary_key=True)
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
