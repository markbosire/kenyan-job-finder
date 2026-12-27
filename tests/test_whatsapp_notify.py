import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import whatsapp_notify as wn  # noqa: E402
from app.db import get_db, init_db_conn  # noqa: E402


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_db(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    conn = get_db(db_path)
    init_db_conn(conn)
    conn.execute(
        "INSERT INTO users (email, name, password_hash) VALUES (?, 'Grace', 'x')",
        ("grace@example.com",),
    )
    uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.commit()
    conn.close()
    return db_path, uid


TEST_ALERT_JOB_TYPES = [
    "Administrative & Office Support",
    "Records & Information Management",
    "International Relations",
    "Research & Policy",
    "Programme Management",
    "Monitoring & Evaluation",
    "ESG & Sustainability",
    "Climate & Environment",
    "Governance & Compliance",
    "Development & Trade",
]


def _add_profile(conn, uid, *, phone="+254793521690", frequency="on_post",
                 levels=None, started="2026-12-27T00:00:00Z",
                 desired=None, job_types=None):
    levels = ["Entry level", "Internship"] if levels is None else levels
    desired = ["Administrative Assistant", "Office Assistant", "Intern"] if desired is None else desired
    if job_types is None:
        job_types = TEST_ALERT_JOB_TYPES
    conn.execute(
        """
        INSERT INTO user_profiles
            (user_id, full_name, desired_jobs, job_levels, whatsapp_phone,
             alert_frequency, alert_levels, alert_job_types, alerts_started_at)
        VALUES (?, 'Grace Mumbua Mutua', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            uid,
            json.dumps(desired),
            json.dumps(["Internship", "Entry level", "Mid level"]),
            phone,
            frequency,
            json.dumps(levels),
            json.dumps(job_types),
            started,
        ),
    )


def _add_job(conn, url, title, *, company="Acme Kenya", location="Nairobi",
             date_posted="2026-12-27", source="BrighterMonday",
             description="Manage office operations and records.", first_delivered="2026-12-27T00:30:00Z",
             uid=None, status=None, direct_url_status=None, application_method=None):
    conn.execute(
        """
        INSERT INTO jobs
            (url, title, company, location, date_posted, source, description,
             first_seen, last_seen, direct_url_status, application_method)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            url, title, company, location, date_posted, source, description,
            "2026-12-27T00:00:00Z", "2026-12-27T01:00:00Z", direct_url_status,
            application_method,
        ),
    )
    if uid is not None:
        conn.execute(
            """
            INSERT INTO user_jobs (user_id, url, matched_keyword, first_delivered_at, delivered_at, is_new)
            VALUES (?, ?, ?, ?, ?, 1)
            """,
            (uid, url, title, first_delivered, first_delivered),
        )
    if uid is not None and status:
        conn.execute(
            "INSERT INTO job_status (user_id, url, status, updated_at) VALUES (?, ?, ?, ?)",
            (uid, url, status, "2026-12-27T00:40:00Z"),
        )


def test_whatsapp_notifier_criteria_defaults_dedupe_and_message(tmp_path):
    db_path, uid = _make_db(tmp_path)
    conn = get_db(db_path)
    try:
        _add_profile(conn, uid)
        _add_job(conn, "https://ex.test/intern", "Office Assistant Intern",
                 description="Support office admin and records. " + "detail " * 80,
                 first_delivered="2026-12-27T00:25:00Z", uid=uid, status=None,
                 application_method="email")
        _add_job(conn, "https://ex.test/entry", "Data Entry Clerk",
                 first_delivered="2026-12-27T00:20:00Z", uid=uid)
        # Mid-level does not match the default Entry level + Internship alert levels.
        _add_job(conn, "https://ex.test/mid", "Office Administrator",
                 description="Lead office administration and facilities.",
                 first_delivered="2026-12-27T00:30:00Z", uid=uid)
        # Already applied, old feed item, expired item: excluded.
        _add_job(conn, "https://ex.test/applied", "Administrative Assistant",
                 first_delivered="2026-12-27T00:35:00Z", uid=uid, status="applied")
        _add_job(conn, "https://ex.test/old", "Office Assistant",
                 first_delivered="2026-12-26T23:00:00Z", uid=uid)
        _add_job(conn, "https://ex.test/expired", "Office Assistant",
                 first_delivered="2026-12-27T00:36:00Z", uid=uid,
                 direct_url_status="expired")
        # No phone number -> no notification.
        conn.execute(
            "INSERT INTO users (email, name, password_hash) VALUES ('no-phone@example.com', 'No Phone', 'x')"
        )
        uid2 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        _add_profile(conn, uid2, phone="")
        _add_job(conn, "https://ex.test/nophone", "Office Assistant",
                 first_delivered="2026-12-27T00:37:00Z", uid=uid2)
        conn.commit()
    finally:
        conn.close()

    now = datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc)
    sent = []

    def fake_send(phone, text):
        sent.append((phone, text))
        return f"msg-{len(sent)}"

    stats = wn.run_notifications(db_path, now=now, send_func=fake_send)
    assert stats["sent"] == 2, stats
    assert stats["failed"] == 0
    assert stats["eligible"] == 2
    assert [phone for phone, _ in sent] == ["+254793521690", "+254793521690"]
    assert [text.splitlines()[2] for _, text in sent] == [
        "*Office Assistant Intern*", "*Data Entry Clerk*",
    ]
    msg = sent[0][1]
    expected_link = "https://wueh.top/job?url=" + wn.quote("https://ex.test/intern", safe="")
    assert msg.splitlines()[-1] == f"View job details: {expected_link}"
    assert "Company: Acme Kenya" in msg
    assert "Location: Nairobi" in msg
    assert "Posted: 2026-12-27" in msg
    assert "Level: Internship" in msg
    assert "Type: Administrative & Office Support" in msg
    assert "Source: BrighterMonday" in msg
    assert "Application: Email CV" in msg

    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT user_id, job_url, status, provider_message_id FROM whatsapp_notifications ORDER BY job_url"
    ).fetchall()
    conn.close()
    assert rows == [
        (uid, "https://ex.test/entry", "sent", "msg-2"),
        (uid, "https://ex.test/intern", "sent", "msg-1"),
    ]

    # Second check does not resend; notifier dedupes by (user, job).
    sent.clear()
    stats2 = wn.run_notifications(db_path, now=now, send_func=fake_send)
    assert stats2["sent"] == 0 and sent == []

    # Dry-run previews eligible messages without sending/marking.
    conn = get_db(db_path)
    try:
        _add_job(conn, "https://ex.test/preview", "Data Entry Clerk",
                 first_delivered="2026-12-27T00:40:00Z", uid=uid)
        conn.commit()
    finally:
        conn.close()
    dry = wn.run_notifications(db_path, now=now, dry_run=True)
    assert dry["sent"] == 0
    assert len(dry["messages"]) == 1
    assert (
        "https://wueh.top/job?url=" + wn.quote("https://ex.test/preview", safe="")
    ) in dry["messages"][0]["text"]


def test_whatsapp_frequency_and_failure_retry(tmp_path):
    db_path, uid = _make_db(tmp_path)
    conn = get_db(db_path)
    try:
        _add_profile(conn, uid, frequency="hourly")
        _add_job(conn, "https://ex.test/one", "Data Entry Clerk",
                 first_delivered="2026-12-27T00:05:00Z", uid=uid)
        conn.commit()
    finally:
        conn.close()

    calls = []

    def ok_send(phone, text):
        calls.append(phone)
        return "id"

    t1 = datetime(2026, 12, 27, 0, 30, tzinfo=timezone.utc)
    first = wn.run_notifications(db_path, now=t1, send_func=ok_send)
    assert first["sent"] == 1 and len(calls) == 1

    conn = get_db(db_path)
    try:
        _add_job(conn, "https://ex.test/two", "Data Entry Clerk",
                 first_delivered="2026-12-27T00:40:00Z", uid=uid)
        conn.commit()
    finally:
        conn.close()

    t2 = datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc)  # only 30m after first
    skipped = wn.run_notifications(db_path, now=t2, send_func=ok_send)
    assert skipped["sent"] == 0
    assert skipped["skipped_frequency"] == 1
    assert len(calls) == 1

    # At >1h, pending job is sent; a failed send is retried next run.
    t3 = datetime(2026, 12, 27, 1, 31, tzinfo=timezone.utc)
    def bad_send(phone, text):
        raise wn.NotificationError("WhatsApp sender is not connected")
    failed = wn.run_notifications(db_path, now=t3, send_func=bad_send)
    assert failed["failed"] == 1
    assert failed["sent"] == 0
    conn = sqlite3.connect(db_path)
    assert conn.execute(
        "SELECT status, error FROM whatsapp_notifications WHERE job_url = 'https://ex.test/two'"
    ).fetchone() == ("failed", "WhatsApp sender is not connected")
    conn.close()

    t4 = datetime(2026, 12, 27, 1, 35, tzinfo=timezone.utc)
    retried = wn.run_notifications(db_path, now=t4, send_func=ok_send)
    assert retried["sent"] == 1
    assert len(calls) == 2


def test_whatsapp_train_defaults_baseline_when_started_at_missing(tmp_path):
    db_path, uid = _make_db(tmp_path)
    conn = get_db(db_path)
    try:
        _add_profile(conn, uid, started=None)
        _add_job(conn, "https://ex.test/old-backlog", "Data Entry Clerk",
                 first_delivered="2026-12-26T00:00:00Z", uid=uid)
        conn.commit()
    finally:
        conn.close()
    now = datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc)
    calls = []
    stats = wn.run_notifications(db_path, now=now, send_func=lambda p, t: calls.append(p) or "id")
    assert stats["sent"] == 0 and calls == []
    conn = sqlite3.connect(db_path)
    started = conn.execute(
        "SELECT alerts_started_at FROM user_profiles WHERE user_id = ?", (uid,)
    ).fetchone()[0]
    conn.close()
    assert started == "2026-12-27T02:00:00Z"


def test_send_whatsapp_message_posts_to_local_service(monkeypatch):
    calls = []

    class Resp:
        status_code = 200
        def json(self):
            return {"ok": True, "id": "MSG123"}

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return Resp()

    monkeypatch.setattr(wn.requests, "post", fake_post)
    monkeypatch.setenv("WHATSAPP_SEND_TOKEN", "secret-token")
    mid = wn.send_whatsapp_message("+254793521690", "hello", api_url="http://127.0.0.1:3010/send")
    assert mid == "MSG123"
    assert calls == [{
        "url": "http://127.0.0.1:3010/send",
        "json": {"to": "+254793521690", "text": "hello"},
        "headers": {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": "Bearer secret-token",
        },
        "timeout": wn.DEFAULT_SEND_TIMEOUT,
    }]

    class BadResp:
        status_code = 503
        def json(self):
            return {"ok": False, "error": "WhatsApp sender is not connected"}

    monkeypatch.setattr(wn.requests, "post", lambda *a, **kw: BadResp())
    try:
        wn.send_whatsapp_message("+254793521690", "hello")
        assert False, "expected NotificationError"
    except wn.NotificationError as exc:
        assert "not connected" in str(exc)


def test_whatsapp_frequency_filter_only_processes_matching_users(tmp_path):
    db_path, uid1 = _make_db(tmp_path)
    conn = get_db(db_path)
    try:
        _add_profile(conn, uid1, phone="+254700000001", frequency="hourly")
        _add_job(conn, "https://ex.test/hourly", "Data Entry Clerk",
                 first_delivered="2026-12-27T00:10:00Z", uid=uid1)
        conn.execute(
            "INSERT INTO users (email, name, password_hash) VALUES ('daily@example.com', 'Daily', 'x')"
        )
        uid2 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        _add_profile(conn, uid2, phone="+254700000002", frequency="daily")
        _add_job(conn, "https://ex.test/daily", "Data Entry Clerk",
                 first_delivered="2026-12-27T00:10:00Z", uid=uid2)
        conn.commit()
    finally:
        conn.close()

    sent = []
    now = datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc)
    stats = wn.run_notifications(
        db_path, now=now,
        send_func=lambda phone, text: sent.append(phone) or "id",
        frequency_filter="hourly",
    )
    assert stats["users_checked"] == 1
    assert stats["sent"] == 1
    assert sent == ["+254700000001"]

    stats2 = wn.run_notifications(
        db_path, now=now,
        send_func=lambda phone, text: sent.append(phone) or "id",
        frequency_filter="daily",
    )
    assert stats2["users_checked"] == 1
    assert stats2["sent"] == 1
    assert sent == ["+254700000001", "+254700000002"]


def test_whatsapp_frequency_grace_allows_schedule_boundary(tmp_path):
    db_path, uid = _make_db(tmp_path)
    conn = get_db(db_path)
    try:
        _add_profile(conn, uid, frequency="hourly")
        _add_job(conn, "https://ex.test/one", "Data Entry Clerk",
                 first_delivered="2026-12-27T00:05:00Z", uid=uid)
        conn.commit()
    finally:
        conn.close()
    sent = []
    t1 = datetime(2026, 12, 27, 1, 0, 5, tzinfo=timezone.utc)
    first = wn.run_notifications(
        db_path, now=t1, send_func=lambda p, t: sent.append("one") or "id1"
    )
    assert first["sent"] == 1
    conn = get_db(db_path)
    try:
        _add_job(conn, "https://ex.test/two", "Data Entry Clerk",
                 first_delivered="2026-12-27T01:30:00Z", uid=uid)
        conn.commit()
    finally:
        conn.close()
    # Next hourly slot is 02:00:00, only 3595s after 01:00:05 — grace makes it due.
    t2 = datetime(2026, 12, 27, 2, 0, 0, tzinfo=timezone.utc)
    second = wn.run_notifications(
        db_path, now=t2, send_func=lambda p, t: sent.append("two") or "id2"
    )
    assert second["sent"] == 1
    assert sent == ["one", "two"]


def test_whatsapp_notifies_only_selected_job_types(tmp_path):
    db_path, uid = _make_db(tmp_path)
    conn = get_db(db_path)
    try:
        _add_profile(
            conn, uid,
            levels=["Entry level", "Internship", "Mid level"],
            job_types=["Research & Policy", "International Relations",
                       "ESG & Sustainability", "Climate & Environment"],
            desired=["Policy Research Assistant", "Programme Officer", "ESG Analyst",
                     "Administrative Assistant", "Research Assistant"],
        )
        _add_job(conn, "https://ex.test/policy", "Policy Research Assistant",
                 description="Policy research and analysis role.",
                 first_delivered="2026-12-27T00:10:00Z", uid=uid)
        _add_job(conn, "https://ex.test/programme", "Programme Officer",
                 description="Coordinate programme activities.",
                 first_delivered="2026-12-27T00:11:00Z", uid=uid)
        _add_job(conn, "https://ex.test/esg", "ESG Analyst",
                 description="Sustainability reporting and ESG analysis.",
                 first_delivered="2026-12-27T00:12:00Z", uid=uid)
        _add_job(conn, "https://ex.test/admin", "Administrative Assistant",
                 description="Provide administrative support and manage files.",
                 first_delivered="2026-12-27T00:13:00Z", uid=uid)
        conn.commit()
    finally:
        conn.close()

    sent = []
    now = datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc)
    stats = wn.run_notifications(
        db_path, now=now,
        send_func=lambda phone, text: sent.append(text) or "id",
    )
    assert stats["sent"] == 2
    titles = [text.splitlines()[2].strip("*") for text in sent]
    assert titles == ["ESG Analyst", "Policy Research Assistant"]

    # Empty job-type selection suppresses alerts for that user.
    conn = get_db(db_path)
    try:
        conn.execute(
            "UPDATE user_profiles SET alert_job_types='[]' WHERE user_id=?", (uid,)
        )
        _add_job(conn, "https://ex.test/other", "Research Assistant",
                 first_delivered="2026-12-27T00:14:00Z", uid=uid)
        conn.commit()
    finally:
        conn.close()
    suppressed = wn.run_notifications(
        db_path, now=datetime(2026, 12, 27, 1, 5, tzinfo=timezone.utc),
        send_func=lambda phone, text: sent.append(text) or "id",
    )
    assert suppressed["sent"] == 0
    assert len(sent) == 2
