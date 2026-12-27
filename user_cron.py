#!/usr/bin/env python3
"""Per-user job lookup + distribution cron.

For every account with a complete profile this job:
1. looks up fresh MyJobMag + BrighterMonday postings for the profile's
   desired job titles (lightweight requests-only, bounded pages/details;
   existing URLs are skipped),
2. stores verified new postings in the shared jobs pool and runs the normal
   direct-link/application-method enrichment for new MyJobMag rows,
3. distributes active pool jobs matching the profile's desired roles and job
   levels into ``user_jobs`` (the account's personal feed),
4. records lookup/distribution counts in ``user_lookup_runs``.

Usage:
    python user_cron.py [--db ./data/jobs.db] [--days 30]
                        [--max-pages 1] [--max-details 12]
                        [--user-id N] [--skip-lookup] [--skip-enrich]
                        [--dry-run] [--verbose]
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, timezone

from app import job_relevance
from app.classification import job_level_for
from app.db import get_db, init_db_conn
from app.job_visibility import visible_jobs_sql
from app.user_jobs import (
    distribute_user_jobs,
    list_complete_profiles,
    match_job_for_profile,
    now_iso,
)
from myjobmag_client import new_session, search_myjobmag, verify_myjobmag_jobs

lgr = logging.getLogger()

DEFAULT_DAYS = 30
DEFAULT_MAX_PAGES = 1
DEFAULT_MAX_DETAILS = 12
DEFAULT_MAX_LOOKUP_KEYWORDS = 20
DEFAULT_DETAIL_WORKERS = 4


def _mark_runs_error(db_path, run_ids, message):
    if not run_ids:
        return
    conn = get_db(db_path)
    try:
        finished = now_iso()
        for run_id in run_ids.values():
            conn.execute(
                "UPDATE user_lookup_runs SET finished_at=?, status='error', "
                "error=? WHERE id=?",
                (finished, str(message)[:500], run_id),
            )
        conn.commit()
    finally:
        conn.close()


def select_lookup_queries(desired_jobs, max_lookup_keywords):
    """Pick up to N distinct lookup titles spread across the profile's list."""
    titles = []
    seen = set()
    for title in desired_jobs or []:
        text = str(title or "").strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            titles.append(text)
    limit = max(1, int(max_lookup_keywords or 1))
    if len(titles) <= limit:
        return titles
    if limit == 1:
        return [titles[0]]
    selected = []
    used = set()
    for i in range(limit):
        idx = round(i * (len(titles) - 1) / (limit - 1))
        if idx not in used:
            used.add(idx)
            selected.append(titles[idx])
    return selected


def lookup_brightermonday(profile, days_limit, max_pages, search_keywords=None,
                          log=None):
    """Lightweight BrighterMonday search for one profile's desired roles.

    Search page queries can be a smaller curated set while cards are still
    filtered against the profile's full desired-title list.
    """
    from scrapers.brightermonday import BrighterMonday
    config = {
        "keywords": profile.get("desired_jobs") or [],
        "days_limit": days_limit,
        "brightermonday_max_pages": max(1, int(max_pages or 1)),
    }
    if search_keywords:
        config["brightermonday_search_keywords"] = list(search_keywords)
    scraper = BrighterMonday(config)
    return list(scraper.scrape() or [])


def _lookup_candidate_matches(db_path, profile, jobs, log=None):
    """Match lightweight lookup candidates to a profile.

    With AI relevance enabled, uses semantic title+description decisions
    (so generic titles like "Intern" are judged by the description) with the
    same level check as the static matcher. When AI relevance is disabled,
    preserves the legacy deterministic matcher.
    """
    out = {}
    if not jobs:
        return out
    if not job_relevance.is_enabled():
        for job in jobs:
            matched = match_job_for_profile(job, profile)
            if matched:
                out[job_relevance.job_key(job)] = matched
        return out
    uid = profile.get("user_id")
    conn = get_db(db_path)
    try:
        full_profile = (
            job_relevance.load_relevance_profile(conn, uid)
            if uid is not None else {}
        ) or profile
        decisions = job_relevance.classify_jobs(
            full_profile, jobs, conn=conn, user_id=uid, log=log
        )
    finally:
        conn.close()
    levels = profile.get("job_levels") or []
    for job in jobs:
        decision = decisions.get(job_relevance.job_key(job)) or {}
        if not decision.get("relevant"):
            continue
        if levels:
            level = job_level_for(
                job.get("title") or "", job.get("description") or ""
            )
            if level not in levels:
                continue
        out[job_relevance.job_key(job)] = decision.get("matched_role") or "Relevant match"
    return out


def _resolve_and_classify_new(db_path, new_urls=None, log=None):
    """Run direct-link + method enrichment for newly stored job URLs."""
    log = log or lgr
    urls = set(new_urls or ())
    if not urls:
        return {}
    stats = {}
    try:
        from app.direct_links import resolve_database_links
        stats["links"] = resolve_database_links(
            db_path, max_workers=4, urls=urls, log=log
        )
    except Exception as exc:  # pragma: no cover - network helper safety
        log.warning("User cron: link resolution skipped: %s", exc)
    try:
        from app.application_method import enrich_database_methods
        stats["methods"] = enrich_database_methods(
            db_path, max_workers=4, urls=urls, log=log
        )
    except Exception as exc:  # pragma: no cover
        log.warning("User cron: method detection skipped: %s", exc)
    return stats


def _lookup_profiles(db_path, profiles, days_limit, max_pages, max_details,
                     max_lookup_keywords=DEFAULT_MAX_LOOKUP_KEYWORDS,
                     lookup_keywords=None, log=None):
    """Search fresh MyJobMag postings per complete profile.

    Returns ``(collected_jobs, per_user_state, collected_urls)``. Search
    result URLs already present in the pool are skipped, and each candidate
    URL is detail-verified/queued at most once per run.
    """
    log = log or lgr
    conn = get_db(db_path)
    try:
        known_urls = {
            r[0] for r in conn.execute("SELECT url FROM jobs").fetchall()
            if r[0]
        }
    finally:
        conn.close()

    state = {}
    for profile in profiles:
        state[profile["user_id"]] = {
            "lookups": {},
            "fetched_urls": set(),
            "new_urls": [],
            "errors": [],
        }

    collected = []
    seen_candidates = set()
    session = new_session()
    try:
        for profile in profiles:
            uid = profile["user_id"]
            ustate = state[uid]
            if lookup_keywords:
                lookup_queries = list(dict.fromkeys(
                    str(q).strip() for q in lookup_keywords if str(q).strip()
                ))
            else:
                lookup_queries = select_lookup_queries(
                    profile.get("desired_jobs") or [], max_lookup_keywords
                )
            for query in lookup_queries:
                if not query:
                    continue
                results = []
                try:
                    results = search_myjobmag(
                        query,
                        max_pages=max_pages,
                        days_limit=days_limit,
                        session=session,
                        timeout=15,
                        pause=0.15,
                    )
                except Exception as exc:
                    ustate["errors"].append(f"{query}: {exc}")
                    log.warning("User %s lookup '%s' failed: %s", uid, query, exc)
                look = {"found": len(results or []), "new_candidates": 0}
                raw_candidates = []
                for job in results or []:
                    url = job.get("url") or ""
                    if not url:
                        continue
                    ustate["fetched_urls"].add(url)
                    if url in known_urls or url in seen_candidates:
                        continue
                    if job.get("expired"):
                        continue
                    seen_candidates.add(url)
                    raw_candidates.append(job)
                matched_candidates = _lookup_candidate_matches(
                    db_path, profile, raw_candidates, log=log
                )
                candidates = []
                for job in raw_candidates:
                    if job_relevance.job_key(job) in matched_candidates:
                        look["new_candidates"] += 1
                        candidates.append(job)
                if candidates:
                    verified = candidates
                    try:
                        verified = verify_myjobmag_jobs(
                            candidates,
                            timeout=15,
                            max_workers=DEFAULT_DETAIL_WORKERS,
                            max_details=max_details,
                            log=log,
                        )
                    except Exception as exc:
                        ustate["errors"].append(f"{query} detail: {exc}")
                        log.warning(
                            "User %s detail verification '%s' failed: %s",
                            uid, query, exc,
                        )
                    for job in verified or []:
                        url = job.get("url") or ""
                        if not url or url in known_urls or job.get("expired"):
                            continue
                        known_urls.add(url)
                        ustate["new_urls"].append(url)
                        collected.append(job)
                ustate["lookups"][query] = look

            # Second lightweight lookup source: BrighterMonday search pages.
            bm_jobs = []
            try:
                bm_jobs = lookup_brightermonday(
                    profile, days_limit=days_limit, max_pages=max_pages,
                    search_keywords=lookup_queries, log=log,
                )
            except Exception as exc:
                ustate["errors"].append(f"BrighterMonday: {exc}")
                log.warning("User %s BrighterMonday lookup failed: %s", uid, exc)
            bm_look = {"found": len(bm_jobs or []), "new_candidates": 0}
            bm_candidates = []
            for job in bm_jobs or []:
                url = job.get("url") or ""
                if not url:
                    continue
                ustate["fetched_urls"].add(url)
                if url in known_urls or url in seen_candidates:
                    continue
                if job.get("expired"):
                    continue
                seen_candidates.add(url)
                bm_candidates.append(job)
            bm_matched = _lookup_candidate_matches(
                db_path, profile, bm_candidates, log=log
            )
            for job in bm_candidates:
                if job_relevance.job_key(job) not in bm_matched:
                    continue
                url = job.get("url") or ""
                known_urls.add(url)
                bm_look["new_candidates"] += 1
                ustate["new_urls"].append(url)
                collected.append(job)
            if bm_look["found"] or bm_look["new_candidates"]:
                ustate["lookups"]["BrighterMonday"] = bm_look
    finally:
        try:
            session.close()
        except Exception:
            pass
    collected_urls = {job.get("url") for job in collected if job.get("url")}
    return collected, state, collected_urls


def _dry_run_preview(db_path, profiles):
    conn = get_db(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT url, title, description, company, location, source
            FROM jobs
            WHERE {visible_jobs_sql()}
            """
        ).fetchall()
    finally:
        conn.close()
    out = []
    for profile in profiles:
        matched = 0
        by_keyword = {}
        for row in rows:
            job = dict(row)
            keyword = match_job_for_profile(job, profile)
            if keyword:
                matched += 1
                by_keyword[keyword] = by_keyword.get(keyword, 0) + 1
        out.append({
            "user_id": profile["user_id"],
            "email": profile.get("email", ""),
            "keywords": profile.get("desired_jobs") or [],
            "levels": profile.get("job_levels") or [],
            "matched": matched,
            "by_keyword": by_keyword,
        })
    return out


def run_user_cron(db_path="./data/jobs.db", days_limit=DEFAULT_DAYS,
                  max_pages=DEFAULT_MAX_PAGES, max_details=DEFAULT_MAX_DETAILS,
                  max_lookup_keywords=DEFAULT_MAX_LOOKUP_KEYWORDS,
                  lookup_keywords=None, user_id=None, skip_lookup=False,
                  dry_run=False, enrich=True, log=None):
    """Look up fresh postings and distribute the active pool per user."""
    log = log or lgr
    started_clock = time.perf_counter()
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        profiles = list_complete_profiles(conn)
        if user_id is not None:
            profiles = [p for p in profiles if p["user_id"] == int(user_id)]
        if dry_run:
            preview = _dry_run_preview(db_path, profiles)
            return {
                "dry_run": True,
                "checked_users": len(preview),
                "users": preview,
                "elapsed_seconds": round(time.perf_counter() - started_clock, 2),
            }
        run_started = now_iso()
        run_ids = {}
        for profile in profiles:
            cur = conn.execute(
                """
                INSERT INTO user_lookup_runs
                    (user_id, started_at, status, keywords_json, levels_json)
                VALUES (?, ?, 'running', ?, ?)
                """,
                (
                    profile["user_id"], run_started,
                    json.dumps(profile.get("desired_jobs") or []),
                    json.dumps(profile.get("job_levels") or []),
                ),
            )
            run_ids[profile["user_id"]] = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    if not profiles:
        log.info("User cron: no complete profiles to process")
        return {
            "checked_users": 0, "users": [], "new_jobs_stored": 0,
            "elapsed_seconds": round(time.perf_counter() - started_clock, 2),
        }

    log.info("User cron: processing %d complete profile(s)", len(profiles))

    collected = []
    lookup_state = {}
    collected_urls = set()
    lookup_error = None
    dedupe_stats = {}
    try:
        if not skip_lookup:
            collected, lookup_state, collected_urls = _lookup_profiles(
                db_path, profiles, days_limit=days_limit,
                max_pages=max_pages, max_details=max_details,
                max_lookup_keywords=max_lookup_keywords,
                lookup_keywords=lookup_keywords, log=log,
            )
        if collected:
            from run import store_in_sqlite
            stored = store_in_sqlite(collected, db_path) or {}
            log.info(
                "User cron: stored %d new posting(s) (%s inserted, %s updated)",
                len(collected), stored.get("inserted", 0), stored.get("updated", 0),
            )
        from maintenance import dedupe_database
        dedupe_stats = dedupe_database(db_path, log=log)
        log.info("User cron: dedupe after store: %s", dedupe_stats)
        if collected and enrich and collected_urls:
            _resolve_and_classify_new(
                db_path, new_urls=collected_urls, log=log
            )
    except Exception as exc:
        lookup_error = str(exc)
        log.exception("User cron: lookup/store failed: %s", exc)
        _mark_runs_error(db_path, run_ids, exc)

    conn = get_db(db_path)
    users_out = []
    try:
        for profile in profiles:
            uid = profile["user_id"]
            rid = run_ids.get(uid)
            ustate = lookup_state.get(uid) or {
                "lookups": {}, "fetched_urls": set(), "new_urls": [],
                "errors": [],
            }
            err = lookup_error or "; ".join(ustate.get("errors") or [])
            dist = {
                "matched": 0, "delivered": 0, "added": 0,
                "new_delivered": 0, "removed": 0,
            }
            status = "error" if lookup_error else "ok"
            try:
                dist = distribute_user_jobs(
                    conn, uid, profile, now=now_iso(), new_urls=collected_urls
                )
            except Exception as exc:
                conn.rollback()
                status = "error"
                err = str(exc)
                log.exception("User cron: distribution failed for user %s: %s",
                              uid, exc)
            finished = now_iso()
            if rid:
                conn.execute(
                    """
                    UPDATE user_lookup_runs
                    SET finished_at=?, status=?, lookups_json=?, fetched=?,
                        new_jobs=?, matched=?, delivered=?, new_delivered=?,
                        removed=?, error=?
                    WHERE id=?
                    """,
                    (
                        finished, status,
                        json.dumps(ustate.get("lookups") or {}),
                        len(ustate.get("fetched_urls") or ()),
                        len(ustate.get("new_urls") or ()),
                        dist["matched"], dist["delivered"],
                        dist["new_delivered"], dist["removed"],
                        err[:500] if err else None,
                        rid,
                    ),
                )
                conn.commit()
            log.info(
                "User %s (%s): fetched=%d new_jobs=%d matched=%d new=%d "
                "removed=%d status=%s",
                uid, profile.get("email", ""),
                len(ustate.get("fetched_urls") or ()),
                len(ustate.get("new_urls") or ()),
                dist["matched"], dist["new_delivered"], dist["removed"], status,
            )
            users_out.append({
                "user_id": uid,
                "email": profile.get("email", ""),
                "keywords": profile.get("desired_jobs") or [],
                "levels": profile.get("job_levels") or [],
                "run_id": rid,
                "fetched": len(ustate.get("fetched_urls") or ()),
                "new_jobs": len(ustate.get("new_urls") or ()),
                "matched": dist["matched"],
                "delivered": dist["delivered"],
                "added": dist["added"],
                "new_delivered": dist["new_delivered"],
                "removed": dist["removed"],
                "status": status,
                "error": err,
                "lookups": ustate.get("lookups") or {},
            })
    finally:
        conn.close()

    elapsed = round(time.perf_counter() - started_clock, 2)
    log.info(
        "User cron done: users=%d new_jobs_stored=%d matched=%d new_delivered=%d in %.2fs",
        len(users_out), len(collected),
        sum(u["matched"] for u in users_out),
        sum(u["new_delivered"] for u in users_out),
        elapsed,
    )
    return {
        "checked_users": len(users_out),
        "new_jobs_stored": len(collected),
        "dedupe": dedupe_stats,
        "users": users_out,
        "elapsed_seconds": elapsed,
    }


def main():
    parser = argparse.ArgumentParser(description="Per-user job lookup + distribution cron")
    parser.add_argument("--db", default="./data/jobs.db")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help="Freshness window for lookups (default 30)")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES,
                        help="MyJobMag search pages per desired job (default 1)")
    parser.add_argument("--max-details", type=int, default=DEFAULT_MAX_DETAILS,
                        help="Max new-post detail checks per user (default 12)")
    parser.add_argument("--max-lookup-keywords", type=int,
                        default=DEFAULT_MAX_LOOKUP_KEYWORDS,
                        help="Max desired job titles used for online lookups per user (default 20, spread across the list)")
    parser.add_argument("--keywords", default=None,
                        help="Manual comma-separated lookup keywords override for this run (distribution still uses the profile)")
    parser.add_argument("--user-id", type=int, default=None,
                        help="Only process one user id")
    parser.add_argument("--skip-lookup", action="store_true",
                        help="Skip online lookup; only redistribute existing pool")
    parser.add_argument("--skip-enrich", action="store_true",
                        help="Skip link/method enrichment for newly stored jobs")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview per-user matches without DB writes or lookups")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    lookup_keywords = None
    if args.keywords:
        lookup_keywords = [
            k.strip() for k in args.keywords.split(",") if k.strip()
        ]
    stats = run_user_cron(
        args.db,
        days_limit=args.days,
        max_pages=args.max_pages,
        max_details=args.max_details,
        max_lookup_keywords=args.max_lookup_keywords,
        lookup_keywords=lookup_keywords,
        user_id=args.user_id,
        skip_lookup=args.skip_lookup,
        dry_run=args.dry_run,
        enrich=not args.skip_enrich,
        log=lgr,
    )
    print("User cron:", json.dumps(stats, sort_keys=True))


if __name__ == "__main__":
    main()
