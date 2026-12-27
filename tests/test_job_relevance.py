import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import get_db, init_db_conn  # noqa: E402
from app import job_relevance as jr  # noqa: E402


def _seed_profile(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    conn = get_db(db_path)
    init_db_conn(conn)
    conn.execute(
        "INSERT INTO users (email, name, password_hash) VALUES ('grace@example.com', 'Grace', 'x')"
    )
    uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    desired = [
        "Policy Research Assistant", "Programme Assistant", "Communications Intern",
        "Research Officer", "Records Management Officer", "Administrative Assistant",
    ]
    conn.execute(
        """INSERT INTO user_profiles
           (user_id, full_name, headline, location, summary, desired_jobs, job_levels)
           VALUES (?, 'Grace Mumbua', 'International Relations & Policy Graduate',
                   'Nairobi, Kenya', 'Policy research and communications graduate.',
                   ?, ?)""",
        (uid, json.dumps(desired), json.dumps(["Internship", "Entry level", "Mid level"])),
    )
    conn.execute(
        "INSERT INTO user_experiences (user_id, job_title, company, is_current, description) "
        "VALUES (?, 'Attachment', 'Ministry of Foreign Affairs', 1, 'Policy research and stakeholder engagement.')",
        (uid,),
    )
    conn.execute(
        "INSERT INTO user_skills (user_id, name) VALUES (?, 'Policy Research')", (uid,)
    )
    conn.commit()
    return db_path, conn, uid


def test_parse_decisions_requires_exact_ids_and_booleans():
    content = json.dumps({"decisions": [
        {"id": "j1", "relevant": True, "role": "Policy Intern", "confidence": 0.9, "reason": "policy"},
        {"id": "j2", "relevant": "false", "role": "", "confidence": 0.2, "reason": "unrelated"},
    ]})
    out = jr.parse_decisions(content, ["j1", "j2"])
    assert out["j1"]["relevant"] is True
    assert out["j1"]["matched_role"] == "Policy Intern"
    assert out["j2"]["relevant"] is False

    missing = json.dumps({"decisions": [{"id": "j1", "relevant": True}]})
    try:
        jr.parse_decisions(missing, ["j1", "j2"])
        assert False, "expected missing decision error"
    except jr.RelevanceParseError:
        pass


def test_classify_jobs_llm_handles_generic_intern_title_and_caches(tmp_path, monkeypatch):
    db_path, conn, uid = _seed_profile(tmp_path)
    profile = jr.load_relevance_profile(conn, uid)
    jobs = [
        {
            "url": "https://ex.test/comms-intern", "title": "Intern",
            "company": "Sustain Kenya", "location": "Nairobi", "source": "MyJobMag",
            "date_posted": "2026-12-20",
            "description": "Support the communications and advocacy team with press releases, social media and stakeholder updates for a climate policy programme.",
        },
        {
            "url": "https://ex.test/warehouse-intern", "title": "Intern",
            "company": "Acme Logistics", "location": "Mombasa", "source": "MyJobMag",
            "date_posted": "2026-12-20",
            "description": "Assist the warehouse team with stock counts, dispatch records and coordinate deliveries.",
        },
        {
            "url": "https://ex.test/software-engineer", "title": "Senior Software Engineer",
            "company": "TechCo", "location": "Nairobi", "source": "BrighterMonday",
            "date_posted": "2026-12-20",
            "description": "Build scalable Python APIs and maintain cloud infrastructure.",
        },
    ]
    calls = []

    def fake_call(provider, model, api_key, messages, timeout=30):
        calls.append((provider, model, messages))
        payload = json.loads(messages[1]["content"].split("\n\n", 1)[1])
        decisions = []
        for item in payload["jobs"]:
            title = item["title"].lower()
            desc = item["description"].lower()
            relevant = ("communications" in desc or "advocacy" in desc)
            decisions.append({
                "id": item["id"], "relevant": relevant,
                "role": "Communications Intern" if relevant else "",
                "confidence": 0.93 if relevant else 0.9,
                "reason": "semantic match" if relevant else "unrelated field",
            })
        return {
            "content": json.dumps({"decisions": decisions}),
            "input_tokens": 100, "output_tokens": 50,
        }

    monkeypatch.setenv("AI_RELEVANCE_ENABLED", "1")
    monkeypatch.setattr(jr.ai, "build_provider_chain", lambda: [("gemini", "k", ["fake-model"])])
    monkeypatch.setattr(jr.ai, "_call_model", fake_call)

    decisions = jr.classify_jobs(profile, jobs, conn=conn, user_id=uid)
    assert decisions["https://ex.test/comms-intern"]["relevant"] is True
    assert decisions["https://ex.test/comms-intern"]["matched_role"] == "Communications Intern"
    assert decisions["https://ex.test/warehouse-intern"]["relevant"] is False
    assert decisions["https://ex.test/software-engineer"]["relevant"] is False
    assert len(calls) == 1

    # Second call reads all decisions from the cache (no new LLM call).
    decisions2 = jr.classify_jobs(profile, jobs, conn=conn, user_id=uid)
    assert len(calls) == 1
    assert decisions2["https://ex.test/comms-intern"]["relevant"] is True
    assert decisions2["https://ex.test/comms-intern"]["source"] == "cache"

    # Changing the job description invalidates that job's cached decision.
    changed = [dict(jobs[0])]
    changed[0]["description"] = "Support warehouse stock counts and delivery dispatch."
    jr.classify_jobs(profile, changed, conn=conn, user_id=uid)
    assert len(calls) == 2

    # Cache table persisted one row per job for this user.
    count = conn.execute("SELECT COUNT(*) FROM job_relevance WHERE user_id = ?", (uid,)).fetchone()[0]
    assert count == 3
    conn.close()


def test_filter_jobs_falls_back_to_static_when_ai_unavailable(tmp_path, monkeypatch):
    db_path, conn, uid = _seed_profile(tmp_path)
    profile = jr.load_relevance_profile(conn, uid)
    jobs = [
        {"url": "https://ex.test/policy", "title": "Policy Research Assistant",
         "company": "KIPPRA", "description": "Research role", "source": "Fuzu"},
        {"url": "https://ex.test/irrelevant", "title": "Senior Software Engineer",
         "company": "TechCo", "description": "Build APIs", "source": "Fuzu"},
    ]

    monkeypatch.setenv("AI_RELEVANCE_ENABLED", "1")
    monkeypatch.setattr(jr.ai, "build_provider_chain", lambda: [("gemini", "k", ["fake-model"])])
    def fail(*args, **kwargs):
        raise RuntimeError("provider down")
    monkeypatch.setattr(jr.ai, "_call_model", fail)

    kept, stats = jr.filter_jobs(
        profile, jobs, conn=conn, user_id=uid, log=__import__("logging").getLogger("test")
    )
    assert [j["url"] for j in kept] == ["https://ex.test/policy"]
    assert kept[0]["relevance_provider"] == "fallback-static"
    assert stats["Fuzu"] == {"total": 2, "kept": 1, "dropped": 1}
    conn.close()


def test_filter_jobs_disabled_uses_static_fallback(tmp_path):
    db_path, conn, uid = _seed_profile(tmp_path)
    profile = jr.load_relevance_profile(conn, uid)
    jobs = [
        {"url": "https://ex.test/policy", "title": "Policy Research Assistant",
         "description": "Research", "source": "Test"},
        {"url": "https://ex.test/wrong", "title": "Accountant",
         "description": "Accounts", "source": "Test"},
    ]
    kept, stats = jr.filter_jobs(profile, jobs, conn=conn, user_id=uid)
    assert [j["url"] for j in kept] == ["https://ex.test/policy"]
    assert stats["Test"]["dropped"] == 1
    conn.close()


def test_classify_jobs_splits_batch_when_model_returns_invalid_json(tmp_path, monkeypatch):
    db_path, conn, uid = _seed_profile(tmp_path)
    profile = jr.load_relevance_profile(conn, uid)
    jobs = [
        {"url": "https://ex.test/1", "title": "Intern",
         "description": "Communications and advocacy internship.", "source": "Test"},
        {"url": "https://ex.test/2", "title": "Intern",
         "description": "Warehouse stock counts and dispatch.", "source": "Test"},
    ]
    calls = []

    def fake_call(provider, model, api_key, messages, timeout=30):
        payload = json.loads(messages[1]["content"].split("\n\n", 1)[1])
        calls.append(len(payload["jobs"]))
        if len(payload["jobs"]) > 1:
            return {"content": "not valid json", "input_tokens": 1, "output_tokens": 1}
        item = payload["jobs"][0]
        rel = "communications" in item["description"].lower()
        return {
            "content": json.dumps({"decisions": [{
                "id": item["id"], "relevant": rel, "role": "Communications Intern" if rel else "",
                "confidence": 0.9, "reason": "split test",
            }]}),
            "input_tokens": 1, "output_tokens": 1,
        }

    monkeypatch.setenv("AI_RELEVANCE_ENABLED", "1")
    monkeypatch.setattr(jr.ai, "build_provider_chain", lambda: [("gemini", "k", ["fake"])])
    monkeypatch.setattr(jr.ai, "_call_model", fake_call)
    decisions = jr.classify_jobs(profile, jobs, conn=conn, user_id=uid)
    assert decisions["https://ex.test/1"]["relevant"] is True
    assert decisions["https://ex.test/2"]["relevant"] is False
    assert calls == [2, 1, 1]
    conn.close()
