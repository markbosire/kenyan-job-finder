"""Authentication blueprint: JSON register/login/logout/me endpoints."""

import json
import re
import sqlite3

from flask import Blueprint, current_app, jsonify, request, session
from flask_login import UserMixin, current_user, login_user, logout_user
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db

bp = Blueprint("auth", __name__)

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
PASSWORD_MIN_LEN = 8
PASSWORD_MAX_LEN = 256
NAME_MAX_LEN = 100


class User(UserMixin):
    """Minimal Flask-Login user object backed by a users row."""

    def __init__(self, user_id, email, name):
        self.id = user_id
        self.email = email
        self.name = name

    @classmethod
    def from_row(cls, row):
        return cls(row["id"], row["email"], row["name"]) if row else None

    def to_dict(self):
        return {"id": self.id, "email": self.email, "name": self.name}


def _json_body():
    """Return the parsed JSON object, or None for missing/malformed/non-object bodies.

    Falls back to parsing the raw body when Content-Type is not application/json
    so simple clients/tests still work.
    """
    data = request.get_json(silent=True)
    if data is None:
        raw = request.get_data(as_text=True)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return None
    return data if isinstance(data, dict) else None


def _normalize_email(value):
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _user_payload(user):
    return jsonify({"user": user.to_dict()})


@bp.route("/api/auth/register", methods=["POST"])
def register():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400

    email = _normalize_email(data.get("email"))
    if not email or len(email) > 254 or not EMAIL_RE.match(email):
        return jsonify({"error": "Invalid email address"}), 400

    password = data.get("password")
    if not isinstance(password, str) or not (
        PASSWORD_MIN_LEN <= len(password) <= PASSWORD_MAX_LEN
    ):
        return jsonify(
            {"error": f"Password must be between {PASSWORD_MIN_LEN} and {PASSWORD_MAX_LEN} characters"}
        ), 400

    name = data.get("name")
    if name is None:
        name = None
    elif not isinstance(name, str):
        return jsonify({"error": "Invalid name"}), 400
    else:
        name = name.strip() or None
        if name is not None and len(name) > NAME_MAX_LEN:
            return jsonify({"error": f"Name must be at most {NAME_MAX_LEN} characters"}), 400

    password_hash = generate_password_hash(password, method="scrypt")

    conn = get_db(current_app.config["DATABASE"])
    try:
        try:
            cur = conn.execute(
                "INSERT INTO users (email, name, password_hash) VALUES (?, ?, ?)",
                (email, name, password_hash),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            return jsonify({"error": "An account with this email already exists"}), 409
        user_id = cur.lastrowid
    finally:
        conn.close()

    user = User(user_id, email, name)
    login_user(user, remember=True)
    session.permanent = True
    return _user_payload(user), 201


@bp.route("/api/auth/login", methods=["POST"])
def login():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400

    email = _normalize_email(data.get("email"))
    password = data.get("password")
    generic_error = (jsonify({"error": "Invalid email or password"}), 401)

    if not email or not isinstance(password, str) or not password:
        return generic_error

    conn = get_db(current_app.config["DATABASE"])
    try:
        row = conn.execute(
            "SELECT id, email, name, password_hash FROM users WHERE email = ?",
            (email,),
        ).fetchone()
    finally:
        conn.close()

    valid = False
    if row is not None:
        try:
            valid = check_password_hash(row["password_hash"], password)
        except (ValueError, TypeError):
            valid = False
    if not valid:
        return generic_error

    user = User(row["id"], row["email"], row["name"])
    login_user(user, remember=True)
    session.permanent = True
    return _user_payload(user), 200


@bp.route("/api/auth/logout", methods=["POST"])
def logout():
    logout_user()
    return jsonify({"ok": True}), 200


@bp.route("/api/auth/me", methods=["GET"])
def me():
    if not current_user.is_authenticated:
        return jsonify({"error": "Not authenticated"}), 401
    return _user_payload(current_user), 200
