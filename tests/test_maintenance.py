import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import maintenance as mt  # noqa: E402
from app.db import get_db, init_db_conn  # noqa: E402


class FakeResp:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text


def make_db(tmp_path):
    path = str(tmp_path / "jobs.db")
    conn = get_db(path)
    init_db_conn(conn)
    conn.execute(
        "INSERT INTO users (email, name, password_hash) VALUES ('u@example.com', 'U', 'x')"
    )
    conn.commit()
    conn.close()
    return path


def insert_job(conn, **kw):
    now = "2026-12-25T00:00:00Z"
    row = {
        "url": "", "title": "", "company": "", "location": "",
        "date_posted": "", "source": "Test", "description": "",
        "first_seen": now, "last_seen": now, "job_id": "",
        "date_verified": 0, "date_source": "", "verified_at": "",
    }
    row.update(kw)
    conn.execute(
        """INSERT INTO jobs
           (url, title, company, location, date_posted, source, description,
            first_seen, last_seen, job_id, date_verified, date_source, verified_at)
           VALUES (:url, :title, :company, :location, :date_posted, :source, :description,
                   :first_seen, :last_seen, :job_id, :date_verified, :date_source, :verified_at)""",
        row,
    )


def test_extract_detail_info_prefers_jobposting_and_itemprop():
    html = """
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"JobPosting","title":"Data Analyst",
     "datePosted":"2026-12-22T08:00:00Z","hiringOrganization":{"name":"Acme"},
     "jobLocation":{"address":{"addressLocality":"Nairobi","addressCountry":"KE"}}}
    </script>
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"WebPage","datePublished":"2019-04-19T15:20:34+03:00"}
    </script>
    """
    info = mt.extract_detail_info(html, now=datetime(2026, 12, 25))
    assert info["date_posted"] == "2026-12-22"
    assert info["date_source"] == "jsonld_jobposting"
    assert info["title"] == "Data Analyst"
    assert info["company"] == "Acme"
    assert "Nairobi" in info["location"]

    # WebPage datePublished must not be mistaken for the job's posted date.
    html2 = """
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"WebPage","datePublished":"2019-04-19T15:20:34+03:00"}
    </script>
    <div itemprop="datePosted" style="display:none">2026-12-24T09:47:29+00:00</div>
    """
    info2 = mt.extract_detail_info(html2, now=datetime(2026, 12, 25))
    assert info2["date_posted"] == "2026-12-24"
    assert info2["date_source"] == "itemprop_datePosted"

    html3 = '<script>window.__DATA__ = {"datePosted": "2026-12-23T00:00:00Z"}</script>'
    info3 = mt.extract_detail_info(html3, now=datetime(2026, 12, 25))
    assert info3["date_posted"] == "2026-12-23"
    assert info3["date_source"] == "embedded_datePosted"


def test_verify_linkedin_uses_guest_endpoint_and_relative_date(monkeypatch):
    seen = []

    def fake_fetch(url, timeout=None, session=None):
        seen.append(url)
        return FakeResp(200, '<span class="posted-time-ago__text posted-time-ago__text--new topcard__flavor--metadata"> 2 days ago </span>')

    monkeypatch.setattr(mt, "_fetch", fake_fetch)
    job = {"url": "https://www.linkedin.com/jobs/view/4489645110",
           "title": "Dev", "company": "X", "location": "Kenya",
           "date_posted": "2026-12-20", "source": "JobSpy/Linkedin",
           "description": "desc"}
    out = mt.verify_job_detail(job, now=datetime(2026, 12, 25))
    assert "jobs-guest/jobs/api/jobPosting/4489645110" in seen[0]
    assert out["date_posted"] == "2026-12-23"
    assert out["date_verified"] == 1
    assert out["date_source"].startswith("linkedin_relative")


def test_verify_jobs_drops_verified_stale_and_flags_unverified(monkeypatch):
    def fake_fetch(url, timeout=None, session=None):
        if "old" in url:
            return FakeResp(200, '<script type="application/ld+json">'
                '{"@type":"JobPosting","datePosted":"2026-11-01T00:00:00Z"}</script>')
        if "nodate" in url:
            return FakeResp(200, "<html><body>No date here</body></html>")
        if "fail" in url:
            raise mt.requests.Timeout("timed out")
        return FakeResp(200, '<script type="application/ld+json">'
            '{"@type":"JobPosting","datePosted":"2026-12-24T00:00:00Z"}</script>')

    monkeypatch.setattr(mt, "_fetch", fake_fetch)
    now = datetime(2026, 12, 25)
    jobs = [
        {"url": "https://x.test/old", "title": "Old", "company": "A", "location": "Nairobi",
         "date_posted": "2026-12-20", "source": "T", "description": ""},
        {"url": "https://x.test/nodate", "title": "NoDate", "company": "A", "location": "Nairobi",
         "date_posted": "2026-12-24", "source": "T", "description": ""},
        {"url": "https://x.test/fail", "title": "Fail", "company": "A", "location": "Nairobi",
         "date_posted": "2026-12-24", "source": "T", "description": ""},
        {"url": "https://x.test/fresh", "title": "Fresh", "company": "A", "location": "Nairobi",
         "date_posted": "", "source": "T", "description": ""},
    ]
    kept, stats = mt.verify_jobs(jobs, days_limit=7, max_workers=2, now=now,
                                 timeout=1, log=mt.lgr)
    urls = [j["url"] for j in kept]
    assert "https://x.test/old" not in urls  # actual detail date is stale
    assert "https://x.test/nodate" in urls
    assert "https://x.test/fail" in urls
    fresh = [j for j in kept if j["url"] == "https://x.test/fresh"][0]
    assert fresh["date_posted"] == "2026-12-24" and fresh["date_verified"] == 1
    no_date = [j for j in kept if j["url"] == "https://x.test/nodate"][0]
    assert no_date["date_verified"] == 0 and no_date["date_source"] == "no_date_on_detail"
    assert stats["stale_dropped"] == 1
    assert stats["verified"] == 2  # old (verified stale) + fresh
    assert stats["unverified"] == 2


DESC = ("We are seeking an experienced engineer to build scalable Python and Flask "
        "REST APIs, design PostgreSQL schemas, deploy on AWS with Docker and CI/CD, "
        "and collaborate with product and design teams in Nairobi Kenya.")


def test_dedupe_merges_duplicates_migrates_user_data_and_keeps_repost(tmp_path):
    db_path = make_db(tmp_path)
    conn = get_db(db_path)
    insert_job(conn, url="https://a.example/job", title="Senior Python Developer",
               company="Acme Kenya Ltd", location="Nairobi, Kenya",
               date_posted="2026-12-20", source="Work.ke",
               description=DESC + " Extra details about the team and benefits.",
               date_verified=1, first_seen="2026-12-20T00:00:00Z",
               last_seen="2026-12-25T00:00:00Z")
    insert_job(conn, url="https://b.example/job", title="Senior Python Developer",
               company="Acme Limited", location="Nairobi",
               date_posted="2026-12-21", source="BrighterMonday",
               description=DESC, date_verified=0,
               first_seen="2026-12-21T00:00:00Z",
               last_seen="2026-12-25T00:00:00Z")
    # Same role but posted ~2.5 months earlier -> valid repost, keep both.
    insert_job(conn, url="https://c.example/old-repost", title="Senior Python Developer",
               company="Acme Kenya Ltd", location="Nairobi, Kenya",
               date_posted="2026-10-01", source="TestBoard",
               description=DESC, first_seen="2026-10-01T00:00:00Z")
    # Different company -> not duplicate.
    insert_job(conn, url="https://d.example/job", title="Senior Python Developer",
               company="Different Corp", location="Nairobi, Kenya",
               date_posted="2026-12-20", source="Work.ke", description=DESC)
    # Different role -> not duplicate.
    insert_job(conn, url="https://e.example/job", title="Marketing Manager",
               company="Acme Kenya Ltd", location="Nairobi, Kenya",
               date_posted="2026-12-20", source="Work.ke", description=DESC)
    conn.execute(
        "INSERT INTO job_status (user_id, url, status, updated_at) VALUES (1, 'https://b.example/job', 'applied', '2026-12-22')"
    )
    conn.execute(
        """INSERT INTO generated_documents
           (user_id, job_url, cv_text, cover_letter_text, email_subject, email_body,
            cv_pdf_path, cover_pdf_path, provider, model)
           VALUES (1, 'https://b.example/job', 'cv', 'cl', 's', 'b', '/tmp/cv.pdf', '/tmp/cl.pdf', 'p', 'm')"""
    )
    conn.commit()
    conn.close()

    stats = mt.dedupe_database(db_path, repost_window_days=21, dry_run=False, log=mt.lgr)
    assert stats["removed"] == 1
    assert stats["reposts_kept"] >= 1
    assert stats["clusters"] == 1

    conn = get_db(db_path)
    urls = {r[0] for r in conn.execute("SELECT url FROM jobs")}
    assert "https://b.example/job" not in urls
    assert "https://a.example/job" in urls
    assert "https://c.example/old-repost" in urls  # repost kept
    assert "https://d.example/job" in urls and "https://e.example/job" in urls
    status = conn.execute(
        "SELECT status FROM job_status WHERE url = 'https://a.example/job'"
    ).fetchone()
    assert status and status[0] == "applied"
    doc = conn.execute(
        "SELECT job_url FROM generated_documents WHERE user_id = 1"
    ).fetchone()
    assert doc and doc[0] == "https://a.example/job"
    conn.close()


def test_dedupe_dry_run_changes_nothing(tmp_path):
    db_path = make_db(tmp_path)
    conn = get_db(db_path)
    for url, title, desc in [("https://1.test/a", "Data Engineer", DESC),
                             ("https://2.test/b", "Data Engineer", DESC)]:
        insert_job(conn, url=url, title=title, company="Acme", location="Nairobi",
                   date_posted="2026-12-20", source="T", description=desc)
    conn.commit()
    conn.close()
    stats = mt.dedupe_database(db_path, dry_run=True, log=mt.lgr)
    assert stats["removed"] == 1
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    conn.close()


def test_verify_database_updates_dates_and_prunes_stale(tmp_path, monkeypatch):
    db_path = make_db(tmp_path)
    conn = get_db(db_path)
    insert_job(conn, url="https://old.test/1", title="Old", company="A",
               location="Nairobi", date_posted="2026-12-20", source="T",
               description="short old")
    insert_job(conn, url="https://recent.test/2", title="Recent", company="A",
               location="Nairobi", date_posted="", source="T",
               description="short recent")
    conn.commit()
    conn.close()

    monkeypatch.setattr(mt, "_now", lambda: datetime(2026, 12, 25))

    def fake_fetch(url, timeout=None, session=None):
        if "old.test" in url:
            return FakeResp(200, '<script type="application/ld+json">'
                '{"@type":"JobPosting","datePosted":"2026-10-01T00:00:00Z"}</script>')
        return FakeResp(200, '<script type="application/ld+json">'
            '{"@type":"JobPosting","datePosted":"2026-12-24T00:00:00Z"}</script>')

    monkeypatch.setattr(mt, "_fetch", fake_fetch)
    stats = mt.verify_database(db_path, days_limit=7, prune_stale=True,
                               max_workers=2, timeout=1, log=mt.lgr)
    assert stats["stale_found"] == 1
    assert stats["stale_pruned"] == 1
    conn = get_db(db_path)
    rows = conn.execute("SELECT url, date_posted, date_verified FROM jobs").fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0]["url"] == "https://recent.test/2"
    assert rows[0]["date_posted"] == "2026-12-24"
    assert rows[0]["date_verified"] == 1
