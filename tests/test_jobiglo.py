import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scrapers.jobiglo import Jobiglo, parse_job_detail  # noqa: E402


JOBIGLO_DETAIL_HTML = """
<!doctype html><html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"JobPosting",
 "title":"Senior Backend Engineer",
 "description":"Fallback JSON-LD description",
 "datePosted":"2026-12-05T07:45:53+00:00",
 "hiringOrganization":{"@type":"Organization","name":"Acme Kenya"},
 "jobLocation":{"@type":"Place","address":{"@type":"PostalAddress","addressCountry":"KE","addressLocality":"Nairobi"}}}
</script>
</head><body><main>
<h2 class="text-lg font-semibold">Job description</h2>
<div class="prose prose-sm">
  <h3>About the role</h3>
  <p>Acme is hiring a <strong>Senior Backend Engineer</strong> in Nairobi.</p>
  <h3>Key responsibilities</h3>
  <ul>
    <li>Build Python APIs</li>
    <li>Own PostgreSQL performance
      <ul><li>Indexing and migrations</li></ul>
    </li>
  </ul>
  <h3>Required skills</h3>
  <ul><li>Python, Flask, SQL</li></ul>
</div>
</main></body></html>
"""


SEARCH_HTML = """
<div class="rounded-xl shadow-sm p-5">
  <h3><a href="https://ke.jobiglo.com/job-senior-backend-engineer-j-abc123">Senior Backend Engineer</a></h3>
  <p class="text-gray-500">Acme Kenya</p>
  <span class="text-xs text-gray-400">New</span>
</div>
"""


def test_parse_job_detail_prefers_rendered_prose_and_extracts_fields():
    detail = parse_job_detail(JOBIGLO_DETAIL_HTML)
    desc = detail["description"]
    assert "About the role" in desc
    assert "Acme is hiring a Senior Backend Engineer in Nairobi." in desc
    assert "Key responsibilities" in desc
    assert "• Build Python APIs" in desc
    assert "  • Indexing and migrations" in desc
    assert "Fallback JSON-LD description" not in desc
    assert detail["location"] == "Nairobi, KE"
    assert detail["company"] == "Acme Kenya"
    assert detail["date_posted"] == "2026-12-05"
    assert detail["title"] == "Senior Backend Engineer"


def test_parse_job_detail_falls_back_to_jsonld_description():
    html = """<html><body><main>
    <script type="application/ld+json">
    {"@type":"JobPosting","description":"Plain description from JSON-LD",
     "jobLocationType":"TELECOMMUTE"}
    </script></main></body></html>"""
    detail = parse_job_detail(html)
    assert detail["description"] == "Plain description from JSON-LD"
    assert detail["location"] == "Remote"


def test_jobiglo_enrich_records_fills_description(monkeypatch):
    scraper = Jobiglo({"keywords": ["software engineer"]})

    def fake_request(url, method="get", return_raw=False, retries=3):
        if "job-senior-backend-engineer" in url:
            return JOBIGLO_DETAIL_HTML
        return None

    monkeypatch.setattr(scraper, "send_request", fake_request)
    records = [{
        "title": "Senior Backend Engineer",
        "company": "Acme Kenya",
        "location": "",
        "url": "https://ke.jobiglo.com/job-senior-backend-engineer-j-abc123",
        "date_posted": "2026-12-05",
        "source": "Jobiglo",
        "description": "",
        "job_id": "abc123",
    }]
    enriched = scraper._enrich_records(records)
    assert enriched[0]["description"].startswith("About the role")
    assert enriched[0]["location"] == "Nairobi, KE"
