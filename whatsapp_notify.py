#!/usr/bin/env python3
"""Send WhatsApp alerts for newly delivered jobs that meet a user's criteria.

Runs after each job cron check (see ``notify_cron.sh`` and
``user_search.sh``). For every profile with a WhatsApp number it selects
active jobs added to that user's feed since notification alerts were turned on,
filters them by the profile's alert levels (default: Entry level + Internship),
honours the profile's alert frequency, and sends one readable text "card" per
job through the local Baileys WhatsApp service, ending with the Wueh! job detail
link.

Usage:
    python whatsapp_notify.py [--db ./data/jobs.db] [--dry-run]
                              [--user-id N] [--limit N] [--verbose]
    python whatsapp_notify.py --test-to +254793521690 ["--test-text ..."]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from app.application_method import application_method_label
from app.classification import classify_job_for_profile
from app.db import get_db, init_db_conn
from app.job_visibility import visible_jobs_sql
from app.profile import (
    ALERT_FREQUENCY_VALUES,
    DEFAULT_ALERT_FREQUENCY,
    DEFAULT_ALERT_JOB_TYPES,
    DEFAULT_ALERT_LEVELS,
)

lgr = logging.getLogger()

DEFAULT_WHATSAPP_API_URL = "http://127.0.0.1:3010/send"
DEFAULT_PUBLIC_BASE_URL = "https://wueh.top"
DEFAULT_SEND_TIMEOUT = 30
# Allow a scheduled frequency cron (e.g. top of the hour) to still be "due"
# when the previous send happened a few seconds/minutes after the boundary.
FREQUENCY_GRACE_SECONDS = 120

ALERT_FREQUENCY_SECONDS = {
    "on_post": 0,
    "hourly": 3600,
    "every_2h": 7200,
    "every_6h": 21600,
    "twice_daily": 43200,
    "daily": 86400,
}


class NotificationError(RuntimeError):
    pass


def _now_dt(value=None):
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        dt = value
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    parsed = _parse_dt(value)
    if parsed is None:
        raise ValueError("invalid datetime value")
    return parsed


def _parse_dt(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json_list(raw, default=None):
    if raw in (None, ""):
        return list(default or [])
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return list(default or [])
    if not isinstance(value, list):
        return list(default or [])
    return [str(item).strip() for item in value if str(item).strip()]


def _clean_snippet(value, limit=280):
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        return text[: max(1, limit - 1)].rstrip() + "…"
    return text


def build_job_message(job, *, job_level, job_type, base_url=None):
    """Build the text-readable job card sent over WhatsApp.

    Includes the same fields as a job card and ends with the Wueh! job detail
    page link.
    """
    base = str(base_url or os.environ.get("PUBLIC_BASE_URL") or DEFAULT_PUBLIC_BASE_URL).rstrip("/")
    title = str(job.get("title") or "Untitled role").strip()
    company = str(job.get("company") or "Unknown company").strip()
    location = str(job.get("location") or "Location not listed").strip()
    date_posted = str(job.get("date_posted") or "Not listed").strip()
    source = str(job.get("source") or "Unknown source").strip()
    method = str(job.get("application_method") or "unknown").strip() or "unknown"
    method_label = application_method_label(method)
    job_url = str(job.get("url") or "").strip()
    detail_url = f"{base}/job?url={quote(job_url, safe='')}"

    lines = [
        "New job match on Wueh!",
        "",
        f"*{title}*",
        f"Company: {company}",
        f"Location: {location}",
        f"Posted: {date_posted}",
        f"Level: {job_level}",
        f"Type: {job_type}",
        f"Source: {source}",
        f"Application: {method_label}",
    ]
    matched = str(job.get("matched_keyword") or "").strip()
    if matched:
        lines.append(f"Matched role: {matched}")
    snippet = _clean_snippet(job.get("description"))
    if snippet:
        lines.extend(["", snippet])
    lines.extend(["", f"View job details: {detail_url}"])
    return "\n".join(lines).strip()


def send_whatsapp_message(phone, text, *, api_url=None, token=None, timeout=DEFAULT_SEND_TIMEOUT):
    """POST one message to the local WhatsApp HTTP service."""
    url = (
        api_url
        or os.environ.get("WHATSAPP_API_URL")
        or DEFAULT_WHATSAPP_API_URL
    )
    token = (
        token
        if token is not None
        else os.environ.get("WHATSAPP_SEND_TOKEN", "")
    )
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.post(
            url,
            json={"to": phone, "text": text},
            headers=headers,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise NotificationError(f"WhatsApp service unreachable: {exc.__class__.__name__}") from exc
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code != 200 or not isinstance(payload, dict) or not payload.get("ok"):
        message = ""
        if isinstance(payload, dict):
            message = str(payload.get("error") or "")
        if not message:
            message = f"WhatsApp service returned HTTP {response.status_code}"
        raise NotificationError(message)
    return str(payload.get("id") or "")


def _record_notification(conn, user_id, job_url, phone, status, message_text,
                         attempted_at, *, message_id="", error="", sent_at=None):
    conn.execute(
        """
        INSERT INTO whatsapp_notifications
            (user_id, job_url, phone, status, provider_message_id, error,
             message_text, attempted_at, sent_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, job_url) DO UPDATE SET
            phone = excluded.phone,
            status = excluded.status,
            provider_message_id = excluded.provider_message_id,
            error = excluded.error,
            message_text = excluded.message_text,
            attempted_at = excluded.attempted_at,
            sent_at = excluded.sent_at
        """,
        (
            user_id,
            job_url,
            phone,
            status,
            message_id or None,
            error or None,
            message_text,
            attempted_at,
            sent_at,
        ),
    )


def _load_users(conn, user_id=None):
    sql = """
        SELECT u.id AS user_id, u.email, u.name,
               up.full_name, up.headline, up.location, up.summary, up.phone,
               up.desired_jobs, up.job_levels,
               up.whatsapp_phone, up.alert_frequency, up.alert_levels,
               up.alert_job_types, up.alerts_started_at
        FROM users u
        JOIN user_profiles up ON up.user_id = u.id
        WHERE TRIM(COALESCE(up.whatsapp_phone, '')) != ''
    """
    params = []
    if user_id is not None:
        sql += " AND u.id = ?"
        params.append(int(user_id))
    sql += " ORDER BY u.id ASC"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _candidate_jobs(conn, user_id, started_at):
    rows = conn.execute(
        f"""
        SELECT j.url, j.title, j.company, j.location, j.date_posted,
               j.source, j.description, j.direct_url, j.direct_url_status,
               j.application_method, j.application_method_confidence,
               j.application_method_evidence, j.application_method_fingerprint,
               j.application_method_checked_at, j.last_seen,
               uj.matched_keyword, uj.first_delivered_at,
               s.status
        FROM user_jobs uj
        JOIN jobs j ON j.url = uj.url
        LEFT JOIN job_status s
               ON s.url = j.url AND s.user_id = uj.user_id
        LEFT JOIN whatsapp_notifications wn
               ON wn.user_id = uj.user_id AND wn.job_url = uj.url
        WHERE uj.user_id = ?
          AND {visible_jobs_sql('j')}
          AND uj.first_delivered_at >= ?
          AND COALESCE(s.status, '') NOT IN ('applied', 'ignored')
          AND (wn.id IS NULL OR wn.status != 'sent')
        ORDER BY j.date_posted DESC, uj.first_delivered_at DESC, j.url ASC
        """,
        (user_id, started_at),
    ).fetchall()
    return [dict(row) for row in rows]


def run_notifications(db_path="./data/jobs.db", *, now=None, send_func=None,
                      dry_run=False, user_id=None, limit=None, log=None,
                      frequency_filter=None):
    """Send due WhatsApp alerts; returns stats plus ``messages`` on dry-run.

    ``frequency_filter`` limits processing to users whose profile
    ``alert_frequency`` equals that value (used by the frequency-specific cron
    entries). Without a filter all users are evaluated against their own
    profile frequency, which is still the source of truth.
    """
    log = log or lgr
    if frequency_filter:
        frequency_filter = str(frequency_filter).strip().lower()
        if frequency_filter not in ALERT_FREQUENCY_VALUES:
            raise ValueError(f"unknown alert frequency: {frequency_filter}")
    now_dt = _now_dt(now)
    now_iso = _iso(now_dt)
    send_func = send_func or (lambda phone, text: send_whatsapp_message(phone, text))
    stats = {
        "users_with_phone": 0,
        "users_checked": 0,
        "skipped_frequency": 0,
        "eligible": 0,
        "sent": 0,
        "failed": 0,
        "messages": [],
    }
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        users = _load_users(conn, user_id=user_id)
        stats["users_with_phone"] = len(users)
        for user in users:
            uid = int(user["user_id"])
            phone = str(user.get("whatsapp_phone") or "").strip()
            if not phone:
                continue
            freq = str(user.get("alert_frequency") or DEFAULT_ALERT_FREQUENCY).strip().lower()
            if freq not in ALERT_FREQUENCY_VALUES:
                freq = DEFAULT_ALERT_FREQUENCY
            if frequency_filter and freq != frequency_filter:
                continue
            stats["users_checked"] += 1

            started_at = user.get("alerts_started_at")
            started_dt = _parse_dt(started_at)
            if not started_dt:
                # First activation baseline: do not spam pre-existing feed jobs.
                conn.execute(
                    "UPDATE user_profiles SET alerts_started_at = ? WHERE user_id = ?",
                    (now_iso, uid),
                )
                conn.commit()
                log.info("User %s: initialized WhatsApp alert baseline at %s", uid, now_iso)
                continue

            interval = ALERT_FREQUENCY_SECONDS.get(freq, 0)
            last_row = conn.execute(
                "SELECT MAX(sent_at) AS last_sent FROM whatsapp_notifications "
                "WHERE user_id = ? AND status = 'sent'",
                (uid,),
            ).fetchone()
            last_sent_dt = _parse_dt(last_row["last_sent"] if last_row else None)
            if interval > 0 and last_sent_dt is not None:
                elapsed = (now_dt - last_sent_dt).total_seconds()
                if elapsed + FREQUENCY_GRACE_SECONDS < interval:
                    stats["skipped_frequency"] += 1
                    log.info(
                        "User %s: frequency %s not due (elapsed %ds < %ds)",
                        uid, freq, int(elapsed), interval,
                    )
                    continue

            alert_levels = _load_json_list(
                user.get("alert_levels"), default=DEFAULT_ALERT_LEVELS
            )
            if not alert_levels:
                log.info("User %s: no alert levels selected; skipping", uid)
                continue
            alert_set = {level.strip().lower() for level in alert_levels}
            alert_job_types = _load_json_list(
                user.get("alert_job_types"), default=DEFAULT_ALERT_JOB_TYPES
            )
            if not alert_job_types:
                log.info("User %s: no alert job types selected; skipping", uid)
                continue
            alert_type_set = {t.strip().lower() for t in alert_job_types}
            profile = {
                "desired_jobs": _load_json_list(user.get("desired_jobs")),
                "job_levels": _load_json_list(user.get("job_levels")),
            }

            candidates = _candidate_jobs(conn, uid, str(started_at))
            for job in candidates:
                first_dt = _parse_dt(job.get("first_delivered_at"))
                if first_dt is None or first_dt < started_dt:
                    continue
                job_level, job_type = classify_job_for_profile(job, profile)
                if str(job_level or "").strip().lower() not in alert_set:
                    continue
                if str(job_type or "").strip().lower() not in alert_type_set:
                    continue
                if limit is not None and stats["sent"] + stats["failed"] >= int(limit):
                    break
                message = build_job_message(
                    job, job_level=job_level, job_type=job_type
                )
                stats["eligible"] += 1
                if dry_run:
                    stats["messages"].append({
                        "user_id": uid,
                        "phone": phone,
                        "job_url": job["url"],
                        "text": message,
                    })
                    log.info(
                        "DRY-RUN user %s -> %s: %s",
                        uid, phone, job.get("title"),
                    )
                    continue
                try:
                    message_id = send_func(phone, message)
                except Exception as exc:
                    error = str(exc)[:500]
                    _record_notification(
                        conn, uid, job["url"], phone, "failed", message,
                        now_iso, error=error,
                    )
                    conn.commit()
                    stats["failed"] += 1
                    log.warning(
                        "WhatsApp alert failed user %s job %s: %s",
                        uid, job["url"], error,
                    )
                else:
                    _record_notification(
                        conn, uid, job["url"], phone, "sent", message,
                        now_iso, message_id=message_id, sent_at=now_iso,
                    )
                    conn.commit()
                    stats["sent"] += 1
                    log.info(
                        "WhatsApp alert sent user %s -> %s: %s",
                        uid, phone, job.get("title"),
                    )
        return stats
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Send WhatsApp job alerts")
    parser.add_argument("--db", default="./data/jobs.db")
    parser.add_argument("--user-id", type=int, default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--frequency", default=None,
        choices=sorted(ALERT_FREQUENCY_VALUES),
        help="Only process users whose profile alert_frequency matches",
    )
    parser.add_argument("--test-to", default=None,
                        help="Send one test message to this number and exit")
    parser.add_argument("--test-text", default=(
        "Wueh! WhatsApp job alerts are connected. "
        "You will receive new job matches here."
    ))
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    if args.test_to:
        try:
            message_id = send_whatsapp_message(args.test_to, args.test_text)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            raise SystemExit(1)
        print(json.dumps({
            "ok": True, "to": args.test_to, "id": message_id,
        }))
        return
    stats = run_notifications(
        args.db,
        dry_run=args.dry_run,
        user_id=args.user_id,
        limit=args.limit,
        frequency_filter=args.frequency,
        log=lgr,
    )
    print("WhatsApp alerts:", json.dumps(stats, sort_keys=True, ensure_ascii=False))


if __name__ == "__main__":
    main()
