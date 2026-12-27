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


def _mkjob(url, title, company, desc, *, location="Nairobi", posted="2026-12-20",
           source="Board", verified=0):
    return {
        "url": url, "title": title, "company": company, "location": location,
        "description": desc, "date_posted": posted, "source": source,
        "first_seen": posted + "T00:00:00Z", "last_seen": posted + "T00:00:00Z",
        "job_id": "", "date_verified": verified, "date_source": "",
        "verified_at": "",
    }


FULL_DESC = (
    "We are seeking an experienced professional to design develop test and maintain "
    "reliable systems collaborate with cross functional teams document technical "
    "decisions support production operations analyse problems communicate clearly "
    "with stakeholders and deliver high quality results for clients across Kenya "
    "and the wider region while upholding professional standards and continuous learning. "
) * 2


def test_dedupe_matches_aliases_decorations_levels_and_qualified_titles():
    cases = [
        (
            _mkjob("https://a.test/1", "Technical Support Agent (L2)", "Influx. Inc",
                   FULL_DESC, location=""),
            _mkjob("https://b.test/1", "Technical Support Agent (Tier 2)", "Influx",
                   FULL_DESC),
            "L2 / Tier 2 normalize to the same level",
        ),
        (
            _mkjob("https://a.test/2",
                   "Customer & Technical Support Officer Application at Medbook Kenya Limited",
                   "Medbook Kenya Limited", "Medbook Africa is on a mission to transform healthcare ...",
                   location="Kenya", posted="2026-12-01"),
            _mkjob("https://b.test/2", "Customer & Technical Support Officer",
                   "Medbook Kenya Limited",
                   "About the Role You will support clients troubleshoot system issues ...",
                   posted="2026-12-04"),
            "board-added 'Application at <company>' decoration",
        ),
        (
            _mkjob("https://a.test/3", "ServiceNow Developer NGO Job IRC", "IRC",
                   "IT Jobs. IRC Jobs. ServiceNow Developer supporting administration ...",
                   posted="2026-11-30"),
            _mkjob("https://b.test/3", "ServiceNow Developer",
                   "International Rescue Committee", FULL_DESC, posted="2026-12-04"),
            "acronym + decoration 'NGO Job IRC'",
        ),
        (
            _mkjob("https://a.test/4", "Senior IT & Odoo Developer (200K)",
                   "Corporate Staffing", "Job title: Senior IT & Odoo Developer Reports to ...",
                   posted="2026-12-13"),
            _mkjob("https://b.test/4", "Senior IT & Odoo Developer",
                   "Corporate Staffing", FULL_DESC, posted="2026-12-12"),
            "compensation badge in parentheses",
        ),
        (
            _mkjob("https://a.test/5", "Programmes Officer East Africa",
                   "Paradigm Initiative",
                   FULL_DESC + " The Programmes Officer coordinates planning implementation "
                   "monitoring reporting advocacy research fundraising and stakeholder "
                   "engagement for digital rights and digital inclusion programmes.",
                   posted="2026-12-22"),
            _mkjob("https://b.test/5", "Programmes Officer – East Africa (Kenya-based)",
                   "PARADIGM INITIATIVE.",
                   "We are looking for a Programmes Officer East Africa. The role is based in "
                   "Kenya and coordinates planning implementation monitoring reporting "
                   "advocacy research fundraising and stakeholder engagement ...",
                   posted="2026-12-25"),
            "meta location qualifier confirmed by snippet",
        ),
        (
            _mkjob("https://a.test/6", "Sales Associate", "Adept Systems",
                   FULL_DESC + " The Sales Associate helps customers choose fashion retail "
                   "products, provides styling advice, processes transactions and maintains "
                   "store displays at the Giovane Gentile store.", posted="2026-12-18"),
            _mkjob("https://b.test/6", "Sales Associate - Fashion Retail", "Adept Systems",
                   "About the role Adept Systems is hiring a Sales Associate for its fashion "
                   "retail store. The associate helps customers choose products, achieves "
                   "individual sales targets and supports store operations with styling advice, "
                   "transactions and stock management.", posted="2026-12-05"),
            "base-vs-qualified title confirmed by matching role description",
        ),
        (
            _mkjob("https://a.test/7", "Fullstack Developer", "Britam",
                   FULL_DESC + " Build responsive web applications using Flutter, Next.js, "
                   "Go and Python, design APIs, maintain databases and collaborate on code "
                   "quality, testing and deployment pipelines.", posted="2026-12-22"),
            _mkjob("https://b.test/7", "Fullstack Developer (Flutter, Next.js, Go, Python)",
                   "Britam",
                   "About the role Britam is looking for a Full-Stack Developer to design, "
                   "build and maintain cross-platform mobile apps with Flutter, web interfaces "
                   "with Next.js and backend services with Go and Python, including APIs, "
                   "databases, testing and CI/CD pipelines.", posted="2026-12-04"),
            "technology stack qualifier confirmed by description",
        ),
    ]
    for a, b, label in cases:
        verdict = mt.classify_pair(a, b)
        assert verdict == "duplicate", (label, verdict)


def test_dedupe_handles_publisher_alias_and_near_identical_description():
    # Board puts the publisher name in the company field, while the actual
    # employer is named in both descriptions.
    relief = _mkjob(
        "https://a.test/relief", "Research Associate", "Relief Web",
        "Research, teaching & training - We are hiring Research Associate LOCATION: "
        "Nairobi, Kenya. Laterite is looking for an experienced Research Associate "
        "with strong quantitative qualitative and mixed methods research skills to "
        "manage projects design technical approaches and support field teams ...",
        posted="2026-12-05",
    )
    laterite = _mkjob(
        "https://b.test/laterite", "Research Associate - Kenya", "Laterite",
        FULL_DESC + " Laterite was founded in 2010 and our Nairobi office opened in 2018. "
        "Our project portfolio is varied and ranges from data collection to full-cycle "
        "research. As a Research Associate based in our Kenya office you will manage "
        "several research projects, coordinate project teams, ensure implementation "
        "according to protocols, manage budgets and timelines and design technical approaches.",
        posted="2026-11-26",
    )
    assert mt.classify_pair(relief, laterite) == "duplicate"

    # Different company labels, but the full description names Zenrows as the
    # employer and is otherwise the same job.
    same_desc = (FULL_DESC + " Zenrows is the web data infrastructure for AI. "
                 "Zenrows helps developers extract and structure data at scale. " + " ".join(
        f"unique role detail {word} for the Zenrows platform engineering team"
        for word in ("alpha", "beta", "gamma", "delta", "epsilon", "zeta")
    ))
    a = _mkjob("https://a.test/same", "Staff Software Engineer", "WeRemoto",
               same_desc, source="GoogleJobs")
    b = _mkjob("https://b.test/same", "Staff Software Engineer", "Zenrows",
               same_desc, source="GoogleJobs")
    assert mt.classify_pair(a, b) == "duplicate"

    # A company field equal to a job-board source name is an aggregator alias.
    c = _mkjob("https://c.test/source", "Distributed Systems Engineer",
               "BrighterMonday", FULL_DESC, source="GoogleJobs", posted="2026-12-21")
    d = _mkjob("https://d.test/source", "Distributed Systems Engineer",
               "Canonical", "The role entails automated testing infrastructure and "
               "reliability validation for cloud orchestration tools and applications ...",
               source="BrighterMonday", posted="2026-12-08")
    assert mt.classify_pair(c, d) == "duplicate"


def test_dedupe_keeps_distinct_roles_grades_locations_and_boilerplate():
    boilerplate = (
        "Our organisation operates across multiple countries and teams. This position "
        "offers a competitive salary, health benefits, flexible working arrangements and "
        "opportunities for professional development in a collaborative environment. "
        "Applications are reviewed on a rolling basis and only shortlisted candidates "
        "will be contacted for interviews. " * 2
    )
    positives = [
        (
            _mkjob("https://a.test/sre", "Senior Site Reliability Engineer", "Canonical",
                   "Canonical is a provider of open source software. Our platform is used "
                   "in breakthrough initiatives such as public cloud, data science, AI and "
                   "IoT. We are hiring a Senior Site Reliability Engineer for next generation "
                   "operations at scale using pure Python infrastructure as code, from bare "
                   "metal to containers and applications. Our goal is to perfect enterprise "
                   "operations and automate dependable infrastructure across distributed data "
                   "centres and cloud environments. " * 2),
            _mkjob("https://b.test/sre", "Senior Site Reliability Engineer - Public Cloud",
                   "Canonical",
                   "We need an experienced engineer to drive reliability and resilience of "
                   "the public cloud image delivery system and archive mirrors. The role owns "
                   "operational practice and infrastructure lifecycle, designs scalable "
                   "deployment pipelines, uses Terraform GitHub Actions Juju and observability "
                   "frameworks, prepares release verification and supports on-call rotations "
                   "for regional image publication. " * 2),
            "generic SRE vs Public Cloud role",
        ),
        (
            _mkjob("https://a.test/bsa1", "Business Solutions Architect - Finance", "Naivas",
                   boilerplate),
            _mkjob("https://b.test/bsa2", "Business Solutions Architect - Loyalty and CRM",
                   "Naivas", boilerplate),
            "two qualified architecture roles",
        ),
        (
            _mkjob("https://a.test/ra1", "Research Assistant - Governance Division", "KIPPRA",
                   boilerplate),
            _mkjob("https://b.test/ra2", "Research Assistant - Macroeconomics Division",
                   "KIPPRA", boilerplate),
            "two research divisions",
        ),
        (
            _mkjob("https://a.test/net2", "Senior Backend Engineer II (.NET)", "M-KOPA",
                   boilerplate),
            _mkjob("https://b.test/net3", "Senior Backend Engineer III (.NET)", "M-KOPA",
                   boilerplate),
            "different engineering grades II vs III",
        ),
        (
            _mkjob("https://a.test/pmo", "Programme Management Officer", "United Nations",
                   boilerplate),
            _mkjob("https://b.test/pmo-p3",
                   "Programme Management Officer (Fixed Term Limited) P3", "United Nations",
                   boilerplate),
            "grade P3 vs ungraded role",
        ),
        (
            _mkjob("https://a.test/maas", "Senior Software Engineer - MAAS", "Canonical",
                   boilerplate),
            _mkjob("https://b.test/k8s",
                   "Senior Software Engineer - Python/Golang - Kubernetes", "Canonical",
                   boilerplate),
            "different product teams",
        ),
        (
            _mkjob("https://a.test/ml1", "Machine Learning Engineer", "Placements24",
                   FULL_DESC, location="Nyeri"),
            _mkjob("https://b.test/ml2", "Machine Learning Engineer", "Placements24",
                   FULL_DESC, location="Meru"),
            "same role in different towns Nyeri vs Meru",
        ),
        (
            _mkjob("https://a.test/sales", "Field Sales Associate", "Keep IT Cool",
                   FULL_DESC, location="Nairobi"),
            _mkjob("https://b.test/sales-kisumu", "Field Sales Associate - Kisumu",
                   "Keep IT Cool", FULL_DESC, location="Kisumu"),
            "same role advertised for Kisumu vs Nairobi",
        ),
        (
            _mkjob("https://a.test/ld", "Learning and Development Intern", "One Acre Fund",
                   "About One Acre Fund Founded in 2006 we equip smallholder farmers with "
                   "farm supplies seedlings credit and training across nine countries ..."),
            _mkjob("https://b.test/gld", "Global Learning and Development Intern",
                   "One Acre Fund",
                   "About One Acre Fund Founded in 2006 we equip smallholder farmers with "
                   "farm supplies seedlings credit and training across nine countries ..."),
            "global vs local intern with identical truncated boilerplate",
        ),
    ]
    for a, b, label in positives:
        verdict = mt.classify_pair(a, b)
        assert verdict is None, (label, verdict)


def test_dedupe_merges_remote_and_multi_location_variants():
    a = _mkjob("https://a.test/remote", "Senior Software Engineer - Python/Golang - Kubernetes",
               "Canonical", FULL_DESC, location="Kenya (+182 others)", posted="2026-12-08")
    b = _mkjob("https://b.test/remote", "Senior Software Engineer - Python/Golang - Kubernetes",
               "Canonical", FULL_DESC, location="Nairobi, Nairobi County, Kenya",
               posted="2026-12-24")
    assert mt.classify_pair(a, b) == "duplicate"


def test_run_main_auto_dedupes_after_scrape(tmp_path, monkeypatch):
    import argparse
    import run

    db_path = str(tmp_path / "jobs.db")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    desc = (
        "We are looking for a software engineer to build web applications, design "
        "APIs, maintain databases, write automated tests, review code and work with "
        "product teams to deliver reliable services for clients across Kenya."
    ) * 3
    jobs = [
        _mkjob("https://a.test/scrape-1", "Software Engineer", "Acme",
               desc, posted="2026-12-25", source="Work.ke"),
        _mkjob("https://b.test/scrape-2", "Software Engineer", "Acme",
               desc, posted="2026-12-25", source="BrighterMonday"),
    ]
    args = argparse.Namespace(
        keywords_file=None, keywords="software engineer", days=30,
        output=str(out_dir), skip_jobspy=False, skip_kenya=False,
        nontech=False, skip_verify=False, dump_json=None, db=db_path,
    )
    monkeypatch.setattr(run, "parse_args", lambda: args)
    monkeypatch.setattr(run, "scrape_jobs", lambda *a, **kw: jobs)
    import app.direct_links as direct_links
    import app.application_method as application_method
    monkeypatch.setattr(direct_links, "resolve_database_links",
                        lambda *a, **kw: {})
    monkeypatch.setattr(application_method, "enrich_database_methods",
                        lambda *a, **kw: {})
    run.main()
    conn = get_db(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    finally:
        conn.close()


def test_canonical_url_preserves_whatjobs_job_fragments_in_dedupe():
    import maintenance as mt
    base = "https://en-ke.whatjobs.com/jobs/technology-in-kenya"
    a = {
        "url": base + "#job-4206089",
        "title": "Senior Software Engineer - AI Platform",
        "company": "KES160,000 per year", "location": "Kenya",
        "description": "Build AI platform systems in Python and cloud infrastructure.",
    }
    b = {
        "url": base + "#job-4200003",
        "title": "Senior Software Engineer - AI/ML",
        "company": "KES220,000 per year", "location": "Kenya",
        "description": "Build machine learning systems and data pipelines.",
    }
    assert mt.canonical_url(a["url"]).endswith("#job-4206089")
    assert mt.canonical_url(b["url"]).endswith("#job-4200003")
    assert mt.classify_pair(a, b) is None
    assert mt.classify_pair(a, dict(a)) == "duplicate"
    clusters, _ = mt.find_duplicate_clusters([a, b])
    assert clusters == []
