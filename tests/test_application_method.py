import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.application_method as am  # noqa: E402
from app.db import get_db, init_db, init_db_conn  # noqa: E402


def _cf_hex(email, key=0x42):
    data = bytes([key]) + bytes(ord(ch) ^ key for ch in email)
    return data.hex()


def _method_for_description(text):
    result = am.description_method_result({"description": text})
    return result["method"]


def test_description_detection_email_form_mixed_unknown():
    email_texts = [
        "How to apply: email your application to careers@example.com with the job title in the subject line.",
        "Interested? Send your CV to jobs@example.net.",
        "To apply, send your CV quoting the job title in the subject line to the recruiter.",
        "Kindly send your application letter, CV and cover letter to vacancies@example.org by Friday.",
        "Applications should be sent to the email provided.",
    ]
    for text in email_texts:
        assert _method_for_description(text) == "email", text

    form_texts = [
        "How to apply: submit your CV in English using the form below.",
        "To apply, send your CV and cover letter through the company's contact form.",
        "Ready to apply? Send your application via Ashby.",
        "Apply through the Corus International careers page: https://example.com/apply.",
        "Apply via the platform here.",
        "Apply online using the application form.",
        "Apply now",
        "Submit your CV and Application on Company Website: Click Here",
    ]
    for text in form_texts:
        assert _method_for_description(text) == "form", text

    mixed_texts = [
        "Applications close on 12 December 2026 via the careers page or by email to the recruiter.",
        "Apply through the company's careers page or by email by Friday.",
        "Apply online using the form below or email your CV to jobs@example.com.",
    ]
    for text in mixed_texts:
        assert _method_for_description(text) == "mixed", text

    unknown_texts = [
        "",
        "Build reliable distributed systems with Python and Kafka.",
        "Apply software engineering principles when designing services.",
        "Additional benefits may apply depending on the location.",
        "Please submit your CV in English.",
        "For reasonable accommodation please email access@example.com.",
        "Successful candidates will be contacted only through email ending with @example.com.",
        "Email us at vacancies@example.com for your advert/promo to be featured in this section.",
        "Read our privacy policy or email privacy@example.com for data protection requests.",
        "For questions email careers@example.com.",
    ]
    for text in unknown_texts:
        assert _method_for_description(text) == "unknown", text


def test_description_email_notice_and_accessibility_do_not_leak():
    result = am.analyze_text(
        "We will then email you a link to complete your application on the hiring platform.",
        source="description",
    )
    assert am._decide_method(result["evidence"])[0] == "form"
    assert not any(
        ev["channel"] == "email" for ev in result["evidence"]
    )


def test_html_mailto_and_application_form_detection():
    html = """
    <html><body>
      <h1>Backend Engineer</h1>
      <p>How to apply: send your CV to <a href="mailto:careers@acme.com">careers@acme.com</a>.</p>
      <form id="application-form" action="/apply" method="post">
        <label for="name">Full name</label><input id="name" name="name">
        <label for="email">Email</label><input id="email" type="email" name="email">
        <label for="cv">Upload CV</label><input id="cv" type="file" name="resume">
        <button type="submit">Submit application</button>
      </form>
    </body></html>
    """
    result = am.analyze_html(html, "https://example.com/jobs/1")
    channels = {ev["channel"] for ev in result["evidence"]}
    assert "email" in channels and "form" in channels
    assert any(ev["kind"] == "page_application_form" for ev in result["evidence"])
    # Explicit email instructions stay primary even when a board/widget form
    # is also present; both channels remain in the evidence list.
    assert am._decide_method(result["evidence"])[0] == "email"


def test_cloudflare_email_decode_and_negative_context():
    email = "careers@onfonmobile.com"
    hx = _cf_hex(email)
    html = f"""
    <html><body><h1>Cloud Engineer</h1>
      <p>Method of Application</p>
      <p>Send your CV to
        <a class="__cf_email__" data-cfemail="{hx}"
           href="/cdn-cgi/l/email-protection">[email&#160;protected]</a> Subject line: Cloud Engineer</p>
    </body></html>
    """
    result = am.analyze_html(html, "https://jobwebkenya.com/jobs/cloud-engineer/")
    assert am._decide_method(result["evidence"])[0] == "email"
    cf_ev = [ev for ev in result["evidence"] if ev["kind"] == "page_cfemail"]
    assert cf_ev and cf_ev[0]["email"] == email

    # Accessibility/accommodation contacts must be ignored (even with CF encoding).
    hr_hex = _cf_hex("hr@example.com", key=0x17)
    html2 = f"""
    <html><body><p>Persons with disabilities who need accommodation in the
      application process can email
      <a data-cfemail="{hr_hex}" href="/cdn-cgi/l/email-protection">[email protected]</a>
      for support.</p></body></html>
    """
    result2 = am.analyze_html(html2, "https://example.com/job/2")
    assert am._decide_method(result2["evidence"])[0] != "email"


def test_html_jsonld_and_ignored_non_application_forms():
    html = """
    <html><head>
      <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"JobPosting","title":"Dev",
       "applicationContact":{"@type":"ContactPoint","email":"jobs@acme.com"}}
      </script>
    </head><body><h1>Dev</h1></body></html>
    """
    result = am.analyze_html(html, "https://example.com/job/1")
    assert am._decide_method(result["evidence"])[0] == "email"
    assert any(ev["kind"] == "jsonld_application_contact" for ev in result["evidence"])

    # Newsletter and CV-only upload/talent-pool widgets are not application forms.
    newsletter = """
    <html><body><form>
      <input type="email" name="email" placeholder="Email">
      <button type="submit">Subscribe to newsletter</button>
    </form></body></html>
    """
    r1 = am.analyze_html(newsletter, "https://example.com/job/1")
    assert am._decide_method(r1["evidence"])[0] == "unknown"

    cv_only = """
    <html><body><form action="/cv/upload">
      <input type="hidden" name="source_job_id" value="123">
      <input type="file" name="cv">
      <button type="submit">Upload my CV</button>
    </form></body></html>
    """
    r2 = am.analyze_html(cv_only, "https://example.com/job/1")
    assert am._decide_method(r2["evidence"])[0] == "unknown"


def test_html_jsonld_description_apply_link_and_expired_page():
    html = """
    <html><head>
      <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"JobPosting","title":"Dev",
       "description":"<p>Apply for this job: <a href='https://apply.workable.com/acme/j/ABC/apply/'>Apply</a></p>"}
      </script>
    </head><body><div id="root">Loading...</div></body></html>
    """
    result = am.analyze_html(html, "https://jobs.workable.com/view/abc")
    assert any(c["url"].startswith("https://apply.workable.com") for c in result["candidates"])
    # JS-only shell: apply URL is only a candidate to follow; no page-level
    # form/email evidence is fabricated from the shell itself.
    assert result["js_only"] is True
    assert am._decide_method(result["evidence"])[0] == "unknown"

    expired_html = """
    <html><body><h1>Frontend Developer</h1>
      <div>This job is no longer available. It expired on 22/12/2026.</div>
      <button>Apply now</button>
    </body></html>
    """
    expired = am.analyze_html(expired_html, "https://ke.jobiglo.com/job-x")
    assert expired["expired"] is True
    assert expired["evidence"] == []


def test_page_expired_result_is_skipped(monkeypatch):
    calls = []

    def fake_fetch(url, timeout=None, session=None):
        calls.append(url)
        return {
            "error": "", "url": url, "status": 200, "final_url": url,
            "html": "<html><body><div>Application deadline has expired</div>"
                    "<button>Apply now</button></body></html>",
        }

    monkeypatch.setattr(am, "fetch_page", fake_fetch)
    job = {
        "url": "https://example.com/job/expired", "title": "Dev",
        "description": "", "direct_url": "", "direct_url_status": "",
    }
    result = am.detect_application_method(job, fetch=True, session=object())
    assert result["method"] == "unknown"
    assert any("Expired" in note for note in result["notes"])
    assert calls == ["https://example.com/job/expired"]


def test_detection_follows_apply_link_to_application_form(monkeypatch):
    pages = {
        "https://jobs.example/listing": """
            <html><body><h1>Backend Engineer</h1>
            <p>Build APIs and services.</p>
            <a href="https://ats.example/apply/1">Apply now</a>
            </body></html>
        """,
        "https://ats.example/apply/1": """
            <html><body><h1>Apply: Backend Engineer</h1>
            <form action="/submit" method="post">
              <input name="first_name" placeholder="First name">
              <input name="last_name" placeholder="Last name">
              <input name="email" type="email" placeholder="Email">
              <input name="resume" type="file">
              <button type="submit">Submit application</button>
            </form></body></html>
        """,
    }

    def fake_fetch(url, timeout=None, session=None):
        html = pages.get(url, "")
        return {
            "error": "" if html else "http_404", "url": url,
            "status": 200 if html else 404, "final_url": url, "html": html,
        }

    monkeypatch.setattr(am, "fetch_page", fake_fetch)
    job = {
        "url": "https://jobs.example/listing",
        "title": "Backend Engineer",
        "description": "Build APIs and services.",
        "direct_url": "",
        "direct_url_status": "",
    }
    result = am.detect_application_method(job, fetch=True, session=object())
    assert result["method"] == "form"
    assert "https://ats.example/apply/1" in result["inspected_urls"]
    assert any(
        ev["kind"] == "page_application_form"
        and ev.get("page_url") == "https://ats.example/apply/1"
        for ev in result["evidence"]
    )
    assert am.application_method_tooltip(result["evidence"], "form")


def test_detection_falls_back_to_description_when_page_blocked(monkeypatch):
    def fake_fetch(url, timeout=None, session=None):
        return {
            "error": "http_403", "url": url, "status": 403,
            "final_url": url, "html": "",
        }

    monkeypatch.setattr(am, "fetch_page", fake_fetch)
    job = {
        "url": "https://example.com/job/1", "title": "Dev",
        "description": "Send your CV to jobs@example.com with the job title as the subject line.",
        "direct_url": "", "direct_url_status": "",
    }
    result = am.detect_application_method(job, fetch=True, session=object())
    assert result["method"] == "email"
    assert result["fetch_errors"] == ["https://example.com/job/1:http_403"]
    assert "jobs@example.com" in am.application_method_tooltip(
        result["evidence"], "email"
    )


def test_resolve_application_method_uses_fresh_cache_and_invalidates():
    job = {
        "url": "https://example.com/job/1", "title": "Dev",
        "description": "Send your CV to jobs@example.com.",
        "direct_url": "", "direct_url_status": "",
    }
    fallback = am.resolve_application_method(job, None)
    assert fallback["method"] == "email"
    assert fallback["fresh"] is False

    fp = am.job_fingerprint(job)
    evidence = [{
        "channel": "form", "kind": "page_application_form", "source": "page",
        "weight": 0.64, "detail": "Application form (file upload)",
    }]
    row = {
        "application_method": "form",
        "application_method_confidence": 0.64,
        "application_method_evidence": json.dumps({
            "method": "form", "evidence": evidence,
            "inspected_urls": ["https://example.com/job/1"],
        }),
        "application_method_fingerprint": fp,
        "application_method_checked_at": "2026-12-25T18:00:00Z",
    }
    fresh = am.resolve_application_method(job, row)
    assert fresh["method"] == "form"
    assert fresh["label"] == "Online form"
    assert fresh["fresh"] is True
    assert fresh["evidence"] == evidence

    changed = dict(job, description="Build data pipelines.")
    stale = am.resolve_application_method(changed, row)
    assert stale["fresh"] is False
    assert stale["method"] == "unknown"
    assert stale["label"] == "Not specified"


def _make_methods_db(tmp_path):
    path = str(tmp_path / "jobs.db")
    init_db(path)
    conn = get_db(path)
    try:
        init_db_conn(conn)
        conn.execute(
            """INSERT INTO jobs (url, title, company, source, description,
                   first_seen, last_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("https://example.com/a", "Dev A", "Acme", "Test", "Apply online", "t", "t"),
        )
        conn.execute(
            """INSERT INTO jobs (url, title, company, source, description,
                   first_seen, last_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("https://example.com/b", "Dev B", "Beta", "Test", "Email CV to jobs@beta.com", "t", "t"),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def test_enrich_database_methods_caches_and_refreshes(monkeypatch, tmp_path):
    db_path = _make_methods_db(tmp_path)
    calls = []

    def fake_detect(job, fetch=True, timeout=None, session=None):
        calls.append(job["url"])
        method = "email" if "Email CV" in job["description"] else "form"
        return {
            "method": method,
            "confidence": 0.6,
            "scores": {"email": 0.6 if method == "email" else 0.0,
                       "form": 0.6 if method == "form" else 0.0, "mixed": 0.0},
            "evidence": [{
                "channel": method, "kind": "page_test", "source": "page",
                "weight": 0.6, "detail": f"Detected {method}",
            }],
            "inspected_urls": ["https://example.com/page"],
            "fetch_errors": [],
            "notes": [],
            "fingerprint": am.job_fingerprint(job),
        }

    monkeypatch.setattr(am, "detect_application_method", fake_detect)

    stats = am.enrich_database_methods(db_path, max_workers=2)
    assert stats["checked"] == 2
    assert stats["updated"] == 2
    assert stats["by_method"] == {"email": 1, "form": 1, "mixed": 0, "unknown": 0}
    assert sorted(calls) == ["https://example.com/a", "https://example.com/b"]

    conn = get_db(db_path)
    try:
        rows = {r["url"]: dict(r) for r in conn.execute(
            "SELECT url, application_method, application_method_confidence, "
            "application_method_evidence, application_method_fingerprint "
            "FROM jobs"
        )}
    finally:
        conn.close()
    assert rows["https://example.com/a"]["application_method"] == "form"
    assert rows["https://example.com/b"]["application_method"] == "email"
    assert rows["https://example.com/b"]["application_method_confidence"] == 0.6
    stored = json.loads(rows["https://example.com/b"]["application_method_evidence"])
    assert stored["method"] == "email"
    assert stored["evidence"][0]["detail"] == "Detected email"

    # Fresh cache: nothing re-fetched.
    calls.clear()
    stats2 = am.enrich_database_methods(db_path, max_workers=2)
    assert stats2["checked"] == 0
    assert stats2["skipped_cached"] == 2
    assert calls == []

    # Changing a description invalidates only that row's fingerprint.
    conn = get_db(db_path)
    try:
        conn.execute(
            "UPDATE jobs SET description=? WHERE url=?",
            ("Apply via the application form", "https://example.com/b"),
        )
        conn.commit()
    finally:
        conn.close()
    stats3 = am.enrich_database_methods(db_path, max_workers=1)
    assert stats3["checked"] == 1
    assert stats3["skipped_cached"] == 1
    assert calls == ["https://example.com/b"]

    # force re-checks every row; dry_run performs analysis but no writes.
    calls.clear()
    stats4 = am.enrich_database_methods(
        db_path, force=True, max_workers=2, dry_run=True
    )
    assert stats4["checked"] == 2
    assert stats4["updated"] == 0
    assert sorted(calls) == ["https://example.com/a", "https://example.com/b"]

def test_platform_apply_markers_onsite_offsite_and_modal_noise():
    onsite_html = """
    <html><body><h1>Senior Software Engineer</h1>
      <button class="apply-button apply-button--default top-card-layout__cta"
              data-tracking-control-name="public_jobs_apply-link-onsite">Apply</button>
    </body></html>
    """
    onsite = am.analyze_html(onsite_html, "https://www.linkedin.com/jobs/view/123")
    assert am._decide_method(onsite["evidence"])[0] == "form"
    assert any(ev["kind"] == "page_platform_onsite_apply"
               for ev in onsite["evidence"])
    tip = am.application_method_tooltip(onsite["evidence"], "form")
    assert "LinkedIn" in tip and "easy apply" in tip.lower() or "onsite apply" in tip.lower()

    offsite_html = """
    <html><body><h1>Senior Software Engineer</h1>
      <div class="contextual-sign-in-modal"
           data-impression-id="public_jobs_apply-link-offsite_contextual-sign-in-modal">
        <button data-modal="job-details-topcard-apply-modal">Apply</button>
        <button data-tracking-control-name="public_jobs_apply-link-offsite_contextual-sign-in-modal_modal_dismiss">Dismiss</button>
      </div>
    </body></html>
    """
    offsite = am.analyze_html(offsite_html, "https://www.linkedin.com/jobs/view/456")
    # Offsite apply points away from the platform; without an exposed external
    # URL it is Unknown (not assumed an online form).
    assert offsite["offsite_apply"] is True
    assert am._decide_method(offsite["evidence"])[0] == "unknown"
    tip2 = am.application_method_tooltip(
        [], "unknown",
        notes=["Offsite/platform apply control; external destination not exposed"],
    )
    assert "offsite" in tip2.lower()

    # Dismiss/join controls alone must not be treated as an apply channel.
    noise_html = """
    <html><body>
      <button data-tracking-control-name="public_jobs_apply-link-offsite_contextual-sign-in-modal_modal_dismiss">Dismiss</button>
      <a data-tracking-control-name="public_jobs_apply-link-offsite_contextual-sign-in-modal_join_link">Join</a>
    </body></html>
    """
    noise = am.analyze_html(noise_html, "https://www.linkedin.com/jobs/view/789")
    assert am._decide_method(noise["evidence"])[0] == "unknown"


def test_unknown_tooltip_explains_blocked_page():
    tip = am.application_method_tooltip(
        [], "unknown", fetch_errors=["https://www.linkedin.com/jobs/view/1:http_429"]
    )
    assert "unavailable" in tip.lower()
    assert "rate" in tip.lower() or "blocked" in tip.lower()
    plain = am.application_method_tooltip([], "unknown")
    assert "No application method" in plain
    expired = am.application_method_tooltip(
        [], "unknown", notes=["Expired/unavailable page: https://example.com/job"]
    )
    assert "expired" in expired.lower()

def _fake_fetcher(pages):
    def fake_fetch(url, timeout=None, session=None):
        html = pages.get(url)
        if html is None:
            return {"error": "http_404", "url": url, "status": 404,
                    "final_url": url, "html": ""}
        return {"error": "", "url": url, "status": 200,
                "final_url": url, "html": html}
    return fake_fetch


def test_external_aggregator_uses_target_and_unknown_if_js_only(monkeypatch):
    wrapper = "https://www.corporatestaffing.co.ke/job/software-dev/"
    target = "https://palladium.csod.com/ux/ats/careersite/2/home/requisition/25867"
    wrapper_html = """
    <html><body><h1>Software Developer</h1>
      <p>How to apply: Click here to apply</p>
      <a href="https://palladium.csod.com/ux/ats/careersite/2/home/requisition/25867">Click here to apply</a>
      <form><input name="name"><input type="file" name="cv"><button>Apply for Job</button></form>
    </body></html>
    """
    js_shell = (
        "<html><body><div id='root'>Loading...</div>"
        "<script src='app.js'></script><script src='vendor.js'></script>"
        "</body></html>"
    )
    monkeypatch.setattr(am, "fetch_page",
                        _fake_fetcher({wrapper: wrapper_html, target: js_shell}))
    job = {
        "source": "CorporateStaffing", "url": wrapper,
        "title": "Software Developer", "company": "Palladium",
        "description": "How to apply: Click here to apply",
        "direct_url": target, "direct_url_status": "resolved",
    }
    result = am.detect_application_method(job, fetch=True, session=object())
    assert result["method"] == "unknown"
    assert any(ev.get("page_url") == target for ev in result["evidence"]) is False
    assert any("JS-only" in n for n in result["notes"])
    tip = am.application_method_tooltip(
        result["evidence"], result["method"], notes=result["notes"],
        fetch_errors=result["fetch_errors"],
    )
    assert "js-only" in tip.lower() or "unreadable" in tip.lower()

    form_html = """
    <html><body><h1>Software Developer at Palladium</h1>
      <form action="/apply"><input name="name"><input type="email" name="email">
      <input type="file" name="resume"><button>Submit application</button></form>
    </body></html>
    """
    monkeypatch.setattr(am, "fetch_page",
                        _fake_fetcher({wrapper: wrapper_html, target: form_html}))
    ok = am.detect_application_method(job, fetch=True, session=object())
    assert ok["method"] == "form"
    assert any(ev.get("page_url") == target and ev["kind"] == "page_application_form"
               for ev in ok["evidence"])


def test_platform_aggregator_in_site_apply_is_form(monkeypatch):
    page = "https://www.brightermonday.co.ke/listings/backend-1"
    html = """
    <html><body><h1>Backend Engineer</h1>
      <a href="/account/login?apply=1">Log In and Apply</a>
      <p>Build APIs with Python.</p>
    </body></html>
    """
    monkeypatch.setattr(am, "fetch_page", _fake_fetcher({page: html}))
    job = {
        "source": "BrighterMonday", "url": page, "title": "Backend Engineer",
        "company": "Acme", "description": "Build APIs with Python.",
        "direct_url": "", "direct_url_status": "direct",
    }
    result = am.detect_application_method(job, fetch=True, session=object())
    assert result["method"] == "form"
    assert any(ev["kind"] == "page_apply_link" for ev in result["evidence"])


def test_linkedin_onsite_offsite_and_external_target(monkeypatch):
    url = "https://www.linkedin.com/jobs/view/123"
    base_job = {
        "source": "JobSpy/Linkedin", "url": url, "title": "Backend Engineer",
        "company": "Acme", "direct_url": "", "direct_url_status": "direct",
    }
    onsite_html = """
    <html><body><h1>Backend Engineer</h1>
      <button data-tracking-control-name="public_jobs_apply-link-onsite">Apply</button>
    </body></html>
    """
    monkeypatch.setattr(am, "fetch_page", _fake_fetcher({url: onsite_html}))
    onsite = am.detect_application_method(dict(base_job), fetch=True, session=object())
    assert onsite["method"] == "form"

    offsite_html = """
    <html><body><h1>Backend Engineer</h1>
      <div class="contextual-sign-in-modal"
           data-impression-id="public_jobs_apply-link-offsite_contextual-sign-in-modal">
        <button data-modal="job-details-topcard-apply-modal">Apply</button>
      </div>
    </body></html>
    """
    monkeypatch.setattr(am, "fetch_page", _fake_fetcher({url: offsite_html}))
    offsite = am.detect_application_method(dict(base_job), fetch=True, session=object())
    assert offsite["method"] == "unknown"
    assert any("Offsite" in n for n in offsite["notes"])

    external = "https://ats.example.com/jobs/123"
    external_html = """
    <html><body><h1>Backend Engineer at Acme</h1>
      <form action="/apply"><input name="name"><input type="email" name="email">
      <input type="file" name="cv"><button>Submit application</button></form>
    </body></html>
    """
    offsite_with_link = offsite_html.replace(
        "</body>",
        f"<p>Apply externally: <a href='{external}'>Apply now</a></p></body>",
    )
    monkeypatch.setattr(am, "fetch_page",
                        _fake_fetcher({url: offsite_with_link, external: external_html}))
    linked = am.detect_application_method(dict(base_job), fetch=True, session=object())
    assert linked["method"] == "form"
    assert any(ev.get("page_url") == external for ev in linked["evidence"])


def test_direct_ats_js_only_shell_is_unknown(monkeypatch):
    url = "https://jobs.ashbyhq.com/Acme/abc"
    shell = (
        "<html><head><title>Backend Engineer</title></head>"
        "<body><div id='app'></div><script src='bundle.js'></script>"
        "<script src='vendor.js'></script></body></html>"
    )
    monkeypatch.setattr(am, "fetch_page", _fake_fetcher({url: shell}))
    job = {
        "source": "Ashby/M-KOPA", "url": url, "title": "Backend Engineer",
        "company": "Acme", "description": "Build APIs.", "direct_url": "",
        "direct_url_status": "direct",
    }
    result = am.detect_application_method(job, fetch=True, session=object())
    assert result["method"] == "unknown"
    assert any("JS-only" in n for n in result["notes"])

def test_aggregator_listing_with_email_instruction_beats_js_external_target(monkeypatch):
    wrapper = "https://www.jobwebkenya.com/jobs/email-apply-role"
    target = "https://jobs.example-ats.com/apply/123"
    wrapper_html = """
    <html><body><h1>Accountant at Acme</h1>
      <p>Interested candidates should send their CV to
         <a href="mailto:hr@acme.co.ke">hr@acme.co.ke</a> by 30 Dec 2026.</p>
      <a href="https://jobs.example-ats.com/apply/123">Apply now</a>
    </body></html>
    """
    js_shell = (
        "<html><body><div id='root'>Loading...</div>"
        "<script src='app.js'></script></body></html>"
    )
    monkeypatch.setattr(
        am, "fetch_page",
        _fake_fetcher({wrapper: wrapper_html, target: js_shell}),
    )
    job = {
        "source": "Jobwebkenya", "url": wrapper,
        "title": "Accountant", "company": "Acme",
        "description": "Interested candidates should send their CV to hr@acme.co.ke",
        "direct_url": target, "direct_url_status": "resolved",
    }
    result = am.detect_application_method(job, fetch=True, session=object())
    assert result["method"] == "email"
    assert any(ev.get("channel") == "email" and ev.get("weight", 0) >= 0.4
               for ev in result["evidence"])


def test_js_only_page_with_jsonld_direct_apply_stays_unknown(monkeypatch):
    url = "https://jobs.ashbyhq.com/Acme/abc"
    shell = """
    <html><head>
      <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"JobPosting",
       "title":"Backend Engineer","directApply":true,
       "hiringOrganization":{"@type":"Organization","name":"Acme"},
       "description":"<p>Build APIs with Python.</p>"}
      </script>
    </head><body><div id="app"></div><script src="bundle.js"></script></body></html>
    """
    monkeypatch.setattr(am, "fetch_page", _fake_fetcher({url: shell}))
    job = {
        "source": "Ashby/M-KOPA", "url": url, "title": "Backend Engineer",
        "company": "Acme", "description": "Build APIs with Python.",
        "direct_url": "", "direct_url_status": "direct",
    }
    result = am.detect_application_method(job, fetch=True, session=object())
    assert result["method"] == "unknown"
    assert any("JS-only" in n for n in result["notes"])
    assert result["source_pattern"] == "ats_platform"

def test_wrapper_decoy_form_ignored_when_external_target_is_js_only(monkeypatch):
    wrapper = "https://jobwebkenya.com/jobs/software-developer"
    target = "https://palladium.csod.com/ux/ats/careersite/2/home/requisition/99"
    wrapper_html = """
    <html><body><h1>Software Developer at Palladium</h1>
      <form action="/decoy-apply"><input name="name">
        <input type="email" name="email"><input type="file" name="cv">
        <button>Submit application</button></form>
      <p>Or apply on the employer site:
        <a href="https://palladium.csod.com/ux/ats/careersite/2/home/requisition/99">Apply now</a>
      </p>
    </body></html>
    """
    js_shell = (
        "<html><body><div id='app'></div>"
        "<script src='bundle.js'></script></body></html>"
    )
    monkeypatch.setattr(
        am, "fetch_page",
        _fake_fetcher({wrapper: wrapper_html, target: js_shell}),
    )
    job = {
        "source": "Jobwebkenya", "url": wrapper,
        "title": "Software Developer", "company": "Palladium",
        "description": "Apply now via the employer site.",
        "direct_url": "", "direct_url_status": "direct",
    }
    result = am.detect_application_method(job, fetch=True, session=object())
    assert result["method"] == "unknown"
    assert any("JS-only" in n for n in result["notes"])
    assert result["source_pattern"] == "external_aggregator"

def test_expired_and_removed_postings_are_not_classified():
    for status, expected_note in (("expired", "expired"),
                                  ("removed", "removed")):
        job = {
            "source": "Jobwebkenya",
            "url": "https://jobwebkenya.com/jobs/old-role/",
            "title": "Old Role", "company": "Acme",
            "description": "Apply by email to hr@acme.co.ke",
            "direct_url": "", "direct_url_status": status,
        }
        result = am.detect_application_method(job, fetch=False)
        assert result["method"] == "unknown"
        assert result["evidence"] == []
        assert any(expected_note in n for n in result["notes"])
        tip = am.application_method_tooltip(
            result["evidence"], result["method"], notes=result["notes"]
        )
        if status == "removed":
            assert "removed" in tip.lower()
        else:
            assert "expired" in tip.lower()
