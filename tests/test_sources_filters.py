import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.classification import (  # noqa: E402
    job_level_for, job_type_for, job_type_for_policy,
    profile_job_type_taxonomy,
)
from app.db import init_db  # noqa: E402


TEST_PROFILE = {
    "full_name": "Amina Wanjiku",
    "headline": "Software Engineer",
    "location": "Nairobi",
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


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "jobs.db")


@pytest.fixture
def app(db_path):
    application = create_app(db_path=db_path, secret_key="test-secret-key")
    application.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=True)
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def register(client, email="ada@example.com", complete=True):
    resp = client.post(
        "/api/auth/register",
        json={"email": email, "password": "password123", "name": "Ada"},
    )
    if resp.status_code == 201 and complete:
        assert client.put("/api/profile", json=TEST_PROFILE).status_code == 200
    return resp


def insert_job(db_path, url, title, source="TestBoard", location="Nairobi",
               date_posted="2026-12-20", description="Build systems",
               last_seen="2026-12-25T08:00:00", direct_url="",
               direct_url_status=""):
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO jobs
           (url, job_id, title, company, location, date_posted, source, description,
            first_seen, last_seen, direct_url, direct_url_status)
           VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (url, title, "Acme", location, date_posted, source, description, last_seen,
         last_seen, direct_url, direct_url_status),
    )
    conn.commit()
    conn.close()


def test_job_level_and_type_classification():
    assert job_level_for("Senior Backend Engineer") == "Senior"
    assert job_level_for("Junior Software Developer") == "Junior"
    assert job_level_for("Software Development Intern") == "Internship"
    assert job_level_for("Engineering Manager") == "Manager"
    assert job_level_for("Lead Software Engineer") == "Lead / Principal"
    assert job_level_for("Software Engineer") == "Mid level"

    assert job_type_for("Senior Backend Engineer") == "Backend"
    assert job_type_for("Frontend Software Engineer") == "Frontend"
    assert job_type_for("Full-stack Developer") == "Full Stack"
    assert job_type_for("Senior Mobile & Platform Engineer - iOS/Android") == "Mobile"
    assert job_type_for("DevOps Engineer") == "DevOps / Cloud"
    assert job_type_for("Senior Data Engineer") == "Data"
    assert job_type_for("Machine Learning Engineer") == "AI / ML"
    assert job_type_for("Quality Assurance (QA) & DevOps Engineer") == "QA / Testing"
    assert job_type_for("Information Technology Support Associate") == "IT Support"
    assert job_type_for("UI/UX Designer") == "Design / UX"
    assert job_type_for("Software Engineer - Remote") == "Software Engineering"
    assert job_type_for("Area Trade Developer") == "Other"


def test_jobs_api_includes_level_and_type(client, db_path):
    register(client)
    insert_job(db_path, "https://example.com/1", "Senior Backend Engineer",
               source="GoogleJobs", direct_url="https://example.com/posting/1",
               direct_url_status="resolved")
    insert_job(db_path, "https://example.com/2", "Junior Frontend Developer", source="Fuzu")
    jobs = client.get("/api/jobs").get_json()
    by_url = {j["url"]: j for j in jobs}
    assert by_url["https://example.com/1"]["job_level"] == "Senior"
    assert by_url["https://example.com/1"]["job_type"] == "Backend"
    assert by_url["https://example.com/2"]["job_level"] == "Junior"
    assert by_url["https://example.com/2"]["job_type"] == "Frontend"


def test_sources_page_and_api(db_path, app):
    register_c = app.test_client()
    assert register(register_c, email="sources@example.com").status_code == 201
    insert_job(db_path, "https://example.com/1", "Senior Backend Engineer", source="GoogleJobs",
               date_posted="2026-12-01", last_seen="2026-12-25T08:00:00",
               direct_url="https://example.com/posting/1", direct_url_status="resolved")
    insert_job(db_path, "https://example.com/2", "Junior Frontend Developer", source="Fuzu",
               date_posted="2026-12-10", last_seen="2026-12-25T08:00:00")
    insert_job(db_path, "https://example.com/3", "Data Engineer", source="GoogleJobs",
               date_posted="2026-12-05", last_seen="2026-12-25T08:00:00",
               direct_url="https://example.com/posting/3", direct_url_status="resolved")

    assert register_c.post(
        "/api/status", json={"url": "https://example.com/1", "status": "applied"}
    ).status_code == 200
    assert register_c.post(
        "/api/status", json={"url": "https://example.com/3", "status": "ignored"}
    ).status_code == 200

    payload = register_c.get("/api/sources").get_json()
    assert payload["summary"]["total_jobs"] == 3
    assert payload["summary"]["source_count"] == 2
    assert payload["summary"]["earliest"] == "2026-12-01"
    assert payload["summary"]["latest"] == "2026-12-10"
    assert payload["summary"]["run_at"] == "2026-12-25T08:00:00"
    assert payload["summary"]["run_at_eat"] == "2026-12-25 11:00:00 EAT"
    assert payload["sources"][0]["name"] == "GoogleJobs"
    assert payload["sources"][0]["count"] == 2
    assert payload["sources"][0]["applied"] == 1
    assert payload["sources"][0]["ignored"] == 1
    assert payload["sources"][0]["share"] == 66.7
    assert payload["sources"][1]["name"] == "Fuzu"

    page = register_c.get("/sources")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "GoogleJobs" in html
    assert "Fuzu" in html
    assert "LATEST RUN" in html
    assert "Current run" not in html
    assert "2026-12-25 11:00:00 EAT" in html
    assert "2026-12-25 08:00:00" not in html
    assert "/?source=Fuzu" in html

    # A recent per-user cron check is shown even when no new jobs arrived.
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO user_lookup_runs
           (user_id, started_at, finished_at, status)
           VALUES (1, '2026-12-27T11:00:02Z', '2026-12-27T11:00:43Z', 'ok')"""
    )
    conn.commit()
    conn.close()
    latest = register_c.get("/api/sources").get_json()
    assert latest["summary"]["run_at"] == "2026-12-27T11:00:43Z"
    assert latest["summary"]["run_at_eat"] == "2026-12-27 14:00:43 EAT"
    latest_html = register_c.get("/sources").get_data(as_text=True)
    assert "LATEST RUN" in latest_html
    assert "2026-12-27 14:00:43 EAT" in latest_html


def test_sources_requires_auth_and_complete_profile(client):
    assert client.get("/api/sources").status_code == 401
    assert client.get("/sources").status_code == 302
    assert "/login" in client.get("/sources").headers["Location"]

    register(client, complete=False)
    assert client.get("/api/sources").status_code == 403
    assert client.get("/api/sources").get_json()["needs_profile"] is True
    assert client.get("/sources").status_code == 302
    assert "/profile" in client.get("/sources").headers["Location"]


def test_jobs_page_markup_has_tabs_filters_and_actions(client, db_path):
    register(client)
    index_resp = client.get("/")
    html = index_resp.get_data(as_text=True)
    assert "no-store" in index_resp.headers.get("Cache-Control", "")
    assert "All Jobs" in html
    assert "Bookmarked Jobs" in html
    assert "Applied Jobs" in html
    assert "Ignored Jobs" in html
    assert (html.index("All Jobs") < html.index("Bookmarked Jobs")
            < html.index("Applied Jobs") < html.index("Ignored Jobs"))
    assert 'data-tab="bookmarked"' in html
    assert 'id="count-bookmarked"' in html
    assert "bookmark-btn" in html
    assert "Administrative & Office Support" in html
    assert "Records & Information Management" in html
    assert "HR, Procurement & Logistics" in html
    assert "More details" in html
    assert 'data-detail-href' in html
    assert 'id="level-filter"' in html
    assert 'id="type-filter"' in html
    assert 'id="method-filter"' in html
    assert 'id="date-filter"' in html
    assert 'value="1d"' in html and "Last 1 day" in html
    assert 'value="7d"' in html and "Last 1 week" in html
    assert 'value="14d"' in html and "Last 2 weeks" in html
    assert 'value="30d"' in html and "Last 1 month" in html
    assert 'value="older"' in html and "Older than 1 month" in html
    assert 'value="email"' in html and "Email CV" in html
    assert 'value="form"' in html and "Online form" in html
    assert 'value="mixed"' in html and "Email or online" in html
    assert 'value="unknown"' in html and "Not specified" in html
    assert 'id="remembered-list"' in html
    assert 'id="open-filters-btn"' in html
    assert 'id="filters-panel"' in html
    assert 'id="close-filters-btn"' in html
    assert 'id="apply-filters-btn"' in html
    assert 'id="pagination"' in html
    assert 'id="page-info"' in html
    assert 'id="page-controls"' in html
    assert 'const PAGE_SIZE = 20;' in html
    assert 'href="/sources"' in html
    # Sources chart/overview moved to /sources.
    assert "Jobs per source" not in html
    assert "Top sources by volume" not in html


def test_saved_searches_crud_and_isolation(app, db_path):
    a = app.test_client()
    assert register(a, email="a@example.com").status_code == 201
    b = app.test_client()
    assert register(b, email="b@example.com").status_code == 201

    empty = a.get("/api/saved-searches").get_json()
    assert empty == {"searches": []}

    created = a.post("/api/saved-searches", json={
        "q": "python", "source": "GoogleJobs", "location": "Nairobi",
        "level": "Senior", "type": "Backend", "tab": "applied",
    })
    assert created.status_code == 200
    search = created.get_json()["search"]
    assert search["label"] == '"python" · Backend · Senior · GoogleJobs · Nairobi · Applied Jobs'
    assert search["query"] == {
        "q": "python", "source": "GoogleJobs", "location": "Nairobi",
        "level": "Senior", "type": "Backend", "tab": "applied",
    }

    # Same normalized query upserts instead of duplicating.
    again = a.post("/api/saved-searches", json={
        "q": "  python ", "source": "GoogleJobs", "location": "Nairobi",
        "level": "Senior", "type": "Backend", "tab": "applied",
    })
    assert again.status_code == 200
    assert again.get_json()["search"]["id"] == search["id"]
    assert len(a.get("/api/saved-searches").get_json()["searches"]) == 1

    second = a.post("/api/saved-searches", json={"type": "Backend"})
    assert second.status_code == 200
    listed = a.get("/api/saved-searches").get_json()["searches"]
    assert [s["query"] for s in listed] == [{"type": "Backend"}, search["query"]]

    # Other users don't see or delete another user's saved searches.
    assert b.get("/api/saved-searches").get_json() == {"searches": []}
    assert b.delete(f"/api/saved-searches/{search['id']}").status_code == 404

    deleted = a.delete(f"/api/saved-searches/{search['id']}")
    assert deleted.status_code == 200
    assert [s["query"] for s in a.get("/api/saved-searches").get_json()["searches"]] == [{"type": "Backend"}]

    bookmarked = a.post("/api/saved-searches", json={"tab": "bookmarked"})
    assert bookmarked.status_code == 200
    bm = bookmarked.get_json()["search"]
    assert bm["label"] == "Bookmarked Jobs"
    assert bm["query"] == {"tab": "bookmarked"}

    dated = a.post("/api/saved-searches", json={"date": "7d", "tab": "applied"})
    assert dated.status_code == 200
    dm = dated.get_json()["search"]
    assert dm["label"] == "Last 1 week · Applied Jobs"
    assert dm["query"] == {"date": "7d", "tab": "applied"}


def test_saved_searches_validation_and_gating(client):
    assert client.get("/api/saved-searches").status_code == 401
    register(client, complete=False)
    assert client.get("/api/saved-searches").status_code == 403
    assert client.post("/api/saved-searches", json={"type": "Backend"}).status_code == 403

    client.post("/api/auth/logout")
    register(client, email="full@example.com", complete=True)
    assert client.post("/api/saved-searches", data="not json", content_type="application/json").status_code == 400
    assert client.post("/api/saved-searches", json={}).status_code == 400
    assert client.post("/api/saved-searches", json={"source": "all", "tab": "all"}).status_code == 400
    assert client.post("/api/saved-searches", json={"tab": "bogus"}).status_code == 400
    assert client.post("/api/saved-searches", json={"date": "bogus"}).status_code == 400
    assert client.post("/api/saved-searches", json={"q": ["bad"]}).status_code == 400
    assert client.delete("/api/saved-searches/999").status_code == 404


def test_job_detail_uses_classified_badges_and_actions(client, db_path):
    register(client)
    url = "https://example.com/detail"
    insert_job(db_path, url, "Senior Backend Engineer", source="GoogleJobs",
               description="Send your CV to jobs@example.com with the subject line 'Backend'.")
    resp = client.get("/job?url=" + url)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Go to posting" in html
    assert "hero-generate-btn" in html
    assert "Generate CV" in html
    assert "Senior" in html and "Backend" in html
    assert "Email CV" in html
    assert "detect-note" in html
    assert "jobs@example.com" in html
    assert "Generate CV, cover letter &amp; email" in html
    assert 'href="/sources"' in html


def test_jobs_api_exposes_application_method(client, db_path):
    register(client)
    insert_job(db_path, "https://example.com/email-job", "Backend Engineer",
               description="Send your CV to jobs@example.com with subject line Backend.")
    insert_job(db_path, "https://example.com/form-job", "Frontend Engineer",
               description="Apply online using the application form.")
    insert_job(db_path, "https://example.com/mixed-job", "Platform Engineer",
               description="Apply through the company careers page or by email to jobs@example.com.")
    insert_job(db_path, "https://example.com/unknown-job", "Data Engineer",
               description="Build reliable distributed data pipelines.")
    resp = client.get("/api/jobs")
    assert "no-store" in resp.headers.get("Cache-Control", "")
    jobs = {j["url"]: j for j in resp.get_json()}
    assert jobs["https://example.com/email-job"]["application_method"] == "email"
    assert jobs["https://example.com/email-job"]["application_method_label"] == "Email CV"
    assert jobs["https://example.com/email-job"]["application_method_evidence"]
    assert "jobs@example.com" in jobs["https://example.com/email-job"]["application_method_tooltip"]
    assert jobs["https://example.com/form-job"]["application_method"] == "form"
    assert jobs["https://example.com/form-job"]["application_method_label"] == "Online form"
    assert jobs["https://example.com/mixed-job"]["application_method"] == "mixed"
    assert jobs["https://example.com/mixed-job"]["application_method_label"] == "Email or online"
    assert jobs["https://example.com/unknown-job"]["application_method"] == "unknown"
    assert jobs["https://example.com/unknown-job"]["application_method_label"] == "Not specified"


def test_jobs_api_uses_cached_method_analysis(client, db_path):
    from app.application_method import job_fingerprint
    import json as json_lib
    register(client)
    url = "https://example.com/cached-job"
    insert_job(db_path, url, "Backend Engineer", description="Build systems")
    job = {
        "url": url, "title": "Backend Engineer", "description": "Build systems",
        "direct_url": "", "direct_url_status": "",
    }
    evidence = [{
        "channel": "email", "kind": "page_mailto", "source": "page",
        "weight": 0.55, "detail": "Mailto link jobs@example.com",
    }]
    conn = sqlite3.connect(db_path)
    conn.execute(
        """UPDATE jobs SET application_method='email',
               application_method_confidence=0.55,
               application_method_evidence=?,
               application_method_checked_at='2026-12-25T18:00:00Z',
               application_method_fingerprint=?
           WHERE url=?""",
        (json_lib.dumps({"evidence": evidence}), job_fingerprint(job), url),
    )
    conn.commit()
    conn.close()
    listed = {j["url"]: j for j in client.get("/api/jobs").get_json()}
    cached = listed[url]
    assert cached["application_method"] == "email"
    assert cached["application_method_label"] == "Email CV"
    assert cached["application_method_evidence"] == evidence
    assert cached["application_method_fresh"] is True
    assert cached["application_method_checked_at"] == "2026-12-25T18:00:00Z"
    detail = client.get("/job?url=" + url).get_data(as_text=True)
    assert "detect-note" in detail
    assert "Mailto link jobs@example.com" in detail


def test_saved_searches_support_application_method_filter(app, db_path):
    a = app.test_client()
    assert register(a, email="method@example.com").status_code == 201
    created = a.post("/api/saved-searches", json={"method": "email", "type": "Backend"})
    assert created.status_code == 200
    search = created.get_json()["search"]
    assert search["query"] == {"method": "email", "type": "Backend"}
    assert search["label"] == "Backend · Email CV"
    for method, label in (("form", "Online form"), ("mixed", "Email or online"),
                          ("unknown", "Not specified")):
        resp = a.post("/api/saved-searches", json={"method": method})
        assert resp.status_code == 200
        assert resp.get_json()["search"]["label"] == label
    assert a.post("/api/saved-searches", json={"method": "bogus"}).status_code == 400

def test_job_detail_hides_unresolved_search_engine_posting_link(client, db_path):
    from app.direct_links import is_search_results_url
    register(client)
    url = "https://www.google.com/search?q=Dev+Acme&ibp=htl;jobs&docid=abc"
    insert_job(db_path, url, "Senior Backend Engineer", source="GoogleJobs",
               description="Build APIs.")
    from urllib.parse import quote
    html = client.get("/job?url=" + quote(url, safe="")).get_data(as_text=True)
    assert 'id="go-to-posting"' not in html
    assert 'id="posting-unavailable"' in html
    assert "Posting link unavailable" in html
    jobs = client.get("/api/jobs").get_json()
    assert all(j["url"] != url for j in jobs)
    assert client.get("/api/sources").get_json()["summary"]["total_jobs"] == 0
    assert is_search_results_url(url) is True
    assert is_search_results_url("https://example.com/jobs/1") is False


def test_googlejobs_without_posting_link_is_hidden_from_list_and_sources(client, db_path):
    register(client)
    unlinked = "https://www.google.com/search?q=Dev+Acme&ibp=htl;jobs&docid=unlinked"
    blocked = "https://www.google.com/search?q=Dev+Beta&ibp=htl;jobs&docid=blocked"
    linked = "https://www.google.com/search?q=Dev+Gamma&ibp=htl;jobs&docid=linked"
    direct = "https://example.com/jobs/direct"
    insert_job(db_path, unlinked, "Senior Backend Engineer", source="GoogleJobs")
    insert_job(db_path, blocked, "Platform Engineer", source="GoogleJobs",
               direct_url_status="blocked")
    insert_job(db_path, linked, "Full Stack Engineer", source="GoogleJobs",
               direct_url="https://example.com/ats/123", direct_url_status="resolved")
    insert_job(db_path, direct, "Data Engineer", source="BrighterMonday")
    listed = {j["url"] for j in client.get("/api/jobs").get_json()}
    assert listed == {linked, direct}
    payload = client.get("/api/sources").get_json()
    assert payload["summary"]["total_jobs"] == 2
    source_counts = {s["name"]: s["count"] for s in payload["sources"]}
    assert source_counts == {"GoogleJobs": 1, "BrighterMonday": 1}

def test_job_detail_and_api_reflect_expired_posting(client, db_path):
    register(client)
    url = "https://example.com/expired-job"
    active_url = "https://example.com/active-job"
    removed_url = "https://example.com/removed-job"
    insert_job(db_path, url, "Senior Backend Engineer",
               description="Build APIs.")
    insert_job(db_path, active_url, "Active Backend Engineer",
               description="Build APIs.")
    insert_job(db_path, removed_url, "Removed Backend Engineer",
               description="Build APIs.")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE jobs SET direct_url=?, direct_url_status='expired' WHERE url=?",
        ("https://example.com/real-posting", url),
    )
    conn.execute(
        "UPDATE jobs SET direct_url='', direct_url_status='removed' WHERE url=?",
        (removed_url,),
    )
    conn.commit()
    conn.close()
    api_jobs = client.get("/api/jobs").get_json()
    jobs = {j["url"]: j for j in api_jobs}
    assert url not in jobs
    assert removed_url not in jobs
    assert active_url in jobs
    assert len(api_jobs) == 1
    sources = client.get("/api/sources").get_json()
    assert sources["summary"]["total_jobs"] == 1
    assert sum(s["count"] for s in sources["sources"]) == 1
    detail = client.get("/job?url=" + url).get_data(as_text=True)
    assert "Posting expired" in detail
    assert 'id="go-to-posting"' not in detail
    assert 'id="posting-unavailable"' in detail
    removed_detail = client.get("/job?url=" + removed_url).get_data(as_text=True)
    assert "Posting removed" in removed_detail
    assert 'id="go-to-posting"' not in removed_detail

def test_policy_profile_job_type_taxonomy():
    tech_profile = {"desired_jobs": ["Software Engineer", "Full Stack Developer", "Python Developer"]}
    policy_profile = {"desired_jobs": ["Research Assistant", "Policy Analyst", "Programme Officer", "ESG Analyst"]}
    assert profile_job_type_taxonomy(tech_profile) == "tech"
    assert profile_job_type_taxonomy(policy_profile) == "policy"
    assert job_type_for("Senior Backend Engineer") == "Backend"

    cases = {
        "Research Assistant - Economic Modelling Division": "Research & Policy",
        "Business Research Analyst": "Research & Policy",
        "Monitoring and Evaluation Officer": "Monitoring & Evaluation",
        "Programme Management Intern": "Programme Management",
        "Project Assistant (NGO) - Kericho": "Programme Management",
        "ESG Analyst": "ESG & Sustainability",
        "Sustainability Intern": "ESG & Sustainability",
        "Climate Finance Analyst": "Climate & Environment",
        "Environmental Policy Officer": "Research & Policy",
        "Communications Officer": "Communications & Advocacy",
        "Risk and Compliance Officer": "Governance & Compliance",
        "Group Data Protection Officer": "Governance & Compliance",
        "Foreign Service Officer": "International Relations",
        "Humanitarian Affairs Assistant": "Humanitarian & Refugee",
        "Gender Officer (Kenya)": "Gender & Inclusion",
        "Safeguarding Intern": "Gender & Inclusion",
        "Development Studies Intern": "Development & Trade",
        "Learning and Development Intern": "Operations & Admin",
        "Administration Officer": "Administrative & Office Support",
        "Accountant": "Other",
        # Political / electoral / diplomatic
        "Political Party Programme Officer": "Politics & Elections",
        "Party Secretariat Officer": "Politics & Elections",
        "Campaign Assistant": "Politics & Elections",
        "Campaign Strategist": "Politics & Elections",
        "Electoral Officer": "Politics & Elections",
        "Election Observer": "Politics & Elections",
        "Voter Education Officer": "Politics & Elections",
        "Civic Education Officer": "Politics & Elections",
        "Constituency Office Coordinator": "Politics & Elections",
        "Constituency Development Officer": "Politics & Elections",
        "Parliamentary Liaison Officer": "Politics & Elections",
        "Personal Assistant to a Member of Parliament": "Politics & Elections",
        "Hansard Reporter": "Politics & Elections",
        "Lobbyist": "Politics & Elections",
        "Speechwriter": "Politics & Elections",
        "Press Officer": "Communications & Advocacy",
        "Communications Officer": "Communications & Advocacy",
        "Political Correspondent": "Communications & Advocacy",
        "Diplomatic Correspondent": "International Relations",
        "International Relations Officer": "International Relations",
        "International Affairs Analyst": "International Relations",
        "Foreign Policy Analyst": "International Relations",
        "Geopolitical Analyst": "International Relations",
        "Global Affairs Associate": "International Relations",
        "International Cooperation Officer": "International Relations",
        "Bilateral Relations Officer": "International Relations",
        "Multilateral Affairs Officer": "International Relations",
        "Public Diplomacy Officer": "International Relations",
        "Cultural Diplomacy Officer": "International Relations",
        "Embassy Assistant": "International Relations",
        "Delegation Coordinator": "International Relations",
        "Treaty Assistant": "International Relations",
        "Mediation Support Officer": "International Relations",
        "Security Analyst": "Security & Intelligence",
        "Intelligence Analyst": "Security & Intelligence",
        "International Development Associate": "Development & Trade",
        # Sales / customer / marketing
        "Sales Representative": "Sales & Business Development",
        "Sales Executive": "Sales & Business Development",
        "Sales Associate": "Sales & Business Development",
        "Sales Coordinator": "Sales & Business Development",
        "Telesales Agent": "Sales & Business Development",
        "Account Executive": "Sales & Business Development",
        "Business Development Associate": "Sales & Business Development",
        "Customer Success Associate": "Customer Service & Success",
        "Customer Service Representative": "Customer Service & Success",
        "Marketing Assistant": "Marketing & Social Media",
        "Marketing Executive": "Marketing & Social Media",
        "Digital Marketing Associate": "Marketing & Social Media",
        "Social Media Coordinator": "Marketing & Social Media",
        "Brand Ambassador": "Marketing & Social Media",
        "Market Research Assistant": "Marketing & Social Media",
    }
    for title, expected in cases.items():
        assert job_type_for_policy(title) == expected, (title, job_type_for_policy(title))


def test_jobs_api_uses_profile_specific_job_types(client, db_path):
    register(client)
    insert_job(db_path, "https://example.com/tech", "Senior Backend Engineer",
               source="BrighterMonday")
    insert_job(db_path, "https://example.com/research",
               "Research Assistant - Economic Modelling Division", source="BrighterMonday")
    jobs = {j["url"]: j for j in client.get("/api/jobs").get_json()}
    assert jobs["https://example.com/tech"]["job_type"] == "Backend"
    assert jobs["https://example.com/research"]["job_type"] == "Other"

    # Switch the same user to a policy/research profile: same jobs now use the
    # policy taxonomy instead of the tech taxonomy.
    policy_profile = {
        **TEST_PROFILE,
        "desired_jobs": ["Research Assistant", "Policy Analyst", "Programme Officer", "ESG Analyst"],
        "job_levels": ["Internship", "Entry level", "Junior", "Mid level"],
    }
    assert client.put("/api/profile", json=policy_profile).status_code == 200
    insert_job(db_path, "https://example.com/mne", "Monitoring and Evaluation Officer",
               source="BrighterMonday")
    insert_job(db_path, "https://example.com/intern", "Programme Management Intern",
               source="BrighterMonday")
    jobs = {j["url"]: j for j in client.get("/api/jobs").get_json()}
    assert jobs["https://example.com/research"]["job_type"] == "Research & Policy"
    assert jobs["https://example.com/mne"]["job_type"] == "Monitoring & Evaluation"
    assert jobs["https://example.com/intern"]["job_type"] == "Programme Management"
    assert jobs["https://example.com/tech"]["job_type"] == "Other"
    detail = client.get("/job?url=https://example.com/research").get_data(as_text=True)
    assert "Research &amp; Policy" in detail


def test_new_administrative_and_records_job_types():
    expected = {
        "Administrative Assistant": ("Administrative & Office Support", "Mid level"),
        "Office Administrator": ("Administrative & Office Support", "Mid level"),
        "Office Assistant": ("Administrative & Office Support", "Mid level"),
        "Office Manager Trainee": ("Administrative & Office Support", "Entry level"),
        "Front Office Administrator": ("Administrative & Office Support", "Mid level"),
        "Receptionist": ("Administrative & Office Support", "Mid level"),
        "Secretary": ("Administrative & Office Support", "Mid level"),
        "Personal Assistant": ("Administrative & Office Support", "Mid level"),
        "Virtual Assistant": ("Administrative & Office Support", "Mid level"),
        "Clerical Officer": ("Administrative & Office Support", "Mid level"),
        "Office Clerk": ("Administrative & Office Support", "Mid level"),
        "General Clerk": ("Administrative & Office Support", "Mid level"),
        "Records Management Officer": ("Records & Information Management", "Mid level"),
        "Records Assistant": ("Records & Information Management", "Mid level"),
        "Records Clerk": ("Records & Information Management", "Mid level"),
        "Registry Clerk": ("Records & Information Management", "Mid level"),
        "Registry Assistant": ("Records & Information Management", "Mid level"),
        "Filing Clerk": ("Records & Information Management", "Mid level"),
        "File Management Assistant": ("Records & Information Management", "Mid level"),
        "Archives Assistant": ("Records & Information Management", "Mid level"),
        "Archivist Trainee": ("Records & Information Management", "Entry level"),
        "Document Controller": ("Records & Information Management", "Mid level"),
        "Documentation Assistant": ("Records & Information Management", "Mid level"),
        "Information Management Assistant": ("Records & Information Management", "Mid level"),
        "Data Entry Clerk": ("Records & Information Management", "Entry level"),
        "Data Management Assistant": ("Records & Information Management", "Mid level"),
        "Database Administrator Assistant": ("Records & Information Management", "Mid level"),
        "Correspondence Clerk": ("Administrative & Office Support", "Mid level"),
        "Mailroom Clerk": ("Administrative & Office Support", "Mid level"),
        "Dispatch Clerk": ("Administrative & Office Support", "Mid level"),
        "Minute Secretary": ("Administrative & Office Support", "Mid level"),
        "Board Secretariat Assistant": ("Administrative & Office Support", "Mid level"),
        "Committee Secretary": ("Administrative & Office Support", "Mid level"),
        "Scheduling Coordinator": ("Administrative & Office Support", "Mid level"),
        "Travel Coordinator": ("Administrative & Office Support", "Mid level"),
        "Logistics Assistant": ("HR, Procurement & Logistics", "Mid level"),
        "Procurement Assistant": ("HR, Procurement & Logistics", "Mid level"),
        "Human Resources Assistant": ("HR, Procurement & Logistics", "Mid level"),
        "Personnel Records Clerk": ("Records & Information Management", "Mid level"),
        "Admissions Officer": ("Administrative & Office Support", "Mid level"),
        "Customer Care Desk Officer": ("Customer Service & Success", "Mid level"),
    }
    for title, (job_type, level) in expected.items():
        assert job_type_for_policy(title) == job_type, (title, job_type_for_policy(title))
        assert job_level_for(title) == level, (title, job_level_for(title))
    assert profile_job_type_taxonomy({
        "desired_jobs": ["Administrative Assistant", "Records Clerk", "Receptionist"]
    }) == "policy"
