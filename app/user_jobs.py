"""Per-user job distribution helpers.

The per-user cron (``user_cron.py``) looks up fresh postings for each
completed profile's desired roles, then matches the active shared job pool to
each profile and stores the resulting feed in ``user_jobs``.

Matching rules:
- role title matches at least one of ``desired_jobs`` (shared relevance rules),
- classified ``job_level`` is one of the profile's ``job_levels`` (when set),
- only active/listable postings are distributed (no expired/removed/unlinked
  GoogleJobs rows).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from app.classification import job_level_for
from app.job_visibility import visible_jobs_sql
from relevance import matched_keyword_for_job


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_list(raw):
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(x).strip() for x in value if str(x).strip()]


def list_complete_profiles(conn):
    """Return complete user profiles with their user metadata."""
    rows = conn.execute(
        """
        SELECT u.id AS user_id, u.email, u.name,
               up.full_name, up.location, up.desired_jobs, up.job_levels,
               (SELECT COUNT(*) FROM user_experiences e
                WHERE e.user_id = u.id) AS experience_count,
               (SELECT COUNT(*) FROM user_skills k
                WHERE k.user_id = u.id) AS skill_count
        FROM users u
        LEFT JOIN user_profiles up ON up.user_id = u.id
        ORDER BY u.id ASC
        """
    ).fetchall()
    profiles = []
    for row in rows:
        desired = _load_list(row["desired_jobs"])
        levels = _load_list(row["job_levels"])
        if not desired or not levels:
            continue
        if int(row["experience_count"] or 0) <= 0:
            continue
        if int(row["skill_count"] or 0) <= 0:
            continue
        profiles.append({
            "user_id": int(row["user_id"]),
            "email": row["email"] or "",
            "name": row["full_name"] or row["name"] or "",
            "location": row["location"] or "",
            "desired_jobs": desired,
            "job_levels": levels,
        })
    return profiles


def match_job_for_profile(job, profile):
    """Return the matched desired-role keyword, or None if not a feed match."""
    if not job or not profile:
        return None
    keywords = profile.get("desired_jobs") or []
    if not keywords:
        return None
    keyword = matched_keyword_for_job(job, keywords)
    if not keyword:
        return None
    levels = profile.get("job_levels") or []
    if levels:
        level = job_level_for(
            job.get("title") or "", job.get("description") or ""
        )
        if level not in levels:
            return None
    return keyword


def distribute_user_jobs(conn, user_id, profile, now=None, new_urls=None):
    """Rebuild the user's distributed feed from the active shared pool.

    Existing matches keep their first_delivered_at; disappeared/unmatched rows
    are removed. Newly added rows are flagged ``is_new`` for the next list
    view (on the very first backfill only URLs discovered by this run's live
    lookup are flagged so an initial import is not all "new").
    """
    now = now or now_iso()
    new_urls = set(new_urls or ())

    jobs = conn.execute(
        f"""
        SELECT url, title, description, company, location, source,
               date_posted, first_seen, last_seen
        FROM jobs
        WHERE {visible_jobs_sql()}
        """
    ).fetchall()

    matches = {}
    from . import job_relevance
    if job_relevance.is_enabled():
        job_dicts = [dict(row) for row in jobs]
        full_profile = job_relevance.load_relevance_profile(conn, user_id) or profile
        decisions = job_relevance.classify_jobs(
            full_profile, job_dicts, conn=conn, user_id=user_id
        )
        levels = profile.get("job_levels") or []
        for job in job_dicts:
            decision = decisions.get(job_relevance.job_key(job)) or {}
            if not decision.get("relevant"):
                continue
            if levels:
                level = job_level_for(
                    job.get("title") or "", job.get("description") or ""
                )
                if level not in levels:
                    continue
            matches[job["url"]] = (
                decision.get("matched_role") or "Relevant match"
            )
    else:
        for row in jobs:
            job = dict(row)
            keyword = match_job_for_profile(job, profile)
            if keyword:
                matches[job["url"]] = keyword

    existing = {
        row["url"]: row
        for row in conn.execute(
            "SELECT url, is_new FROM user_jobs WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    }

    prior_ok = conn.execute(
        "SELECT 1 FROM user_lookup_runs "
        "WHERE user_id = ? AND status = 'ok' LIMIT 1",
        (user_id,),
    ).fetchone() is not None
    initial_backfill = not prior_ok

    removed = 0
    for url in list(existing):
        if url not in matches:
            conn.execute(
                "DELETE FROM user_jobs WHERE user_id = ? AND url = ?",
                (user_id, url),
            )
            removed += 1

    added = 0
    new_delivered = 0
    for url, keyword in matches.items():
        if url in existing:
            conn.execute(
                """
                UPDATE user_jobs
                SET matched_keyword = ?, delivered_at = ?, is_new = 0
                WHERE user_id = ? AND url = ?
                """,
                (keyword, now, user_id, url),
            )
            continue
        is_new = 1
        if initial_backfill and url not in new_urls:
            is_new = 0
        conn.execute(
            """
            INSERT INTO user_jobs
                (user_id, url, matched_keyword, delivered_at,
                 first_delivered_at, is_new)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, url, keyword, now, now, is_new),
        )
        added += 1
        if is_new:
            new_delivered += 1
    conn.commit()
    return {
        "matched": len(matches),
        "delivered": len(matches),
        "added": added,
        "new_delivered": new_delivered,
        "removed": removed,
    }
