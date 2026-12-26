import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import user_cron  # noqa: E402
from app import create_app  # noqa: E402
from app.db import get_db, init_db  # noqa: E402
from app.user_jobs import (  # noqa: E402
    distribute_user_jobs,
    list_complete_profiles,
    match_job_for_profile,
)

TEST_PROFILE = {
    "full_name": "Amina Wanjiku",
    "headline": "Software Engineer",
    "location": "Nairobi, Kenya",
    "desired_jobs": ["Software Engineer"],
    "job_levels": ["Mid level", "Senior"],
    "experiences": [
        {
            "job_title": "Software Engineer",
            "company": "Acme",
            "location": "Nairobi",
            "start_date": "2022-01",
            "end_date": "",
            "is_current": True,
            "description": "Built APIs.",
        }
    ],
    "skills": ["Python", "SQL"],
}


def _insert_job(conn, url, title, *, source="TestBoard", description="Build APIs",
                level_status="direct", direct_url="", date_posted="2026-12-25"):
    now = "2026-12-25T08:00:00Z"
    conn.execute(
        """INSERT INTO jobs
           (url, job_id, title, company, location, date_posted, source, description,
            first_seen, last_seen, direct_url, direct_url_status)
           VALUES (?, NULL, ?, 'Acme', 'Nairobi', ?, ?, ?, ?, ?, ?, ?)""",
        (url, title, date_posted, source, description, now, now,
         direct_url, level_status),
    )


def _seed_complete_user(conn, email="ada@example.com"):
    conn.execute(
        "INSERT INTO users (email, name, password_hash) VALUES (?, 'Ada', 'x')",
        (email,),
    )
    uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        """INSERT INTO user_profiles
           (user_id, full_name, location, desired_jobs, job_levels)
           VALUES (?, 'Ada', 'Nairobi, Kenya', ?, ?)""",
        (uid, json.dumps(TEST_PROFILE["desired_jobs"]),
         json.dumps(TEST_PROFILE["job_levels"])),
    )
    conn.execute(
        "INSERT INTO user_experiences (user_id, job_title, company, is_current) "
        "VALUES (?, 'Software Engineer', 'Acme', 1)",
        (uid,),
    )
    conn.execute(
        "INSERT INTO user_skills (user_id, name) VALUES (?, 'Python')", (uid,)
    )
    return uid


def test_match_job_for_profile_filters_roles_and_levels():
    profile = {
        "desired_jobs": ["Software Engineer", "Python Developer"],
        "job_levels": ["Mid level", "Senior"],
    }
    assert match_job_for_profile(
        {"title": "Senior Software Engineer"}, profile
    ) == "Software Engineer"
    assert match_job_for_profile(
        {"title": "Python Developer", "description": "Build APIs"}, profile
    ) == "Python Developer"
    assert match_job_for_profile(
        {"title": "Junior Software Engineer"}, profile
    ) is None
    assert match_job_for_profile(
        {"title": "Data Scientist"}, profile
    ) is None
    assert match_job_for_profile(
        {"title": "Software Engineer Intern"}, profile
    ) is None


def test_distribute_user_jobs_builds_scoped_feed_and_flags_new(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        uid = _seed_complete_user(conn)
        _insert_job(conn, "https://ex.test/old", "Senior Software Engineer")
        _insert_job(conn, "https://ex.test/mismatch", "Data Scientist")
        _insert_job(conn, "https://ex.test/junior", "Junior Software Engineer")
        _insert_job(conn, "https://ex.test/expired", "Senior Software Engineer",
                    level_status="expired")
        _insert_job(conn, "https://ex.test/unlinked-google",
                    "Senior Software Engineer", source="GoogleJobs",
                    level_status="unresolved")
        conn.commit()
        profile = list_complete_profiles(conn)[0]
        first = distribute_user_jobs(
            conn, uid, profile, now="2026-12-26T00:00:00Z"
        )
        assert first == {
            "matched": 1, "delivered": 1, "added": 1,
            "new_delivered": 0, "removed": 0,
        }
        rows = {
            r["url"]: r for r in conn.execute(
                "SELECT * FROM user_jobs WHERE user_id = ?", (uid,)
            ).fetchall()
        }
        assert set(rows) == {"https://ex.test/old"}
        assert rows["https://ex.test/old"]["matched_keyword"] == "Software Engineer"
        assert rows["https://ex.test/old"]["is_new"] == 0

        # Mark a successful run and add a newly matched job.
        conn.execute(
            "INSERT INTO user_lookup_runs "
            "(user_id, started_at, finished_at, status) "
            "VALUES (?, 't', 't', 'ok')",
            (uid,),
        )
        _insert_job(conn, "https://ex.test/new", "Senior Python Developer")
        conn.commit()
        second = distribute_user_jobs(
            conn, uid, profile, now="2026-12-26T01:00:00Z"
        )
        assert second["matched"] == 1  # Python Developer not in desired list
        assert second["new_delivered"] == 0
        # Add a newly matching role discovered after the prior run.
        _insert_job(conn, "https://ex.test/new-role", "Software Engineer")
        conn.commit()
        third = distribute_user_jobs(
            conn, uid, profile, now="2026-12-26T02:00:00Z"
        )
        assert third["matched"] == 2
        assert third["added"] == 1
        assert third["new_delivered"] == 1
        rows = {
            r["url"]: r for r in conn.execute(
                "SELECT * FROM user_jobs WHERE user_id = ?", (uid,)
            ).fetchall()
        }
        assert rows["https://ex.test/new-role"]["is_new"] == 1
        assert rows["https://ex.test/old"]["first_delivered_at"] == "2026-12-26T00:00:00Z"

        # Expiring the old job removes it from the feed on redistribution.
        conn.execute(
            "UPDATE jobs SET direct_url_status='expired' WHERE url='https://ex.test/old'"
        )
        conn.commit()
        fourth = distribute_user_jobs(
            conn, uid, profile, now="2026-12-26T03:00:00Z"
        )
        assert fourth["matched"] == 1
        assert fourth["removed"] == 1
        remaining = [
            r["url"] for r in conn.execute(
                "SELECT url FROM user_jobs WHERE user_id = ?", (uid,)
            ).fetchall()
        ]
        assert remaining == ["https://ex.test/new-role"]
    finally:
        conn.close()


def test_run_user_cron_looks_up_stores_and_distributes(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        uid = _seed_complete_user(conn)
        _insert_job(conn, "https://ex.test/existing", "Senior Software Engineer")
        conn.commit()
    finally:
        conn.close()

    new_url = "https://www.myjobmag.co.ke/job/senior-software-engineer-newco"
    search_calls = []

    def fake_search(query, **kwargs):
        search_calls.append(query)
        if query == "Software Engineer":
            return [
                {
                    "url": "https://ex.test/existing",
                    "title": "Senior Software Engineer",
                    "company": "Acme", "location": "Nairobi",
                    "date_posted": "2026-12-25", "source": "MyJobMag",
                    "description": "Existing", "job_id": "existing",
                },
                {
                    "url": new_url,
                    "title": "Senior Software Engineer",
                    "company": "NewCo", "location": "Nairobi",
                    "date_posted": "2026-12-25", "source": "MyJobMag",
                    "description": "Build APIs", "job_id": "newco-1",
                },
                {
                    "url": "https://www.myjobmag.co.ke/job/accountant",
                    "title": "Accountant", "company": "NewCo",
                    "location": "Nairobi", "date_posted": "2026-12-25",
                    "source": "MyJobMag", "description": "Accounts",
                    "job_id": "acc-1",
                },
                {
                    "url": "https://www.myjobmag.co.ke/job/lead-engineer",
                    "title": "Lead Software Engineer", "company": "NewCo",
                    "location": "Nairobi", "date_posted": "2026-12-25",
                    "source": "MyJobMag", "description": "Lead teams",
                    "job_id": "lead-1",
                },
            ]
        return []

    verified_calls = []

    def fake_verify(jobs, **kwargs):
        verified_calls.append([j["url"] for j in jobs])
        return jobs

    enrich_calls = []
    monkeypatch.setattr(user_cron, "search_myjobmag", fake_search)
    monkeypatch.setattr(user_cron, "verify_myjobmag_jobs", fake_verify)
    monkeypatch.setattr(
        user_cron, "lookup_brightermonday", lambda *a, **kw: []
    )
    monkeypatch.setattr(
        user_cron, "_resolve_and_classify_new",
        lambda db_path, new_urls=None, log=None:
            enrich_calls.append((db_path, set(new_urls or ()))) or {},
    )

    stats = user_cron.run_user_cron(db_path=db_path, enrich=True)
    assert stats["checked_users"] == 1
    assert stats["new_jobs_stored"] == 1
    user = stats["users"][0]
    assert user["user_id"] == uid
    assert user["status"] == "ok"
    assert user["new_jobs"] == 1
    assert user["matched"] == 2
    assert user["new_delivered"] == 1
    assert "Software Engineer" in search_calls
    assert verified_calls == [[new_url]]
    assert enrich_calls == [(db_path, {new_url})]
    assert user["lookups"]["Software Engineer"] == {
        "found": 4, "new_candidates": 1,
    }

    conn = get_db(db_path)
    try:
        job_row = conn.execute(
            "SELECT title, source FROM jobs WHERE url = ?", (new_url,)
        ).fetchone()
        assert job_row is not None and job_row["title"] == "Senior Software Engineer"
        feed = {
            r["url"]: dict(r) for r in conn.execute(
                "SELECT * FROM user_jobs WHERE user_id = ?", (uid,)
            ).fetchall()
        }
        assert set(feed) == {"https://ex.test/existing", new_url}
        assert feed[new_url]["is_new"] == 1
        assert feed[new_url]["matched_keyword"] == "Software Engineer"
        assert feed["https://ex.test/existing"]["is_new"] == 0
        run = conn.execute(
            "SELECT * FROM user_lookup_runs WHERE user_id = ? ORDER BY id DESC",
            (uid,),
        ).fetchone()
        assert run["status"] == "ok"
        assert run["new_jobs"] == 1
        assert run["matched"] == 2
        assert run["delivered"] == 2
        assert run["new_delivered"] == 1
        assert json.loads(run["keywords_json"]) == ["Software Engineer"]
        assert run["finished_at"]
    finally:
        conn.close()

    # Second run: the now-existing URL is skipped, no duplicate rows, and
    # previous new flags settle.
    stats2 = user_cron.run_user_cron(db_path=db_path, enrich=True)
    assert stats2["new_jobs_stored"] == 0
    assert stats2["users"][0]["matched"] == 2
    assert stats2["users"][0]["new_delivered"] == 0
    conn = get_db(db_path)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM user_jobs WHERE user_id = ?", (uid,)
        ).fetchone()[0] == 2
        assert conn.execute(
            "SELECT SUM(is_new) FROM user_jobs WHERE user_id = ?", (uid,)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM user_lookup_runs WHERE user_id = ?", (uid,)
        ).fetchone()[0] == 2
    finally:
        conn.close()


def _register_client(app, email="feed@example.com"):
    client = app.test_client()
    assert client.post(
        "/api/auth/register",
        json={"email": email, "password": "password123", "name": "Feed"},
    ).status_code == 201
    assert client.put("/api/profile", json=TEST_PROFILE).status_code == 200
    return client


def test_feed_api_scopes_to_user_after_cron_and_reports_runs(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    app = create_app(db_path=db_path, secret_key="feed-secret")
    app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=True)
    conn = get_db(db_path)
    try:
        _insert_job(conn, "https://ex.test/match", "Senior Software Engineer")
        _insert_job(conn, "https://ex.test/other", "Data Scientist")
        conn.commit()
    finally:
        conn.close()

    client = _register_client(app)
    # Before any distribution, fallback global active pool is shown (existing behavior).
    before = client.get("/api/jobs").get_json()
    assert {j["url"] for j in before} == {
        "https://ex.test/match", "https://ex.test/other",
    }
    assert all(j["feed_ready"] is False for j in before)

    stats = user_cron.run_user_cron(db_path=db_path, skip_lookup=True)
    assert stats["users"][0]["matched"] == 1
    feed = client.get("/api/jobs").get_json()
    assert [j["url"] for j in feed] == ["https://ex.test/match"]
    job = feed[0]
    assert job["feed_ready"] is True
    assert job["matched_keyword"] == "Software Engineer"
    assert job["delivered_at"]
    assert job["first_delivered_at"]
    assert job["is_new"] is False

    conn = get_db(db_path)
    try:
        _insert_job(conn, "https://ex.test/new-match", "Software Engineer")
        conn.commit()
    finally:
        conn.close()
    user_cron.run_user_cron(db_path=db_path, skip_lookup=True)
    feed = {j["url"]: j for j in client.get("/api/jobs").get_json()}
    assert set(feed) == {"https://ex.test/match", "https://ex.test/new-match"}
    assert feed["https://ex.test/new-match"]["is_new"] is True
    assert feed["https://ex.test/match"]["is_new"] is False

    sources = client.get("/api/sources").get_json()
    assert sources["summary"]["total_jobs"] == 2
    assert sum(s["count"] for s in sources["sources"]) == 2

    runs_resp = client.get("/api/feed/runs")
    assert runs_resp.status_code == 200
    payload = runs_resp.get_json()
    assert payload["feed_ready"] is True
    assert payload["feed_count"] == 2
    assert len(payload["runs"]) == 2
    latest = payload["runs"][0]
    assert latest["status"] == "ok"
    assert latest["matched"] == 2
    assert latest["new_delivered"] == 1
    assert latest["keywords"] == ["Software Engineer"]
    assert latest["levels"] == ["Mid level", "Senior"]
    assert client.get("/").status_code == 200


def test_user_cron_dry_run_does_not_write(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        _seed_complete_user(conn)
        _insert_job(conn, "https://ex.test/match", "Software Engineer")
        conn.commit()
    finally:
        conn.close()
    stats = user_cron.run_user_cron(db_path=db_path, dry_run=True)
    assert stats["dry_run"] is True
    assert stats["users"][0]["matched"] == 1
    conn = get_db(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM user_jobs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM user_lookup_runs").fetchone()[0] == 0
    finally:
        conn.close()

def test_user_cron_stores_brightermonday_lookup_and_flags_new(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        _seed_complete_user(conn)
        conn.commit()
    finally:
        conn.close()

    bm_new = "https://www.brightermonday.co.ke/listings/senior-software-engineer"
    bm_wrong_level = "https://www.brightermonday.co.ke/listings/junior-software-developer"

    monkeypatch.setattr(user_cron, "search_myjobmag", lambda *a, **kw: [])
    monkeypatch.setattr(
        user_cron, "lookup_brightermonday",
        lambda *a, **kw: [
            {"url": bm_new, "title": "Senior Software Engineer",
             "company": "Living Goods", "location": "Nairobi",
             "date_posted": "2026-12-25", "source": "BrighterMonday",
             "description": "Build APIs"},
            {"url": bm_wrong_level, "title": "Junior Software Developer",
             "company": "Other", "location": "Nairobi",
             "date_posted": "2026-12-25", "source": "BrighterMonday",
             "description": "Junior role"},
        ],
    )
    monkeypatch.setattr(
        user_cron, "_resolve_and_classify_new",
        lambda *a, **kw: {},
    )
    stats = user_cron.run_user_cron(db_path=db_path)
    assert stats["new_jobs_stored"] == 1
    user = stats["users"][0]
    assert user["lookups"]["BrighterMonday"] == {
        "found": 2, "new_candidates": 1,
    }
    assert user["matched"] == 1
    assert user["new_delivered"] == 1
    conn = get_db(db_path)
    try:
        urls = {r[0] for r in conn.execute("SELECT url FROM jobs")}
        assert bm_new in urls
        assert bm_wrong_level not in urls
        feed = conn.execute(
            "SELECT url, is_new, matched_keyword FROM user_jobs"
        ).fetchone()
        assert dict(feed) == {
            "url": bm_new, "is_new": 1,
            "matched_keyword": "Software Engineer",
        }
    finally:
        conn.close()

def test_online_lookup_uses_capped_desired_titles(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    titles = [f"Policy Role {i}" for i in range(25)]
    profile = {
        "user_id": 1,
        "email": "many@example.com",
        "desired_jobs": titles,
        "job_levels": ["Entry level", "Mid level"],
    }
    searches = []
    bm_searches = []
    bm_profile_desired = []
    monkeypatch.setattr(
        user_cron, "search_myjobmag",
        lambda query, **kw: searches.append(query) or [],
    )
    monkeypatch.setattr(
        user_cron, "lookup_brightermonday",
        lambda prof, **kw: (
            bm_searches.append(list(kw.get("search_keywords") or []))
            or bm_profile_desired.append(list(prof["desired_jobs"])) or []
        ),
    )
    user_cron._lookup_profiles(
        db_path, [profile], days_limit=30, max_pages=1, max_details=12,
        max_lookup_keywords=5,
    )
    expected = [titles[0], titles[6], titles[12], titles[18], titles[24]]
    assert searches == expected
    assert bm_searches == [expected]
    # Card filtering still uses the full desired-title list.
    assert bm_profile_desired == [titles]

    # Manual --keywords override replaces the online search terms while
    # leaving profile matching untouched.
    searches.clear()
    bm_searches.clear()
    user_cron._lookup_profiles(
        db_path, [profile], days_limit=30, max_pages=1, max_details=12,
        max_lookup_keywords=5,
        lookup_keywords=["Research Intern", "Policy Intern", "Research Intern"],
    )
    assert searches == ["Research Intern", "Policy Intern"]
    assert bm_searches == [["Research Intern", "Policy Intern"]]


def test_user_cron_auto_dedupes_after_store(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        uid = _seed_complete_user(conn)
        conn.commit()
    finally:
        conn.close()

    desc = (
        "Build reliable backend services, design APIs, maintain databases, write "
        "automated tests, review code and collaborate with product and design teams "
        "to deliver scalable software for customers across Kenya and the region."
    ) * 3

    def fake_search(query, **kwargs):
        if query == "Software Engineer":
            return [
                {
                    "url": "https://ex.test/new-a",
                    "title": "Senior Software Engineer",
                    "company": "NewCo", "location": "Nairobi",
                    "date_posted": "2026-12-25", "source": "MyJobMag",
                    "description": desc, "job_id": "new-a",
                },
                {
                    "url": "https://ex.test/new-b",
                    "title": "Senior Software Engineer",
                    "company": "NewCo", "location": "Nairobi",
                    "date_posted": "2026-12-25", "source": "MyJobMag",
                    "description": desc, "job_id": "new-b",
                },
            ]
        return []

    monkeypatch.setattr(user_cron, "search_myjobmag", fake_search)
    monkeypatch.setattr(
        user_cron, "verify_myjobmag_jobs", lambda jobs, **kw: jobs
    )
    monkeypatch.setattr(
        user_cron, "lookup_brightermonday", lambda *a, **kw: []
    )
    monkeypatch.setattr(
        user_cron, "_resolve_and_classify_new", lambda **kw: {}
    )

    stats = user_cron.run_user_cron(db_path=db_path, enrich=True)
    assert stats["dedupe"]["removed"] == 1
    conn = get_db(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM user_jobs WHERE user_id = ?", (uid,)
        ).fetchone()[0] == 1
    finally:
        conn.close()
