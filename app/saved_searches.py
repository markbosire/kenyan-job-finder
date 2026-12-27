"""Per-user remembered job filter queries ("saved searches").

The jobs page persists the active filter state locally + in the URL, and also
remembers distinct filter combinations server-side so a user can restore a
previous search with one click from any browser.
"""

from __future__ import annotations

import json
import sqlite3

from .db import get_db

ALLOWED_QUERY_KEYS = ("q", "source", "location", "level", "type", "method", "date", "tab")
TAB_VALUES = ("all", "bookmarked", "applied", "ignored")
DATE_VALUES = ("1d", "3d", "7d", "14d", "30d", "older")
DATE_LABELS = {
    "1d": "Last 1 day",
    "3d": "Last 3 days",
    "7d": "Last 1 week",
    "14d": "Last 2 weeks",
    "30d": "Last 1 month",
    "older": "Older than 1 month",
}
MAX_SAVED_PER_USER = 12


class SavedSearchValidationError(ValueError):
    pass


def _clean_value(value, field, max_len=160):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SavedSearchValidationError(f"{field} must be a string")
    value = " ".join(value.split()).strip()
    if len(value) > max_len:
        raise SavedSearchValidationError(
            f"{field} must be at most {max_len} characters"
        )
    return value


def normalize_query(data):
    """Validate/normalize a filter payload into a compact query dict."""
    if not isinstance(data, dict):
        raise SavedSearchValidationError("Invalid query")
    if isinstance(data.get("query"), dict):
        data = data["query"]
    query = {}
    for key, max_len in (
        ("q", 160),
        ("source", 90),
        ("location", 90),
        ("level", 60),
        ("type", 60),
        ("method", 30),
        ("date", 12),
    ):
        value = _clean_value(data.get(key), key, max_len)
        if key in ("source", "level", "type", "date") and value.lower() in ("all", "any"):
            value = ""
        if value:
            query[key] = value

    method = query.get("method", "")
    if method:
        method = method.lower()
        if method not in ("email", "form", "mixed", "unknown"):
            raise SavedSearchValidationError(
                "method must be email, form, mixed or unknown"
            )
        query["method"] = method

    date_value = query.get("date", "")
    if date_value:
        date_value = date_value.lower()
        if date_value not in DATE_VALUES:
            raise SavedSearchValidationError(
                "date must be one of: 1d, 3d, 7d, 14d, 30d, older"
            )
        query["date"] = date_value

    tab = data.get("tab", "all")
    if tab is None or tab == "":
        tab = "all"
    if not isinstance(tab, str):
        raise SavedSearchValidationError("tab must be a string")
    tab = tab.strip().lower()
    if tab not in TAB_VALUES:
        raise SavedSearchValidationError(
            "tab must be one of: all, bookmarked, applied, ignored"
        )
    if tab != "all":
        query["tab"] = tab
    return query


def query_json(query):
    return json.dumps(query, sort_keys=True, separators=(",", ":"))


def query_label(query):
    """Human-friendly label used for saved-filter chips."""
    parts = []
    if query.get("q"):
        parts.append(f'"{query["q"]}"')
    if query.get("type"):
        parts.append(query["type"])
    if query.get("level"):
        parts.append(query["level"])
    if query.get("source"):
        parts.append(query["source"])
    if query.get("location"):
        parts.append(query["location"])
    method_labels = {
        "email": "Email CV",
        "form": "Online form",
        "mixed": "Email or online",
        "unknown": "Not specified",
    }
    if query.get("date") in DATE_LABELS:
        parts.append(DATE_LABELS[query["date"]])
    if query.get("method") in method_labels:
        parts.append(method_labels[query["method"]])
    if query.get("tab") == "bookmarked":
        parts.append("Bookmarked Jobs")
    elif query.get("tab") == "applied":
        parts.append("Applied Jobs")
    elif query.get("tab") == "ignored":
        parts.append("Ignored Jobs")
    label = " · ".join(parts) or "All jobs"
    if len(label) > 110:
        label = label[:107].rstrip() + "…"
    return label


def _row_payload(row):
    query = {}
    try:
        query = json.loads(row["query_json"] or "{}")
    except (TypeError, ValueError):
        query = {}
    return {
        "id": row["id"],
        "label": row["label"],
        "query": query,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_saved_searches(db_path, user_id, limit=8):
    conn = get_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT id, label, query_json, created_at, updated_at
            FROM saved_searches
            WHERE user_id = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
            (user_id, int(limit)),
        ).fetchall()
        return [_row_payload(row) for row in rows]
    finally:
        conn.close()


def remember_search(db_path, user_id, data):
    query = normalize_query(data)
    if not query:
        raise SavedSearchValidationError("No active filters to remember")
    canonical = query_json(query)
    label = query_label(query)
    conn = get_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO saved_searches (user_id, label, query_json, updated_at)
            VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            ON CONFLICT(user_id, query_json) DO UPDATE SET
                label = excluded.label,
                updated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now')
            """,
            (user_id, label, canonical),
        )
        # Keep only the most recent remembered searches per user.
        conn.execute(
            """
            DELETE FROM saved_searches
            WHERE user_id = ?
              AND id NOT IN (
                SELECT id FROM saved_searches
                WHERE user_id = ?
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
              )
            """,
            (user_id, user_id, MAX_SAVED_PER_USER),
        )
        row = conn.execute(
            """
            SELECT id, label, query_json, created_at, updated_at
            FROM saved_searches
            WHERE user_id = ? AND query_json = ?
            """,
            (user_id, canonical),
        ).fetchone()
        conn.commit()
        return _row_payload(row)
    finally:
        conn.close()


def delete_saved_search(db_path, user_id, search_id):
    conn = get_db(db_path)
    try:
        cur = conn.execute(
            "DELETE FROM saved_searches WHERE id = ? AND user_id = ?",
            (int(search_id), user_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()
