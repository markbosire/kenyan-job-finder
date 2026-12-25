"""Flask application factory for Wueh!."""

import os
from datetime import timedelta

from flask import Flask, jsonify, redirect, request, url_for
from flask_login import LoginManager
from werkzeug.exceptions import HTTPException

from .auth import User, bp as auth_bp
from .db import get_db, init_db
from .profile import bp as profile_bp
from .routes import bp as main_bp

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SECRET_KEY = "dev-secret-change-me-in-production"


def _env_truthy(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def create_app(db_path=None, secret_key=None):
    """Create and configure the Flask app.

    Args:
        db_path: SQLite file path; defaults to ./data/jobs.db.
        secret_key: overrides the SECRET_KEY env var / dev fallback.
    """
    app = Flask(__name__)

    resolved_db = os.path.abspath(db_path or os.path.join("data", "jobs.db"))
    secret = secret_key or os.environ.get("SECRET_KEY") or DEFAULT_SECRET_KEY
    secure_cookie = _env_truthy("SESSION_COOKIE_SECURE")

    app.config.update(
        SECRET_KEY=secret,
        DATABASE=resolved_db,
        INDEX_HTML=os.path.join(REPO_ROOT, "data", "index.html"),
        SESSION_COOKIE_NAME="kjf_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=secure_cookie,
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        REMEMBER_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_SAMESITE="Lax",
        REMEMBER_COOKIE_SECURE=secure_cookie,
        REMEMBER_COOKIE_DURATION=timedelta(days=30),
    )
    # Preserve dict key insertion order in JSON (matches the old stdlib API).
    app.json.sort_keys = False

    init_db(app.config["DATABASE"])

    login_manager = LoginManager()
    login_manager.login_view = "main.login"
    login_manager.login_message = None
    login_manager.init_app(app)

    @login_manager.user_loader
    def load_user(user_id):
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return None
        conn = get_db(app.config["DATABASE"])
        try:
            row = conn.execute(
                "SELECT id, email, name FROM users WHERE id = ?", (uid,)
            ).fetchone()
        finally:
            conn.close()
        return User.from_row(row)

    @login_manager.unauthorized_handler
    def unauthorized():
        # API clients get JSON 401 instead of an HTML redirect to /login.
        if request.path.startswith("/api/"):
            return jsonify({"error": "Not authenticated"}), 401
        next_path = request.full_path if request.query_string else request.path
        return redirect(url_for("main.login", next=next_path))

    @app.errorhandler(HTTPException)
    def handle_http_exception(exc):
        if request.path.startswith("/api/"):
            return jsonify({"error": exc.description or exc.name}), exc.code
        return exc.get_response()

    app.register_blueprint(auth_bp)
    app.register_blueprint(profile_bp)
    app.register_blueprint(main_bp)

    return app
