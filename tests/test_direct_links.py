import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app import direct_links  # noqa: E402
from app.db import init_db  # noqa: E402
from app.direct_links import (  # noqa: E402
    extract_direct_candidates,
    extract_direct_link,
    resolve_database_links,
    resolve_job_link,
    unwrap_redirect_url,
)


class FakeResponse:
    def __init__(self, status_code=200, text="", url=""):
        self.status_code = status_code
        self.text = text
        self.url = url


def test_unwrap_redirect_urls():
    assert unwrap_redirect_url(
        "https://www.google.com/url?q=https%3A%2F%2Femployer.example%2Fjobs%2F1&sa=D"
    ) == "https://employer.example/jobs/1"
    assert unwrap_redirect_url(
        "https://board.example/redirect?url=https%3A%2F%2Fjobs.example.com%2Fabc"
    ) == "https://jobs.example.com/abc"
    assert unwrap_redirect_url("https://employer.example/jobs/2") == "https://employer.example/jobs/2"
    assert unwrap_redirect_url("javascript:alert(1)") is None


def test_extract_prefers_apply_link_and_ignores_social_login():
    html = """
    <html><body>
      <a href="/register/candidate">Candidate Registration</a>
      <a href="https://www.facebook.com/company">Share on Facebook</a>
      <a href="https://www.linkedin.com/company/123/">LinkedIn</a>
      <a href="https://wa.me/212600000000">WhatsApp us</a>
      <a href="https://ke.jobiglo.com/login">Log in</a>
      <a href="https://www.kenyajob.com/job-vacancies-kenya/foo-123" class="btn apply">Apply now &rarr;</a>
    </body></html>
    """
    cands = extract_direct_candidates(html, "https://ke.jobiglo.com/job-software-dev")
    assert cands[0]["url"] == "https://www.kenyajob.com/job-vacancies-kenya/foo-123"
    assert all("facebook" not in c["url"] and "wa.me" not in c["url"] for c in cands)


def test_extract_jsonld_and_embedded_apply_url():
    html = """
    <html><head>
      <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"JobPosting",
       "url":"https://careers.example.com/jobs/123",
       "hiringOrganization":{"@type":"Organization","sameAs":"https://example.com"}}
      </script>
    </head><body></body></html>
    """
    assert extract_direct_link(html, "https://board.example.com/job/1") == "https://careers.example.com/jobs/123"

    embed = '<html><script>window.__DATA__ = {"applyUrl": "https:\\/\\/ats.example.com\\/apply\\/99"};</script></html>'
    assert extract_direct_link(embed, "https://board.example.com/job/2") == "https://ats.example.com/apply/99"


def test_resolve_job_link_follows_public_apply_and_fallbacks(monkeypatch):
    pages = {
        "https://ke.jobiglo.com/job-x": FakeResponse(
            200,
            '<a href="https://www.kenyajob.com/job-vacancies-kenya/foo">Apply now &rarr;</a>',
            "https://ke.jobiglo.com/job-x",
        ),
        "https://www.kenyajob.com/job-vacancies-kenya/foo": FakeResponse(
            403, "blocked", "https://www.kenyajob.com/job-vacancies-kenya/foo"
        ),
        "https://board.example.com/direct": FakeResponse(200, "<h1>Job</h1>", "https://board.example.com/direct"),
        "https://board.example.com/login-redirect": FakeResponse(
            200, "login", "https://board.example.com/login"
        ),
        "https://board.example.com/blocked": FakeResponse(403, "forbidden", "https://board.example.com/blocked"),
    }
    monkeypatch.setattr(direct_links, "_fetch", lambda session, url, timeout: pages.get(url))

    agg = resolve_job_link("https://ke.jobiglo.com/job-x")
    assert agg["status"] == "resolved"
    assert agg["direct_url"] == "https://www.kenyajob.com/job-vacancies-kenya/foo"

    direct = resolve_job_link("https://board.example.com/direct")
    assert direct["status"] == "direct"
    assert direct["direct_url"] == ""

    login = resolve_job_link("https://board.example.com/login-redirect")
    assert login["status"] == "login_required"

    blocked = resolve_job_link("https://board.example.com/blocked")
    assert blocked["status"] == "blocked"

    # LinkedIn guest page exposes applyUrl as an outbound company link.
    guest_html = (
        '<code id="applyUrl">https://www.linkedin.com/redir/redirect?url='
        'https%3A%2F%2Femployer.example%2Fcareers%2F42</code>'
    )
    monkeypatch.setattr(
        direct_links, "_fetch",
        lambda session, url, timeout: FakeResponse(200, guest_html, url),
    )
    li = resolve_job_link("https://www.linkedin.com/jobs/view/4489645110")
    assert li["status"] == "resolved"
    assert li["direct_url"] == "https://employer.example/careers/42"


def test_resolve_database_links_caches_and_api_exposes_direct_url(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.executemany(
        """INSERT INTO jobs (url, title, company, location, date_posted, source, description,
                             first_seen, last_seen)
           VALUES (?, ?, 'Acme', 'Nairobi', '2026-12-20', ?, 'desc', '2026-12-20', '2026-12-20')""",
        [
            ("https://ke.jobiglo.com/job-a", "Backend Engineer", "Jobiglo"),
            ("https://board.example.com/job-b", "Frontend Engineer", "TestBoard"),
        ],
    )
    conn.commit()
    conn.close()

    calls = []

    def fake_resolve(url, source="", timeout=10, session=None):
        calls.append(url)
        if "jobiglo" in url:
            return {"direct_url": "https://www.kenyajob.com/job-vacancies-kenya/a",
                    "status": "resolved", "final_url": url, "reason": "test"}
        return {"direct_url": "", "status": "direct", "final_url": url, "reason": "test"}

    monkeypatch.setattr(direct_links, "resolve_job_link", fake_resolve)
    stats = resolve_database_links(db_path, max_workers=2)
    assert stats["checked"] == 2
    assert stats["resolved"] == 1
    assert stats["direct"] == 1

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT direct_url, direct_url_status FROM jobs WHERE url LIKE '%jobiglo%'").fetchone()
    assert row["direct_url"] == "https://www.kenyajob.com/job-vacancies-kenya/a"
    assert row["direct_url_status"] == "resolved"
    row2 = conn.execute("SELECT direct_url, direct_url_status FROM jobs WHERE url LIKE '%board.example%'").fetchone()
    assert row2["direct_url"] in (None, "")
    assert row2["direct_url_status"] == "direct"
    conn.close()

    # Second run uses cache; force re-resolves.
    calls.clear()
    cached = resolve_database_links(db_path, max_workers=2)
    assert cached["checked"] == 0 and cached["skipped_cached"] == 2 and calls == []
    forced = resolve_database_links(db_path, max_workers=2, force=True)
    assert forced["checked"] == 2 and len(calls) == 2

    # API exposes the cached direct URL and falls back to the source URL.
    app = create_app(db_path=db_path, secret_key="test-secret")
    app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=True)
    client = app.test_client()
    client.post("/api/auth/register", json={"email": "links@example.com", "password": "password123", "name": "Links"})
    client.put("/api/profile", json={
        "full_name": "Links User", "desired_jobs": ["Backend Engineer"],
        "job_levels": ["Mid level"], "skills": ["Python"],
        "experiences": [{"job_title": "Engineer", "company": "Acme"}],
    })
    jobs = {j["url"]: j for j in client.get("/api/jobs").get_json()}
    j = jobs["https://ke.jobiglo.com/job-a"]
    assert j["direct_url"] == "https://www.kenyajob.com/job-vacancies-kenya/a"
    assert j["direct_url_resolved"] is True
    fallback = jobs["https://board.example.com/job-b"]
    assert fallback["direct_url"] == "https://board.example.com/job-b"
    assert fallback["direct_url_resolved"] is False

    detail = client.get("/job?url=https://ke.jobiglo.com/job-a")
    assert detail.status_code == 200
    assert "https://www.kenyajob.com/job-vacancies-kenya/a" in detail.get_data(as_text=True)


def test_google_search_url_borrows_cross_source_direct_link(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.executemany(
        """INSERT INTO jobs (url, title, company, location, date_posted, source, description,
                             first_seen, last_seen, direct_url, direct_url_status)
           VALUES (?, ?, 'Acme', 'Nairobi', '2026-12-20', ?, 'desc', '2026-12-20', '2026-12-20', ?, ?)""",
        [
            ("https://www.google.com/search?q=x&ibp=htl;jobs&docid=abc",
             "Senior Backend Engineer", "GoogleJobs", None, None),
            ("https://www.brightermonday.co.ke/listings/backend-123",
             "Senior Backend Engineer", "BrighterMonday",
             "https://ats.example.com/jobs/123", "resolved"),
        ],
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(
        direct_links, "resolve_job_link",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not fetch")),
    )
    monkeypatch.setattr(
        direct_links, "_validate_posting_page",
        lambda *a, **kw: {"status": "active", "reason": "verified_posting"},
    )
    stats = resolve_database_links(db_path, source="GoogleJobs", max_workers=1)
    assert stats["checked"] == 1
    assert stats["resolved"] == 1
    assert stats["cross_source_matches"] == 1
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT direct_url, direct_url_status FROM jobs WHERE source='GoogleJobs'"
    ).fetchone()
    conn.close()
    assert row == ("https://ats.example.com/jobs/123", "resolved")

def test_resolve_job_link_flags_expired_and_removed_pages(monkeypatch):
    pages = {
        "https://ke.jobiglo.com/job-expired": FakeResponse(
            200,
            "<html><body><div>This job is no longer available. "
            "This job expired on 15/12/2026.</div></body></html>",
            "https://ke.jobiglo.com/job-expired",
        ),
        "https://board.example.com/missing": FakeResponse(
            404, "not found", "https://board.example.com/missing"
        ),
    }
    monkeypatch.setattr(
        direct_links, "_fetch",
        lambda session, url, timeout: pages.get(url),
    )
    expired = resolve_job_link("https://ke.jobiglo.com/job-expired")
    assert expired["status"] == "expired"
    assert expired["direct_url"] == ""
    removed = resolve_job_link("https://board.example.com/missing")
    assert removed["status"] == "removed"

def test_google_unresolved_provider_cooldown_and_force_retry(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    checked_at = "2099-01-01T00:00:00Z"
    conn.execute(
        """INSERT INTO jobs (url, title, company, location, source, description,
                             first_seen, last_seen, direct_url_status,
                             direct_url_resolved_at, direct_url_search_checked_at)
           VALUES (?, ?, ?, ?, 'GoogleJobs', ?, '2026-12-20', '2026-12-20',
                   'unresolved', ?, ?)""",
        ("https://www.google.com/search?q=cooldown&ibp=htl;jobs&docid=x",
         "Platform Engineer", "Acme", "via LinkedIn", "desc",
         "2026-12-20T00:00:00Z", checked_at),
    )
    conn.commit()
    conn.close()

    called = []

    def fake_lookup(title, company="", timeout=10):
        called.append((title, company))
        return {"url": "https://www.linkedin.com/jobs/view/123",
                "title": title, "company": company}

    monkeypatch.setattr(direct_links, "lookup_linkedin_job", fake_lookup)
    monkeypatch.setattr(
        direct_links, "_resolve_verified_candidate",
        lambda *a, **kw: {"direct_url": "https://www.linkedin.com/jobs/view/123",
                          "status": "resolved", "reason": "verified_posting"},
    )
    skipped = resolve_database_links(db_path, source="GoogleJobs", max_workers=1)
    assert skipped["checked"] == 0
    assert skipped["skipped_cached"] == 1
    assert called == []

    forced = resolve_database_links(db_path, source="GoogleJobs", max_workers=1,
                                    force=True)
    assert forced["checked"] == 1
    assert forced["resolved"] == 1
    assert forced["linkedin_matches"] == 1
    assert len(called) == 1
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT direct_url, direct_url_status FROM jobs WHERE source='GoogleJobs'"
    ).fetchone()
    conn.close()
    assert row == ("https://www.linkedin.com/jobs/view/123", "resolved")


def test_source_pattern_registry_for_aggregators_and_ats():
    import source_patterns as sp
    assert sp.source_kind("MyJobMag") == sp.MIXED_AGGREGATOR
    assert sp.source_kind("Jobwebkenya") == sp.EXTERNAL_AGGREGATOR
    assert sp.source_kind("BrighterMonday") == sp.PLATFORM_AGGREGATOR
    assert sp.source_kind("JobSpy/Linkedin") == sp.LINKEDIN
    assert sp.source_kind("GoogleJobs") == sp.GOOGLE_INDEX
    assert sp.host_kind("https://palladium.csod.com/ux/ats") == sp.ATS_PLATFORM
    assert sp.pattern_kind(
        "CorporateStaffing",
        "https://www.corporatestaffing.co.ke/job/x",
        "https://palladium.csod.com/ux/ats/careersite/2/home/requisition/1",
    ) == sp.ATS_PLATFORM
    assert sp.handled_provider_source("MyJobMag") == "MyJobMag"
    assert sp.handled_provider_source("Great Kenya Jobs") == ""

def test_google_jobgether_provider_lookup_resolves_live_offer(tmp_path, monkeypatch):
    db_path = str(tmp_path / "jobs.db")
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO jobs (url, title, company, location, source, description,
                             first_seen, last_seen, direct_url_status)
           VALUES (?, ?, ?, ?, 'GoogleJobs', ?, '2026-12-20', '2026-12-20',
                   'unresolved')""",
        ("https://www.google.com/search?q=jg&ibp=htl;jobs&docid=jg",
         "Senior Software Developer", "Ithemba Recruitment",
         "Nairobi, Kenya via Jobgether", "desc"),
    )
    conn.commit()
    conn.close()

    calls = []

    def fake_jobgether(title, company="", timeout=10):
        calls.append((title, company))
        return {
            "url": "https://jobgether.com/offer/2-senior-software-developer",
            "title": "Senior Software Developer",
            "company": "Ithemba Recruitment",
            "verified": True,
        }

    monkeypatch.setattr(direct_links, "lookup_jobgether_job", fake_jobgether)
    stats = resolve_database_links(db_path, source="GoogleJobs", max_workers=1)
    assert stats["checked"] == 1
    assert stats["resolved"] == 1
    assert stats["jobgether_matches"] == 1
    assert calls == [("Senior Software Developer", "Ithemba Recruitment")]
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT direct_url, direct_url_status, direct_url_search_checked_at "
        "FROM jobs WHERE source='GoogleJobs'"
    ).fetchone()
    conn.close()
    assert row[0] == "https://jobgether.com/offer/2-senior-software-developer"
    assert row[1] == "resolved"
    assert row[2]

def test_resolve_job_link_redirect_to_expired_page_is_expired(monkeypatch):
    class RedirectExpired:
        status_code = 200
        text = ("<html><head><title>Job expired</title></head><body>"
                "<p>This job has expired and is no longer available.</p>"
                "</body></html>")
        url = "https://ats.example.com/jobs/old"

    monkeypatch.setattr(
        direct_links, "_fetch",
        lambda session, url, timeout: RedirectExpired(),
    )
    result = resolve_job_link("https://board.example.com/out/old")
    assert result["status"] == "expired"
    assert result["direct_url"] == ""

def test_verified_candidate_checks_target_even_when_source_is_active(monkeypatch):
    calls = []

    def fake_validate(url, *args, **kwargs):
        calls.append(url)
        if "source.example" in url:
            return {"status": "active", "reason": "verified_posting"}
        return {"status": "expired", "reason": "posting_expired"}

    monkeypatch.setattr(direct_links, "_validate_posting_page", fake_validate)
    result = direct_links._resolve_verified_candidate(
        "https://ats.example.com/job/9", "Backend Engineer", "Acme",
        session=object(), timeout=5,
        source_url="https://source.example/job/9", trust_source=True,
    )
    assert result["status"] == "expired"
    assert result["direct_url"] == ""
    assert len(calls) == 2

def test_resolve_job_link_rejects_expired_followed_ats_target(monkeypatch):
    source = "https://www.myjobmag.co.ke/job/frontend-developer-intern-britam"
    taleo = "https://britam.taleo.net/careersection/ke/jobdetail.ftl?job=38678"
    pages = {
        source: FakeResponse(
            200,
            f'<html><body><a href="{taleo}">Apply now</a></body></html>',
            source,
        ),
        taleo: FakeResponse(
            200,
            '<html><head><title>Britam</title></head><body>'
            '<form action="unavailablerequisition.ftl">'
            '<input value="unavaibleRequisitionPage"></form></body></html>',
            taleo,
        ),
    }
    monkeypatch.setattr(
        direct_links, "_fetch",
        lambda session, url, timeout: pages.get(url),
    )
    result = resolve_job_link(source)
    assert result["status"] == "expired"
    assert result["direct_url"] == ""
