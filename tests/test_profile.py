import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.profile import JOB_LEVEL_OPTIONS, get_profile, save_profile  # noqa: E402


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


COMPLETE_PROFILE = {
    "full_name": "Amina Wanjiku",
    "headline": "Full-Stack Software Engineer",
    "location": "Nairobi, Kenya",
    "phone": "+254700000000",
    "summary": "Engineer building web platforms.",
    "desired_jobs": ["Software Engineer", "Python Developer"],
    "job_levels": ["Mid level", "Senior"],
    "experiences": [
        {
            "job_title": "Software Engineer",
            "company": "Acme Ltd",
            "location": "Nairobi",
            "start_date": "2022-01",
            "end_date": "",
            "is_current": True,
            "description": "Built REST APIs and React frontends.",
        }
    ],
    "skills": ["Python", "Flask", "SQL", "React"],
}


def raw_register(client, email="ada@example.com", name="Ada"):
    return client.post(
        "/api/auth/register",
        json={"email": email, "password": "password123", "name": name},
    )


def test_incomplete_profile_gate_and_completion_flow(client):
    assert raw_register(client).status_code == 201

    # Incomplete profile: jobs page and jobs APIs are gated to /profile.
    root = client.get("/")
    assert root.status_code == 302
    assert "/profile" in root.headers["Location"]

    profile_page = client.get("/profile")
    assert profile_page.status_code == 200
    assert b"profile" in profile_page.data.lower()

    jobs_resp = client.get("/api/jobs")
    assert jobs_resp.status_code == 403
    assert jobs_resp.get_json()["needs_profile"] is True
    assert client.get("/api/status").status_code == 403
    assert client.get("/job?url=https://x.test/1").status_code == 302

    prof = client.get("/api/profile")
    assert prof.status_code == 200
    data = prof.get_json()
    assert data["profile"]["completed"] is False
    assert len(data["profile"]["missing"]) == 4
    assert data["options"]["job_levels"] == JOB_LEVEL_OPTIONS

    # Saving a partial draft is allowed, but does not unlock jobs.
    partial = {
        "desired_jobs": ["Software Engineer"],
        "job_levels": ["mid level"],
        "skills": ["Python"],
        "experiences": [],
    }
    saved = client.put("/api/profile", json=partial)
    assert saved.status_code == 200
    body = saved.get_json()
    assert body["completed"] is False
    assert body["redirect"] == "/profile"
    assert body["profile"]["job_levels"] == ["Mid level"]  # canonicalized
    assert any("job experience" in m.lower() for m in body["missing"])
    assert client.get("/api/jobs").status_code == 403

    # Complete profile unlocks the jobs home and APIs, redirecting to "/".
    saved = client.put("/api/profile", json=COMPLETE_PROFILE)
    assert saved.status_code == 200
    body = saved.get_json()
    assert body["ok"] is True
    assert body["completed"] is True
    assert body["missing"] == []
    assert body["redirect"] == "/"
    assert body["profile"]["desired_jobs"] == ["Software Engineer", "Python Developer"]
    assert body["profile"]["job_levels"] == ["Mid level", "Senior"]
    assert body["profile"]["experiences"][0]["company"] == "Acme Ltd"
    assert body["profile"]["skills"] == ["Python", "Flask", "SQL", "React"]

    assert client.get("/").status_code == 200
    assert client.get("/api/jobs").status_code == 200
    assert client.get("/profile").status_code == 200


def test_profile_requires_auth_and_validates_payload(client):
    assert client.get("/api/profile").status_code == 401
    assert client.put("/api/profile", json=COMPLETE_PROFILE).status_code == 401
    assert client.get("/profile").status_code == 302

    raw_register(client)
    # Malformed JSON
    bad = client.put("/api/profile", data="not json", content_type="application/json")
    assert bad.status_code == 400
    # Invalid job level
    r = client.put("/api/profile", json={**COMPLETE_PROFILE, "job_levels": ["Galactic Overlord"]})
    assert r.status_code == 400 and "job_levels" in r.get_json()["error"]
    # Experience missing company
    r = client.put("/api/profile", json={
        **COMPLETE_PROFILE,
        "experiences": [{"job_title": "Engineer", "company": ""}],
    })
    assert r.status_code == 400 and "company" in r.get_json()["error"]
    # Bad list type
    r = client.put("/api/profile", json={**COMPLETE_PROFILE, "skills": "Python"})
    assert r.status_code == 400 and "list" in r.get_json()["error"].lower()
    # Oversized field
    r = client.put("/api/profile", json={**COMPLETE_PROFILE, "headline": "x" * 201})
    assert r.status_code == 400


def test_profile_save_replaces_children_and_is_user_scoped(client):
    raw_register(client, email="a@example.com")
    assert client.put("/api/profile", json=COMPLETE_PROFILE).status_code == 200

    updated = {
        **COMPLETE_PROFILE,
        "desired_jobs": ["DevOps Engineer"],
        "job_levels": ["Senior"],
        "experiences": [
            {
                "job_title": "DevOps Engineer",
                "company": "Beta",
                "is_current": True,
                "end_date": "should be cleared",
            }
        ],
        "skills": ["AWS", "Docker"],
    }
    resp = client.put("/api/profile", json=updated)
    assert resp.status_code == 200
    prof = resp.get_json()["profile"]
    assert prof["desired_jobs"] == ["DevOps Engineer"]
    assert prof["job_levels"] == ["Senior"]
    assert len(prof["experiences"]) == 1
    assert prof["experiences"][0]["job_title"] == "DevOps Engineer"
    assert prof["experiences"][0]["end_date"] == ""
    assert prof["skills"] == ["AWS", "Docker"]

    # Invalid update must not wipe the previously saved profile.
    bad = client.put("/api/profile", json={**COMPLETE_PROFILE, "job_levels": ["Nope"]})
    assert bad.status_code == 400
    still = client.get("/api/profile").get_json()["profile"]
    assert still["skills"] == ["AWS", "Docker"]
    assert still["completed"] is True

    # Another user has an independent empty profile.
    client.post("/api/auth/logout")
    raw_register(client, email="b@example.com")
    other = client.get("/api/profile").get_json()["profile"]
    assert other["completed"] is False
    assert other["skills"] == [] and other["experiences"] == []
    assert other["desired_jobs"] == []


def test_profile_direct_layer_helpers(db_path):
    raw = {
        **COMPLETE_PROFILE,
        "experiences": COMPLETE_PROFILE["experiences"] + [
            {"job_title": "", "company": "", "location": "", "start_date": "",
             "end_date": "", "description": "", "is_current": False}
        ],
        "desired_jobs": COMPLETE_PROFILE["desired_jobs"] + ["software engineer", "  "],
        "skills": COMPLETE_PROFILE["skills"] + ["Python", ""],
    }
    # Use app context user from test DB via save_profile directly.
    from app.db import get_db, init_db
    init_db(db_path)
    conn = get_db(db_path)
    conn.execute("INSERT INTO users (email, name, password_hash) VALUES ('u@x.com','U','x')")
    conn.commit()
    conn.close()
    prof = save_profile(db_path, 1, raw)
    assert len(prof["experiences"]) == 1  # blank row skipped
    assert prof["desired_jobs"] == ["Software Engineer", "Python Developer"]
    assert prof["skills"] == ["Python", "Flask", "SQL", "React"]
    assert prof["completed"] is True
    fetched = get_profile(db_path, 1)
    assert fetched["completed"] is True

def test_profile_allows_many_desired_job_titles():
    from app.profile import ProfileValidationError, validate_profile_payload
    payload = dict(COMPLETE_PROFILE)
    payload["desired_jobs"] = [f"Policy Role {i}" for i in range(127)]
    clean = validate_profile_payload(payload)
    assert len(clean["desired_jobs"]) == 127
    payload["desired_jobs"] = [f"Policy Role {i}" for i in range(226)]
    assert len(validate_profile_payload(payload)["desired_jobs"]) == 226
    payload["desired_jobs"] = [f"Role {i}" for i in range(301)]
    with pytest.raises(ProfileValidationError):
        validate_profile_payload(payload)


def test_profile_notification_settings_defaults_and_validation(client):
    assert raw_register(client, email="notify@example.com").status_code == 201
    prof = client.get("/api/profile").get_json()["profile"]
    assert prof["whatsapp_phone"] == ""
    assert prof["alert_frequency"] == "on_post"
    assert prof["alert_levels"] == ["Entry level", "Internship"]
    assert prof["alert_job_types"] == [
        "International Relations", "Research & Policy", "Programme Management",
        "Monitoring & Evaluation", "ESG & Sustainability", "Climate & Environment",
        "Governance & Compliance", "Development & Trade",
    ]
    assert prof["alerts_started_at"] is None
    options = client.get("/api/profile").get_json()["options"]
    assert any(item["value"] == "on_post" and item["label"] == "When a job is posted"
               for item in options["alert_frequencies"])
    assert "Backend" in options["alert_job_types"]
    assert "Research & Policy" in options["default_alert_job_types"]
    assert "International Relations" in options["default_alert_job_types"]
    assert "ESG & Sustainability" in options["default_alert_job_types"]

    page = client.get("/profile").get_data(as_text=True)
    assert "WhatsApp job alerts" in page
    assert 'id="whatsapp-phone"' in page
    assert 'id="alert-frequency"' in page
    assert "When a job is posted" in page
    assert "Every hour" in page
    assert "Every 2 hours" in page
    assert "Every 6 hours" in page
    assert "Twice a day" in page
    assert "Daily" in page
    assert 'id="alert-levels-list"' in page
    assert 'id="alert-job-types-list"' in page
    assert "Job types to alert me about" in page

    payload = {
        **COMPLETE_PROFILE,
        "whatsapp_phone": "0793 521 690",
        "alert_frequency": "every_6h",
        "alert_levels": ["Internship", "Entry level"],
        "alert_job_types": ["International Relations", "Research & Policy",
                            "ESG & Sustainability", "Climate & Environment"],
    }
    saved = client.put("/api/profile", json=payload)
    assert saved.status_code == 200, saved.get_data(as_text=True)
    body = saved.get_json()["profile"]
    assert body["whatsapp_phone"] == "+254793521690"
    assert body["alert_frequency"] == "every_6h"
    assert body["alert_levels"] == ["Internship", "Entry level"]
    assert body["alert_job_types"] == [
        "International Relations", "Research & Policy",
        "ESG & Sustainability", "Climate & Environment",
    ]
    assert body["alerts_started_at"]

    # Old clients that omit notification fields must not wipe saved settings.
    updated = client.put("/api/profile", json={
        **COMPLETE_PROFILE, "desired_jobs": ["Office Assistant"]
    })
    assert updated.status_code == 200
    body = updated.get_json()["profile"]
    assert body["whatsapp_phone"] == "+254793521690"
    assert body["alert_frequency"] == "every_6h"
    assert body["alert_levels"] == ["Internship", "Entry level"]
    assert body["alert_job_types"] == [
        "International Relations", "Research & Policy",
        "ESG & Sustainability", "Climate & Environment",
    ]

    assert client.put("/api/profile", json={**COMPLETE_PROFILE, "whatsapp_phone": "not-a-phone"}).status_code == 400
    assert client.put("/api/profile", json={**COMPLETE_PROFILE, "alert_frequency": "monthly"}).status_code == 400
    assert client.put("/api/profile", json={**COMPLETE_PROFILE, "alert_levels": ["Wizard"]}).status_code == 400
    assert client.put("/api/profile", json={**COMPLETE_PROFILE, "alert_job_types": ["Wizard"]}).status_code == 400
