import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.db import init_db  # noqa: E402


TEST_PROFILE = {
    "full_name": "Amina Wanjiku",
    "headline": "Policy Analyst",
    "location": "Nairobi",
    "desired_jobs": ["Research Assistant", "Policy Analyst", "Programme Officer", "ESG Analyst"],
    "job_levels": ["Internship", "Entry level", "Junior", "Mid level", "Senior"],
    "experiences": [{
        "job_title": "Policy Analyst",
        "company": "Acme",
        "location": "Nairobi",
        "start_date": "2022-01",
        "end_date": "",
        "is_current": True,
        "description": "Policy research.",
    }],
    "skills": ["Research"],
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


def register(client, email="pager@example.com"):
    resp = client.post(
        "/api/auth/register",
        json={"email": email, "password": "password123", "name": "Pager"},
    )
    assert resp.status_code == 201
    assert client.put("/api/profile", json=TEST_PROFILE).status_code == 200


def insert_job(db_path, url, title, **overrides):
    init_db(db_path)
    data = {
        "url": url,
        "title": title,
        "company": "Acme",
        "location": "Nairobi",
        "date_posted": datetime.now(timezone.utc).date().isoformat(),
        "source": "TestBoard",
        "description": "Policy research role.",
        "last_seen": "2026-12-25T08:00:00",
        "direct_url": "",
        "direct_url_status": "",
    }
    data.update(overrides)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO jobs
           (url, job_id, title, company, location, date_posted, source, description,
            first_seen, last_seen, direct_url, direct_url_status)
           VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            data["url"], data["title"], data["company"], data["location"],
            data["date_posted"], data["source"], data["description"],
            data["last_seen"], data["last_seen"], data["direct_url"],
            data["direct_url_status"],
        ),
    )
    conn.commit()
    conn.close()


def seed_jobs(db_path, total=25):
    for i in range(total):
        source = "Fuzu" if i % 2 else "BrighterMonday"
        location = "Nairobi" if i % 2 else "Remote"
        title = (
            "Senior Backend Engineer" if i % 3 == 0
            else "Research Assistant" if i % 3 == 1
            else "Programme Management Intern"
        )
        description = (
            "Send your CV to jobs@example.com with subject Backend."
            if i == 0
            else "Policy research and programme support."
        )
        insert_job(
            db_path,
            f"https://example.com/job-{i}",
            title,
            company=f"Company {i}",
            source=source,
            location=location,
            description=description,
            date_posted=(
                datetime.now(timezone.utc).date() - timedelta(days=i)
            ).isoformat(),
        )


def test_jobs_api_pagination_and_lightweight_facets(client, db_path):
    register(client)
    seed_jobs(db_path, 25)
    resp = client.get("/api/jobs?page=1&per_page=20&include_facets=1")
    assert resp.status_code == 200
    assert "no-store" in resp.headers.get("Cache-Control", "")
    payload = resp.get_json()
    assert len(payload["jobs"]) == 20
    assert payload["pagination"] == {
        "page": 1, "per_page": 20, "total": 25, "total_pages": 2,
        "start": 1, "end": 20, "has_prev": False, "has_next": True,
    }
    assert payload["counts"] == {
        "all": 25, "bookmarked": 0, "applied": 0, "ignored": 0,
    }
    assert payload["feed_ready"] is False
    assert set(payload["facets"]) == {"sources", "levels", "types"}
    assert set(payload["facets"]["sources"]) == {"BrighterMonday", "Fuzu"}
    assert "Senior" in payload["facets"]["levels"]
    assert "Research & Policy" in payload["facets"]["types"]

    page2 = client.get("/api/jobs?page=2&per_page=20").get_json()
    assert len(page2["jobs"]) == 5
    assert page2["pagination"]["page"] == 2
    assert page2["pagination"]["has_prev"] is True
    assert "facets" not in page2

    # Out-of-range pages clamp to the last page.
    clamped = client.get("/api/jobs?page=99&per_page=20").get_json()
    assert clamped["pagination"]["page"] == 2
    assert len(clamped["jobs"]) == 5

    # Legacy unpaginated endpoint stays a JSON list for existing clients/tests.
    legacy = client.get("/api/jobs").get_json()
    assert isinstance(legacy, list)
    assert len(legacy) == 25


def test_jobs_api_server_side_filters_and_status_counts(client, db_path):
    register(client)
    seed_jobs(db_path, 25)
    first_url = "https://example.com/job-0"
    assert client.post(
        "/api/status", json={"url": first_url, "status": "applied"}
    ).status_code == 200

    payload = client.get("/api/jobs?page=1&per_page=20&include_facets=1").get_json()
    assert payload["counts"]["all"] == 24
    assert payload["counts"]["applied"] == 1
    assert payload["pagination"]["total"] == 24
    assert all(j["url"] != first_url for j in payload["jobs"])

    applied = client.get("/api/jobs?page=1&per_page=20&tab=applied").get_json()
    assert applied["pagination"]["total"] == 1
    assert applied["jobs"][0]["url"] == first_url
    assert applied["jobs"][0]["status"] == "applied"

    # Search/filter combinations are server-side and paginated.
    filtered = client.get(
        "/api/jobs?page=1&per_page=20&q=Assistant&source=Fuzu&location=Nairobi"
    ).get_json()
    assert filtered["pagination"]["total"] >= 1
    assert all("Assistant" in j["title"] for j in filtered["jobs"])
    assert all(j["source"] == "Fuzu" and "Nairobi" in j["location"] for j in filtered["jobs"])

    # Level/type/method filters use the profile taxonomy and method analysis.
    by_level = client.get(
        "/api/jobs?page=1&per_page=20&level=Internship&type=Programme%20Management"
    ).get_json()
    assert by_level["pagination"]["total"] >= 1
    assert all(j["job_level"] == "Internship" for j in by_level["jobs"])
    assert all(j["job_type"] == "Programme Management" for j in by_level["jobs"])

    by_method = client.get("/api/jobs?page=1&per_page=20&tab=applied&method=email").get_json()
    assert by_method["pagination"]["total"] >= 1
    assert all(
        j["application_method"] in ("email", "mixed") for j in by_method["jobs"]
    )


def test_jobs_api_date_filter_and_empty_page(client, db_path):
    register(client)
    today = datetime.now(timezone.utc).date()
    insert_job(db_path, "https://example.com/new", "New Policy Analyst",
               date_posted=today.isoformat())
    insert_job(db_path, "https://example.com/old", "Old Policy Analyst",
               date_posted=(today - timedelta(days=60)).isoformat())
    recent = client.get("/api/jobs?page=1&per_page=20&date=7d").get_json()
    assert recent["pagination"]["total"] == 1
    assert recent["jobs"][0]["url"] == "https://example.com/new"
    older = client.get("/api/jobs?page=1&per_page=20&date=older").get_json()
    assert older["pagination"]["total"] == 1
    assert older["jobs"][0]["url"] == "https://example.com/old"
    empty = client.get("/api/jobs?page=1&per_page=20&q=zzzz-no-match").get_json()
    assert empty["pagination"]["total"] == 0
    assert empty["pagination"]["total_pages"] == 0
    assert empty["jobs"] == []


def test_jobs_page_has_loading_skeletons_and_paginated_fetch_markup(client):
    register(client)
    html = client.get("/").get_data(as_text=True)
    assert 'class="job-row skeleton-row"' in html
    assert 'id="results-loading"' in html
    assert "Loading jobs…" in html
    assert "Loading…" in html
    assert 'class="n is-loading" id="count-all"' in html
    assert 'class="n is-loading" id="count-bookmarked"' in html
    assert 'class="n is-loading" id="count-applied"' in html
    assert 'class="n is-loading" id="count-ignored"' in html
    assert "skeleton-shimmer" in html
    assert "AbortController" in html
    assert "buildJobsParams" in html
    assert "include_facets" in html
    assert "pagination" in html
    # Filters are URL-scoped while on the jobs page; no localStorage restore.
    assert "storedState()" not in html
    assert "localStorage.setItem(STORAGE_PREFIX" not in html
    assert "const initial = fromUrl || Object.assign({}, DEFAULT_STATE)" in html
    assert "event.persisted" in html or "e.persisted" in html
    assert "syncStateFromLocation" in html
    # No unconditional client-side all-jobs fetch marker left behind.
    assert "JOBS = await jobsResp.json()" not in html
