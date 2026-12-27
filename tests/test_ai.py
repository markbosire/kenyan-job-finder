"""Tests for per-job AI generation, provider hierarchy and full rate limiter.

All HTTP is mocked; every test uses a temp SQLite DB and temp generated dir.
"""

import copy
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ai, create_app, cv, db  # noqa: E402
from app.candidate_profile import build_candidate_profile  # noqa: E402
from app.db import init_db  # noqa: E402


GEMINI_URL_PREFIX = "https://generativelanguage.googleapis.com/v1beta/models/"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

SAMPLE_PAYLOAD = {
    "job": {
        "title": "Backend Engineer",
        "company": "Acme Kenya",
        "key_requirements": ["Python", "Flask", "PostgreSQL", "REST APIs"],
    },
    "cv": {
        "summary": (
            "Full-stack software engineer with 5+ years building Flask and "
            "PostgreSQL payment APIs and React dashboards for Kenyan fintechs."
        ),
        "skills": [
            "Languages: Python, JavaScript, TypeScript, SQL",
            "Frameworks: Flask, Django, FastAPI, React",
            "Databases: PostgreSQL, MySQL, Redis",
        ],
        "experience": [
            {
                "title": "Senior Software Engineer",
                "company": "SavannaPay (fictional digital payments company)",
                "location": "Nairobi, Kenya",
                "dates": "Mar 2023 - Present",
                "bullets": [
                    "Led design and delivery of Flask and PostgreSQL REST APIs for merchant payments.",
                    "Built React and TypeScript dashboards for reconciliation and reporting.",
                ],
            }
        ],
        "education": [
            {
                "degree": "Bachelor of Science in Computer Science",
                "institution": "University of Nairobi",
                "location": "Nairobi, Kenya",
                "dates": "2015 - 2019",
                "details": "Second Class Honours (Upper Division)",
            }
        ],
        "certifications": ["AWS Certified Cloud Practitioner (Amazon Web Services, 2022)"],
    },
    "cover_letter": (
        "Dear Hiring Manager,\n\n"
        "I am excited to apply for the Backend Engineer role at Acme Kenya. "
        "My experience building Flask and PostgreSQL REST APIs at SavannaPay "
        "aligns closely with your requirements.\n\n"
        "Sincerely,\nAmina Applicant"
    ),
    "email": {
        "subject": "Application for Backend Engineer - Amina Applicant",
        "body": (
            "Dear Hiring Team,\n\n"
            "I am applying for the Backend Engineer role at Acme Kenya. "
            "My CV and cover letter are attached. My Flask, PostgreSQL and "
            "REST API experience makes me a strong fit for this role.\n\n"
            "Kind regards,\nAmina Applicant"
        ),
    },
}


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = {}

    def json(self):
        if self._payload is None:
            raise ValueError("response has no JSON body")
        return self._payload


def chat_envelope(content, usage=None):
    envelope = {"choices": [{"message": {"role": "assistant", "content": content}}]}
    if usage is not None:
        envelope["usage"] = usage
    return envelope


def gemini_envelope(content, prompt_tokens=None, candidate_tokens=None, extra_parts=()):
    envelope = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [*extra_parts, {"text": content}],
                }
            }
        ]
    }
    if prompt_tokens is not None or candidate_tokens is not None:
        usage = {}
        if prompt_tokens is not None:
            usage["promptTokenCount"] = prompt_tokens
        if candidate_tokens is not None:
            usage["candidatesTokenCount"] = candidate_tokens
        if prompt_tokens is not None and candidate_tokens is not None:
            usage["totalTokenCount"] = prompt_tokens + candidate_tokens
        envelope["usageMetadata"] = usage
    return envelope


def fenced_payload(payload=None):
    return "```json\n" + json.dumps(payload or SAMPLE_PAYLOAD) + "\n```"


TEST_PROFILE = {
    "full_name": "Amina Applicant",
    "headline": "Software Engineer",
    "location": "Nairobi",
    "desired_jobs": ["Software Engineer"],
    "job_levels": ["Mid level"],
    "experiences": [
        {
            "job_title": "Software Engineer",
            "company": "Acme",
            "location": "Nairobi",
            "start_date": "2022-01",
            "end_date": "",
            "is_current": True,
            "description": "Built REST APIs.",
        }
    ],
    "skills": ["Python", "SQL"],
}

TEST_CANDIDATE = build_candidate_profile(TEST_PROFILE, email="a@example.com")



def register(client, email="a@example.com", password="password123", name="Amina Applicant"):
    resp = client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "name": name},
    )
    if resp.status_code == 201:
        client.put("/api/profile", json=TEST_PROFILE)
    return resp


def insert_job(
    db_path,
    url,
    title="Backend Engineer",
    company="Acme Kenya",
    description="Python Flask PostgreSQL REST APIs",
):
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT OR REPLACE INTO jobs
           (url, job_id, title, company, location, date_posted, source, description, first_seen, last_seen)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            url,
            None,
            title,
            company,
            "Nairobi, Kenya",
            "2026-12-20",
            "TestBoard",
            description,
            "2026-12-20",
            "2026-12-20",
        ),
    )
    conn.commit()
    conn.close()


def job_dict(url, title="Backend Engineer", company="Acme Kenya", description="Python Flask PostgreSQL REST APIs"):
    return {
        "url": url,
        "title": title,
        "company": company,
        "location": "Nairobi, Kenya",
        "date_posted": "2026-12-20",
        "source": "TestBoard",
        "description": description,
    }


def ai_usage_rows(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = [dict(row) for row in conn.execute("SELECT * FROM ai_usage ORDER BY id").fetchall()]
    conn.close()
    return rows


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "jobs.db")


@pytest.fixture
def app(tmp_path, db_path, monkeypatch):
    # Fully isolate tests from .env, ambient settings and real network.
    monkeypatch.setattr(ai, "ENV_PATH", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.setenv("AI_DAILY_LIMIT_PER_USER", "10")
    for name in (
        "GEMINI_MODEL",
        "GEMINI_FALLBACK_MODELS",
        "GROQ_MODEL",
        "OPENROUTER_MODEL",
        "OPENROUTER_FALLBACK_MODELS",
        "GEMINI_RPM",
        "GEMINI_TPM",
        "GEMINI_RPD",
        "GEMINI_TPD",
        "GROQ_RPM",
        "GROQ_TPM",
        "GROQ_RPD",
        "GROQ_TPD",
        "OPENROUTER_RPM",
        "OPENROUTER_RPD",
        "OPENROUTER_TPM",
        "OPENROUTER_TPD",
        "GROQ_DAILY_LIMIT",
        "OPENROUTER_DAILY_LIMIT",
    ):
        monkeypatch.delenv(name, raising=False)

    def _forbid_network(*args, **kwargs):
        raise AssertionError("Real network call attempted in tests")

    monkeypatch.setattr(ai.requests, "post", _forbid_network)

    application = create_app(db_path=db_path, secret_key="test-ai-secret")
    application.config.update(
        TESTING=True,
        PROPAGATE_EXCEPTIONS=True,
        GENERATED_DIR=str(tmp_path / "generated"),
    )
    return application


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def mock_ai(monkeypatch):
    """Fake Groq provider: one successful response with real usage; records calls."""
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        payload = kwargs.get("json") or {}
        calls.append(
            {
                "url": url,
                "headers": headers or {},
                "json": payload,
                "timeout": timeout,
            }
        )
        return FakeResponse(
            200,
            chat_envelope(
                fenced_payload(),
                usage={"prompt_tokens": 1234, "completion_tokens": 567, "total_tokens": 1801},
            ),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post)
    return calls


def _doc_id(payload):
    match = re.search(r"/api/jobs/artifacts/(\d+)/cv\.pdf$", payload["cv"]["pdf_url"])
    assert match, payload["cv"]["pdf_url"]
    return int(match.group(1))


# ---------------------------------------------------------------------------
# Core generation / caching / PDF behavior
# ---------------------------------------------------------------------------

def test_generate_creates_pdfs_caches_and_force_regenerates(
    app, client, mock_ai, db_path, monkeypatch
):
    reg = register(client)
    assert reg.status_code == 201
    uid = reg.get_json()["user"]["id"]

    url = "https://example.com/jobs/backend-1"
    insert_job(
        db_path,
        url,
        title="Senior Backend Engineer",
        company="Acme Kenya",
        description="We need Python, Flask, PostgreSQL and AWS experience to build REST APIs.",
    )

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data["ok"] is True
    assert data["cached"] is False
    assert data["provider"] == "groq/openai/gpt-oss-120b"
    assert data["model"] == "openai/gpt-oss-120b"
    assert data["limits"] == {"user_remaining_today": 9}
    assert data["generated_at"].endswith("Z")

    assert "AMINA APPLICANT" in data["cv"]["text"]
    for heading in ("SUMMARY", "SKILLS", "EXPERIENCE", "EDUCATION", "CERTIFICATIONS"):
        assert heading in data["cv"]["text"]
    assert "Dear Hiring Manager" in data["cover_letter"]["text"]
    assert data["cover_letter"]["text"].endswith("Amina Applicant\n")
    assert data["email"]["subject"] == SAMPLE_PAYLOAD["email"]["subject"]
    assert "attached" in data["email"]["body"].lower()

    assert len(mock_ai) == 1
    call = mock_ai[0]
    assert call["url"] == GROQ_URL
    assert call["headers"]["Authorization"] == "Bearer test-groq-key"
    assert "Mozilla" in call["headers"]["User-Agent"]
    assert call["headers"]["HTTP-Referer"] == "http://127.0.0.1:9090"
    assert call["headers"]["X-Title"] == "Wueh!"
    assert call["timeout"] == 60
    assert call["json"]["model"] == "openai/gpt-oss-120b"
    assert call["json"]["max_tokens"] == 4096
    prompt = call["json"]["messages"][1]["content"]
    assert "Senior Backend Engineer" in prompt
    assert "We need Python, Flask, PostgreSQL" in prompt
    assert "Amina Applicant" in prompt
    assert "a@example.com" in prompt
    assert "Built REST APIs." in prompt
    assert "SavannaPay" not in prompt
    assert "Amina Wanjiku" not in prompt
    assert "MUST NOT invent" in prompt

    # PDF files land under data/generated/user_<uid>/<sha256[:16]>/ (temp dir here).
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    art_dir = os.path.join(app.config["GENERATED_DIR"], f"user_{uid}", digest)
    for fname in ("cv.pdf", "cover_letter.pdf"):
        path = os.path.join(art_dir, fname)
        assert os.path.isfile(path)
        with open(path, "rb") as handle:
            blob = handle.read()
        assert blob.startswith(b"%PDF")
        assert len(blob) > 500

    doc_id = _doc_id(data)
    for pdf_url in (data["cv"]["pdf_url"], data["cover_letter"]["pdf_url"]):
        pdf_resp = client.get(pdf_url)
        assert pdf_resp.status_code == 200
        assert pdf_resp.mimetype == "application/pdf"
        assert pdf_resp.data.startswith(b"%PDF")
        assert len(pdf_resp.data) > 500
        pdf_resp.close()

    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT id, user_id, job_url, cv_text, cover_letter_text, email_subject, "
        "email_body, cv_pdf_path, cover_pdf_path, provider, model FROM generated_documents WHERE id = ?",
        (doc_id,),
    ).fetchone()
    conn.close()
    assert row is not None
    assert row[1] == uid and row[2] == url
    assert "AMINA APPLICANT" in row[3]
    assert "Dear Hiring Manager" in row[4]
    assert row[5] == SAMPLE_PAYLOAD["email"]["subject"]
    assert row[9] == "groq/openai/gpt-oss-120b"
    assert row[10] == "openai/gpt-oss-120b"
    assert os.path.isfile(row[7]) and os.path.isfile(row[8])

    rows = ai_usage_rows(db_path)
    assert len(rows) == 1
    usage = rows[0]
    assert usage["provider"] == "groq"
    assert usage["model"] == "openai/gpt-oss-120b"
    assert usage["status"] == "ok"
    assert usage["input_tokens"] == 1234
    assert usage["output_tokens"] == 567
    assert usage["estimated_input_tokens"] > 0
    assert usage["estimated_output_tokens"] == 4096
    assert usage["reserved_output_tokens"] == 4096
    assert usage["created_at"].endswith("Z")

    # Second call is served from cache: no extra AI call, no quota burn.
    cached = client.post("/api/jobs/generate", json={"url": url})
    assert cached.status_code == 200
    cdata = cached.get_json()
    assert cdata["cached"] is True
    assert cdata["provider"] == "groq/openai/gpt-oss-120b"
    assert cdata["cv"]["pdf_url"] == data["cv"]["pdf_url"]
    assert cdata["limits"] == {"user_remaining_today": 9}
    assert len(mock_ai) == 1
    assert len(ai_usage_rows(db_path)) == 1

    # force=true regenerates, counts against quota, updates artifacts in place.
    second_payload = copy.deepcopy(SAMPLE_PAYLOAD)
    second_payload["email"]["subject"] = "Regenerated subject"

    def fake_post_second(url, headers=None, timeout=None, **kwargs):
        mock_ai.append(
            {
                "url": url,
                "headers": headers or {},
                "json": kwargs.get("json") or {},
                "timeout": timeout,
            }
        )
        return FakeResponse(
            200,
            chat_envelope(
                fenced_payload(second_payload),
                usage={"prompt_tokens": 100, "completion_tokens": 50},
            ),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post_second)
    forced = client.post("/api/jobs/generate", json={"url": url, "force": True})
    assert forced.status_code == 200
    fdata = forced.get_json()
    assert fdata["cached"] is False
    assert fdata["provider"] == "groq/openai/gpt-oss-120b"
    assert fdata["email"]["subject"] == "Regenerated subject"
    assert fdata["limits"] == {"user_remaining_today": 8}
    assert len(mock_ai) == 2
    assert _doc_id(fdata) == doc_id

    rows = ai_usage_rows(db_path)
    assert len(rows) == 2
    assert rows[1]["status"] == "ok"
    assert rows[1]["input_tokens"] == 100
    assert rows[1]["output_tokens"] == 50

    pdf_resp = client.get(fdata["cv"]["pdf_url"])
    assert pdf_resp.status_code == 200 and pdf_resp.data.startswith(b"%PDF")
    pdf_resp.close()


def test_user_isolation_artifacts_and_detail_page(client, mock_ai, db_path):
    url = "https://example.com/jobs/isolated-1"
    title = "Platform Engineer - Payments"
    insert_job(db_path, url, title=title, description="Python Docker PostgreSQL")

    assert register(client, email="alice@example.com", name="Alice").status_code == 201
    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 200
    a_data = resp.get_json()
    a_doc_id = _doc_id(a_data)
    assert a_data["provider"] == "groq/openai/gpt-oss-120b"
    assert len(mock_ai) == 1

    template_path = ROOT / "app" / "templates" / "job.html"
    if not template_path.is_file():
        pytest.skip("app/templates/job.html not present yet (built by template agent)")
    page = client.get("/job", query_string={"url": url})
    assert page.status_code == 200
    assert title in page.get_data(as_text=True)

    # Switch to user B.
    assert client.post("/api/auth/logout").status_code == 200
    assert register(client, email="bob@example.com", name="Bob").status_code == 201

    # B cannot fetch A's generated PDFs (404, never leaks the file).
    for kind in ("cv.pdf", "cover_letter.pdf"):
        denied = client.get(f"/api/jobs/artifacts/{a_doc_id}/{kind}")
        assert denied.status_code in (403, 404)
        assert not denied.data.startswith(b"%PDF")

    page_b = client.get("/job", query_string={"url": url})
    assert page_b.status_code == 200
    assert title in page_b.get_data(as_text=True)

    # B generating the same job is not served A's cache and gets a separate doc.
    resp_b = client.post("/api/jobs/generate", json={"url": url})
    assert resp_b.status_code == 200
    b_data = resp_b.get_json()
    assert b_data["cached"] is False
    assert len(mock_ai) == 2
    b_doc_id = _doc_id(b_data)
    assert b_doc_id != a_doc_id
    assert b_data["limits"] == {"user_remaining_today": 9}

    # A's artifact is still inaccessible to B, and still accessible to A.
    assert client.get(f"/api/jobs/artifacts/{a_doc_id}/cv.pdf").status_code in (403, 404)
    assert (
        client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "password123"},
        ).status_code
        == 200
    )
    own = client.get(f"/api/jobs/artifacts/{a_doc_id}/cv.pdf")
    assert own.status_code == 200 and own.data.startswith(b"%PDF")
    own.close()
    assert client.get(f"/api/jobs/artifacts/{b_doc_id}/cv.pdf").status_code in (403, 404)

    # Non-existent document / unknown kind -> 404.
    assert client.get("/api/jobs/artifacts/999999/cv.pdf").status_code == 404
    assert client.get(f"/api/jobs/artifacts/{a_doc_id}/other.pdf").status_code == 404


def test_ai_endpoints_require_auth(client, db_path):
    url = "https://example.com/jobs/auth-1"
    insert_job(db_path, url)

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 401
    assert resp.is_json and "error" in resp.get_json()

    art = client.get("/api/jobs/artifacts/1/cv.pdf")
    assert art.status_code == 401
    assert art.is_json

    page = client.get("/job", query_string={"url": url})
    assert page.status_code == 302
    assert "/login" in page.headers["Location"]


def test_generate_validation_errors(client, db_path):
    assert register(client).status_code == 201

    assert client.post("/api/jobs/generate", json={}).status_code == 400
    assert client.post("/api/jobs/generate", json={"url": "   "}).status_code == 400
    assert client.post("/api/jobs/generate", json={"url": 123}).status_code == 400

    missing = client.post("/api/jobs/generate", json={"url": "https://example.com/nope"})
    assert missing.status_code == 404
    assert "error" in missing.get_json()

    malformed = client.post(
        "/api/jobs/generate", data="not json", content_type="application/json"
    )
    assert malformed.status_code == 400
    assert "error" in malformed.get_json()

    missing_page = client.get("/job", query_string={"url": "https://example.com/nope"})
    assert missing_page.status_code == 404


# ---------------------------------------------------------------------------
# Per-user cap
# ---------------------------------------------------------------------------

def test_user_daily_quota_returns_429_and_cache_stays_free(
    app, client, mock_ai, db_path, monkeypatch
):
    monkeypatch.setenv("AI_DAILY_LIMIT_PER_USER", "1")
    url1 = "https://example.com/jobs/quota-1"
    url2 = "https://example.com/jobs/quota-2"
    insert_job(db_path, url1, title="Job One")
    insert_job(db_path, url2, title="Job Two")
    assert register(client).status_code == 201

    first = client.post("/api/jobs/generate", json={"url": url1})
    assert first.status_code == 200
    assert first.get_json()["limits"] == {"user_remaining_today": 0}
    assert len(mock_ai) == 1

    # Serving an existing cached artifact does not need quota or AI.
    cached = client.post("/api/jobs/generate", json={"url": url1})
    assert cached.status_code == 200
    assert cached.get_json()["cached"] is True
    assert len(mock_ai) == 1

    # A new generation is rejected with 429 and never calls a provider.
    second = client.post("/api/jobs/generate", json={"url": url2})
    assert second.status_code == 429
    assert second.is_json
    assert "limit" in second.get_json()["error"].lower()
    assert len(mock_ai) == 1

    # force=true also counts and is rejected.
    forced = client.post("/api/jobs/generate", json={"url": url1, "force": True})
    assert forced.status_code == 429
    assert len(mock_ai) == 1

    conn = sqlite3.connect(db_path)
    count = conn.execute(
        "SELECT COUNT(*) FROM generated_documents WHERE job_url = ?", (url2,)
    ).fetchone()[0]
    conn.close()
    assert count == 0


def test_user_daily_cap_counts_pending_rows(app, client, db_path, monkeypatch):
    monkeypatch.setenv("AI_DAILY_LIMIT_PER_USER", "1")
    url = "https://example.com/jobs/pending-cap"
    insert_job(db_path, url)
    reg = register(client)
    uid = reg.get_json()["user"]["id"]

    conn = db.get_db(db_path)
    try:
        db.record_ai_usage(
            conn, uid, "https://example.com/other", "gemini", "gemini-4-hydrogen", "pending"
        )
        conn.commit()
    finally:
        conn.close()

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 429
    assert "limit" in resp.get_json()["error"].lower()
    # Pending row blocks before any provider reservation/HTTP call.
    assert len(ai_usage_rows(db_path)) == 1


# ---------------------------------------------------------------------------
# Gemini primary path / provider hierarchy
# ---------------------------------------------------------------------------

def test_gemini_primary_success_parses_candidates_and_records_usage(
    app, client, db_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        calls.append(
            {
                "url": url,
                "headers": headers or {},
                "json": kwargs.get("json") or {},
                "timeout": timeout,
            }
        )
        # A thought part with its own JSON must be skipped, not parsed.
        return FakeResponse(
            200,
            gemini_envelope(
                fenced_payload(),
                prompt_tokens=321,
                candidate_tokens=654,
                extra_parts=[{"text": '{"thought": "ignore me"}', "thought": True}],
            ),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post)
    url = "https://example.com/jobs/gemini-1"
    insert_job(
        db_path,
        url,
        title="Senior Backend Engineer",
        description="Python, Flask, PostgreSQL and AWS experience required.",
    )
    reg = register(client)
    uid = reg.get_json()["user"]["id"]

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data["ok"] is True
    assert data["cached"] is False
    assert data["provider"] == "gemini/gemini-3.5-flash-lite"
    assert data["model"] == "gemini-3.5-flash-lite"
    assert data["limits"] == {"user_remaining_today": 9}
    assert data["email"]["subject"] == SAMPLE_PAYLOAD["email"]["subject"]
    assert "AMINA APPLICANT" in data["cv"]["text"]

    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == (
        GEMINI_URL_PREFIX + "gemini-3.5-flash-lite:generateContent"
    )
    assert call["headers"]["x-goog-api-key"] == "test-gemini-key"
    assert "Authorization" not in call["headers"]
    assert "Mozilla" in call["headers"]["User-Agent"]
    assert call["timeout"] == 60
    body = call["json"]
    assert body["generationConfig"] == {
        "temperature": 0.4,
        "maxOutputTokens": 4096,
        "responseMimeType": "application/json",
    }
    assert body["contents"][0]["role"] == "user"
    prompt = body["contents"][0]["parts"][0]["text"]
    assert "Amina Applicant" in prompt
    assert "Senior Backend Engineer" in prompt
    assert "PostgreSQL" in prompt
    assert "Return ONLY this JSON object" in prompt

    rows = ai_usage_rows(db_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "gemini"
    assert row["model"] == "gemini-3.5-flash-lite"
    assert row["status"] == "ok"
    assert row["input_tokens"] == 321
    assert row["output_tokens"] == 654
    assert row["estimated_input_tokens"] > 0
    assert row["estimated_output_tokens"] == 4096
    assert row["reserved_output_tokens"] == 4096

    conn = sqlite3.connect(db_path)
    doc = conn.execute(
        "SELECT provider, model FROM generated_documents WHERE user_id = ? AND job_url = ?",
        (uid, url),
    ).fetchone()
    conn.close()
    assert doc == ("gemini/gemini-3.5-flash-lite", "gemini-3.5-flash-lite")


def test_provider_hierarchy_gemini_groq_openrouter_fallback(
    app, client, db_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        payload = kwargs.get("json") or {}
        calls.append({"url": url, "headers": headers or {}, "json": payload})
        n = len(calls)
        if "generativelanguage" in url:
            if n <= 2:
                return FakeResponse(
                    429,
                    {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}},
                    "RESOURCE_EXHAUSTED",
                )
            return FakeResponse(500, {"error": "internal"}, "500")
        if "groq.com" in url:
            return FakeResponse(503, {"error": "unavailable"}, "503")
        if payload.get("model") == "nvidia/nemotron-3.5-super-vl:free":
            return FakeResponse(429, {"error": "rate limited"}, "429")
        return FakeResponse(
            200,
            chat_envelope(
                fenced_payload(),
                usage={"prompt_tokens": 111, "completion_tokens": 222, "total_tokens": 333},
            ),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post)
    url = "https://example.com/jobs/hierarchy-1"
    insert_job(db_path, url)
    assert register(client).status_code == 201

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data["provider"] == (
        "openrouter/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    )
    assert data["model"] == "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    assert data["cached"] is False
    assert data["limits"] == {"user_remaining_today": 9}

    # Strict order: Gemini models (defaults) -> Groq -> OpenRouter models.
    assert len(calls) == 6
    assert calls[0]["url"] == GEMINI_URL_PREFIX + "gemini-3.5-flash-lite:generateContent"
    assert calls[1]["url"] == GEMINI_URL_PREFIX + "gemini-3.1-flash-lite:generateContent"
    assert calls[2]["url"] == GEMINI_URL_PREFIX + "gemini-4-hydrogen:generateContent"
    assert calls[3]["url"] == GROQ_URL
    assert calls[3]["json"]["model"] == "openai/gpt-oss-120b"
    assert calls[4]["url"] == OPENROUTER_URL
    assert calls[4]["json"]["model"] == "nvidia/nemotron-3.5-super-vl:free"
    assert calls[5]["url"] == OPENROUTER_URL
    assert calls[5]["json"]["model"] == "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    # Flash-Lite models leave default minimal thinking; Hydrogen gets low.
    assert "thinkingConfig" not in calls[0]["json"]["generationConfig"]
    assert "thinkingConfig" not in calls[1]["json"]["generationConfig"]
    assert calls[2]["json"]["generationConfig"]["thinkingConfig"] == {
        "thinkingLevel": "low"
    }

    for call in calls[:3]:
        assert call["headers"]["x-goog-api-key"] == "test-gemini-key"
    assert calls[3]["headers"]["Authorization"] == "Bearer test-groq-key"
    assert calls[3]["headers"]["User-Agent"].startswith("Mozilla/")
    for call in calls[4:]:
        assert call["headers"]["Authorization"] == "Bearer test-or-key"
        assert call["headers"]["HTTP-Referer"] == "http://127.0.0.1:9090"
        assert call["headers"]["X-Title"] == "Wueh!"

    rows = ai_usage_rows(db_path)
    assert [(r["provider"], r["model"], r["status"]) for r in rows] == [
        ("gemini", "gemini-3.5-flash-lite", "rate_limited"),
        ("gemini", "gemini-3.1-flash-lite", "rate_limited"),
        ("gemini", "gemini-4-hydrogen", "error"),
        ("groq", "openai/gpt-oss-120b", "error"),
        ("openrouter", "nvidia/nemotron-3.5-super-vl:free", "rate_limited"),
        ("openrouter", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", "ok"),
    ]
    # Errors/429 release the output reserve but keep the conservative input estimate.
    for row in rows[:-1]:
        assert row["output_tokens"] == 0
        assert row["input_tokens"] == row["estimated_input_tokens"] > 0
    assert rows[-1]["input_tokens"] == 111
    assert rows[-1]["output_tokens"] == 222


def test_provider_fallback_on_429_and_invalid_json(
    app, client, db_path, monkeypatch
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        calls.append(
            {
                "url": url,
                "headers": headers or {},
                "json": kwargs.get("json") or {},
                "timeout": timeout,
            }
        )
        if len(calls) == 1:
            return FakeResponse(429, {"error": {"message": "rate limited"}}, "rate limited")
        if len(calls) == 2:
            return FakeResponse(200, chat_envelope("this is not json at all"))
        return FakeResponse(
            200,
            chat_envelope("Here you go:\n```json\n" + json.dumps(SAMPLE_PAYLOAD) + "\n```\nDone."),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post)
    url = "https://example.com/jobs/fallback-1"
    insert_job(db_path, url, title="Backend Engineer", description="Python Flask PostgreSQL")
    assert register(client).status_code == 201

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data["provider"] == (
        "openrouter/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    )
    assert data["model"] == "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    assert data["cached"] is False
    assert data["limits"] == {"user_remaining_today": 9}

    assert len(calls) == 3
    assert calls[0]["url"] == GROQ_URL
    assert calls[0]["headers"]["Authorization"] == "Bearer test-groq-key"
    assert calls[0]["json"]["model"] == "openai/gpt-oss-120b"
    assert calls[1]["url"] == OPENROUTER_URL
    assert calls[1]["json"]["model"] == "nvidia/nemotron-3.5-super-vl:free"
    assert calls[2]["url"] == OPENROUTER_URL
    assert calls[2]["json"]["model"] == "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    for call in calls[1:]:
        assert call["headers"]["Authorization"] == "Bearer test-or-key"
        assert call["headers"]["HTTP-Referer"] == "http://127.0.0.1:9090"
        assert call["headers"]["X-Title"] == "Wueh!"
        assert "Mozilla" in call["headers"]["User-Agent"]

    rows = ai_usage_rows(db_path)
    assert [(r["provider"], r["model"], r["status"]) for r in rows] == [
        ("groq", "openai/gpt-oss-120b", "rate_limited"),
        ("openrouter", "nvidia/nemotron-3.5-super-vl:free", "invalid_response"),
        ("openrouter", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", "ok"),
    ]
    assert rows[1]["output_tokens"] == ai.estimate_tokens("this is not json at all")
    assert rows[2]["output_tokens"] == ai.estimate_tokens(
        "Here you go:\n```json\n" + json.dumps(SAMPLE_PAYLOAD) + "\n```\nDone."
    )


def test_all_providers_fail_returns_502_and_no_document(
    app, client, db_path, monkeypatch
):
    def fake_post(*args, **kwargs):
        return FakeResponse(500, {"error": "boom"}, "server error")

    monkeypatch.setattr(ai.requests, "post", fake_post)
    url = "https://example.com/jobs/all-fail"
    insert_job(db_path, url)
    assert register(client).status_code == 201

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 502
    assert "error" in resp.get_json()

    conn = sqlite3.connect(db_path)
    doc_count = conn.execute("SELECT COUNT(*) FROM generated_documents").fetchone()[0]
    conn.close()
    assert doc_count == 0
    rows = ai_usage_rows(db_path)
    assert len(rows) == 1
    assert rows[0]["status"] == "error"
    assert rows[0]["output_tokens"] == 0


def test_no_api_keys_returns_503(client, db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GROQ_API_KEY", "")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    url = "https://example.com/jobs/no-keys"
    insert_job(db_path, url)
    assert register(client).status_code == 201

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 503
    assert "not configured" in resp.get_json()["error"].lower()


# ---------------------------------------------------------------------------
# Full rate limiting: RPM, TPM, RPD, TPD, day boundaries
# ---------------------------------------------------------------------------

def test_rpm_limit_blocks_second_call_and_falls_back(
    app, client, db_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("GEMINI_RPM", "1")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "")
    fixed = [datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(ai, "_now", lambda: fixed[0])
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        calls.append({"url": url, "json": kwargs.get("json") or {}})
        if "generativelanguage" in url:
            return FakeResponse(
                200, gemini_envelope(fenced_payload(), prompt_tokens=100, candidate_tokens=50)
            )
        return FakeResponse(
            200,
            chat_envelope(
                fenced_payload(), usage={"prompt_tokens": 100, "completion_tokens": 50}
            ),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post)
    url1 = "https://example.com/jobs/rpm-1"
    url2 = "https://example.com/jobs/rpm-2"
    url3 = "https://example.com/jobs/rpm-3"
    for url in (url1, url2, url3):
        insert_job(db_path, url)
    assert register(client).status_code == 201

    first = client.post("/api/jobs/generate", json={"url": url1})
    assert first.status_code == 200
    assert first.get_json()["provider"] == "gemini/gemini-3.5-flash-lite"
    assert len(calls) == 1

    # Second Gemini call inside the rolling 60s window is skipped; Groq serves it.
    second = client.post("/api/jobs/generate", json={"url": url2})
    assert second.status_code == 200, second.get_data(as_text=True)
    assert second.get_json()["provider"] == "groq/openai/gpt-oss-120b"
    assert len(calls) == 2
    assert calls[0]["url"].startswith(GEMINI_URL_PREFIX)
    assert calls[1]["url"] == GROQ_URL

    rows = ai_usage_rows(db_path)
    assert [(r["provider"], r["model"], r["status"]) for r in rows] == [
        ("gemini", "gemini-3.5-flash-lite", "ok"),
        ("groq", "openai/gpt-oss-120b", "ok"),
    ]

    # After the minute rolls over Gemini is eligible again.
    fixed[0] = fixed[0] + timedelta(seconds=61)
    third = client.post("/api/jobs/generate", json={"url": url3})
    assert third.status_code == 200
    assert third.get_json()["provider"] == "gemini/gemini-3.5-flash-lite"
    assert len(calls) == 3
    assert calls[2]["url"].startswith(GEMINI_URL_PREFIX)


def test_tpm_limit_blocks_when_estimate_exceeds_rolling_minute(
    app, client, db_path, monkeypatch
):
    url1 = "https://example.com/jobs/tpm-1"
    url2 = "https://example.com/jobs/tpm-2"
    insert_job(db_path, url1)
    insert_job(db_path, url2)
    est1 = ai.estimate_messages_tokens(ai.build_messages(job_dict(url1), TEST_CANDIDATE)) + 4096
    est2 = ai.estimate_messages_tokens(ai.build_messages(job_dict(url2), TEST_CANDIDATE)) + 4096
    monkeypatch.setenv("GROQ_TPM", str(max(est1, est2)))
    fixed = [datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(ai, "_now", lambda: fixed[0])
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        calls.append(url)
        return FakeResponse(
            200,
            chat_envelope(
                fenced_payload(), usage={"prompt_tokens": 100, "completion_tokens": 50}
            ),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post)
    assert register(client).status_code == 201

    first = client.post("/api/jobs/generate", json={"url": url1})
    assert first.status_code == 200
    assert len(calls) == 1

    # First call finalized with 150 actual tokens; adding the second call's
    # estimate+reserve now exceeds the rolling TPM cap.
    second = client.post("/api/jobs/generate", json={"url": url2})
    assert second.status_code == 429
    assert "quota" in second.get_json()["error"].lower()
    assert len(calls) == 1

    rows = ai_usage_rows(db_path)
    assert len(rows) == 1
    assert rows[0]["status"] == "ok"
    assert rows[0]["input_tokens"] == 100 and rows[0]["output_tokens"] == 50


def test_groq_tpd_blocks_daily_tokens(app, client, db_path, monkeypatch):
    url1 = "https://example.com/jobs/tpd-1"
    url2 = "https://example.com/jobs/tpd-2"
    insert_job(db_path, url1)
    insert_job(db_path, url2)
    est1 = ai.estimate_messages_tokens(ai.build_messages(job_dict(url1), TEST_CANDIDATE)) + 4096
    est2 = ai.estimate_messages_tokens(ai.build_messages(job_dict(url2), TEST_CANDIDATE)) + 4096
    monkeypatch.setenv("GROQ_RPM", "100")
    monkeypatch.setenv("GROQ_TPM", "100000")
    monkeypatch.setenv("GROQ_TPD", str(max(est1, est2)))
    fixed = [datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(ai, "_now", lambda: fixed[0])
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        calls.append(url)
        return FakeResponse(
            200,
            chat_envelope(
                fenced_payload(), usage={"prompt_tokens": 100, "completion_tokens": 50}
            ),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post)
    assert register(client).status_code == 201

    first = client.post("/api/jobs/generate", json={"url": url1})
    assert first.status_code == 200
    second = client.post("/api/jobs/generate", json={"url": url2})
    assert second.status_code == 429
    assert "quota" in second.get_json()["error"].lower()
    assert len(calls) == 1
    assert len(ai_usage_rows(db_path)) == 1


def test_rpd_limit_blocks_second_generation(app, client, db_path, monkeypatch):
    monkeypatch.setenv("GROQ_RPD", "1")
    fixed = [datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(ai, "_now", lambda: fixed[0])
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        calls.append(url)
        return FakeResponse(
            200,
            chat_envelope(
                fenced_payload(), usage={"prompt_tokens": 100, "completion_tokens": 50}
            ),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post)
    url1 = "https://example.com/jobs/rpd-1"
    url2 = "https://example.com/jobs/rpd-2"
    insert_job(db_path, url1)
    insert_job(db_path, url2)
    assert register(client).status_code == 201

    first = client.post("/api/jobs/generate", json={"url": url1})
    assert first.status_code == 200
    second = client.post("/api/jobs/generate", json={"url": url2})
    assert second.status_code == 429
    assert "rate limit" in second.get_json()["error"].lower()
    assert len(calls) == 1
    assert len(ai_usage_rows(db_path)) == 1


def test_provider_daily_cap_zero_returns_429_without_calling_provider(
    app, client, db_path, monkeypatch
):
    monkeypatch.setenv("GROQ_RPD", "0")
    url = "https://example.com/jobs/provider-cap"
    insert_job(db_path, url)
    assert register(client).status_code == 201

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 429
    error = resp.get_json()["error"].lower()
    assert "quota" in error or "rate limit" in error
    assert ai_usage_rows(db_path) == []


def test_all_providers_exhausted_precheck_returns_429(
    app, client, db_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")
    monkeypatch.setenv("GEMINI_RPM", "0")
    monkeypatch.setenv("GROQ_RPM", "0")
    monkeypatch.setenv("OPENROUTER_RPM", "0")
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        calls.append(url)
        return FakeResponse(200, chat_envelope(fenced_payload()))

    monkeypatch.setattr(ai.requests, "post", fake_post)
    url = "https://example.com/jobs/all-exhausted"
    insert_job(db_path, url)
    assert register(client).status_code == 201

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 429
    error = resp.get_json()["error"].lower()
    assert "rate limit" in error and "quota" in error
    assert calls == []
    assert ai_usage_rows(db_path) == []


def test_all_providers_rate_limited_returns_429(app, client, db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "")
    monkeypatch.setenv("OPENROUTER_FALLBACK_MODELS", "")
    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        calls.append(url)
        return FakeResponse(429, {"error": {"status": "RESOURCE_EXHAUSTED"}}, "429")

    monkeypatch.setattr(ai.requests, "post", fake_post)
    url = "https://example.com/jobs/all-rate-limited"
    insert_job(db_path, url)
    assert register(client).status_code == 201

    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 429
    assert "rate limit" in resp.get_json()["error"].lower()
    assert len(calls) == 3
    rows = ai_usage_rows(db_path)
    assert [r["status"] for r in rows] == ["rate_limited"] * 3
    assert [r["provider"] for r in rows] == ["gemini", "groq", "openrouter"]


def test_gemini_day_boundary_pacific_and_utc_providers():
    winter_before_pt_midnight = datetime(2026, 12, 25, 3, 0, tzinfo=timezone.utc)
    assert db.provider_day_bounds("gemini", winter_before_pt_midnight) == (
        "2026-12-24T08:00:00Z",
        "2026-12-25T08:00:00Z",
    )
    winter_after_pt_midnight = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
    assert db.provider_day_bounds("gemini", winter_after_pt_midnight) == (
        "2026-12-25T08:00:00Z",
        "2026-12-26T08:00:00Z",
    )
    # PDT (UTC-7) during summer.
    summer = datetime(2026, 7, 1, 6, 30, tzinfo=timezone.utc)
    assert db.provider_day_bounds("gemini", summer) == (
        "2026-06-30T07:00:00Z",
        "2026-07-01T07:00:00Z",
    )
    # Groq/OpenRouter use UTC calendar days.
    assert db.provider_day_bounds("groq", winter_before_pt_midnight) == (
        "2026-12-25T00:00:00Z",
        "2026-12-26T00:00:00Z",
    )
    assert db.provider_day_bounds("openrouter", winter_before_pt_midnight) == (
        "2026-12-25T00:00:00Z",
        "2026-12-26T00:00:00Z",
    )


def test_gemini_rpd_uses_pacific_day_boundary(tmp_path):
    db_path = str(tmp_path / "limiter.db")
    db.init_db(db_path)
    conn = db.get_db(db_path)
    try:
        before_pt_midnight = datetime(2026, 12, 25, 7, 0, tzinfo=timezone.utc)
        after_pt_midnight = datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc)
        same_pt_day = datetime(2026, 12, 25, 8, 45, tzinfo=timezone.utc)

        first, report = db.reserve_ai_usage(
            conn,
            1,
            "https://example.com/a",
            "gemini",
            "gemini-4-hydrogen",
            estimated_input_tokens=100,
            reserved_output_tokens=100,
            rpm=5,
            tpm=250000,
            rpd=1,
            tpd=None,
            per_model=True,
            now=before_pt_midnight,
        )
        assert first is not None, report
        db.finalize_ai_usage(conn, first, "ok", input_tokens=100, output_tokens=100)

        # Same UTC day but a new Pacific day -> the old row no longer counts.
        second, report2 = db.reserve_ai_usage(
            conn,
            1,
            "https://example.com/b",
            "gemini",
            "gemini-4-hydrogen",
            estimated_input_tokens=100,
            reserved_output_tokens=100,
            rpm=5,
            tpm=250000,
            rpd=1,
            tpd=None,
            per_model=True,
            now=after_pt_midnight,
        )
        assert second is not None, report2
        db.finalize_ai_usage(conn, second, "ok", input_tokens=100, output_tokens=100)

        # Third call is in the same Pacific day -> RPD exceeded and skipped.
        third, report3 = db.reserve_ai_usage(
            conn,
            1,
            "https://example.com/c",
            "gemini",
            "gemini-4-hydrogen",
            estimated_input_tokens=100,
            reserved_output_tokens=100,
            rpm=5,
            tpm=250000,
            rpd=1,
            tpd=None,
            per_model=True,
            now=same_pt_day,
        )
        assert third is None
        assert report3["reason"] == "rpd"

        # Contrast: Groq's UTC day includes both 07:00Z and 08:30Z.
        groq_first, _ = db.reserve_ai_usage(
            conn,
            1,
            "https://example.com/g1",
            "groq",
            "openai/gpt-oss-120b",
            estimated_input_tokens=100,
            reserved_output_tokens=100,
            rpm=10,
            tpm=8000,
            rpd=1,
            tpd=200000,
            now=before_pt_midnight,
        )
        assert groq_first is not None
        db.finalize_ai_usage(conn, groq_first, "ok", input_tokens=100, output_tokens=100)
        groq_second, groq_report = db.reserve_ai_usage(
            conn,
            1,
            "https://example.com/g2",
            "groq",
            "openai/gpt-oss-120b",
            estimated_input_tokens=100,
            reserved_output_tokens=100,
            rpm=10,
            tpm=8000,
            rpd=1,
            tpd=200000,
            now=after_pt_midnight,
        )
        assert groq_second is None
        assert groq_report["reason"] == "rpd"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Model lists / default caps / env / .env parser
# ---------------------------------------------------------------------------

def test_gemini_model_chain_defaults_and_env_override(monkeypatch, tmp_path):
    monkeypatch.setattr(ai, "ENV_PATH", str(tmp_path / "missing.env"))
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_FALLBACK_MODELS", raising=False)
    assert ai._gemini_models() == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-4-hydrogen",
    ]
    # Paid-only models must never be defaults.
    assert "gemini-4-carbon" not in ai._gemini_models()
    assert "gemini-4-neon" not in ai._gemini_models()

    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv(
        "GEMINI_FALLBACK_MODELS", "gemini-3.6-flash, gemini-3.8-flash, gemini-3.5-flash-lite"
    )
    assert ai._gemini_models() == [
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
    ]

    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "")
    assert ai._gemini_models() == ["gemini-3.8-flash"]


def test_openrouter_model_chain_defaults_and_env_override(monkeypatch, tmp_path):
    monkeypatch.setattr(ai, "ENV_PATH", str(tmp_path / "missing.env"))
    monkeypatch.delenv("OPENROUTER_MODEL", raising=False)
    monkeypatch.delenv("OPENROUTER_FALLBACK_MODELS", raising=False)
    assert ai._openrouter_models() == [
        "nvidia/nemotron-3.5-super-vl:free",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
        "recursive/flint-v1.1:free",
    ]

    monkeypatch.setenv("OPENROUTER_MODEL", "custom/primary:free")
    monkeypatch.setenv(
        "OPENROUTER_FALLBACK_MODELS", "custom/fb1:free, custom/fb2:free , custom/fb1:free"
    )
    assert ai._openrouter_models() == [
        "custom/primary:free",
        "custom/fb1:free",
        "custom/fb2:free",
    ]


def test_default_rate_limits_and_env_overrides(app, monkeypatch):
    flash = {"rpm": 5, "tpm": 250000, "rpd": 20, "tpd": None}
    for model in (
        "gemini-4-hydrogen",
        "gemini-helium",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.7-flash",
    ):
        assert ai.get_model_limits("gemini", model) == flash
    for model in ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
        assert ai.get_model_limits("gemini", model) == {
            "rpm": 15,
            "tpm": 250000,
            "rpd": 500,
            "tpd": None,
        }
    for model in ("gemma-4-31b-it", "gemma-4-26b-a4b-it"):
        assert ai.get_model_limits("gemini", model) == {
            "rpm": 30,
            "tpm": 16000,
            "rpd": 14400,
            "tpd": None,
        }
    # Unknown Gemini models fall back to conservative flash-class limits.
    assert ai.get_model_limits("gemini", "some-new-free-model") == flash
    assert ai.get_model_limits("groq", "openai/gpt-oss-120b") == {
        "rpm": 10,
        "tpm": 8000,
        "rpd": 100,
        "tpd": 200000,
    }
    assert ai.get_model_limits("openrouter", "nvidia/nemotron-3.5-super-vl:free") == {
        "rpm": 20,
        "tpm": None,
        "rpd": 50,
        "tpd": None,
    }
    assert ai.DEFAULT_MAX_OUTPUT_TOKENS == 4096

    monkeypatch.setenv("GEMINI_RPM", "2")
    monkeypatch.setenv("GEMINI_TPM", "1000")
    monkeypatch.setenv("GEMINI_RPD", "3")
    monkeypatch.setenv("GROQ_RPM", "4")
    monkeypatch.setenv("GROQ_TPM", "5000")
    monkeypatch.setenv("GROQ_RPD", "6")
    monkeypatch.setenv("GROQ_TPD", "7000")
    monkeypatch.setenv("OPENROUTER_RPM", "8")
    monkeypatch.setenv("OPENROUTER_RPD", "9")
    assert ai.get_model_limits("gemini", "gemini-4-hydrogen") == {
        "rpm": 2,
        "tpm": 1000,
        "rpd": 3,
        "tpd": None,
    }
    assert ai.get_model_limits("groq", "openai/gpt-oss-120b") == {
        "rpm": 4,
        "tpm": 5000,
        "rpd": 6,
        "tpd": 7000,
    }
    assert ai.get_model_limits("openrouter", "x") == {
        "rpm": 8,
        "tpm": None,
        "rpd": 9,
        "tpd": None,
    }


def test_limits_report_contains_caps_and_usage(app, db_path):
    conn = db.get_db(db_path)
    try:
        report = ai.get_limits_report(conn)
    finally:
        conn.close()
    assert report["user_daily_limit"] == 10
    assert report["gemini"]["gemini-4-hydrogen"]["caps"]["rpm"] == 5
    assert report["gemini"]["gemini-4-hydrogen"]["usage"] == {
        "rpm_requests": 0,
        "rpm_tokens": 0,
        "rpd_requests": 0,
        "rpd_tokens": 0,
    }
    assert report["groq"]["openai/gpt-oss-120b"]["caps"]["tpd"] == 200000
    assert report["openrouter"]["nvidia/nemotron-3.5-super-vl:free"]["caps"]["rpd"] == 50


def test_ai_usage_table_migrates_legacy_columns(tmp_path):
    path = str(tmp_path / "legacy_ai.db")
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE ai_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            job_url TEXT,
            provider TEXT NOT NULL,
            model TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )
        """
    )
    conn.execute(
        "INSERT INTO ai_usage (user_id, job_url, provider, model, status) "
        "VALUES (1, 'u', 'groq', 'openai/gpt-oss-120b', 'success')"
    )
    conn.commit()
    conn.close()

    init_db(path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(ai_usage)")}
    rows = conn.execute("SELECT provider, status, input_tokens, output_tokens FROM ai_usage").fetchall()
    conn.close()
    for column in (
        "input_tokens",
        "output_tokens",
        "estimated_input_tokens",
        "estimated_output_tokens",
        "reserved_output_tokens",
    ):
        assert column in cols
    assert rows == [("groq", "success", 0, 0)]


def test_load_env_parser_reads_file_without_overriding(tmp_path, monkeypatch):
    env_file = tmp_path / "test.env"
    env_file.write_text(
        "# comment line\n"
        "KJF_TEST_A=from_file\n"
        'KJF_TEST_B="quoted value"\n'
        "export KJF_TEST_C='single quoted'\n"
        "GEMINI_API_KEY=from_env_file\n"
        "KJF_TEST_A=ignored_second\n"
    )
    monkeypatch.setenv("KJF_TEST_A", "preexisting")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    for key in ("KJF_TEST_B", "KJF_TEST_C"):
        os.environ.pop(key, None)
    try:
        ai.load_env(str(env_file))
        assert os.environ["KJF_TEST_A"] == "preexisting"
        assert os.environ["KJF_TEST_B"] == "quoted value"
        assert os.environ["KJF_TEST_C"] == "single quoted"
        assert os.environ["GEMINI_API_KEY"] == "from_env_file"
    finally:
        for key in ("KJF_TEST_B", "KJF_TEST_C", "GEMINI_API_KEY"):
            os.environ.pop(key, None)

def test_ai_prompts_keep_volunteering_out_of_work_experience():
    messages = ai.build_messages(job_dict("https://example.com/jobs/vol-1"), TEST_CANDIDATE)
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert messages[0]["role"] == "system"
    assert "NEVER place volunteering" in system
    assert "cv.experience" in system
    assert "cv.volunteer" in system
    assert "Never put volunteer roles" in user
    assert '"volunteer": [' in user
    assert "Volunteer Experience" in user


def test_cv_keeps_volunteer_roles_separate_and_moves_misplaced_entries(tmp_path):
    raw = copy.deepcopy(SAMPLE_PAYLOAD["cv"])
    raw["volunteer"] = [
        {
            "title": "Volunteer",
            "organization": "Champions for SDGs",
            "location": "Nairobi, Kenya",
            "dates": "Dec 2024 - Present",
            "bullets": ["Ran community outreach on the SDGs."],
        }
    ]
    # Simulate a model ignoring the prompt and putting a volunteer role under
    # experience; a paid "Volunteer Coordinator" role must not be moved.
    raw["experience"].append(
        {
            "title": "Volunteer",
            "company": "Community Cleanup Trust",
            "location": "Nairobi, Kenya",
            "dates": "Jan 2024 - Mar 2024",
            "bullets": ["Supported weekend cleanups."],
        }
    )
    raw["experience"].append(
        {
            "title": "Volunteer Coordinator",
            "company": "Acme Nonprofit",
            "location": "Nairobi, Kenya",
            "dates": "2022 - 2023",
            "bullets": ["Coordinated volunteer programmes."],
        }
    )
    data = cv.normalize_cv_data(raw)
    exp_titles = [item["title"] for item in data["experience"]]
    vol_titles = [item["title"] for item in data["volunteer"]]
    assert "Volunteer" not in exp_titles
    assert "Volunteer Coordinator" in exp_titles
    assert vol_titles.count("Volunteer") == 2
    assert "Champions for SDGs" in [v["company"] for v in data["volunteer"]]
    assert "Community Cleanup Trust" in [v["company"] for v in data["volunteer"]]

    text = cv.build_cv_text(data)
    experience_part = text.split("\nEXPERIENCE\n", 1)[1].split(
        "\nVOLUNTEER EXPERIENCE\n", 1
    )[0]
    volunteer_part = text.split("\nVOLUNTEER EXPERIENCE\n", 1)[1].split(
        "\nEDUCATION\n", 1
    )[0]
    assert "Champions for SDGs" not in experience_part
    assert "Community Cleanup Trust" not in experience_part
    assert "Volunteer Coordinator" in experience_part
    assert "Champions for SDGs" in volunteer_part
    assert "Community Cleanup Trust" in volunteer_part

    pdf_path = tmp_path / "cv.pdf"
    cv.render_cv_pdf(data, str(pdf_path))
    assert pdf_path.read_bytes().startswith(b"%PDF")

def test_generate_uses_logged_in_profile_and_invalidates_on_profile_change(
    client, mock_ai, db_path
):
    url = "https://example.com/jobs/policy-research-1"
    insert_job(
        db_path, url, title="Policy Research Assistant", company="KIPPRA",
        description="Support policy research, data analysis and stakeholder engagement.",
    )
    assert register(client, email="amina@example.com").status_code == 201
    first = client.post("/api/jobs/generate", json={"url": url})
    assert first.status_code == 200, first.get_data(as_text=True)
    first_data = first.get_json()
    assert first_data["cached"] is False
    assert "AMINA APPLICANT" in first_data["cv"]["text"]
    assert "amina@example.com" in first_data["cv"]["text"]
    assert "Amina Wanjiku" not in first_data["cv"]["text"]
    assert "Policy Research Assistant" in first_data["cover_letter"]["text"]
    first_prompt = mock_ai[0]["json"]["messages"][1]["content"]
    assert "Amina Applicant" in first_prompt
    assert "amina@example.com" in first_prompt
    assert "Built REST APIs." in first_prompt
    assert "Policy Research Assistant" in first_prompt
    assert "SavannaPay" not in first_prompt
    assert "Amina Wanjiku" not in first_prompt

    updated = {
        **TEST_PROFILE,
        "full_name": "Grace Mumbua Mutua",
        "headline": "Policy Researcher",
        "summary": "Research and policy professional focused on ESG and youth development.",
        "phone": "+254703914693",
        "skills": ["Policy Analysis", "Research and Documentation", "ESG Reporting"],
    }
    assert client.put("/api/profile", json=updated).status_code == 200
    second = client.post("/api/jobs/generate", json={"url": url})
    assert second.status_code == 200, second.get_data(as_text=True)
    second_data = second.get_json()
    assert second_data["cached"] is False
    assert "GRACE MUMBUA MUTUA" in second_data["cv"]["text"]
    assert "amina@example.com" in second_data["cv"]["text"]
    assert "AMINA APPLICANT" not in second_data["cv"]["text"]
    second_prompt = mock_ai[1]["json"]["messages"][1]["content"]
    assert "Grace Mumbua Mutua" in second_prompt
    assert "Policy Analysis" in second_prompt
    assert "ESG Reporting" in second_prompt
    assert "Amina Applicant" not in second_prompt


def test_default_user_daily_limit_is_250():
    assert ai.DEFAULT_AI_DAILY_LIMIT_PER_USER == 250


def test_candidate_profile_from_db_splits_volunteering_and_contact():
    profile = {
        **TEST_PROFILE,
        "full_name": "Grace Mumbua Mutua",
        "phone": "+254703914693",
        "summary": "Policy researcher.",
        "experiences": TEST_PROFILE["experiences"] + [
            {
                "job_title": "Volunteer",
                "company": "Champions for SDGs",
                "location": "Nairobi",
                "start_date": "2024-12",
                "end_date": "",
                "is_current": True,
                "description": "SDG awareness campaigns.",
            }
        ],
        "skills": ["Policy Analysis", "ESG Reporting"],
    }
    candidate = build_candidate_profile(profile, email="mumbuagrace930@gmail.com")
    assert candidate["full_name"] == "Grace Mumbua Mutua"
    assert candidate["email"] == "mumbuagrace930@gmail.com"
    assert candidate["phone"] == "+254703914693"
    assert [e["title"] for e in candidate["experience"]] == ["Software Engineer"]
    assert candidate["volunteer"][0]["title"] == "Volunteer"
    assert candidate["volunteer"][0]["company"] == "Champions for SDGs"
    messages = ai.build_messages(job_dict("https://example.com/jobs/grace"), candidate)
    assert "Champions for SDGs" in messages[1]["content"]
    assert "Grace Mumbua Mutua" in messages[1]["content"]

def test_editable_docx_downloads_for_cv_and_cover_letter(
    client, mock_ai, db_path
):
    url = "https://example.com/jobs/docx-1"
    insert_job(db_path, url, title="Policy Research Assistant", company="KIPPRA")
    assert register(client, email="docx@example.com").status_code == 201
    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data["cv"]["docx_url"] == data["cv"]["pdf_url"].replace(".pdf", ".docx")
    assert data["cover_letter"]["docx_url"] == (
        data["cover_letter"]["pdf_url"].replace(".pdf", ".docx")
    )
    for kind, url_key, label in (
        ("cv", "docx_url", "CV"),
        ("cover_letter", "docx_url", "Cover_Letter"),
    ):
        art = client.get(data[kind][url_key])
        assert art.status_code == 200
        assert art.mimetype == (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        assert art.data.startswith(b"PK")
        assert f"_{label}.docx" in art.headers.get("Content-Disposition", "")
        with zipfile.ZipFile(io.BytesIO(art.data)) as zf:
            xml = zf.read("word/document.xml").decode("utf-8", "replace")
        if kind == "cv":
            assert "AMINA APPLICANT" in xml
            assert "SUMMARY" in xml
            assert "EXPERIENCE" in xml
            assert "Led design and delivery" in xml
        else:
            assert "Amina Applicant" in xml
            assert "Dear Hiring Manager" in xml
        art.close()
    # Unknown artifact kind remains 404.
    assert client.get(f"/api/jobs/artifacts/{data['cv']['docx_url'].split('/')[4]}/other.docx").status_code == 404


def test_docx_download_requires_owner_and_auth(client, mock_ai, db_path):
    url = "https://example.com/jobs/docx-auth-1"
    insert_job(db_path, url)
    assert register(client, email="owner@example.com").status_code == 201
    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 200
    docx_url = resp.get_json()["cv"]["docx_url"]
    doc_id = docx_url.split("/")[4]
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get(docx_url).status_code == 401
    assert register(client, email="other@example.com").status_code == 201
    assert client.get(docx_url).status_code in (403, 404)
    assert client.get(f"/api/jobs/artifacts/{doc_id}/missing.docx").status_code == 404


def test_ai_prompt_curates_cv_to_target_job_without_twisting_dates():
    candidate = build_candidate_profile({
        **TEST_PROFILE,
        "full_name": "Grace Mumbua Mutua",
        "headline": "International Relations & Diplomacy Graduate | Policy Research | ESG Reporting",
        "summary": "Policy researcher focused on governance and ESG.",
        "skills": ["Policy Analysis", "Research and Documentation", "ESG Reporting"],
        "experiences": [{
            "job_title": "Research Intern",
            "company": "Suvira Africa",
            "location": "Nairobi, Kenya",
            "start_date": "2026-08",
            "end_date": "",
            "is_current": True,
            "description": (
                "Supporting flagship research on barriers to business formalisation "
                "and policy incentives; conducting desk research and data analysis; "
                "presenting findings and coordinating volunteers."
            ),
        }],
    }, email="grace@example.com")
    job = job_dict(
        "https://example.com/jobs/sales-associate",
        title="Sales Associate",
        company="Adept Systems",
        description="Retail sales associate: customer service, sales targets, market research.",
    )
    system = ai.build_messages(job, candidate)[0]["content"]
    user = ai.build_messages(job, candidate)[1]["content"]

    assert "ATS" in system and "tailored" in system
    assert "Sales Associate" in user
    assert "Suvira Africa" in user
    # Facts and employment dates must stay fixed; years must not be inflated.
    assert "MUST NOT invent" in user
    assert "MUST NEVER twist" in user
    assert "years of experience" in user
    assert "Keep every role's dates" in user
    assert "keep each real title, company, location and dates EXACTLY" in user
    # Summary, headline, skills and bullets must be curated from the posting.
    assert "CURATION IS EXPECTED" in user
    assert "tailor the CV aggressively to the target job title" in user
    assert "business formalisation" in user
    assert "market research, business analysis" in user
    assert "never copy them verbatim" in user
    assert "not policy research" in user
    assert "brief or truncated" in user
    assert "job title/posting keywords" in user
    assert "Rewrite bullets using target" in user
    assert "preserve concrete duties" in user
    assert '"headline": "3-8 word target-job-aligned professional headline"' in user
    assert '"ats_keywords":' in user
    assert "AT LEAST 6 grouped ATS skill bullet lines" in user
    assert "6-8 grouped lines" in user


def test_generate_uses_target_job_headline_not_saved_profile_headline(
    client, db_path, monkeypatch
):
    tailored = copy.deepcopy(SAMPLE_PAYLOAD)
    tailored["cv"]["headline"] = "Market Research & Business Development Professional"
    tailored["cv"]["summary"] = (
        "Market research and business development professional with experience "
        "turning business formalisation and policy research into stakeholder insights."
    )
    tailored["cv"]["skills"] = [
        "Market Research: Business Analysis, Data Collection, Insight Reporting",
        "Engagement: Stakeholder Communication, Coordination, Presentation",
    ]
    tailored["cv"]["experience"][0]["bullets"] = [
        "Led market and business research on formalisation barriers and policy incentives."
    ]

    calls = []

    def fake_post(url, headers=None, timeout=None, **kwargs):
        calls.append(kwargs.get("json") or {})
        return FakeResponse(
            200,
            chat_envelope(
                fenced_payload(tailored),
                usage={"prompt_tokens": 900, "completion_tokens": 400, "total_tokens": 1300},
            ),
        )

    monkeypatch.setattr(ai.requests, "post", fake_post)
    assert register(client, email="headline@example.com").status_code == 201
    url = "https://example.com/jobs/sales-headline-1"
    insert_job(
        db_path, url, title="Sales Associate", company="Adept Systems",
        description="Retail sales, customer service and market research.",
    )
    resp = client.post("/api/jobs/generate", json={"url": url})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    cv_lines = data["cv"]["text"].splitlines()
    assert cv_lines[0] == "AMINA APPLICANT"
    assert cv_lines[1] == "Market Research & Business Development Professional"
    assert "Software Engineer" != cv_lines[1]

    conn = sqlite3.connect(db_path)
    stored = conn.execute(
        "SELECT cv_text, cover_letter_text FROM generated_documents WHERE job_url = ?",
        (url,),
    ).fetchone()
    conn.close()
    assert stored is not None
    assert stored[0].splitlines()[1] == "Market Research & Business Development Professional"
    assert stored[1].splitlines()[1] == "Market Research & Business Development Professional"
    assert "Mar 2023 - Present" in stored[0]
    assert len(calls) == 1
    prompt = calls[0]["messages"][1]["content"]
    assert "Sales Associate" in prompt
    assert "MUST NEVER twist" in prompt


def test_prompt_version_change_invalidates_cached_cv(client, mock_ai, db_path, monkeypatch):
    assert register(client, email="version@example.com").status_code == 201
    url = "https://example.com/jobs/version-1"
    insert_job(db_path, url, title="Software Engineer", company="Acme Kenya")
    first = client.post("/api/jobs/generate", json={"url": url})
    assert first.status_code == 200 and first.get_json()["cached"] is False
    second = client.post("/api/jobs/generate", json={"url": url})
    assert second.status_code == 200 and second.get_json()["cached"] is True
    assert len(mock_ai) == 1

    monkeypatch.setattr(ai, "PROMPT_VERSION", "test-next-prompt-version")
    third = client.post("/api/jobs/generate", json={"url": url})
    assert third.status_code == 200, third.get_data(as_text=True)
    assert third.get_json()["cached"] is False
    assert len(mock_ai) == 2


def test_cv_skills_are_expanded_to_at_least_six_bullet_lines():
    raw = copy.deepcopy(SAMPLE_PAYLOAD["cv"])
    raw["skills"] = [
        "Languages: Python, JavaScript, TypeScript, SQL",
        "Frameworks: Flask, Django, FastAPI, React",
        "Databases: PostgreSQL, MySQL, Redis",
    ]
    data = cv.normalize_cv_data(raw)
    assert len(data["skills"]) >= 6
    text = cv.build_cv_text(data, profile=TEST_CANDIDATE)
    skills_block = text.split("\nSKILLS\n", 1)[1].split("\nEXPERIENCE\n", 1)[0]
    bullets = [line for line in skills_block.splitlines() if line.startswith("- ")]
    assert len(bullets) >= 6
    combined = " ".join(bullets)
    for skill in ("Python", "Flask", "PostgreSQL", "React", "SQL"):
        assert skill in combined
