import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import job_relevance as jr  # noqa: E402
from app.db import get_db, init_db_conn  # noqa: E402
from app.user_jobs import distribute_user_jobs, list_complete_profiles  # noqa: E402
import user_cron  # noqa: E402


def _seed_user(db_path):
    conn = get_db(db_path)
    init_db_conn(conn)
    conn.execute(
        "INSERT INTO users (email, name, password_hash) VALUES ('grace@example.com', 'Grace', 'x')"
    )
    uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        """INSERT INTO user_profiles
           (user_id, full_name, headline, location, summary, desired_jobs, job_levels)
           VALUES (?, 'Grace Mumbua', 'Policy & Communications Graduate', 'Nairobi',
                   'Policy research, advocacy and communications.', ?, ?)""",
        (
            uid,
            json.dumps([
                "Policy Research Assistant", "Communications Intern",
                "Programme Assistant", "Research Officer",
            ]),
            json.dumps(["Internship", "Entry level", "Mid level"]),
        ),
    )
    conn.execute(
        "INSERT INTO user_experiences (user_id, job_title, company, is_current, description) "
        "VALUES (?, 'Attachment', 'Ministry', 1, 'Policy research and communications.')",
        (uid,),
    )
    conn.execute(
        "INSERT INTO user_skills (user_id, name) VALUES (?, 'Policy Research')", (uid,)
    )
    conn.commit()
    return conn, uid


def _insert_job(conn, url, title, description, source="MyJobMag"):
    now = "2026-12-27T08:00:00Z"
    conn.execute(
        """INSERT INTO jobs
           (url, title, company, location, date_posted, source, description,
            first_seen, last_seen, date_verified)
           VALUES (?, ?, 'Acme', 'Nairobi', '2026-12-26', ?, ?, ?, ?, 0)""",
        (url, title, source, description, now, now),
    )


def _mock_llm(monkeypatch, calls):
    def fake_call(provider, model, api_key, messages, timeout=30):
        payload = json.loads(messages[1]["content"].split("\n\n", 1)[1])
        calls.append(payload)
        decisions = []
        for item in payload["jobs"]:
            desc = (item["description"] or "").lower()
            relevant = ("communications" in desc or "advocacy" in desc
                        or "policy research" in desc)
            decisions.append({
                "id": item["id"],
                "relevant": relevant,
                "role": "Communications Intern" if relevant else "",
                "confidence": 0.92 if relevant else 0.88,
                "reason": "description matches career direction" if relevant else "unrelated",
            })
        return {"content": json.dumps({"decisions": decisions}),
                "input_tokens": 100, "output_tokens": 60}

    monkeypatch.setenv("AI_RELEVANCE_ENABLED", "1")
    monkeypatch.setattr(jr.ai, "build_provider_chain", lambda: [("gemini", "k", ["fake"])])
    monkeypatch.setattr(jr.ai, "_call_model", fake_call)


def test_smart_distribution_uses_description_for_generic_intern_title(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    conn, uid = _seed_user(db_path)
    try:
        _insert_job(
            conn, "https://ex.test/comms-intern", "Intern",
            "Support the communications and advocacy team with press releases, "
            "social media and stakeholder updates.",
        )
        _insert_job(
            conn, "https://ex.test/warehouse-intern", "Intern",
            "Assist warehouse stock counts, dispatch records and deliveries.",
        )
        _insert_job(
            conn, "https://ex.test/software-engineer", "Senior Software Engineer",
            "Build APIs in Python and maintain cloud infrastructure.",
        )
        conn.commit()
        calls = []
        _mock_llm(monkeypatch, calls)
        profile = list_complete_profiles(conn)[0]
        stats = distribute_user_jobs(conn, uid, profile, now="2026-12-27T09:00:00Z")
        assert stats["matched"] == 1
        assert stats["added"] == 1
        rows = conn.execute(
            "SELECT url, matched_keyword FROM user_jobs WHERE user_id = ?", (uid,)
        ).fetchall()
        assert [(r["url"], r["matched_keyword"]) for r in rows] == [
            ("https://ex.test/comms-intern", "Communications Intern")
        ]
        assert len(calls) == 1
        assert "communications" in calls[0]["jobs"][0]["description"].lower()

        # Mark an initial successful lookup so subsequent new matches get the New flag.
        conn.execute(
            "INSERT INTO user_lookup_runs (user_id, started_at, finished_at, status) "
            "VALUES (?, '2026-12-27T09:00:00Z', '2026-12-27T09:01:00Z', 'ok')",
            (uid,),
        )
        conn.commit()

        # Second distribution uses cached decisions.
        calls.clear()
        stats2 = distribute_user_jobs(conn, uid, profile, now="2026-12-27T09:30:00Z")
        assert stats2["matched"] == 1
        assert calls == []

        # A new generic-title job is classified by its description.
        _insert_job(
            conn, "https://ex.test/policy-intern", "Graduate Trainee",
            "Join the policy research team to conduct literature reviews and field research.",
        )
        conn.commit()
        stats3 = distribute_user_jobs(conn, uid, profile, now="2026-12-27T10:00:00Z")
        assert stats3["matched"] == 2
        assert stats3["added"] == 1
        assert stats3["new_delivered"] == 1
        assert len(calls) == 1
        assert len(calls[0]["jobs"]) == 1
        cache_count = conn.execute(
            "SELECT COUNT(*) FROM job_relevance WHERE user_id = ?", (uid,)
        ).fetchone()[0]
        assert cache_count == 4
    finally:
        conn.close()


def test_lookup_candidate_matches_uses_smart_relevance_and_levels(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    conn, uid = _seed_user(db_path)
    profile = next(p for p in list_complete_profiles(conn) if p["user_id"] == uid)
    conn.close()
    calls = []
    _mock_llm(monkeypatch, calls)
    jobs = [
        {"url": "https://ex.test/comms-intern", "title": "Intern",
         "description": "Communications and advocacy internship."},
        {"url": "https://ex.test/warehouse-intern", "title": "Intern",
         "description": "Warehouse stock and dispatch support."},
    ]
    matches = user_cron._lookup_candidate_matches(db_path, profile, jobs)
    assert matches == {"https://ex.test/comms-intern": "Communications Intern"}
    assert len(calls) == 1

    # Cache is reused for a repeated check of the same candidates.
    calls.clear()
    matches2 = user_cron._lookup_candidate_matches(db_path, profile, jobs)
    assert matches2 == matches
    assert calls == []

    # Level gate is still enforced: an internship-only profile accepts,
    # a mid/senior-only profile rejects the Internship level even if LLM says relevant.
    senior_profile = dict(profile, job_levels=["Mid level", "Senior"])
    calls.clear()
    matches3 = user_cron._lookup_candidate_matches(db_path, senior_profile, jobs)
    assert matches3 == {}


def test_run_scrape_jobs_uses_profile_llm_filter_for_generic_title(tmp_path, monkeypatch):
    import pandas as pd
    import normalize
    import run as run_module

    db_path = str(tmp_path / "jobs.db")
    conn, uid = _seed_user(db_path)
    profile = jr.load_relevance_profile(conn, uid)
    conn.close()
    job = {
        "url": "https://ex.test/generic-intern",
        "title": "Intern",
        "company": "Acme",
        "location": "Nairobi",
        "date_posted": "2026-12-26",
        "source": "MyJobMag",
        "description": "Communications and advocacy internship supporting press releases.",
        "job_id": "generic-intern",
    }
    monkeypatch.setattr(run_module, "run_kenya_scrapers", lambda config, **kw: [job])
    monkeypatch.setattr(run_module, "run_jobspy_scrapers", lambda *a, **kw: pd.DataFrame())
    monkeypatch.setattr(normalize, "merge_and_dedupe", lambda kenya, jobspy: [dict(job)])
    calls = []
    _mock_llm(monkeypatch, calls)
    out = run_module.scrape_jobs(
        ["Policy Analyst"], days=30, output=str(tmp_path),
        skip_verify=True, profile=profile, profile_user_id=uid, db_path=db_path,
    )
    assert [j["url"] for j in out] == ["https://ex.test/generic-intern"]
    assert out[0]["relevance_provider"] == "gemini/fake"
    assert len(calls) == 1
    # Worker persisted the decision in the test DB.
    conn = get_db(db_path)
    row = conn.execute(
        "SELECT relevant, matched_role FROM job_relevance WHERE user_id = ? AND job_url = ?",
        (uid, "https://ex.test/generic-intern"),
    ).fetchone()
    conn.close()
    assert row["relevant"] == 1
    assert row["matched_role"] == "Communications Intern"


def test_merge_and_dedupe_keeps_richer_description_for_duplicate_hash():
    import pandas as pd
    import normalize

    kenya = [
        {
            "title": "Senior Full Stack Developer", "company": "Pavago",
            "location": "Remote, Kenya", "url": "https://work.example/rich",
            "date_posted": "2026-12-25", "source": "WorkAfro",
            "description": "Build product capabilities across interfaces, APIs, "
                           "databases, cloud resources and CI/CD; mentor engineers.",
            "job_id": "rich-1",
        },
        {
            "title": "Senior Full Stack Developer", "company": "Pavago",
            "location": "Remote, Kenya", "url": "https://workable.example/short",
            "date_posted": "2026-12-25", "source": "Work.ke",
            "description": "Remote · Kenya Engineering",
            "job_id": "short-1",
        },
    ]
    merged = normalize.merge_and_dedupe(kenya, pd.DataFrame())
    assert len(merged) == 1
    assert merged[0]["description"].startswith("Build product capabilities")
    assert merged[0]["url"] == "https://work.example/rich"


def test_merge_and_dedupe_keeps_distinct_roles_with_generic_same_title():
    import pandas as pd
    import normalize

    long_a = (
        "We are hiring an Executive Assistant to support the CEO with calendar "
        "management, board presentations, international travel, expense reports, "
        "stakeholder correspondence and confidential executive communications. "
        "The role coordinates with finance, HR and external partners."
    )
    long_b = (
        "This Executive Assistant role supports the regional programme team with "
        "event logistics, workshop scheduling, procurement of office supplies, "
        "participant registration, field visit coordination and community liaison "
        "across three counties in Kenya."
    )
    kenya = [
        {"title": "Executive Assistant", "company": "Acme", "location": "Nairobi",
         "url": "https://ex.test/ea-1", "date_posted": "2026-12-25",
         "source": "JobSpy/Linkedin", "description": long_a, "job_id": "ea-1"},
        {"title": "Executive Assistant", "company": "Acme", "location": "Nairobi",
         "url": "https://ex.test/ea-2", "date_posted": "2026-12-25",
         "source": "JobSpy/Linkedin", "description": long_b, "job_id": "ea-2"},
    ]
    merged = normalize.merge_and_dedupe(kenya, pd.DataFrame())
    assert len(merged) == 2
    assert {j["url"] for j in merged} == {"https://ex.test/ea-1", "https://ex.test/ea-2"}
