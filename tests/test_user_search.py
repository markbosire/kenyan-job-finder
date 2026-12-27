import json
import sqlite3
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import user_search  # noqa: E402
from app.db import get_db, init_db  # noqa: E402
from app.user_jobs import list_complete_profiles  # noqa: E402


def _insert_job(conn, url, title, source="TestBoard"):
    now = "2026-12-27T00:00:00Z"
    conn.execute(
        """INSERT INTO jobs
           (url, title, company, location, date_posted, source, description,
            first_seen, last_seen, direct_url_status)
           VALUES (?, ?, 'Acme', 'Nairobi', '2026-12-26', ?, 'desc', ?, ?, NULL)""",
        (url, title, source, now, now),
    )


def _seed_user(conn, email, desired_jobs, levels):
    conn.execute(
        "INSERT INTO users (email, name, password_hash) VALUES (?, 'Test', 'x')",
        (email,),
    )
    uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        """INSERT INTO user_profiles
           (user_id, full_name, location, desired_jobs, job_levels)
           VALUES (?, 'Test User', 'Nairobi, Kenya', ?, ?)""",
        (uid, json.dumps(desired_jobs), json.dumps(levels)),
    )
    conn.execute(
        "INSERT INTO user_experiences (user_id, job_title, company, is_current) "
        "VALUES (?, 'Researcher', 'Org', 1)",
        (uid,),
    )
    conn.execute(
        "INSERT INTO user_skills (user_id, name) VALUES (?, 'Research')", (uid,)
    )
    return uid


def test_user_search_parallel_scrapes_isolated_keywords_and_distributes(
    tmp_path, monkeypatch
):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        policy_id = _seed_user(
            conn, "grace@example.com",
            ["Research Assistant", "Policy Analyst", "Programme Officer",
             "ESG Analyst", "Communications Officer"],
            ["Entry level", "Mid level"],
        )
        tech_id = _seed_user(
            conn, "mark@example.com",
            ["Software Engineer", "Backend Developer", "Python Developer"],
            ["Mid level", "Senior"],
        )
        _insert_job(conn, "https://ex.test/existing-policy",
                    "Policy Analyst", source="BrighterMonday")
        conn.commit()
    finally:
        conn.close()

    barrier = threading.Barrier(2)
    calls = {}
    calls_lock = threading.Lock()

    def fake_worker(user_id, keywords, days, db_path, log_dir,
                    skip_verify, skip_jobspy, skip_kenya, timeout):
        # Both users must actually be scraping at the same time.
        barrier.wait(timeout=5)
        with calls_lock:
            calls[user_id] = {
                "keywords": list(keywords),
                "thread": threading.current_thread().name,
            }
        if user_id == policy_id:
            return [
                {"url": "https://ex.test/new-policy",
                 "title": "Research Assistant", "company": "KIPPRA",
                 "source": "Fuzu", "description": "Research role"},
                {"url": "https://ex.test/shared",
                 "title": "Programme Officer", "company": "UN",
                 "source": "Jobiglo", "description": "Programme role"},
            ], ""
        return [
            {"url": "https://ex.test/new-tech",
             "title": "Backend Engineer", "company": "Acme",
             "source": "BrighterMonday", "description": "APIs"},
            {"url": "https://ex.test/shared",
             "title": "Programme Officer", "company": "UN",
             "source": "Jobiglo", "description": "Programme role"},
        ], ""

    enrich_calls = []
    monkeypatch.setattr(user_search, "_run_scrape_worker", fake_worker)
    monkeypatch.setattr(
        user_search, "_resolve_and_classify_new",
        lambda db_path, new_urls=None, log=None:
            enrich_calls.append(set(new_urls or ())) or {},
    )
    stats = user_search.run_user_search(
        db_path, days=30, max_keywords=5, workers=2, enrich=True,
    )
    assert stats["checked_users"] == 2
    assert stats["new_jobs_stored"] == 3
    assert set(calls) == {policy_id, tech_id}
    # Each user's scrape uses only its own profile keywords (spread selection).
    assert set(calls[policy_id]["keywords"]) <= {
        "Research Assistant", "Policy Analyst", "Programme Officer",
        "ESG Analyst", "Communications Officer",
    }
    assert set(calls[tech_id]["keywords"]) <= {
        "Software Engineer", "Backend Developer", "Python Developer",
    }
    assert not set(calls[policy_id]["keywords"]) & set(calls[tech_id]["keywords"])
    assert calls[policy_id]["thread"] != calls[tech_id]["thread"]
    assert enrich_calls == [{
        "https://ex.test/new-policy",
        "https://ex.test/shared",
        "https://ex.test/new-tech",
    }]

    conn = get_db(db_path)
    try:
        urls = {r[0] for r in conn.execute("SELECT url FROM jobs").fetchall()}
        assert urls == {
            "https://ex.test/existing-policy",
            "https://ex.test/new-policy",
            "https://ex.test/new-tech",
            "https://ex.test/shared",
        }
        runs = {
            r["user_id"]: dict(r) for r in conn.execute(
                "SELECT * FROM user_lookup_runs"
            ).fetchall()
        }
        assert set(runs) == {policy_id, tech_id}
        assert runs[policy_id]["status"] == "ok"
        assert runs[tech_id]["status"] == "ok"
        assert runs[policy_id]["fetched"] == 2
        assert runs[tech_id]["fetched"] == 2
        assert runs[policy_id]["new_jobs"] == 2  # shared attributed to policy
        assert runs[tech_id]["new_jobs"] == 1
        assert json.loads(runs[policy_id]["lookups_json"]) == {
            "Fuzu": 1, "Jobiglo": 1,
        }
        assert json.loads(runs[tech_id]["lookups_json"]) == {
            "BrighterMonday": 1, "Jobiglo": 1,
        }
        assert runs[policy_id]["matched"] == 3
        assert runs[tech_id]["matched"] == 1

        policy_feed = {
            r["url"]: dict(r) for r in conn.execute(
                "SELECT * FROM user_jobs WHERE user_id = ?", (policy_id,)
            ).fetchall()
        }
        tech_feed = {
            r["url"]: dict(r) for r in conn.execute(
                "SELECT * FROM user_jobs WHERE user_id = ?", (tech_id,)
            ).fetchall()
        }
        assert set(policy_feed) == {
            "https://ex.test/existing-policy", "https://ex.test/new-policy",
            "https://ex.test/shared",
        }
        assert policy_feed["https://ex.test/new-policy"]["is_new"] == 1
        assert policy_feed["https://ex.test/shared"]["is_new"] == 1
        assert policy_feed["https://ex.test/existing-policy"]["is_new"] == 0
        assert set(tech_feed) == {"https://ex.test/new-tech"}
        assert tech_feed["https://ex.test/new-tech"]["is_new"] == 1
    finally:
        conn.close()


def test_user_search_records_worker_error_without_crashing_other_user(
    tmp_path, monkeypatch
):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        uid1 = _seed_user(conn, "a@example.com", ["Research Assistant"],
                          ["Entry level"])
        uid2 = _seed_user(conn, "b@example.com", ["Software Engineer"],
                          ["Mid level"])
        conn.commit()
    finally:
        conn.close()

    def fake_worker(user_id, keywords, days, db_path, log_dir,
                    skip_verify, skip_jobspy, skip_kenya, timeout):
        if user_id == uid1:
            return [], "scraper exited 1"
        return [
            {"url": "https://ex.test/ok", "title": "Software Engineer",
             "company": "Acme", "source": "Work.ke", "description": "APIs"}
        ], ""

    monkeypatch.setattr(user_search, "_run_scrape_worker", fake_worker)
    monkeypatch.setattr(user_search, "_resolve_and_classify_new", lambda **kw: {})
    stats = user_search.run_user_search(
        db_path, max_keywords=3, workers=2, enrich=False,
    )
    by_user = {u["user_id"]: u for u in stats["users"]}
    assert by_user[uid1]["status"] == "error"
    assert "exited 1" in by_user[uid1]["error"]
    assert by_user[uid2]["status"] == "ok"
    assert by_user[uid2]["matched"] == 1
    conn = get_db(db_path)
    try:
        r1 = conn.execute(
            "SELECT status, error FROM user_lookup_runs WHERE user_id = ?",
            (uid1,),
        ).fetchone()
        assert r1["status"] == "error"
        assert "exited 1" in r1["error"]
        assert conn.execute(
            "SELECT COUNT(*) FROM user_jobs WHERE user_id = ?", (uid2,)
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_user_search_auto_dedupes_after_storing(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        uid = _seed_user(
            conn, "dedupe@example.com", ["Research Assistant"],
            ["Entry level", "Mid level"],
        )
        conn.commit()
    finally:
        conn.close()

    desc = (
        "We are seeking a Research Assistant to support field surveys, clean and "
        "analyse quantitative data, conduct literature reviews, prepare reports and "
        "coordinate with partner organisations and community teams across Kenya."
    ) * 3

    def fake_worker(user_id, keywords, days, db_path, log_dir,
                    skip_verify, skip_jobspy, skip_kenya, timeout):
        return [
            {"url": "https://ex.test/dup-a", "title": "Research Assistant",
             "company": "KIPPRA", "location": "Nairobi",
             "date_posted": "2026-12-26", "source": "Fuzu",
             "description": desc},
            {"url": "https://ex.test/dup-b", "title": "Research Assistant",
             "company": "KIPPRA", "location": "Nairobi",
             "date_posted": "2026-12-26", "source": "Jobiglo",
             "description": desc},
        ], ""

    monkeypatch.setattr(user_search, "_run_scrape_worker", fake_worker)
    stats = user_search.run_user_search(
        db_path, max_keywords=2, workers=1, enrich=False,
    )
    assert stats["dedupe"]["removed"] == 1
    assert stats["new_jobs_stored"] == 1
    conn = get_db(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        feed = conn.execute(
            "SELECT url FROM user_jobs WHERE user_id = ?", (uid,)
        ).fetchall()
        assert len(feed) == 1
        assert feed[0]["url"] in {"https://ex.test/dup-a", "https://ex.test/dup-b"}
    finally:
        conn.close()


def test_run_scrape_worker_passes_profile_file_for_ai_relevance(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        uid = _seed_user(
            conn, "profile@example.com",
            ["Policy Analyst", "Research Assistant"], ["Mid level"],
        )
        conn.commit()
    finally:
        conn.close()

    seen = {}

    class Done:
        returncode = 0

    def fake_run(cmd, **kwargs):
        seen["cmd"] = list(cmd)
        # Worker mode writes merged jobs JSON to --dump-json; return an empty list.
        dump_path = cmd[cmd.index("--dump-json") + 1]
        with open(dump_path, "w", encoding="utf-8") as fh:
            json.dump([], fh)
        return Done()

    monkeypatch.setattr(user_search.subprocess, "run", fake_run)
    jobs, error = user_search._run_scrape_worker(
        uid, ["Policy Analyst"], 30, db_path, str(tmp_path),
        skip_verify=True, skip_jobspy=True, skip_kenya=True, timeout=30,
    )
    assert error == ""
    assert jobs == []
    cmd = seen["cmd"]
    assert "--profile-file" in cmd
    assert cmd[cmd.index("--profile-user-id") + 1] == str(uid)
    profile_path = cmd[cmd.index("--profile-file") + 1]
    # Temp dir is cleaned up after the worker exits, so verify the flag shape.
    assert profile_path.endswith("profile.json")


def test_rotation_batch_cycles_titles_and_updates_cursor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        uid = _seed_user(
            conn, "rotate@example.com",
            ["Title A", "Title B", "Title C", "Title D", "Title E"],
            ["Mid level"],
        )
        conn.commit()
    finally:
        conn.close()

    batches = []

    def fake_worker(user_id, keywords, days, db_path, log_dir,
                    skip_verify, skip_jobspy, skip_kenya, timeout):
        batches.append(list(keywords))
        return [], ""

    monkeypatch.setattr(user_search, "_run_scrape_worker", fake_worker)
    monkeypatch.setattr(user_search, "_resolve_and_classify_new", lambda **kw: {})

    first = user_search.run_rotation_batch(db_path, batch_size=2, enrich=False, workers=1)
    assert batches[-1] == ["Title A", "Title B"]
    assert first["rotation"][0]["next_cursor"] == 2
    conn = get_db(db_path)
    try:
        assert conn.execute(
            "SELECT cursor, last_batch_size FROM search_rotation WHERE user_id=?",
            (uid,),
        ).fetchone()[:] == (2, 2)
    finally:
        conn.close()

    user_search.run_rotation_batch(db_path, batch_size=2, enrich=False, workers=1)
    assert batches[-1] == ["Title C", "Title D"]
    user_search.run_rotation_batch(db_path, batch_size=2, enrich=False, workers=1)
    assert batches[-1] == ["Title E", "Title A"]

    plan = user_search.rotation_plan(db_path, batch_size=2)
    assert plan[0]["keywords"] == ["Title B", "Title C"]
    assert plan[0]["next_cursor"] == 3
    assert plan[0]["total_titles"] == 5


def test_rotation_keeps_small_profile_titles_and_error_does_not_advance(
    tmp_path, monkeypatch
):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = get_db(db_path)
    try:
        uid = _seed_user(
            conn, "small@example.com",
            ["Software Engineer", "Python Developer"], ["Mid level"],
        )
        conn.commit()
    finally:
        conn.close()
    plan = user_search.rotation_plan(db_path, batch_size=8)
    assert plan[0]["keywords"] == ["Software Engineer", "Python Developer"]
    assert plan[0]["next_cursor"] == 0

    # Failed worker should not advance a rotation cursor.
    conn = get_db(db_path)
    try:
        conn.execute(
            "UPDATE user_profiles SET desired_jobs=? WHERE user_id=?",
            (json.dumps(["A", "B", "C", "D"]), uid),
        )
        conn.commit()
    finally:
        conn.close()

    def failing_worker(user_id, keywords, days, db_path, log_dir,
                       skip_verify, skip_jobspy, skip_kenya, timeout):
        return [], "scraper failed"

    monkeypatch.setattr(user_search, "_run_scrape_worker", failing_worker)
    monkeypatch.setattr(user_search, "_resolve_and_classify_new", lambda **kw: {})
    stats = user_search.run_rotation_batch(db_path, batch_size=2, enrich=False, workers=1)
    assert stats["users"][0]["status"] == "error"
    conn = get_db(db_path)
    try:
        row = conn.execute(
            "SELECT cursor FROM search_rotation WHERE user_id=?", (uid,)
        ).fetchone()
        assert row is None
    finally:
        conn.close()
    assert user_search.rotation_plan(db_path, batch_size=2)[0]["keywords"] == ["A", "B"]
