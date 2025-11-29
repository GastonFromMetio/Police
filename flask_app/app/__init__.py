"""Application factory for the ACTIA analyser Flask project."""

from __future__ import annotations

from flask import Flask

from .config import config_by_name
from .extensions import init_extensions
from .routes.main import bp as main_bp
from .settings import load_env_file


def create_app(config_name: str | None = None) -> Flask:
    """Create and configure a Flask application instance."""
    config_name = config_name or "default"
    app = Flask(__name__, instance_relative_config=True)
    load_env_file()
    app.config.from_object(config_by_name[config_name])

    init_extensions(app)
    app.register_blueprint(main_bp)

    return app
