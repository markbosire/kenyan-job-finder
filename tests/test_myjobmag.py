import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import myjobmag_client as mj  # noqa: E402
from app import direct_links  # noqa: E402
from app.db import init_db  # noqa: E402
from scrapers.myjobmag import MyJobMag  # noqa: E402


SEARCH_HTML = """
<html><body><ul class="job-list">
  <li class="job-list-li">
    <ul>
      <li class="job-logo"><a href="/jobs-at/britam"><img alt="Britam"></a></li>
      <li class="job-info"><ul>
        <li class="mag-b"><h2><a href="/job/frontend-developer-intern-britam">Frontend Developer Intern at Britam</a></h2></li>
        <li class="job-desc"> Job Purpose: Build responsive React interfaces ... </li>
        <li class="job-item"><ul><li id="job-date">22 December</li><li id="job-duration"></li></ul></li>
      </ul></li>
    </ul>
  </li>
  <li class="job-list-li"></li>
  <li class="job-list-li search-close-note">
    <div class="scn-head">More jobs close to your search</div>
    <div class="scn-text">Only 1 job matches all your words. The jobs below match some of them.</div>
  </li>
  <li class="job-list-li">
    <ul>
      <li class="job-logo"><a href="/jobs-at/filler"><img alt="Filler Ltd"></a></li>
      <li class="job-info"><ul>
        <li class="mag-b"><h2><a href="/job/retail-account-developer-filler">Retail Account Developer at Filler Ltd</a></h2></li>
        <li class="job-desc">Unrelated filler result</li>
        <li class="job-item"><ul><li id="job-date">20 December</li></ul></li>
      </ul></li>
    </ul>
  </li>
</ul>
<a href="/search/2?q=frontend%20developer&currentpage=1">2</a>
</body></html>
"""

OLD_PAGE_HTML = """
<html><body><ul class="job-list">
  <li class="job-list-li">
    <ul>
      <li class="job-logo"><a href="/jobs-at/oldco"><img alt="Old Co"></a></li>
      <li class="job-info"><ul>
        <li class="mag-b"><h2><a href="/job/old-developer-oldco">Old Developer at Old Co</a></h2></li>
        <li class="job-desc">Old job</li>
        <li class="job-item"><ul><li id="job-date">02 October</li></ul></li>
      </ul></li>
    </ul>
  </li>
</ul></body></html>
"""


ACTIVE_DETAIL_HTML = """
<html><head><title>Software Developer at Acme | MyJobMag</title>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"JobPosting",
 "title":"Software Developer",
 "datePosted":"2026-12-16T08:00:00+03:00",
 "validThrough":"2027-01-15T23:59:59+00:00",
 "description":"<p>Build APIs with Python.</p><ul><li>PostgreSQL</li></ul>",
 "hiringOrganization":{"@type":"Organization","name":"Acme Kenya"},
 "jobLocation":{"@type":"Place","address":{"@type":"PostalAddress",
   "addressLocality":"Nairobi","addressRegion":"Nairobi","addressCountry":"KE"}}}
</script></head><body>
<h1>Software Developer</h1>
<p>Posted: Dec 16, 2026 Expires: Not specified</p>
<p>Method of Application: Apply through our careers page.</p>
</body></html>
"""

EXPIRED_DETAIL_HTML = """
<html><head><title>Old Developer at Old Co | MyJobMag</title></head>
<body><p>Oops! It seems this job from Old Co has expired</p></body></html>
"""

NOT_FOUND_DETAIL_HTML = """
<html><head><title>Job Not Found | MyJobMag</title></head>
<body><p>The page you requested could not be found.</p></body></html>
"""


def test_parse_search_html_stops_at_related_filler():
    now = datetime(2026, 12, 25)
    parsed = mj.parse_search_html(SEARCH_HTML, now=now)
    assert len(parsed["jobs"]) == 1
    job = parsed["jobs"][0]
    assert job["title"] == "Frontend Developer Intern at Britam"
    assert job["company"] == "Britam"
    assert job["url"] == (
        "https://www.myjobmag.co.ke/job/frontend-developer-intern-britam"
    )
    assert job["date_posted"] == "2026-12-22"
    assert job["job_id"] == "frontend-developer-intern-britam"
    assert "Build responsive React interfaces" in job["description"]
    assert parsed["has_more"] is True
    assert all("filler" not in j["url"] for j in parsed["jobs"])


def test_search_uses_date_stop_and_never_skips_cached_pages(monkeypatch):
    calls = []

    def fake_get(session, url, timeout=15, retries=2):
        calls.append(url)
        if "currentpage=1" in url:
            return SEARCH_HTML
        return OLD_PAGE_HTML

    monkeypatch.setattr(mj, "_get", fake_get)
    now = datetime(2026, 12, 25)
    jobs = mj.search_myjobmag("frontend developer", max_pages=3,
                              days_limit=30, now=now)
    assert [j["url"] for j in jobs] == [
        "https://www.myjobmag.co.ke/job/frontend-developer-intern-britam"
    ]
    # Page 2 is fetched once and is all older than the 30-day cutoff; page 3
    # is never requested. A repeated search still returns the job (no cache
    # skip bug like the old scanned_pages implementation).
    assert len(calls) == 2
    calls.clear()
    jobs_again = mj.search_myjobmag("frontend developer", max_pages=3,
                                    days_limit=30, now=now)
    assert len(jobs_again) == 1
    assert len(calls) == 2


def test_search_stops_after_date_sorted_page_older_tail(monkeypatch):
    page = SEARCH_HTML.replace("22 December", "22 December")
    # Add an older real (pre-separator) second job so the page tail is older
    # than the cutoff while still date-descending.
    old_item = """
    <li class="job-list-li">
      <ul>
        <li class="job-logo"><img alt="Older Co"></li>
        <li class="job-info"><ul>
          <li class="mag-b"><h2><a href="/job/older-role-older-co">Older Role at Older Co</a></h2></li>
          <li class="job-desc">Older role</li>
          <li class="job-item"><ul><li id="job-date">10 November</li></ul></li>
        </ul></li>
      </ul>
    </li>
    """
    page = page.replace('<li class="job-list-li"></li>',
                        old_item + '<li class="job-list-li"></li>')
    calls = []

    def fake_get(session, url, timeout=15, retries=2):
        calls.append(url)
        return page

    monkeypatch.setattr(mj, "_get", fake_get)
    jobs = mj.search_myjobmag("frontend developer", max_pages=3,
                              days_limit=30, now=datetime(2026, 12, 25))
    assert len(jobs) == 1
    assert len(calls) == 1


def test_parse_detail_html_active_expired_and_not_found():
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    active = mj.parse_detail_html(ACTIVE_DETAIL_HTML, now=now)
    assert active["expired"] is False
    assert active["title"] == "Software Developer"
    assert active["company"] == "Acme Kenya"
    assert active["location"] == "Nairobi, Nairobi, KE"
    assert active["date_posted"] == "2026-12-16"
    assert "Build APIs with Python." in active["description"]
    assert "PostgreSQL" in active["description"]

    expired = mj.parse_detail_html(EXPIRED_DETAIL_HTML, now=now)
    assert expired["expired"] is True

    missing = mj.parse_detail_html(NOT_FOUND_DETAIL_HTML, now=now)
    assert missing["expired"] is True and missing["missing"] is True

    past_valid = ACTIVE_DETAIL_HTML.replace("2027-01-15", "2026-11-15")
    assert mj.parse_detail_html(past_valid, now=now)["expired"] is True


def test_verify_myjobmag_jobs_drops_expired_and_enriches_active(monkeypatch):
    jobs = [
        {"url": "https://www.myjobmag.co.ke/job/active-role",
         "title": "Software Developer at Acme", "company": "Acme",
         "date_posted": "2026-12-16", "description": "snippet",
         "source": "MyJobMag", "job_id": "active-role"},
        {"url": "https://www.myjobmag.co.ke/job/expired-role",
         "title": "Old Developer at Old Co", "company": "Old Co",
         "date_posted": "2026-12-10", "description": "snippet",
         "source": "MyJobMag", "job_id": "expired-role"},
        {"url": "https://www.myjobmag.co.ke/job/transient-role",
         "title": "Transient Role at Acme", "company": "Acme",
         "date_posted": "2026-12-09", "description": "snippet",
         "source": "MyJobMag", "job_id": "transient-role"},
    ]
    pages = {
        jobs[0]["url"]: ACTIVE_DETAIL_HTML,
        jobs[1]["url"]: EXPIRED_DETAIL_HTML,
        jobs[2]["url"]: None,
    }
    monkeypatch.setattr(mj, "_get",
                        lambda session, url, timeout=15, retries=2: pages.get(url))
    out = mj.verify_myjobmag_jobs(
        jobs, max_workers=2, now=datetime(2026, 12, 25, tzinfo=timezone.utc)
    )
    by_url = {j["url"]: j for j in out}
    assert jobs[0]["url"] in by_url and jobs[2]["url"] in by_url
    assert jobs[1]["url"] not in by_url
    active = by_url[jobs[0]["url"]]
    assert active["title"] == "Software Developer"
    assert active["location"] == "Nairobi, Nairobi, KE"
    assert "Build APIs" in active["description"]


def test_find_myjobmag_job_matches_title_company_and_variants(monkeypatch):
    html = SEARCH_HTML.replace(
        "Frontend Developer Intern at Britam",
        "Fullstack Developer (6 months Fixed Term Contract) at Britam",
    ).replace(
        "/job/frontend-developer-intern-britam",
        "/job/fullstack-developer-britam-1",
    )
    monkeypatch.setattr(mj, "_get",
                        lambda session, url, timeout=15, retries=2: html)
    match = mj.find_myjobmag_job("Fullstack Developer", "Britam",
                                 now=datetime(2026, 12, 25))
    assert match is not None
    assert match["url"] == (
        "https://www.myjobmag.co.ke/job/fullstack-developer-britam-1"
    )
    # Wrong company must not match even when the title matches.
    assert mj.find_myjobmag_job("Fullstack Developer", "Different Corp",
                                now=datetime(2026, 12, 25)) is None


def test_myjobmag_scraper_uses_lightweight_client_and_repeats(monkeypatch):
    sample = [{
        "title": "Software Developer at Acme", "company": "Acme",
        "location": "", "url": "https://www.myjobmag.co.ke/job/software-dev",
        "date_posted": "2026-12-22", "source": "MyJobMag",
        "description": "Build APIs", "job_id": "software-dev",
    }]
    calls = []

    def fake_search(query, max_pages=2, days_limit=0, session=None,
                    timeout=15, pause=0.25, now=None):
        calls.append((query, max_pages, days_limit))
        return list(sample)

    monkeypatch.setattr("scrapers.myjobmag.search_myjobmag", fake_search)
    monkeypatch.setattr("scrapers.myjobmag.new_session", lambda: type(
        "S", (), {"close": lambda self: None})())
    scraper = MyJobMag({
        "keywords": "software developer, software developer",
        "days_limit": 30,
        "myjobmag_verify_details": False,
    })
    first = scraper.scrape()
    second = scraper.scrape()
    assert len(first) == 1 and len(second) == 1
    assert calls == [("software developer", 2, 30)] * 2


def _make_db(tmp_path):
    path = str(tmp_path / "jobs.db")
    init_db(path)
    conn = sqlite3.connect(path)
    conn.execute(
        """INSERT INTO jobs (url, title, company, location, source,
               description, first_seen, last_seen, direct_url,
               direct_url_status, direct_url_resolved_at)
           VALUES (?, ?, ?, ?, ?, ?, 't', 't', ?, ?, ?)""",
        (
            "https://www.google.com/search?q=Fullstack+Developer+Britam&ibp=htl;jobs&docid=abc",
            "Fullstack Developer", "Britam", "Nairobi • via KaziPilot",
            "GoogleJobs", "Build Flutter, Next.js, NestJS, Go, Python apps.",
            "", "unresolved", None,
        ),
    )
    conn.execute(
        """INSERT INTO jobs (url, title, company, location, source,
               description, first_seen, last_seen, direct_url,
               direct_url_status, direct_url_resolved_at)
           VALUES (?, ?, ?, ?, ?, ?, 't', 't', ?, ?, ?)""",
        (
            "https://ke.jobiglo.com/job-fullstack-developer-flutter-nextjs-go-python-j-abc",
            "Fullstack Developer (Flutter, Next.js, Go, Python)",
            "Britam", "", "Jobiglo",
            "Build Flutter, Next.js, NestJS, Go, Python apps.",
            "", "direct", None,
        ),
    )
    conn.commit()
    conn.close()
    return path


def test_resolver_fuzzy_matches_google_to_existing_source(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path)
    monkeypatch.setattr(
        direct_links, "resolve_job_link",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no network")),
    )
    monkeypatch.setattr(
        direct_links, "_validate_posting_page",
        lambda *a, **kw: {"status": "active", "reason": "verified_posting"},
    )
    stats = direct_links.resolve_database_links(
        db_path, source="GoogleJobs", max_workers=1
    )
    assert stats["resolved"] == 1
    assert stats["fuzzy_matches"] == 1
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT direct_url, direct_url_status FROM jobs WHERE source='GoogleJobs'"
    ).fetchone()
    conn.close()
    assert row[0].startswith("https://ke.jobiglo.com/job-fullstack")
    assert row[1] == "resolved"


def test_resolver_myjobmag_lookup_and_description_apply_url(tmp_path, monkeypatch):
    from app.db import init_db as _init
    db_path = str(tmp_path / "links2.db")
    _init(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO jobs (url, title, company, location, source,
               description, first_seen, last_seen, direct_url,
               direct_url_status, direct_url_resolved_at)
           VALUES (?, ?, ?, ?, ?, ?, 't', 't', '', 'unresolved', ?)""",
        (
            "https://www.google.com/search?q=Frontend+Developer+Intern+Britam&ibp=htl;jobs&docid=1",
            "Frontend Developer Intern", "Britam",
            "Nairobi • via MyJobMag", "GoogleJobs",
            "Build responsive UIs.",
            "2026-12-25T19:00:00Z",
        ),
    )
    conn.execute(
        """INSERT INTO jobs (url, title, company, location, source,
               description, first_seen, last_seen, direct_url,
               direct_url_status, direct_url_resolved_at)
           VALUES (?, ?, ?, ?, ?, ?, 't', 't', '', 'unresolved', ?)""",
        (
            "https://www.google.com/search?q=Web+App+Developer+Intern+SafariSTEM&ibp=htl;jobs&docid=2",
            "Web/App Developer Intern", "SafariSTEM",
            "Nairobi • via SafariSTEM", "GoogleJobs",
            "Apply online here: https://hub.safaristem.com/careers/apply/web-app-developer-intern/",
            "2026-12-25T19:00:00Z",
        ),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        direct_links, "lookup_myjobmag_job",
        lambda title, company="": {
            "url": "https://www.myjobmag.co.ke/job/frontend-developer-intern-britam",
        },
    )
    monkeypatch.setattr(
        direct_links, "resolve_job_link",
        lambda url, **kw: {
            "status": "resolved",
            "direct_url": "https://britam.taleo.net/careersection/ke/jobdetail.ftl?job=38678",
        },
    )
    monkeypatch.setattr(
        direct_links, "_validate_posting_page",
        lambda *a, **kw: {"status": "active", "reason": "verified_posting"},
    )
    stats = direct_links.resolve_database_links(
        db_path, source="GoogleJobs", max_workers=1
    )
    assert stats["checked"] == 2
    assert stats["resolved"] == 2
    assert stats["myjobmag_matches"] == 1
    assert stats["description_url_matches"] == 1
    conn = sqlite3.connect(db_path)
    rows = {r[0]: r[1] for r in conn.execute(
        "SELECT title, direct_url FROM jobs WHERE source='GoogleJobs'"
    )}
    conn.close()
    assert rows["Frontend Developer Intern"].startswith(
        "https://britam.taleo.net/"
    )
    assert rows["Web/App Developer Intern"] == (
        "https://hub.safaristem.com/careers/apply/web-app-developer-intern/"
    )


def test_direct_links_follows_myjobmag_apply_now_redirect(monkeypatch):
    class Resp:
        def __init__(self, status, text, url):
            self.status_code = status
            self.text = text
            self.url = url

    pages = {
        "https://www.myjobmag.co.ke/job/frontend-developer-intern-britam": Resp(
            200,
            '<a href="/apply-now/1412664">Britam on britam.taleo.net</a>',
            "https://www.myjobmag.co.ke/job/frontend-developer-intern-britam",
        ),
        "https://www.myjobmag.co.ke/apply-now/1412664": Resp(
            200, "", "https://britam.taleo.net/careersection/ke/jobdetail.ftl?job=38678"
        ),
        "https://britam.taleo.net/careersection/ke/jobdetail.ftl?job=38678": Resp(
            200, "<html><body>Apply</body></html>",
            "https://britam.taleo.net/careersection/ke/jobdetail.ftl?job=38678",
        ),
    }
    monkeypatch.setattr(
        direct_links, "_fetch",
        lambda session, url, timeout: pages.get(url),
    )
    result = direct_links.resolve_job_link(
        "https://www.myjobmag.co.ke/job/frontend-developer-intern-britam"
    )
    assert result["status"] == "resolved"
    assert result["direct_url"] == (
        "https://britam.taleo.net/careersection/ke/jobdetail.ftl?job=38678"
    )


def test_unresolved_google_rows_are_retried_even_if_checked_recently(tmp_path, monkeypatch):
    from app.db import init_db as _init
    db_path = str(tmp_path / "retry.db")
    _init(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO jobs (url, title, company, source, description,
               first_seen, last_seen, direct_url, direct_url_status,
               direct_url_resolved_at)
           VALUES (?, ?, ?, ?, ?, 't', 't', '', 'unresolved', ?)""",
        (
            "https://www.google.com/search?q=Unknown+Role+Acme&ibp=htl;jobs&docid=x",
            "Unknown Role", "Acme Ltd", "GoogleJobs", "Some duties.",
            "2026-12-25T19:30:00Z",
        ),
    )
    conn.commit()
    conn.close()
    stats = direct_links.resolve_database_links(
        db_path, source="GoogleJobs", max_workers=1, dry_run=True
    )
    assert stats["checked"] == 1
    assert stats["skipped_cached"] == 0
    assert stats["unresolved"] == 1

def test_resolver_marks_expired_cross_source_candidate(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path)
    monkeypatch.setattr(
        direct_links, "resolve_job_link",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no network")),
    )
    monkeypatch.setattr(
        direct_links, "_validate_posting_page",
        lambda *a, **kw: {"status": "expired", "reason": "posting_expired"},
    )
    stats = direct_links.resolve_database_links(
        db_path, source="GoogleJobs", max_workers=1
    )
    assert stats["checked"] == 1
    assert stats["expired"] == 1
    assert stats["resolved"] == 0
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT direct_url, direct_url_status FROM jobs WHERE source='GoogleJobs'"
    ).fetchone()
    conn.close()
    assert row == ("", "expired")
