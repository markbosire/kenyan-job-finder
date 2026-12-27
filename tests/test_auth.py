import base64
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.db import init_db  # noqa: E402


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


TEST_PROFILE = {
    "full_name": "Ada",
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
            "description": "Built REST APIs and web apps.",
        }
    ],
    "skills": ["Python", "SQL"],
}


def register(client, email="ada@example.com", password="password123", name="Ada",
             complete_profile=True):
    resp = client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "name": name},
    )
    if resp.status_code == 201 and complete_profile:
        client.put("/api/profile", json=TEST_PROFILE)
    return resp


def login(client, email="ada@example.com", password="password123"):
    return client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
    )


def insert_job(db_path, url, title="Backend Engineer", source="TestBoard"):
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO jobs
           (url, job_id, title, company, location, date_posted, source, description, first_seen, last_seen)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (url, None, title, "Acme", "Nairobi", "2026-12-20", source, "Great job", "2026-12-20", "2026-12-20"),
    )
    conn.commit()
    conn.close()


def test_health_is_public(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_register_login_logout_flow(client):
    resp = register(client, email="Ada@Example.com", name="Ada Lovelace")
    assert resp.status_code == 201
    user = resp.get_json()["user"]
    assert user["email"] == "ada@example.com"
    assert user["name"] == "Ada Lovelace"
    assert "password" not in user and "password_hash" not in user

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.get_json()["user"]["email"] == "ada@example.com"

    out = client.post("/api/auth/logout")
    assert out.status_code == 200
    assert out.get_json()["ok"] is True

    assert client.get("/api/auth/me").status_code == 401

    bad = login(client, email="ada@example.com", password="wrong-password")
    assert bad.status_code == 401
    assert "error" in bad.get_json()

    ok = login(client, email="ADA@example.com", password="password123")
    assert ok.status_code == 200
    assert ok.get_json()["user"]["email"] == "ada@example.com"


def test_register_validation_and_duplicates(client):
    assert client.post("/api/auth/register", json={}).status_code == 400
    assert register(client, email="not-an-email").status_code == 400
    assert register(client, email="short@example.com", password="short").status_code == 400

    assert register(client, email="dup@example.com").status_code == 201
    client.post("/api/auth/logout")
    dup = register(client, email="DUP@example.com")
    assert dup.status_code == 409
    assert "error" in dup.get_json()

    malformed = client.post("/api/auth/login", data="not json", content_type="application/json")
    assert malformed.status_code == 400


def test_password_visibility_toggles_present(client):
    for path, expected_count in (("/login", 1), ("/register", 2)):
        html = client.get(path).get_data(as_text=True)
        assert html.count('data-password-toggle=') == expected_count
        assert 'class="password-toggle"' in html
        assert 'aria-label="Show password"' in html
        assert 'aria-pressed="false"' in html
        assert 'id="i-eye"' in html
        assert 'id="i-eye-off"' in html
        assert "btn.dataset.passwordToggle" in html
        assert "target.type = show ? 'text' : 'password'" in html
        assert "use.setAttribute('href', show ? '#i-eye-off' : '#i-eye')" in html


def test_dashboard_and_api_require_auth(client):
    resp = client.get("/api/jobs")
    assert resp.status_code == 401
    assert resp.is_json

    resp = client.get("/")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]

    assert client.get("/login").status_code == 200
    assert client.get("/register").status_code == 200

    register(client)
    assert client.get("/").status_code == 200
    assert client.get("/api/jobs").status_code == 200


def test_status_is_per_user_and_crud(db_path):
    job_url = "https://example.com/jobs/1"
    insert_job(db_path, job_url)

    app_a = create_app(db_path=db_path, secret_key="secret-a")
    app_a.config.update(TESTING=True)
    a = app_a.test_client()
    assert register(a, email="a@example.com").status_code == 201

    resp = a.post("/api/status", json={"url": job_url, "status": "applied"})
    assert resp.status_code == 200
    assert resp.get_json()["action"] == "saved"

    jobs = a.get("/api/jobs").get_json()
    assert len(jobs) == 1 and jobs[0]["status"] == "applied"

    key = base64.b64encode(f"{job_url}|".encode()).decode()
    assert a.get("/api/status").get_json()[key] == "applied"

    app_b = create_app(db_path=db_path, secret_key="secret-b")
    app_b.config.update(TESTING=True)
    b = app_b.test_client()
    assert register(b, email="b@example.com").status_code == 201
    assert b.get("/api/jobs").get_json()[0]["status"] is None

    assert b.post("/api/status", json={"url": job_url, "status": "ignored"}).status_code == 200
    assert b.get("/api/status").get_json()[key] == "ignored"

    assert a.post("/api/status", json={"url": job_url, "status": "bookmarked"}).status_code == 200
    assert a.get("/api/status").get_json()[key] == "bookmarked"
    assert a.get("/api/jobs").get_json()[0]["status"] == "bookmarked"
    detail = a.get("/job?url=" + job_url).get_data(as_text=True)
    assert "Bookmarked" in detail and "status-bookmarked" in detail
    # A's status must be untouched by B
    assert b.get("/api/status").get_json()[key] == "ignored"
    assert a.post("/api/status", json={"url": job_url, "status": "applied"}).status_code == 200
    assert a.get("/api/status").get_json()[key] == "applied"

    # Clear via null status
    cleared = a.post("/api/status", json={"url": job_url, "status": None})
    assert cleared.status_code == 200
    assert cleared.get_json()["action"] == "cleared"
    assert a.get("/api/jobs").get_json()[0]["status"] is None
    assert b.get("/api/status").get_json()[key] == "ignored"

    # Delete endpoint removes only B's row
    delete = b.delete(f"/api/status/{job_url}")
    assert delete.status_code == 200
    assert b.get("/api/status").get_json() == {}

    assert a.post("/api/status", json={"url": job_url, "status": "bogus"}).status_code == 400
    assert a.post("/api/status", json={"status": "applied"}).status_code == 400


def test_legacy_job_status_table_is_migrated(tmp_path):
    path = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE jobs (
            url TEXT PRIMARY KEY, title TEXT, company TEXT, location TEXT,
            date_posted TEXT, source TEXT, description TEXT, first_seen TEXT, last_seen TEXT
        );
        CREATE TABLE job_status (
            url TEXT PRIMARY KEY,
            status TEXT NOT NULL CHECK(status IN ('applied', 'ignored')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL COLLATE NOCASE UNIQUE,
            name TEXT,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        );
        INSERT INTO users (email, name, password_hash) VALUES ('first@example.com', 'First', 'x');
        INSERT INTO job_status (url, status) VALUES ('https://example.com/legacy', 'applied');
        """
    )
    conn.commit()
    conn.close()

    init_db(path)

    conn = sqlite3.connect(path)
    cols = [row[1] for row in conn.execute("PRAGMA table_info(job_status)")]
    rows = conn.execute("SELECT user_id, url, status FROM job_status").fetchall()
    conn.close()
    assert "user_id" in cols
    assert rows == [(1, "https://example.com/legacy", "applied")]
    # The migrated table accepts the new bookmarked status.
    updated = sqlite3.connect(path)
    updated.execute(
        "UPDATE job_status SET status = 'bookmarked' WHERE user_id = 1 AND url = ?",
        ("https://example.com/legacy",),
    )
    updated.commit()
    assert updated.execute(
        "SELECT status FROM job_status WHERE user_id = 1"
    ).fetchone()[0] == "bookmarked"
    updated.close()


def test_per_user_job_status_table_migrates_bookmarked(tmp_path):
    path = str(tmp_path / "old_status.db")
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL COLLATE NOCASE UNIQUE,
            name TEXT,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        );
        CREATE TABLE job_status (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            url TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('applied','ignored')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, url)
        );
        INSERT INTO users (email, name, password_hash) VALUES ('u@example.com', 'U', 'x');
        INSERT INTO job_status (user_id, url, status) VALUES (1, 'https://example.com/a', 'applied');
        INSERT INTO job_status (user_id, url, status) VALUES (1, 'https://example.com/b', 'ignored');
        """
    )
    conn.commit(); conn.close()
    init_db(path)
    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT user_id, url, status FROM job_status ORDER BY url"
    ).fetchall()
    assert rows == [
        (1, "https://example.com/a", "applied"),
        (1, "https://example.com/b", "ignored"),
    ]
    conn.execute(
        "INSERT INTO job_status (user_id, url, status) VALUES (1, 'https://example.com/c', 'bookmarked')"
    )
    conn.commit()
    assert conn.execute(
        "SELECT status FROM job_status WHERE url = 'https://example.com/c'"
    ).fetchone()[0] == "bookmarked"
    conn.close()
