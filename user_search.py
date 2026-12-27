#!/usr/bin/env python3
"""Per-user all-source full scrape runner (parallel across users).

Each complete profile runs its own independent full scrape (`run.py` pipeline:
every Kenyan source + JobSpy/LinkedIn, merge, relevance gate, date verification)
using keywords selected only from that user's profile. Users are run in parallel
subprocesses with separate logs/temp output; no user's keywords are mixed with
another's. The parent then stores the merged jobs, enriches new URLs and
redistributes feeds per user, recording runs in ``user_lookup_runs``.

Usage:
    python user_search.py [--db ./data/jobs.db] [--days 30]
                          [--max-keywords 20] [--workers 2]
                          [--user-id N] [--keywords "a,b"] [--keywords-file f]
                          [--skip-verify] [--skip-enrich] [--no-parallel]
                          [--timeout 1800] [--dry-run] [--verbose]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

from app.candidate_profile import load_candidate_profile
from app.db import get_db, init_db_conn
from app.user_jobs import (
    distribute_user_jobs,
    list_complete_profiles,
    now_iso,
)
from user_cron import _resolve_and_classify_new, select_lookup_queries

lgr = logging.getLogger()

ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DAYS = 45
DEFAULT_MAX_KEYWORDS = 20
DEFAULT_WORKERS = 2
DEFAULT_TIMEOUT = 1800
DEFAULT_ROTATION_BATCH_SIZE = 8


def _profile_keywords(profile, max_keywords, override=None):
    if override:
        if isinstance(override, str):
            items = [x.strip() for x in override.split(",") if x.strip()]
        else:
            items = [str(x).strip() for x in override if str(x).strip()]
        return list(dict.fromkeys(items))
    return select_lookup_queries(
        profile.get("desired_jobs") or [], max_keywords
    )


def _unique_titles(titles):
    out = []
    seen = set()
    for title in titles or []:
        text = str(title or "").strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            out.append(text)
    return out


def _select_rotation_batch(conn, user_id, desired_jobs, batch_size):
    """Return ``(keywords, next_cursor, total_titles)`` for one rotation step."""
    titles = _unique_titles(desired_jobs)
    total = len(titles)
    if not total:
        return [], 0, 0
    try:
        batch_size = max(1, int(batch_size))
    except (TypeError, ValueError):
        batch_size = DEFAULT_ROTATION_BATCH_SIZE
    if total <= batch_size:
        return list(titles), 0, total
    row = conn.execute(
        "SELECT cursor FROM search_rotation WHERE user_id = ?", (int(user_id),)
    ).fetchone()
    cursor = int(row["cursor"] if row is not None else 0) % total
    chosen = [titles[(cursor + i) % total] for i in range(batch_size)]
    next_cursor = (cursor + batch_size) % total
    return chosen, next_cursor, total


def rotation_plan(db_path="./data/jobs.db", batch_size=DEFAULT_ROTATION_BATCH_SIZE,
                  user_ids=None):
    """Inspect the next rotation batch per complete profile without running."""
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        profiles = list_complete_profiles(conn)
        if user_ids:
            wanted = {int(x) for x in user_ids}
            profiles = [p for p in profiles if p["user_id"] in wanted]
        plan = []
        for profile in profiles:
            uid = profile["user_id"]
            keywords, next_cursor, total = _select_rotation_batch(
                conn, uid, profile.get("desired_jobs") or [], batch_size
            )
            plan.append({
                "user_id": uid,
                "email": profile.get("email", ""),
                "total_titles": total,
                "keywords": keywords,
                "next_cursor": next_cursor,
            })
        return plan
    finally:
        conn.close()


def run_rotation_batch(db_path="./data/jobs.db", batch_size=DEFAULT_ROTATION_BATCH_SIZE,
                       days=DEFAULT_DAYS, user_ids=None, workers=DEFAULT_WORKERS,
                       timeout=DEFAULT_TIMEOUT, skip_verify=False,
                       skip_jobspy=False, skip_kenya=False, enrich=True,
                       log=None):
    """Advance every profile's per-user search-title rotation by one batch."""
    log = log or lgr
    plan = rotation_plan(db_path, batch_size=batch_size, user_ids=user_ids)
    keywords_by_user = {
        entry["user_id"]: entry["keywords"]
        for entry in plan if entry["keywords"]
    }
    if not keywords_by_user:
        log.info("Rotation: no complete profiles/keywords to run")
        return {
            "checked_users": 0, "users": [], "new_jobs_stored": 0,
            "rotation": [], "rotation_batch_size": int(batch_size),
        }
    stats = run_user_search(
        db_path,
        days=days,
        max_keywords=batch_size,
        user_ids=user_ids,
        keywords_by_user=keywords_by_user,
        workers=workers,
        timeout=timeout,
        skip_verify=skip_verify,
        skip_jobspy=skip_jobspy,
        skip_kenya=skip_kenya,
        enrich=enrich,
        log=log,
    )
    by_user = {u.get("user_id"): u for u in stats.get("users") or []}
    entry_by_user = {e["user_id"]: e for e in plan}
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        updated = []
        for uid, entry in entry_by_user.items():
            result = by_user.get(uid) or {}
            if result.get("status") != "ok":
                continue
            conn.execute(
                """
                INSERT INTO search_rotation (user_id, cursor, last_batch_size, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    cursor = excluded.cursor,
                    last_batch_size = excluded.last_batch_size,
                    updated_at = excluded.updated_at
                """,
                (
                    int(uid), int(entry["next_cursor"]),
                    len(entry["keywords"]), now_iso(),
                ),
            )
            updated.append(uid)
        conn.commit()
    finally:
        conn.close()
    stats["rotation"] = plan
    stats["rotation_batch_size"] = int(batch_size)
    stats["rotation_cursors_updated"] = updated
    log.info(
        "Rotation batch done: size=%s cursors_updated=%s",
        batch_size, updated,
    )
    return stats


def _run_scrape_worker(user_id, keywords, days, db_path, log_dir,
                       skip_verify=False, skip_jobspy=False, skip_kenya=False,
                       timeout=DEFAULT_TIMEOUT):
    """Run one user's full-source scrape in an isolated subprocess.

    Returns ``(jobs, error_message)``. Logs go to
    ``<log_dir>/user_search_user_<user_id>.log``.
    """
    tmp_root = tempfile.mkdtemp(prefix=f"wueh_user_{user_id}_")
    kw_path = os.path.join(tmp_root, "keywords.json")
    jobs_path = os.path.join(tmp_root, "jobs.json")
    out_dir = os.path.join(tmp_root, "output")
    os.makedirs(out_dir, exist_ok=True)
    with open(kw_path, "w", encoding="utf-8") as fh:
        json.dump(list(keywords), fh, ensure_ascii=False)

    log_path = os.path.join(log_dir, f"user_search_user_{user_id}.log")
    cmd = [
        sys.executable, os.path.join(ROOT, "run.py"),
        "--keywords-file", kw_path,
        "--dump-json", jobs_path,
        "--days", str(days),
        "--output", out_dir,
        "--db", db_path,
    ]
    try:
        worker_profile = load_candidate_profile(db_path, user_id)
    except Exception:
        worker_profile = None
    if worker_profile and worker_profile.get("desired_jobs"):
        profile_path = os.path.join(tmp_root, "profile.json")
        with open(profile_path, "w", encoding="utf-8") as fh:
            json.dump(worker_profile, fh, ensure_ascii=False)
        cmd.extend([
            "--profile-file", profile_path,
            "--profile-user-id", str(user_id),
        ])
    if skip_verify:
        cmd.append("--skip-verify")
    if skip_jobspy:
        cmd.append("--skip-jobspy")
    if skip_kenya:
        cmd.append("--skip-kenya")

    error = ""
    jobs = []
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    try:
        with open(log_path, "a", encoding="utf-8") as log_fh:
            log_fh.write(
                f"\n===== user {user_id} full-source scrape {now_iso()} =====\n"
                f"keywords ({len(keywords)}): {', '.join(keywords)}\n"
            )
            log_fh.flush()
            try:
                proc = subprocess.run(
                    cmd, cwd=ROOT, env=env, stdout=log_fh,
                    stderr=subprocess.STDOUT, timeout=timeout, check=False,
                )
                if proc.returncode != 0:
                    error = f"scraper exited {proc.returncode}"
            except subprocess.TimeoutExpired:
                error = f"scraper timed out after {timeout}s"
            except Exception as exc:  # pragma: no cover - OS-level safety
                error = f"scraper failed: {exc}"
        if not error and os.path.isfile(jobs_path):
            try:
                with open(jobs_path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, list):
                    jobs = [j for j in loaded if isinstance(j, dict)]
                else:
                    error = "scraper output was not a job list"
            except Exception as exc:
                error = f"could not read scraper output: {exc}"
        elif not error:
            error = "scraper produced no jobs output"
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    return jobs, error


def _mark_run_error(conn, run_id, error):
    conn.execute(
        "UPDATE user_lookup_runs SET finished_at=?, status='error', error=? "
        "WHERE id=?",
        (now_iso(), str(error)[:500], run_id),
    )


def run_user_search(db_path="./data/jobs.db", days=DEFAULT_DAYS,
                    max_keywords=DEFAULT_MAX_KEYWORDS, user_ids=None,
                    keywords_override=None, workers=DEFAULT_WORKERS,
                    timeout=DEFAULT_TIMEOUT, skip_verify=False,
                    skip_jobspy=False, skip_kenya=False, enrich=True,
                    log=None, keywords_by_user=None):
    """Run independent full-source scrapes per user in parallel, then store/distribute."""
    log = log or lgr
    started = time.perf_counter()
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        profiles = list_complete_profiles(conn)
        if user_ids:
            wanted = {int(x) for x in user_ids}
            profiles = [p for p in profiles if p["user_id"] in wanted]
        if not profiles:
            log.info("User search: no complete profiles")
            return {"checked_users": 0, "users": [], "new_jobs_stored": 0}
        existing_urls = {
            r[0] for r in conn.execute("SELECT url FROM jobs").fetchall() if r[0]
        }
        started_at = now_iso()
        tasks = []
        for profile in profiles:
            if keywords_by_user and profile["user_id"] in keywords_by_user:
                keywords = _unique_titles(keywords_by_user[profile["user_id"]])
            else:
                keywords = _profile_keywords(
                    profile, max_keywords, override=keywords_override
                )
            cur = conn.execute(
                """
                INSERT INTO user_lookup_runs
                    (user_id, started_at, status, keywords_json, levels_json)
                VALUES (?, ?, 'running', ?, ?)
                """,
                (
                    profile["user_id"], started_at,
                    json.dumps(keywords, ensure_ascii=False),
                    json.dumps(profile.get("job_levels") or []),
                ),
            )
            tasks.append({
                "profile": profile,
                "user_id": profile["user_id"],
                "keywords": keywords,
                "run_id": cur.lastrowid,
            })
        conn.commit()
    finally:
        conn.close()

    log_dir = os.path.join(ROOT, "data")
    os.makedirs(log_dir, exist_ok=True)
    log.info(
        "User search: %d independent full-source scrape(s), workers=%d, days=%d",
        len(tasks), max(1, int(workers or 1)), days,
    )
    for task in tasks:
        log.info(
            "  user %s keywords (%d): %s",
            task["user_id"], len(task["keywords"]),
            ", ".join(task["keywords"]),
        )

    outcomes = {}
    max_workers = max(1, min(int(workers or 1), len(tasks)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(
                _run_scrape_worker,
                task["user_id"], task["keywords"], days, db_path, log_dir,
                skip_verify, skip_jobspy, skip_kenya, timeout,
            ): task
            for task in tasks
        }
        for fut in as_completed(futures):
            task = futures[fut]
            try:
                jobs, error = fut.result()
            except Exception as exc:  # pragma: no cover
                jobs, error = [], f"worker failed: {exc}"
            outcomes[task["user_id"]] = (jobs, error)
            log.info(
                "User %s scrape done: %d jobs%s",
                task["user_id"], len(jobs),
                f" error={error[:160]}" if error else "",
            )

    # Union of scraped jobs, deduped by URL for storage.
    union = {}
    for task in tasks:
        jobs, _ = outcomes.get(task["user_id"], ([], "missing worker result"))
        for job in jobs:
            url = str(job.get("url") or "").strip()
            if url and url not in union:
                union[url] = job

    inserted_urls = set()
    store_error = ""
    dedupe_stats = {}
    if union:
        try:
            from run import store_in_sqlite
            store_in_sqlite(list(union.values()), db_path)
        except Exception as exc:
            store_error = str(exc)
            log.exception("User search: store/enrichment failed: %s", exc)
    if not store_error:
        try:
            from maintenance import dedupe_database
            dedupe_stats = dedupe_database(db_path, log=log)
            log.info("User search: dedupe after store: %s", dedupe_stats)
            conn_check = get_db(db_path)
            try:
                current_urls = {
                    r[0] for r in conn_check.execute(
                        "SELECT url FROM jobs"
                    ).fetchall() if r[0]
                }
            finally:
                conn_check.close()
            inserted_urls = {
                u for u in union
                if u not in existing_urls and u in current_urls
            }
            log.info(
                "User search: stored %d scraped jobs (%d new URLs)",
                len(union), len(inserted_urls),
            )
            if enrich and inserted_urls:
                _resolve_and_classify_new(
                    db_path, new_urls=inserted_urls, log=log
                )
        except Exception as exc:
            store_error = str(exc)
            log.exception("User search: dedupe/enrichment failed: %s", exc)

    claimed_new = set()
    users_out = []
    conn = get_db(db_path)
    try:
        for task in tasks:
            uid = task["user_id"]
            profile = task["profile"]
            run_id = task["run_id"]
            jobs, error = outcomes.get(uid, ([], "worker produced no result"))
            if store_error:
                error = error or store_error
            source_counts = Counter(
                str(j.get("source") or "Unknown") for j in jobs
            )
            user_urls = {
                str(j.get("url") or "").strip()
                for j in jobs if j.get("url")
            }
            new_for_user = sorted(
                u for u in user_urls if u in inserted_urls and u not in claimed_new
            )
            claimed_new.update(new_for_user)

            if error:
                _mark_run_error(conn, run_id, error)
                conn.commit()
                summary = {
                    "user_id": uid,
                    "email": profile.get("email", ""),
                    "keywords": task["keywords"],
                    "fetched": len(jobs),
                    "sources": dict(source_counts),
                    "new_jobs": len(new_for_user),
                    "matched": 0, "delivered": 0, "new_delivered": 0,
                    "removed": 0, "status": "error", "error": error,
                    "log": f"data/user_search_user_{uid}.log",
                }
            else:
                try:
                    dist = distribute_user_jobs(
                        conn, uid, profile, now=now_iso(),
                        new_urls=user_urls,
                    )
                    conn.execute(
                        """
                        UPDATE user_lookup_runs
                        SET finished_at=?, status='ok', lookups_json=?,
                            fetched=?, new_jobs=?, matched=?, delivered=?,
                            new_delivered=?, removed=?, error=NULL
                        WHERE id=?
                        """,
                        (
                            now_iso(),
                            json.dumps(dict(source_counts), ensure_ascii=False),
                            len(jobs), len(new_for_user),
                            dist["matched"], dist["delivered"],
                            dist["new_delivered"], dist["removed"], run_id,
                        ),
                    )
                    conn.commit()
                    status = "ok"
                except Exception as exc:
                    conn.rollback()
                    _mark_run_error(conn, run_id, exc)
                    conn.commit()
                    log.exception(
                        "User search: distribution failed for user %s: %s",
                        uid, exc,
                    )
                    status = "error"
                    error = str(exc)
                    dist = {
                        "matched": 0, "delivered": 0,
                        "new_delivered": 0, "removed": 0,
                    }
                summary = {
                    "user_id": uid,
                    "email": profile.get("email", ""),
                    "keywords": task["keywords"],
                    "fetched": len(jobs),
                    "sources": dict(source_counts),
                    "new_jobs": len(new_for_user),
                    "matched": dist["matched"],
                    "delivered": dist["delivered"],
                    "new_delivered": dist["new_delivered"],
                    "removed": dist["removed"],
                    "status": status,
                    "error": error,
                    "log": f"data/user_search_user_{uid}.log",
                }
            users_out.append(summary)
            log.info(
                "User search user %s: fetched=%d new=%d matched=%d "
                "new_delivered=%d status=%s sources=%s",
                uid, summary["fetched"], summary["new_jobs"],
                summary["matched"], summary["new_delivered"],
                summary["status"], summary["sources"],
            )
    finally:
        conn.close()

    elapsed = round(time.perf_counter() - started, 2)
    stats = {
        "checked_users": len(users_out),
        "new_jobs_stored": len(inserted_urls),
        "dedupe": dedupe_stats,
        "users": users_out,
        "elapsed_seconds": elapsed,
    }
    log.info(
        "User search done: users=%d stored=%d in %.2fs",
        len(users_out), len(inserted_urls), elapsed,
    )
    return stats


def main():
    parser = argparse.ArgumentParser(
        description="Per-user independent all-source scrape runner"
    )
    parser.add_argument("--db", default="./data/jobs.db")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--max-keywords", type=int, default=DEFAULT_MAX_KEYWORDS)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--user-id", type=int, default=None)
    parser.add_argument("--keywords", default=None,
                        help="Manual comma-separated keyword override")
    parser.add_argument("--keywords-file", default=None,
                        help="JSON list keyword override")
    parser.add_argument("--skip-verify", action="store_true")
    parser.add_argument("--skip-jobspy", action="store_true")
    parser.add_argument("--skip-kenya", action="store_true")
    parser.add_argument("--skip-enrich", action="store_true")
    parser.add_argument("--no-parallel", action="store_true",
                        help="Run user scrapes sequentially (workers=1)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--rotation", action="store_true",
                        help="Advance each profile's search-title rotation batch")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_ROTATION_BATCH_SIZE,
                        help="Titles per rotation batch (default 8)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print selected user keywords and exit")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    override = args.keywords
    if args.keywords_file:
        with open(args.keywords_file, "r", encoding="utf-8") as fh:
            override = json.load(fh)

    if args.dry_run:
        if args.rotation:
            plan = rotation_plan(
                args.db, batch_size=args.batch_size,
                user_ids=[args.user_id] if args.user_id is not None else None,
            )
            print("User search rotation dry-run:", json.dumps(plan, ensure_ascii=False))
            return
        conn = get_db(args.db)
        try:
            profiles = list_complete_profiles(conn)
        finally:
            conn.close()
        if args.user_id is not None:
            profiles = [p for p in profiles if p["user_id"] == args.user_id]
        print("User search dry-run:", json.dumps([
            {
                "user_id": p["user_id"], "email": p.get("email", ""),
                "keywords": _profile_keywords(p, args.max_keywords, override),
            }
            for p in profiles
        ], ensure_ascii=False))
        return

    if args.rotation:
        stats = run_rotation_batch(
            args.db,
            batch_size=args.batch_size,
            days=args.days,
            user_ids=[args.user_id] if args.user_id is not None else None,
            workers=1 if args.no_parallel else args.workers,
            timeout=args.timeout,
            skip_verify=args.skip_verify,
            skip_jobspy=args.skip_jobspy,
            skip_kenya=args.skip_kenya,
            enrich=not args.skip_enrich,
            log=lgr,
        )
        print("User search rotation:", json.dumps(stats, sort_keys=True, default=str))
        return

    stats = run_user_search(
        args.db,
        days=args.days,
        max_keywords=args.max_keywords,
        user_ids=[args.user_id] if args.user_id is not None else None,
        keywords_override=override,
        workers=1 if args.no_parallel else args.workers,
        timeout=args.timeout,
        skip_verify=args.skip_verify,
        skip_jobspy=args.skip_jobspy,
        skip_kenya=args.skip_kenya,
        enrich=not args.skip_enrich,
        log=lgr,
    )
    print("User search:", json.dumps(stats, sort_keys=True, default=str))


if __name__ == "__main__":
    main()
