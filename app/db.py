"""SQLite helpers and shared schema for Wueh!.

All connections are created per request/call with WAL mode, a busy timeout,
foreign keys enabled, and sqlite3.Row rows. The pipeline (run.py) and the web
app (app/) both initialize the database through this module so their schemas
never drift.
"""

import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

USERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL COLLATE NOCASE UNIQUE,
    name TEXT,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
)
"""

JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    url TEXT PRIMARY KEY,
    title TEXT,
    company TEXT,
    location TEXT,
    date_posted TEXT,
    source TEXT,
    description TEXT,
    first_seen TEXT,
    last_seen TEXT,
    job_id TEXT,
    date_verified INTEGER NOT NULL DEFAULT 0,
    date_source TEXT,
    verified_at TEXT,
    direct_url TEXT,
    direct_url_status TEXT,
    direct_url_resolved_at TEXT,
    direct_url_search_checked_at TEXT,
    application_method TEXT,
    application_method_confidence REAL,
    application_method_evidence TEXT,
    application_method_checked_at TEXT,
    application_method_fingerprint TEXT
)
"""

JOB_STATUS_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_status (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('applied','bookmarked','ignored')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, url)
)
"""

GENERATED_DOCUMENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS generated_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_url TEXT NOT NULL,
    cv_text TEXT NOT NULL,
    cover_letter_text TEXT NOT NULL,
    email_subject TEXT NOT NULL,
    email_body TEXT NOT NULL,
    cv_pdf_path TEXT NOT NULL,
    cover_pdf_path TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    profile_fingerprint TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(user_id, job_url)
)
"""

AI_USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    job_url TEXT,
    provider TEXT NOT NULL,
    model TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_input_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_output_tokens INTEGER NOT NULL DEFAULT 0,
    reserved_output_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
)
"""

USER_PROFILES_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_profiles (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    full_name TEXT,
    headline TEXT,
    location TEXT,
    phone TEXT,
    summary TEXT,
    desired_jobs TEXT NOT NULL DEFAULT '[]',
    job_levels TEXT NOT NULL DEFAULT '[]',
    whatsapp_phone TEXT,
    alert_frequency TEXT NOT NULL DEFAULT 'on_post',
    alert_levels TEXT NOT NULL DEFAULT '["Entry level","Internship"]',
    alert_job_types TEXT NOT NULL DEFAULT '["International Relations","Research & Policy","Programme Management","Monitoring & Evaluation","ESG & Sustainability","Climate & Environment","Governance & Compliance","Development & Trade"]',
    alerts_started_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
)
"""

USER_EXPERIENCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_experiences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT,
    start_date TEXT,
    end_date TEXT,
    is_current INTEGER NOT NULL DEFAULT 0,
    description TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0
)
"""

USER_SKILLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0
)
"""

SAVED_SEARCHES_SCHEMA = """
CREATE TABLE IF NOT EXISTS saved_searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    query_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE (user_id, query_json)
)
"""

USER_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_jobs (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    url TEXT NOT NULL REFERENCES jobs(url) ON DELETE CASCADE,
    matched_keyword TEXT,
    delivered_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    first_delivered_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    is_new INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, url)
)
"""

SEARCH_ROTATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS search_rotation (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    cursor INTEGER NOT NULL DEFAULT 0,
    last_batch_size INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
)
"""

JOB_RELEVANCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_relevance (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_url TEXT NOT NULL,
    profile_fingerprint TEXT NOT NULL,
    job_fingerprint TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    relevant INTEGER NOT NULL,
    confidence REAL NOT NULL DEFAULT 0,
    matched_role TEXT,
    reason TEXT,
    provider TEXT,
    model TEXT,
    decided_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    PRIMARY KEY (user_id, job_url)
)
"""

WHATSAPP_NOTIFICATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS whatsapp_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_url TEXT NOT NULL,
    phone TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','sent','failed')),
    provider_message_id TEXT,
    error TEXT,
    message_text TEXT,
    attempted_at TEXT NOT NULL,
    sent_at TEXT,
    UNIQUE(user_id, job_url)
)
"""

USER_LOOKUP_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_lookup_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    keywords_json TEXT NOT NULL DEFAULT '[]',
    levels_json TEXT NOT NULL DEFAULT '[]',
    lookups_json TEXT NOT NULL DEFAULT '{}',
    fetched INTEGER NOT NULL DEFAULT 0,
    new_jobs INTEGER NOT NULL DEFAULT 0,
    matched INTEGER NOT NULL DEFAULT 0,
    delivered INTEGER NOT NULL DEFAULT 0,
    new_delivered INTEGER NOT NULL DEFAULT 0,
    removed INTEGER NOT NULL DEFAULT 0,
    error TEXT
)
"""

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
PACIFIC_TIMEZONE = "America/Los_Angeles"


def _ai_usage_migrations(conn):
    """Add token/rate-limit columns to pre-existing ai_usage tables."""
    usage_cols = _table_columns(conn, "ai_usage")
    for column, ddl in (
        ("input_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("output_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("estimated_input_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("estimated_output_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("reserved_output_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in usage_cols:
            conn.execute(f"ALTER TABLE ai_usage ADD COLUMN {column} {ddl}")


def _ai_usage_indexes(conn):
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_usage_provider_created "
        "ON ai_usage(provider, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_usage_provider_model_created "
        "ON ai_usage(provider, model, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_usage_user_created "
        "ON ai_usage(user_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_usage_created ON ai_usage(created_at)"
    )


def _configure(conn):
    """Apply per-connection PRAGMAs (must run outside a transaction)."""
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # journal_mode returns a row; fetch it so the pragma is applied immediately.
    conn.execute("PRAGMA journal_mode = WAL").fetchone()
    conn.execute("PRAGMA busy_timeout = 5000").fetchone()
    return conn


def get_db(db_path):
    """Open a configured SQLite connection (caller is responsible for closing)."""
    return _configure(sqlite3.connect(db_path))


def _table_columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def init_db_conn(conn):
    """Create/migrate the shared schema on an existing connection."""
    conn.execute(USERS_SCHEMA)

    conn.execute(JOBS_SCHEMA)
    # Older run.py/api.py databases predate the job_id column.
    if "job_id" not in _table_columns(conn, "jobs"):
        conn.execute("ALTER TABLE jobs ADD COLUMN job_id TEXT")
    job_cols = _table_columns(conn, "jobs")
    for column, ddl in (
        ("date_verified", "INTEGER NOT NULL DEFAULT 0"),
        ("date_source", "TEXT"),
        ("verified_at", "TEXT"),
        ("direct_url", "TEXT"),
        ("direct_url_status", "TEXT"),
        ("direct_url_resolved_at", "TEXT"),
        ("direct_url_search_checked_at", "TEXT"),
        ("application_method", "TEXT"),
        ("application_method_confidence", "REAL"),
        ("application_method_evidence", "TEXT"),
        ("application_method_checked_at", "TEXT"),
        ("application_method_fingerprint", "TEXT"),
    ):
        if column not in job_cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_id ON jobs(job_id)")

    status_cols = _table_columns(conn, "job_status")
    if not status_cols:
        conn.execute(JOB_STATUS_SCHEMA)
    elif "user_id" not in status_cols:
        # Legacy job_status is keyed only by url (single shared status). Rebuild
        # it as per-user, attributing existing rows to the earliest user. If no
        # users exist yet the legacy rows cannot be owned by anyone, so drop them.
        conn.execute("ALTER TABLE job_status RENAME TO job_status_legacy")
        conn.execute(JOB_STATUS_SCHEMA)
        first_user = conn.execute(
            "SELECT id FROM users ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if first_user is not None:
            conn.execute(
                """
                INSERT OR IGNORE INTO job_status (user_id, url, status, updated_at)
                SELECT ?, url, status, COALESCE(updated_at, datetime('now'))
                FROM job_status_legacy
                WHERE url IS NOT NULL AND status IN ('applied','bookmarked','ignored')
                """,
                (first_user[0],),
            )
        conn.execute("DROP TABLE job_status_legacy")
    else:
        # Older per-user tables had a CHECK constraint without 'bookmarked'.
        table_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='job_status'"
        ).fetchone()
        table_sql = (table_row[0] or "") if table_row else ""
        if "bookmarked" not in table_sql:
            conn.execute("ALTER TABLE job_status RENAME TO job_status_legacy")
            conn.execute(JOB_STATUS_SCHEMA)
            conn.execute(
                """
                INSERT OR IGNORE INTO job_status (user_id, url, status, updated_at)
                SELECT user_id, url, status, COALESCE(updated_at, datetime('now'))
                FROM job_status_legacy
                WHERE url IS NOT NULL
                  AND status IN ('applied','bookmarked','ignored')
                """
            )
            conn.execute("DROP TABLE job_status_legacy")

    conn.execute(GENERATED_DOCUMENTS_SCHEMA)
    doc_cols = _table_columns(conn, "generated_documents")
    if "profile_fingerprint" not in doc_cols:
        conn.execute(
            "ALTER TABLE generated_documents ADD COLUMN profile_fingerprint TEXT"
        )
    conn.execute(AI_USAGE_SCHEMA)
    conn.execute(USER_PROFILES_SCHEMA)
    profile_cols = _table_columns(conn, "user_profiles")
    for column, ddl in (
        ("whatsapp_phone", "TEXT"),
        ("alert_frequency", "TEXT NOT NULL DEFAULT 'on_post'"),
        (
            "alert_levels",
            "TEXT NOT NULL DEFAULT '[\"Entry level\",\"Internship\"]'",
        ),
        (
            "alert_job_types",
            "TEXT NOT NULL DEFAULT '[\"International Relations\",\"Research & Policy\",\"Programme Management\",\"Monitoring & Evaluation\",\"ESG & Sustainability\",\"Climate & Environment\",\"Governance & Compliance\",\"Development & Trade\"]'",
        ),
        ("alerts_started_at", "TEXT"),
    ):
        if column not in profile_cols:
            conn.execute(f"ALTER TABLE user_profiles ADD COLUMN {column} {ddl}")
    conn.execute(USER_EXPERIENCES_SCHEMA)
    conn.execute(USER_SKILLS_SCHEMA)
    conn.execute(SAVED_SEARCHES_SCHEMA)
    conn.execute(USER_JOBS_SCHEMA)
    conn.execute(USER_LOOKUP_RUNS_SCHEMA)
    conn.execute(SEARCH_ROTATION_SCHEMA)
    conn.execute(JOB_RELEVANCE_SCHEMA)
    conn.execute(WHATSAPP_NOTIFICATIONS_SCHEMA)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_whatsapp_notifications_user_sent "
        "ON whatsapp_notifications(user_id, status, sent_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_experiences_user "
        "ON user_experiences(user_id, sort_order)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_skills_user "
        "ON user_skills(user_id, sort_order)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_saved_searches_user_updated "
        "ON saved_searches(user_id, updated_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_jobs_user_new "
        "ON user_jobs(user_id, is_new)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_lookup_runs_user_started "
        "ON user_lookup_runs(user_id, started_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_job_relevance_user_relevant "
        "ON job_relevance(user_id, relevant)"
    )
    _ai_usage_migrations(conn)
    _ai_usage_indexes(conn)

    conn.commit()


def init_db(db_path):
    """Create/migrate the shared schema at ``db_path``."""
    db_path = os.path.abspath(db_path)
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AI usage / quota helpers (SQLite-backed, thread-safe full rate limiter)
# ---------------------------------------------------------------------------

_AI_USAGE_LOCK = threading.Lock()


def _utc_now(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def format_timestamp(now=None):
    """Return an ISO-8601 UTC timestamp matching the schema's defaults."""
    return _utc_now(now).strftime(TIMESTAMP_FORMAT)


def utc_day_bounds(now=None):
    """Return [start, end) ISO timestamps for the UTC calendar day of ``now``."""
    current = _utc_now(now)
    start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return start.strftime(TIMESTAMP_FORMAT), end.strftime(TIMESTAMP_FORMAT)


def _load_timezone(name):
    if not name or str(name).upper() in ("UTC", "ETC/UTC"):
        return timezone.utc
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return timezone.utc


def day_bounds_for_timezone(tz_name, now=None):
    """Return [start, end) UTC ISO timestamps for the local day in ``tz_name``."""
    current = _utc_now(now)
    tz = _load_timezone(tz_name)
    if tz is timezone.utc:
        return utc_day_bounds(current)
    local = current.astimezone(tz)
    local_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    local_end = local_start + timedelta(days=1)
    return (
        local_start.astimezone(timezone.utc).strftime(TIMESTAMP_FORMAT),
        local_end.astimezone(timezone.utc).strftime(TIMESTAMP_FORMAT),
    )


def provider_day_bounds(provider, now=None):
    """Daily window bounds per provider.

    Gemini free-tier RPD resets at midnight Pacific Time (America/Los_Angeles);
    Groq and OpenRouter reset at midnight UTC.
    """
    if provider == "gemini":
        return day_bounds_for_timezone(PACIFIC_TIMEZONE, now)
    return utc_day_bounds(now)


def rate_window_usage(conn, provider, model=None, per_model=False, now=None, day_bounds=None):
    """Aggregate rolling-60s and daily request/token usage for a limiter scope.

    Every recorded attempt (pending/ok/error/rate_limited/...) counts toward
    request windows. Token windows sum ``input_tokens + output_tokens``, which
    for pending rows includes the reserved output budget and for completed
    rows reflects actual (or estimated fallback) usage.
    """
    current = _utc_now(now)
    window_start = format_timestamp(current - timedelta(seconds=60))
    day_start, day_end = day_bounds or provider_day_bounds(provider, current)
    where = ["provider = ?"]
    params = [provider]
    if per_model:
        where.append("model = ?")
        params.append(model)
    earliest = min(window_start, day_start)
    where_sql = " AND ".join(where)
    row = conn.execute(
        f"""
        SELECT
            COALESCE(SUM(CASE WHEN created_at > ? THEN 1 ELSE 0 END), 0) AS rpm_requests,
            COALESCE(SUM(CASE WHEN created_at > ?
                              THEN COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)
                              ELSE 0 END), 0) AS rpm_tokens,
            COALESCE(SUM(CASE WHEN created_at >= ? AND created_at < ?
                              THEN 1 ELSE 0 END), 0) AS rpd_requests,
            COALESCE(SUM(CASE WHEN created_at >= ? AND created_at < ?
                              THEN COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)
                              ELSE 0 END), 0) AS rpd_tokens
        FROM ai_usage
        WHERE {where_sql} AND created_at >= ?
        """,
        (
            window_start,
            window_start,
            day_start,
            day_end,
            day_start,
            day_end,
            *params,
            earliest,
        ),
    ).fetchone()
    return {
        "rpm_requests": int(row["rpm_requests"] or 0),
        "rpm_tokens": int(row["rpm_tokens"] or 0),
        "rpd_requests": int(row["rpd_requests"] or 0),
        "rpd_tokens": int(row["rpd_tokens"] or 0),
    }


def reserve_ai_usage(
    conn,
    user_id,
    job_url,
    provider,
    model,
    *,
    estimated_input_tokens,
    reserved_output_tokens,
    rpm=None,
    tpm=None,
    rpd=None,
    tpd=None,
    per_model=False,
    day_bounds=None,
    user_daily_limit=None,
    now=None,
):
    """Atomically check all limits and insert a pending usage reservation.

    Returns ``(usage_id, report)`` when the call is allowed, or
    ``(None, report)`` when a limit would be exceeded (``report["reason"]``
    names the limit: user_daily/rpm/tpm/rpd/tpd). The check + insert happen
    under a process-wide threading lock and a SQLite ``BEGIN IMMEDIATE``
    transaction so concurrent threads/processes cannot oversubscribe.
    """
    current = _utc_now(now)
    estimated_input = max(0, int(estimated_input_tokens or 0))
    reserved_output = max(0, int(reserved_output_tokens or 0))
    estimated_total = estimated_input + reserved_output

    with _AI_USAGE_LOCK:
        owns_tx = False
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
                owns_tx = True
            except sqlite3.OperationalError as exc:
                if "within a transaction" not in str(exc).lower():
                    raise

            bounds = day_bounds or provider_day_bounds(provider, current)
            usage = rate_window_usage(
                conn,
                provider,
                model=model,
                per_model=per_model,
                now=current,
                day_bounds=bounds,
            )
            user_used = None
            if user_id is not None and user_daily_limit is not None:
                user_used = user_active_generations_today(conn, user_id, now=current)

            reason = None
            if (
                user_daily_limit is not None
                and user_used is not None
                and user_used >= user_daily_limit
            ):
                reason = "user_daily"
            elif rpm is not None and usage["rpm_requests"] + 1 > rpm:
                reason = "rpm"
            elif tpm is not None and usage["rpm_tokens"] + estimated_total > tpm:
                reason = "tpm"
            elif rpd is not None and usage["rpd_requests"] + 1 > rpd:
                reason = "rpd"
            elif tpd is not None and usage["rpd_tokens"] + estimated_total > tpd:
                reason = "tpd"

            report = {
                "provider": provider,
                "model": model,
                "allowed": reason is None,
                "reason": reason,
                "usage": usage,
                "caps": {"rpm": rpm, "tpm": tpm, "rpd": rpd, "tpd": tpd},
                "estimated_input_tokens": estimated_input,
                "reserved_output_tokens": reserved_output,
                "estimated_total_tokens": estimated_total,
                "user_used_today": user_used,
                "user_daily_limit": user_daily_limit,
                "day_bounds": list(bounds),
                "window_start": format_timestamp(current - timedelta(seconds=60)),
                "evaluated_at": format_timestamp(current),
            }
            if reason is not None:
                if owns_tx:
                    conn.rollback()
                return None, report

            cur = conn.execute(
                """
                INSERT INTO ai_usage (
                    user_id, job_url, provider, model, status,
                    input_tokens, output_tokens,
                    estimated_input_tokens, estimated_output_tokens,
                    reserved_output_tokens, created_at
                ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    job_url,
                    provider,
                    model,
                    estimated_input,
                    reserved_output,
                    estimated_input,
                    reserved_output,
                    reserved_output,
                    format_timestamp(current),
                ),
            )
            usage_id = cur.lastrowid
            report["usage_id"] = usage_id
            if owns_tx:
                conn.commit()
            return usage_id, report
        except Exception:
            if owns_tx:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise


def finalize_ai_usage(conn, usage_id, status, input_tokens=None, output_tokens=None):
    """Update a pending reservation with its final status and actual/estimated tokens.

    ``created_at`` intentionally remains the reservation time so the attempt
    stays in its original rolling/daily window. Output tokens can be set to 0
    to release the output reserve after errors/429s.
    """
    fields = ["status = ?"]
    params = [status]
    if input_tokens is not None:
        fields.append("input_tokens = ?")
        params.append(max(0, int(input_tokens)))
    if output_tokens is not None:
        fields.append("output_tokens = ?")
        params.append(max(0, int(output_tokens)))
    params.append(usage_id)
    conn.execute(
        f"UPDATE ai_usage SET {', '.join(fields)} WHERE id = ?", params
    )
    conn.commit()


def user_active_generations_today(conn, user_id, now=None):
    """Count a user's successful + in-flight generations today (UTC).

    Pending rows count against the per-user cap so concurrent requests cannot
    bypass it; errors, rate limits and invalid responses release the slot.
    """
    start, end = utc_day_bounds(now)
    row = conn.execute(
        """
        SELECT COUNT(*) FROM ai_usage
        WHERE user_id = ? AND status IN ('pending', 'ok', 'success')
              AND created_at >= ? AND created_at < ?
        """,
        (user_id, start, end),
    ).fetchone()
    return int(row[0]) if row else 0


# Backwards-compatible name: now includes pending generations.
user_successes_today = user_active_generations_today


def provider_usage_today(conn, provider, now=None, model=None):
    """Count every recorded provider attempt in the provider's daily window."""
    start, end = provider_day_bounds(provider, now)
    sql = (
        "SELECT COUNT(*) FROM ai_usage "
        "WHERE provider = ? AND created_at >= ? AND created_at < ?"
    )
    params = [provider, start, end]
    if model is not None:
        sql += " AND model = ?"
        params.append(model)
    row = conn.execute(sql, params).fetchone()
    return int(row[0]) if row else 0


def record_ai_usage(
    conn,
    user_id,
    job_url,
    provider,
    model,
    status,
    now=None,
    input_tokens=0,
    output_tokens=0,
    estimated_input_tokens=None,
    estimated_output_tokens=None,
    reserved_output_tokens=0,
):
    """Insert one usage row directly. Caller commits."""
    if estimated_input_tokens is None:
        estimated_input_tokens = input_tokens
    if estimated_output_tokens is None:
        estimated_output_tokens = output_tokens
    cur = conn.execute(
        """
        INSERT INTO ai_usage (
            user_id, job_url, provider, model, status,
            input_tokens, output_tokens,
            estimated_input_tokens, estimated_output_tokens,
            reserved_output_tokens, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            job_url,
            provider,
            model,
            status,
            input_tokens,
            output_tokens,
            estimated_input_tokens,
            estimated_output_tokens,
            reserved_output_tokens,
            format_timestamp(now),
        ),
    )
    return cur.lastrowid


# ---------------------------------------------------------------------------
# Generated document helpers
# ---------------------------------------------------------------------------

def get_generated_document(conn, user_id, job_url):
    """Return the generated_documents row for (user, job) or None."""
    return conn.execute(
        "SELECT * FROM generated_documents WHERE user_id = ? AND job_url = ?",
        (user_id, job_url),
    ).fetchone()


def upsert_generated_document(
    conn,
    user_id,
    job_url,
    *,
    cv_text,
    cover_letter_text,
    email_subject,
    email_body,
    cv_pdf_path,
    cover_pdf_path,
    provider,
    model,
    profile_fingerprint="",
    created_at=None,
):
    """Insert or replace the generated document for (user, job). Caller commits."""
    timestamp = created_at or format_timestamp()
    conn.execute(
        """
        INSERT INTO generated_documents (
            user_id, job_url, cv_text, cover_letter_text,
            email_subject, email_body, cv_pdf_path, cover_pdf_path,
            provider, model, profile_fingerprint, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, job_url) DO UPDATE SET
            cv_text = excluded.cv_text,
            cover_letter_text = excluded.cover_letter_text,
            email_subject = excluded.email_subject,
            email_body = excluded.email_body,
            cv_pdf_path = excluded.cv_pdf_path,
            cover_pdf_path = excluded.cover_pdf_path,
            provider = excluded.provider,
            model = excluded.model,
            profile_fingerprint = excluded.profile_fingerprint,
            created_at = excluded.created_at
        """,
        (
            user_id,
            job_url,
            cv_text,
            cover_letter_text,
            email_subject,
            email_body,
            cv_pdf_path,
            cover_pdf_path,
            provider,
            model,
            profile_fingerprint or "",
            timestamp,
        ),
    )
    return get_generated_document(conn, user_id, job_url)
