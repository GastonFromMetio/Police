"""Database extension instance."""

from __future__ import annotations

from flask_sqlalchemy import SQLAlchemy

# Single SQLAlchemy instance used across the app
db = SQLAlchemy()
