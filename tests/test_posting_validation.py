import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import posting_validation as pv  # noqa: E402


ACTIVE_HTML = """
<html><head><title>Software Developer at Acme Kenya | MyJobMag</title>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"JobPosting",
 "title":"Software Developer",
 "datePosted":"2026-12-16T08:00:00+03:00",
 "validThrough":"2027-01-15T23:59:59+00:00",
 "hiringOrganization":{"@type":"Organization","name":"Acme Kenya"},
 "jobLocation":{"@type":"Place","address":{"@type":"PostalAddress",
   "addressLocality":"Nairobi","addressCountry":"KE"}}}
</script></head><body><h1>Software Developer</h1></body></html>
"""


def test_active_posting_matches_title_and_company():
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    info = pv.parse_posting_html(ACTIVE_HTML, now=now)
    assert info["title"] == "Software Developer"
    assert info["company"] == "Acme Kenya"
    assert info["expired"] is False
    result = pv.classify_posting(info, 200, "Software Developer", "Acme Kenya")
    assert result["exists"] is True
    assert result["verified"] is True
    assert result["expired"] is False
    assert result["title_score"] >= 0.99

    # Company aliases / suffix variations still match.
    assert pv.companies_compatible("Palladium International",
                                   "Palladium: Make It Possible")
    assert pv.companies_compatible("Airtel Africa", "Airtel")
    score = pv.title_similarity("Fullstack Developer",
                                "Fullstack Developer (6 months Fixed Term Contract)")
    assert score >= 0.90


def test_expired_and_removed_postings_are_classified():
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    expired_html = """
    <html><head><title>Fullstack Developer at Britam | MyJobMag</title></head>
    <body><p>Oops! It seems this job from Britam has expired</p></body></html>
    """
    info = pv.parse_posting_html(expired_html, now=now)
    assert info["expired"] is True
    result = pv.classify_posting(info, 200, "Fullstack Developer", "Britam")
    assert result["expired"] is True
    assert result["exists"] is False

    jobiglo_expired = """
    <html><head><title>Fullstack Developer - Jobiglo</title></head>
    <body><div>This job is no longer available. This job expired on 15/12/2026.</div></body></html>
    """
    info2 = pv.parse_posting_html(jobiglo_expired, now=now)
    assert info2["expired"] is True
    assert pv.classify_posting(info2, 200, "Fullstack Developer", "Britam")["expired"] is True

    past_valid = ACTIVE_HTML.replace("2027-01-15", "2026-11-15")
    info3 = pv.parse_posting_html(past_valid, now=now)
    assert info3["expired"] is True
    assert pv.classify_posting(info3, 200, "Software Developer", "Acme Kenya")["expired"] is True


def test_removed_blocked_and_mismatched_pages():
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    removed = pv.parse_posting_html(
        "<html><head><title>Job Not Found | MyJobMag</title></head><body>"
        "<h1>Job Not Found</h1></body></html>", now=now
    )
    assert removed["missing"] is True
    assert pv.classify_posting(removed, 200, "Dev", "Acme")["removed"] is True
    assert pv.classify_posting({}, 410, "Dev", "Acme")["removed"] is True

    blocked = pv.parse_posting_html(
        "<html><head><title>Just a moment...</title></head><body>"
        "Checking your browser before accessing</body></html>", now=now
    )
    assert blocked["blocked"] is True
    assert pv.classify_posting(blocked, 200, "Dev", "Acme")["blocked"] is True

    mismatch_html = """
    <html><head><title>Accountant at Other Corp | Board</title></head>
    <body><h1>Accountant</h1></body></html>
    """
    mismatch = pv.parse_posting_html(mismatch_html, now=now)
    result = pv.classify_posting(mismatch, 200, "Software Developer", "Acme")
    assert result["verified"] is False
    assert result["exists"] is False
    assert result["reason"] == "title_company_mismatch"

def test_taleo_unavailable_requisition_page_is_expired():
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    html = """
    <html><head><title>Britam</title></head><body>
      <form name="ftlform" id="ftlform" method="post"
            action="unavailablerequisition.ftl">
        <input type="hidden" name="ftlpageid"
               id="ftlpageid" value="unavaibleRequisitionPage" />
      </form>
      <script>var msg = ['The job is no longer available.'];</script>
    </body></html>
    """
    info = pv.parse_posting_html(html, now=now)
    assert info["expired"] is True
    result = pv.classify_posting(info, 200, "Frontend Developer Intern", "Britam")
    assert result["expired"] is True
    assert result["exists"] is False
