"""Query relevance filtering tests (per-source gate + DB cleanup)."""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from relevance import (  # noqa: E402
    DEFAULT_KEYWORDS,
    filter_relevant_database,
    filter_relevant_jobs,
    job_matches_query,
    matches_keywords,
)
from scrapers.base import ScraperBase  # noqa: E402
from scrapers.brightermonday import BrighterMonday  # noqa: E402
from app.db import get_db, init_db_conn  # noqa: E402


IRRELEVANT_TITLES = [
    "Boat Engineer",
    "Video Editor",
    "Registered Nurse",
    "Secondary School Teachers (Mathematics & Physics)",
    "Driver & Logistics Officer",
    "Assistant Cooks (Kenya)",
    "SALES REPRESENTATIVE",
    "Sales & Marketing Intern",
    "Tractor Driver",
    "Security Guard",
    "Head Market Risk at National Bank of Kenya",
    "Early Years Teacher (EY1, EY2, Y1)",
]

RELEVANT_TITLES = [
    "Software Engineer - Remote",
    "Software Developer",
    "Senior Software Developer",
    "Full-stack Developer",
    "Fullstack Engineer",
    "Frontend Software Engineer",
    "Back-end Developer",
    "Cloud Architect",
    "Cloud Engineering Manager",
    "DevOps Engineer",
    "DevOps",
    "Site Reliability Engineer",
    "SRE",
    "Platform Engineer",
    "Data Engineer",
    "Data Scientist I",
    "Data Science Research Assistant",
    "AI Engineer",
    "AI Specialist",
    "Machine Learning Engineer",
    "ML Engineer",
    "Solutions Architect",
    "IT Support Officer",
    "Technical Support Agent (Tier 2)",
    "Helpdesk Analyst",
    "Junior Developer",
    "Python Developer",
    "Python Software Engineer",
    "JavaScript Developer",
    "Go Developer",
    "Golang Engineer",
    "API Developer",
    "UI/UX Designer",
    "Mobile Developer",
    "Android Developer",
    "Flutter Developer",
    "Senior Backend Engineer II (.NET)",
    "Lead Java Developer",
    "D365 CE Developer",
]


def test_irrelevant_titles_are_rejected_by_default_query():
    for title in IRRELEVANT_TITLES:
        assert matches_keywords(title, DEFAULT_KEYWORDS) is False, title


def test_relevant_tech_titles_pass_default_query():
    for title in RELEVANT_TITLES:
        assert matches_keywords(title, DEFAULT_KEYWORDS) is True, title


def test_custom_query_uses_its_own_keywords():
    assert matches_keywords("Boat Engineer", "boat engineer") is True
    assert matches_keywords("Software Engineer", "boat engineer") is False
    assert matches_keywords("Video Editor", "video editor") is True
    assert matches_keywords("Video Editor", DEFAULT_KEYWORDS) is False


def test_description_mention_does_not_rescue_irrelevant_title():
    job = {
        "title": "Graduate Geophysicists",
        "description": "You will work with our IT support and software team.",
    }
    assert job_matches_query(job, DEFAULT_KEYWORDS, title_only=True) is False
    assert job_matches_query(job, DEFAULT_KEYWORDS, title_only=False) is True


def test_filter_relevant_jobs_per_source_stats():
    jobs = [
        {"title": "Software Engineer", "source": "GoogleJobs"},
        {"title": "Boat Engineer", "source": "BrighterMonday"},
        {"title": "Video Editor", "source": "BrighterMonday"},
        {"title": "Registered Nurse", "source": "BrighterMonday"},
        {"title": "Data Scientist", "source": "JobSpy/Linkedin"},
        {"title": "Sales Manager", "source": "JobSpy/Linkedin"},
    ]
    kept, stats = filter_relevant_jobs(jobs, DEFAULT_KEYWORDS)
    assert {j["title"] for j in kept} == {"Software Engineer", "Data Scientist"}
    assert stats["BrighterMonday"] == {"total": 3, "kept": 0, "dropped": 3}
    assert stats["GoogleJobs"]["kept"] == 1
    assert stats["JobSpy/Linkedin"]["dropped"] == 1


def test_base_and_brightermonday_local_filters_reject_noise():
    br = BrighterMonday({"keywords": DEFAULT_KEYWORDS})
    assert br._keyword_filter([
        {"title": "Software Developer", "description": ""},
        {"title": "Boat Engineer", "description": ""},
        {"title": "Video Editor", "description": "software developer mentioned"},
    ]) == [{"title": "Software Developer", "description": ""}]

    class Dummy(ScraperBase):
        def scrape(self):
            return []

    base = Dummy({"keywords": DEFAULT_KEYWORDS})
    filtered = base.filter_by_keywords([
        {"title": "DevOps Engineer", "description": ""},
        {"title": "Registered Nurse", "description": "IT support"},
    ])
    assert [j["title"] for j in filtered] == ["DevOps Engineer"]


def test_filter_relevant_database_prunes_and_protects_user_jobs(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    conn = get_db(db_path)
    init_db_conn(conn)
    conn.execute("INSERT INTO users (email, name, password_hash) VALUES ('u@x.com','U','x')")
    for url, title in [
        ("https://x.test/keep", "Software Engineer"),
        ("https://x.test/boat", "Boat Engineer"),
        ("https://x.test/video", "Video Editor"),
        ("https://x.test/protected", "Lead Security Engineer"),
        ("https://x.test/feed", "Programme Officer"),
    ]:
        conn.execute(
            "INSERT INTO jobs (url, title, company, location, date_posted, source, description) "
            "VALUES (?, ?, 'Co', 'Nairobi', '2026-12-20', 'Test', 'desc')",
            (url, title),
        )
    # The user generated a CV for the otherwise non-matching protected job.
    conn.execute(
        "INSERT INTO generated_documents (user_id, job_url, cv_text, cover_letter_text, "
        "email_subject, email_body, cv_pdf_path, cover_pdf_path) "
        "VALUES (1, 'https://x.test/protected', 'cv', 'cl', 's', 'b', '/tmp/a.pdf', '/tmp/b.pdf')"
    )
    conn.execute(
        "INSERT INTO user_jobs (user_id, url, matched_keyword) "
        "VALUES (1, 'https://x.test/feed', 'Programme Officer')"
    )
    conn.commit()
    conn.close()

    stats, removed, protected = filter_relevant_database(db_path, DEFAULT_KEYWORDS)
    assert removed == 2
    assert protected == 2
    assert stats["Test"]["total"] == 5 and stats["Test"]["kept"] == 3
    conn = sqlite3.connect(db_path)
    urls = {r[0] for r in conn.execute("SELECT url FROM jobs")}
    feed_urls = {r[0] for r in conn.execute("SELECT url FROM user_jobs")}
    conn.close()
    assert urls == {
        "https://x.test/keep", "https://x.test/protected", "https://x.test/feed"
    }
    assert feed_urls == {"https://x.test/feed"}


def test_filter_relevant_database_protects_complete_profile_matches(tmp_path):
    import json

    db_path = str(tmp_path / "jobs.db")
    conn = get_db(db_path)
    init_db_conn(conn)
    conn.execute(
        "INSERT INTO users (email, name, password_hash) VALUES ('p@x.com','P','x')"
    )
    uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        """INSERT INTO user_profiles
           (user_id, full_name, location, desired_jobs, job_levels)
           VALUES (?, 'Policy User', 'Nairobi', ?, ?)""",
        (uid, json.dumps(["Policy Analyst"]), json.dumps(["Mid level"])),
    )
    conn.execute(
        "INSERT INTO user_experiences (user_id, job_title, company, is_current) "
        "VALUES (?, 'Policy Analyst', 'Org', 1)",
        (uid,),
    )
    conn.execute(
        "INSERT INTO user_skills (user_id, name) VALUES (?, 'Research')", (uid,)
    )
    for url, title in [
        ("https://x.test/policy", "Policy Analyst"),
        ("https://x.test/tech", "Software Engineer"),
        ("https://x.test/boat", "Boat Engineer"),
    ]:
        conn.execute(
            "INSERT INTO jobs (url, title, company, location, date_posted, source, description) "
            "VALUES (?, ?, 'Co', 'Nairobi', '2026-12-20', 'Test', 'desc')",
            (url, title),
        )
    conn.commit()
    conn.close()

    stats, removed, protected = filter_relevant_database(db_path, DEFAULT_KEYWORDS)
    assert removed == 1
    assert protected == 1
    assert stats["Test"]["total"] == 3 and stats["Test"]["kept"] == 2
    conn = sqlite3.connect(db_path)
    urls = {r[0] for r in conn.execute("SELECT url FROM jobs")}
    conn.close()
    assert urls == {"https://x.test/policy", "https://x.test/tech"}


def test_filter_relevant_database_protects_llm_relevant_jobs(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    conn = get_db(db_path)
    init_db_conn(conn)
    conn.execute("INSERT INTO users (email, name, password_hash) VALUES ('r@x.com','R','x')")
    for url, title in [
        ("https://x.test/semantic", "Intern"),
        ("https://x.test/noise", "Boat Engineer"),
    ]:
        conn.execute(
            "INSERT INTO jobs (url, title, company, location, date_posted, source, description) "
            "VALUES (?, ?, 'Co', 'Nairobi', '2026-12-20', 'Test', 'desc')",
            (url, title),
        )
    conn.execute(
        "INSERT INTO job_relevance "
        "(user_id, job_url, profile_fingerprint, job_fingerprint, prompt_version, relevant) "
        "VALUES (1, 'https://x.test/semantic', 'p', 'j', 'v', 1)"
    )
    conn.commit()
    conn.close()
    stats, removed, protected = filter_relevant_database(db_path, DEFAULT_KEYWORDS)
    assert removed == 1
    assert protected == 1
    conn = sqlite3.connect(db_path)
    urls = {r[0] for r in conn.execute("SELECT url FROM jobs")}
    conn.close()
    assert urls == {"https://x.test/semantic"}
