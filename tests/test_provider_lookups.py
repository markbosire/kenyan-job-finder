import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import provider_lookups as pl  # noqa: E402


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get(self, url, params=None, **kwargs):
        self.calls.append((url, params))
        return FakeResponse(self.payload)


def test_jobgether_lookup_matches_live_api_record(monkeypatch):
    monkeypatch.setattr(pl, "_throttle_jobgether", lambda *a, **kw: None)
    payload = {
        "jobs": [
            {"title": "Frontend Engineer", "company": "Other Co",
             "url": "https://jobgether.com/offer/1-frontend-engineer",
             "postedAt": "2026-12-01T00:00:00Z"},
            {"title": "Senior Software Developer", "company": "Ithemba Recruitment",
             "url": "https://jobgether.com/offer/2-senior-software-developer",
             "postedAt": "2026-12-10T00:00:00Z"},
        ]
    }
    session = FakeSession(payload)
    match = pl.lookup_jobgether_job(
        "Senior Software Developer", "Ithemba Recruitment",
        session=session, timeout=5,
    )
    assert match["url"] == "https://jobgether.com/offer/2-senior-software-developer"
    assert match["verified"] is True
    assert match["score"] >= 0.99
    assert session.calls[0][1]["keyword"] == "Ithemba Recruitment"


def test_jobgether_lookup_falls_back_to_title_and_rejects_mismatch(monkeypatch):
    monkeypatch.setattr(pl, "_throttle_jobgether", lambda *a, **kw: None)

    class SequenceSession:
        def __init__(self):
            self.calls = []

        def get(self, url, params=None, **kwargs):
            self.calls.append(params["keyword"])
            if params["keyword"] == "Acme":
                return FakeResponse({"jobs": []})
            return FakeResponse({"jobs": [
                {"title": "Senior Platform Engineer", "company": "Wrong Co",
                 "url": "https://jobgether.com/offer/wrong",
                 "postedAt": "2026-12-01T00:00:00Z"},
                {"title": "Senior Platform Engineer", "company": "Acme Ltd",
                 "url": "https://jobgether.com/offer/right",
                 "postedAt": "2026-12-11T00:00:00Z"},
            ]})

    session = SequenceSession()
    match = pl.lookup_jobgether_job(
        "Senior Platform Engineer", "Acme", session=session, timeout=5,
    )
    assert match["url"] == "https://jobgether.com/offer/right"
    assert session.calls == ["Acme", "Senior Platform Engineer Acme"]

    none = pl.lookup_jobgether_job(
        "Data Scientist", "Missing Co", session=FakeSession({"jobs": []}),
        timeout=5,
    )
    assert none is None
