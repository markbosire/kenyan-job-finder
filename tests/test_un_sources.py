import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import run as run_module  # noqa: E402
from scrapers.oracle_jobs import DEFAULT_TENANTS as ORACLE_TENANTS, OracleJobs  # noqa: E402
from scrapers.un_aggregators import (  # noqa: E402
    Impactpool, UNJobnet, UNjobs, UNTalent, UNVacancies,
)
from scrapers.un_common import select_jobs  # noqa: E402
from scrapers.un_official import (  # noqa: E402
    FAOJobs, IAEAJobs, IFADJobs, ILOJobs, ITCJobs, TaleoJobsBase,
    UNAIDSJobs, UNCareers, UNOPSJobs, UNVolunteers, WIPOJobs,
)
from scrapers.worldbank import WorldBankJobs  # noqa: E402
from scrapers.workday_jobs import DEFAULT_TENANTS as WORKDAY_TENANTS  # noqa: E402


def _job(title, location="", description="", **extra):
    data = {
        "title": title,
        "company": "Org",
        "location": location,
        "url": "https://example.com/" + title.replace(" ", "-"),
        "date_posted": "2026-12-20",
        "source": "Test",
        "description": description,
        "job_id": title.replace(" ", "-"),
    }
    data.update(extra)
    return data


def test_select_jobs_prefers_kenya_remote_and_caps_global_title_matches():
    jobs = [
        _job("Policy Officer", "Nairobi, Kenya", "public policy research"),
        _job("Research Consultant", "Home Based", "policy analysis"),
        _job("Global Policy Advisor", "Geneva, Switzerland", "policy"),
        _job("Programme Officer", "Geneva, Switzerland", "mentions policy in text only"),
        _job("Old Policy Job", "Nairobi", "policy", date_posted="2026-01-01"),
    ]
    selected = select_jobs(
        jobs, ["Policy"], days_limit=45, max_global=5, source_name="Test"
    )
    titles = [job["title"] for job in selected]
    assert "Policy Officer" in titles
    assert "Research Consultant" in titles
    assert "Global Policy Advisor" in titles
    assert "Programme Officer" not in titles
    assert "Old Policy Job" not in titles

    capped = select_jobs(
        jobs + [_job(f"Global Policy {i}", "Geneva", "policy") for i in range(10)],
        ["Policy"], days_limit=45, max_global=3, source_name="Test",
    )
    global_count = sum(1 for j in capped if "Geneva" in j["location"])
    assert global_count <= 3


def test_uncareers_and_itc_split(monkeypatch):
    sample = [
        {
            "jobId": 123,
            "jobTitle": "Policy Officer",
            "jobDescription": "<p>Public policy research role in Nairobi.</p>",
            "dutyStation": [{"description": "NAIROBI"}],
            "startDate": "2026-12-20T00:00:00.000Z",
            "endDate": "2027-01-15T00:00:00.000Z",
            "jobLevel": "P-3",
            "dept": {"name": "United Nations Environment Programme"},
            "jf": {"Name": "Programme Management"},
        },
        {
            "jobId": 456,
            "jobTitle": "Trade Policy Adviser",
            "jobDescription": "<p>Trade policy advisory role.</p>",
            "dutyStation": [{"description": "GENEVA"}],
            "startDate": "2026-12-21T00:00:00.000Z",
            "endDate": "2027-02-01T00:00:00.000Z",
            "jobLevel": "P-4",
            "dept": {"name": "International Trade Centre"},
        },
    ]
    monkeypatch.setattr(UNCareers, "_fetch_listings", lambda self: sample)
    monkeypatch.setattr(ITCJobs, "_fetch_listings", lambda self: sample)

    un_jobs = UNCareers({"keywords": ["Policy"], "days_limit": 45}).scrape()
    assert len(un_jobs) == 1
    job = un_jobs[0]
    assert job["source"] == "UN Careers"
    assert job["company"] == "UNEP"
    assert job["location"] == "Nairobi"
    assert job["date_posted"] == "2026-12-20"
    assert "jobSearchDescription/123" in job["url"]
    assert "Application deadline: 2027-01-15" in job["description"]

    itc_jobs = ITCJobs({"keywords": ["Trade Policy"], "days_limit": 45}).scrape()
    assert len(itc_jobs) == 1
    assert itc_jobs[0]["source"] == "ITC"
    assert itc_jobs[0]["company"] == "International Trade Centre"
    assert itc_jobs[0]["location"] == "Geneva"


def test_unv_parsing_location_and_youth_note():
    scraper = UNVolunteers({"keywords": ["Programme"], "days_limit": 45})
    rec = {
        "id": 99,
        "name": "\u200bProgramme Support Officer",
        "hostEntity": {"name": "UNFPA Kenya"},
        "country": {"shortDescription": "Kenya"},
        "dutyStations": [{"label": "Nairobi"}],
        "workLocation": {"label": "On UN premises"},
        "volunteerType": {"label": "National"},
        "categoryName": {"label": "Specialist UCoS from Apr2026"},
        "publishDate": "2026-12-22T10:00:00Z",
        "sourcingEndDate": "2027-01-05T00:00:00Z",
        "taskDescription": "<p>Support the youth volunteer programme for ages 18-29.</p>",
    }
    job = scraper._parse_record(rec)
    assert job["title"] == "Programme Support Officer"
    assert job["source"] == "UN Volunteers"
    assert job["location"] == "Nairobi, Kenya"
    assert job["url"] == "https://app.unv.org/opportunities/99"
    assert job["date_posted"] == "2026-12-22"
    assert "youth" in job["description"].lower()

    remote_national = dict(rec)
    remote_national["country"] = {"shortDescription": "India"}
    remote_national["workLocation"] = {"label": "Remote"}
    remote_job = scraper._parse_record(remote_national)
    assert "Remote" not in remote_job["location"]
    assert remote_job["location"] == "India (National)"

    remote_intl = dict(rec)
    remote_intl["country"] = {"shortDescription": "Kenya"}
    remote_intl["workLocation"] = {"label": "Remote"}
    remote_intl["volunteerType"] = {"label": "International"}
    intl_job = scraper._parse_record(remote_intl)
    assert intl_job["location"] == "Remote - Kenya"


def test_successfactors_rss_parser_and_location():
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item><title>Programme Officer (Nairobi, Kenya)</title>
        <description>&lt;p&gt;Duty Station: Nairobi. Policy and research work.&lt;/p&gt;</description>
        <pubDate>Sat, 20 Dec 2026 02:00:00 GMT</pubDate>
        <link>https://jobs.ilo.org/job/Nairobi-Programme-Officer/12345/?utm_source=rss</link></item>
      <item><title>Policy Consultant (Home Based, Remote)</title>
        <description>&lt;p&gt;Home-based policy research.&lt;/p&gt;</description>
        <pubDate>Sun, 21 Dec 2026 02:00:00 GMT</pubDate>
        <link>https://jobs.ilo.org/job/Remote-Policy-Consultant/67890/</link></item>
      <item><title>Finance Assistant (Geneva, Switzerland)</title>
        <description>&lt;p&gt;Finance work.&lt;/p&gt;</description>
        <pubDate>Mon, 22 Dec 2026 02:00:00 GMT</pubDate>
        <link>https://jobs.ilo.org/job/Geneva-Finance-Assistant/11111/</link></item>
    </channel></rss>"""
    scraper = ILOJobs({"keywords": ["Policy"], "days_limit": 45})
    jobs = scraper._parse_rss(xml)
    assert len(jobs) == 3
    by_title = {j["title"]: j for j in jobs}
    nairobi = by_title["Programme Officer (Nairobi, Kenya)"]
    assert nairobi["location"] == "Nairobi, Kenya"
    assert nairobi["source"] == "ILO"
    assert nairobi["job_id"] == "ilo-12345"
    assert nairobi["url"] == "https://jobs.ilo.org/job/Nairobi-Programme-Officer/12345/"
    assert nairobi["date_posted"] == "2026-12-20"

    selected = select_jobs(jobs, ["Policy"], 45, source_name="ILO")
    selected_titles = {j["title"] for j in selected}
    # Kenya job matches policy in description; remote policy title matches;
    # Geneva finance job is excluded.
    assert "Programme Officer (Nairobi, Kenya)" in selected_titles
    assert "Policy Consultant (Home Based, Remote)" in selected_titles
    assert "Finance Assistant (Geneva, Switzerland)" not in selected_titles


def test_taleo_payload_headers_and_detail_extraction():
    scraper = FAOJobs({"keywords": ["Policy"], "days_limit": 45})
    payload = scraper._search_payload(2)
    assert payload["pageNo"] == 2
    assert any(
        item["id"] == "LOCATION"
        for item in payload["filterSelectionParam"]["searchFilterSelections"]
    )
    headers = scraper._headers(scraper.PORTALS[0])
    assert headers["tzname"] == "Africa/Nairobi"
    assert "jobsearch.ftl" in headers["Referer"]

    assert scraper._parse_location_column('["Kenya-Nairobi"]') == "Nairobi, Kenya"
    assert scraper._parse_location_column('["CH-Geneva"]') == "Geneva, Switzerland"
    assert scraper._parse_location_column('["Various Locations-Various Locations"]') == "Various Locations"

    html = """
    <html><body>
      <input name="initialHistory" value="x!|!%3Ch2%3EDuties%3C/h2%3E%3Cp%3EPolicy%20research%20and%20analysis%3C/p%3E!|!2602577!|!Economist!|!%3Cp%3EApply%20by%20deadline%3C/p%3E" />
    </body></html>
    """
    desc = scraper._extract_detail_description(html)
    assert "Duties" in desc
    assert "Policy research and analysis" in desc
    assert "Apply by deadline" in desc


def test_unops_parsing(monkeypatch):
    scraper = UNOPSJobs({"keywords": ["Programme"], "days_limit": 45})
    card_html = """
    <article class="article article--result">
      <h3><a href="https://careers.unops.org/careersmarketplace/JobDetail/Programme-Associate/1234">Programme Associate</a></h3>
      <span class="list-item-Duty Station">Nairobi</span>
      <span class="list-item-Seniority Level">Associate</span>
      <span class="list-item-posted">08-Jan-2027</span>
      <div class="article__content">Programme support in Kenya.</div>
    </article>
    """
    card = scraper._parse_card(BeautifulSoup(card_html, "lxml").select_one("article"))
    assert card["title"] == "Programme Associate"
    assert card["location"] == "Nairobi"
    assert card["url"].endswith("/1234")

    detail_html = """
    <html><body><main>
      <div class="article__content__view__field">
        <div class="article__content__view__field__label">Position Title</div>
        <div class="article__content__view__field__value">Programme Associate</div>
      </div>
      <div class="article__content__view__field">
        <div class="article__content__view__field__label">Duty Station(s)</div>
        <div class="article__content__view__field__value">Nairobi</div>
      </div>
      <div class="article__content__view__field">
        <div class="article__content__view__field__label">Posting Start Date</div>
        <div class="article__content__view__field__value">17-Dec-2026</div>
      </div>
      <article class="article article--details"><div class="article__content">Programme and policy support.</div></article>
    </main></body></html>
    """

    class Resp:
        status_code = 200
        content = detail_html.encode("utf-8")

    monkeypatch.setattr(scraper.session, "get", lambda *a, **kw: Resp())
    job = scraper._parse_detail(card["url"], card)
    assert job["source"] == "UNOPS"
    assert job["title"] == "Programme Associate"
    assert job["location"] == "Nairobi"
    assert job["date_posted"] == "2026-12-17"
    assert "Programme and policy support" in job["description"]


def test_unaids_and_ifad_parsers():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <root><JobPositionInformation>
      <JobPositionTitle>Policy Adviser</JobPositionTitle>
      <JobPositionURL>hrd-cl-vac-view.asp?jobinfo_uid_c=39182&amp;vaclng=en</JobPositionURL>
      <JobPositionGrade>P4</JobPositionGrade>
      <JobPositionContractType>Fixed-term</JobPositionContractType>
      <JobPositionDutyStation>Geneva</JobPositionDutyStation>
      <JobPositionClosingDate>20270115</JobPositionClosingDate>
    </JobPositionInformation></root>"""
    jobs = UNAIDSJobs._parse_feed(xml)
    assert len(jobs) == 1
    job = jobs[0]
    assert job["source"] == "UNAIDS"
    assert job["job_id"] == "unaids-39182"
    assert job["location"] == "Geneva"
    assert "2027-01-15" in job["description"]
    assert "erecruit.unaids.org/public/" in job["url"]

    assert IFADJobs._is_maintenance("<h1>Scheduled maintenance</h1>")
    assert not IFADJobs._is_maintenance("<html><body>Jobs</body></html>")
    ifad_html = '<a href="/psc/IFHRPRDE/CAREERS/JOBS/c/x?JobOpeningId=2095&Page=HRS_APP_JBPST_FL">Programme Officer</a>'
    ifad_jobs = IFADJobs._parse_jobs(ifad_html)
    assert len(ifad_jobs) == 1
    assert ifad_jobs[0]["job_id"] == "ifad-2095"
    assert ifad_jobs[0]["source"] == "IFAD"


def test_worldbank_parser(monkeypatch):
    payload = {
        "status": "Success",
        "data": {
            "totalCount": 2,
            "requisitions": [
                {
                    "requisitionId": 39777,
                    "displayJobTitle": "Senior Policy Analyst",
                    "locations": [{"city": "Nairobi", "country": "KE"}],
                    "postingEffectiveDate": "12/20/2026",
                    "postingExpirationDate": "1/15/2027",
                    "externalDescription": "<p>Policy research role.</p>",
                },
                {
                    "requisitionId": 39778,
                    "displayJobTitle": "Finance Officer",
                    "locations": [{"city": "Washington", "country": "US"}],
                    "postingEffectiveDate": "12/21/2026",
                    "postingExpirationDate": "1/10/2027",
                    "externalDescription": "<p>Finance role.</p>",
                },
            ],
        },
    }

    class Resp:
        status_code = 200
        text = ""

        def json(self):
            return payload

    class Session:
        def get(self, *a, **kw):
            return Resp()

        def post(self, *a, **kw):
            return Resp()

    wb = WorldBankJobs({"keywords": ["Policy"], "days_limit": 45})
    wb.session = Session()
    monkeypatch.setattr(wb, "_get_token", lambda: "fake-token")
    jobs = wb.scrape()
    assert len(jobs) == 1
    job = jobs[0]
    assert job["source"] == "World Bank"
    assert job["location"] == "Nairobi, Kenya"
    assert job["url"] == (
        "https://worldbankgroup.csod.com/ux/ats/careersite/1/"
        "home/requisition/39777?c=worldbankgroup"
    )
    assert job["date_posted"] == "2026-12-20"
    assert "Application deadline: 2027-01-15" in job["description"]


def test_workday_and_oracle_new_tenants():
    oracle_keys = {t["key"] for t in ORACLE_TENANTS}
    assert {"undp", "iom", "unwomen", "unfpa", "wmo", "icao"} <= oracle_keys
    workday_keys = {t["key"] for t in WORKDAY_TENANTS}
    assert {"wfp", "unhcr", "imf"} <= workday_keys
    imf = next(t for t in WORKDAY_TENANTS if t["key"] == "imf")
    assert imf.get("global") is True and imf.get("search_text") == ""

    # Oracle remote inclusion is opt-in per tenant.
    req = {
        "PrimaryLocation": "Home Based",
        "PrimaryLocationCountry": "U2",
        "Title": "Consultant",
    }
    assert OracleJobs._is_kenya(req) is False
    assert OracleJobs._is_kenya(req, include_remote=True) is True


def test_unjobs_and_unjobnet_parsers():
    list_html = """
    <article><div class="job" id="1">
      <a class="jtitle" href="https://unjobs.org/vacancies/123">Programme Officer</a><br/>
      UNEP - United Nations Environment Programme<br/>
      Updated: <time datetime="2026-12-24T10:00:00Z">today</time>
    </div><div class="job" id="2">
      <a class="jtitle" href="https://unjobs.org/vacancies/456">Research Analyst</a><br/>
      WFP - World Food Programme<br/>
      Updated: <time datetime="2026-12-23T10:00:00Z">yesterday</time>
    </div></article>
    """
    uj = UNjobs({"keywords": ["Policy"], "days_limit": 45})
    cards = uj._parse_listing(BeautifulSoup(list_html, "lxml"))
    assert len(cards) == 2
    assert cards[0]["source"] == "UNjobs"
    assert cards[0]["company"] == "UNEP - United Nations Environment Programme"
    detail_html = """
    <html><body>
      <div class="fp-snippet">Policy research role in Nairobi.</div>
      <ul>
        <li class="list-group-item">Organization: UNEP - United Nations Environment Programme</li>
        <li class="list-group-item">Country: Kenya</li>
        <li class="list-group-item">City: Nairobi</li>
      </ul>
    </body></html>
    """
    job = uj._parse_detail(detail_html, cards[0])
    assert job["location"] == "Nairobi, Kenya"
    assert "Policy research" in job["description"]

    jn = UNJobnet({"keywords": ["Policy"], "days_limit": 45})
    jn_html = """
    <div class="row job">
      <a href="/jobs/detail/abc">Policy Officer</a>
      <a class="link-dark" href="/organizations/UNEP">United Nations Environment Programme</a>
      <a href="/countries/Kenya">Kenya</a>
    </div>
    """
    jn_cards = jn._parse_listing(BeautifulSoup(jn_html, "lxml"))
    assert len(jn_cards) == 1
    assert jn_cards[0]["source"] == "UNJobnet"
    assert jn_cards[0]["location"] == "Kenya"
    ld_html = """
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"JobPosting",
     "title":"Policy Officer","description":"<p>Policy research in Kenya.</p>",
     "datePosted":"2026-12-22T08:00:00-05:00","validThrough":"2027-01-05T04:59:59+00:00",
     "identifier":{"@type":"PropertyValue","value":"91734500"},
     "hiringOrganization":{"@type":"Organization","name":"UNEP"},
     "jobLocation":{"@type":"Place","address":{"addressLocality":"Nairobi","addressCountry":"KE"}}}
    </script>
    """
    jn_job = jn._parse_detail(ld_html, jn_cards[0])
    assert jn_job["job_id"] == "unjobnet-91734500"
    assert jn_job["company"] == "UNEP"
    assert jn_job["location"] == "Nairobi, KE"
    assert jn_job["date_posted"] == "2026-12-22"


def test_unvacancies_untalent_impactpool_parsers():
    uv = UNVacancies({"keywords": ["Policy"], "days_limit": 45})
    entry = {
        "id": 49070,
        "slug": "policy-analyst-123",
        "title": "Policy Analyst",
        "organization_name": "UNEP",
        "primary_location": "Nairobi, Kenya",
        "posted_at": "2026-12-24T00:00:00Z",
        "deadline": "2027-01-11T00:00:00Z",
        "summary": "Policy research and analysis.",
        "job_family": "Policy",
    }
    job = uv._job_from_api(entry)
    assert job["source"] == "UNVacancies"
    assert job["job_id"] == "unvacancies-49070"
    assert job["url"] == "https://unvacancies.org/jobs/policy-analyst-123"
    assert job["date_posted"] == "2026-12-24"

    ut = UNTalent({"keywords": ["Policy"], "days_limit": 45})
    ut_html = """
    <div class="job-card">
      <div class="organisation"><div><a href="/orgs/unep">UNEP - Environment Programme</a></div></div>
      <div class="job-title"><h1><a href="https://untalent.org/jobs/policy-officer-1">Policy Officer</a></h1></div>
      <div class="locations">Nairobi ( Kenya )</div>
      <div class="tags"><a class="tag">Mid</a><a class="tag">Policy</a></div>
    </div>
    """
    cards = ut._parse_listing(BeautifulSoup(ut_html, "lxml"))
    assert len(cards) == 1
    assert cards[0]["source"] == "UNTalent"
    assert cards[0]["company"] == "UNEP - Environment Programme"
    assert cards[0]["location"] == "Nairobi ( Kenya )"
    ut_detail = """
    <script type="application/ld+json">
    {"@type":"JobPosting","title":"Policy Officer","datePosted":"2026-12-24T11:40:34+00:00",
     "validThrough":"2027-01-10T04:59:59+00:00","description":"Policy research and analysis.",
     "jobLocation":[{"@type":"Place","name":"Nairobi","address":{"addressLocality":"Nairobi","addressCountry":"KE"}}]}
    </script>
    """
    ut_job = ut._parse_detail(ut_detail, cards[0])
    assert ut_job["date_posted"] == "2026-12-24"
    assert "Application deadline: 2027-01-10" in ut_job["description"]
    assert ut_job["location"] == "Nairobi, KE"

    ip = Impactpool({"keywords": ["Policy"], "days_limit": 45})
    ip_html = """
    <div class="job">
      <a href="/jobs/1255743">
        <h3>Policy Analyst</h3>
        <div class="ip-typography">UNEP - United Nations Environment Programme</div>
        <div class="ip-typography">Nairobi</div>
        <div class="ip-typography">CON</div>
      </a>
    </div>
    """
    ip_cards = ip._parse_listing(BeautifulSoup(ip_html, "lxml"))
    assert len(ip_cards) == 1
    assert ip_cards[0]["source"] == "Impactpool"
    assert ip_cards[0]["title"] == "Policy Analyst"
    assert ip_cards[0]["company"] == "UNEP - United Nations Environment Programme"
    assert ip_cards[0]["location"] == "Nairobi"
    ip_detail = """
    <html><head><title>Policy Analyst | UNEP</title></head><body>
      <div id="job-description">Application deadline: January 11, 2027
      Policy research and analysis in Nairobi.</div>
    </body></html>
    """
    ip_job = ip._parse_detail(ip_detail, ip_cards[0])
    assert "Application deadline: 2027-01-11" in ip_job["description"]
    assert "Policy research" in ip_job["description"]


def test_new_sources_registered_in_run(monkeypatch):
    called = []

    class DummyScraper:
        def __init__(self, config):
            self.config = config

        def scrape(self):
            return []

    class FakeModule:
        def __init__(self, path):
            self.path = path

        def __getattr__(self, name):
            called.append(f"{self.path}.{name}")
            return DummyScraper

    def fake_import(path):
        return FakeModule(path)

    monkeypatch.setattr(run_module.importlib, "import_module", fake_import)
    run_module.run_kenya_scrapers({"keywords": [], "days_limit": 0})
    expected = {
        "scrapers.un_official.UNCareers",
        "scrapers.un_official.ITCJobs",
        "scrapers.un_official.UNVolunteers",
        "scrapers.un_official.ILOJobs",
        "scrapers.un_official.UNESCOJobs",
        "scrapers.un_official.ITUJobs",
        "scrapers.un_official.UNIDOJobs",
        "scrapers.un_official.FAOJobs",
        "scrapers.un_official.WHOJobs",
        "scrapers.un_official.IAEAJobs",
        "scrapers.un_official.WIPOJobs",
        "scrapers.un_official.UNOPSJobs",
        "scrapers.un_official.UNAIDSJobs",
        "scrapers.un_official.IFADJobs",
        "scrapers.worldbank.WorldBankJobs",
        "scrapers.un_aggregators.UNjobs",
        "scrapers.un_aggregators.UNJobnet",
        "scrapers.un_aggregators.UNVacancies",
        "scrapers.un_aggregators.UNTalent",
        "scrapers.un_aggregators.Impactpool",
    }
    assert expected <= set(called)
