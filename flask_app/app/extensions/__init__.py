"""Extensions registry."""

from __future__ import annotations

import os

from flask import Flask

from app.extensions.database import db
from app.services.track_persistence import track_store
from app.services.lines import init_line_cache
from app.services.zones import init_zone_cache


def init_extensions(app: Flask) -> None:
    """Initialize Flask extensions that need the Flask app."""
    if os.environ.get("DISABLE_DB", "").lower() in {"1", "true", "yes"}:
        return
    db.init_app(app)
    track_store.init_app(app)
    with app.app_context():
        db.create_all()
    init_line_cache(app)
    init_zone_cache(app)
