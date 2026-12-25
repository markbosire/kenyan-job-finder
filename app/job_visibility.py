"""Shared SQL helpers for which jobs are visible/active in feeds.

Expired/removed postings and unlinked GoogleJobs rows stay in SQLite for
history/retries, but are not listed or counted. Once a user has at least one
completed per-user cron run, their jobs list and source counts are scoped to
their distributed ``user_jobs`` feed (plus any jobs they explicitly tracked).
Before the first cron run, the dashboard falls back to the global active pool
so new accounts still have something to browse until distribution runs.
"""
from __future__ import annotations


def visible_jobs_sql(alias=""):
    """SQL predicate for active, listable postings for the given table alias."""
    prefix = (alias + ".") if alias else ""
    return (
        f"COALESCE({prefix}direct_url_status, '') NOT IN ('expired', 'removed')"
        " AND ("
        f"LOWER(REPLACE(COALESCE({prefix}source, ''), ' ', '')) != 'googlejobs'"
        f" OR (COALESCE({prefix}direct_url_status, '') = 'resolved'"
        f" AND COALESCE({prefix}direct_url, '') != ''))"
    )


# Backwards-compatible alias used by older scripts.
_visible_jobs_sql = visible_jobs_sql


def has_user_feed(conn, user_id):
    """True when ``user_id`` has at least one successful distribution run."""
    try:
        row = conn.execute(
            "SELECT 1 FROM user_lookup_runs "
            "WHERE user_id = ? AND status = 'ok' LIMIT 1",
            (user_id,),
        ).fetchone()
        return row is not None
    except Exception:
        return False
