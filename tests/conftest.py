import pytest


@pytest.fixture(autouse=True)
def _disable_ai_relevance_in_tests(monkeypatch):
    """Keep the deterministic unit tests offline unless a test opts into AI."""
    monkeypatch.setenv("AI_RELEVANCE_ENABLED", "0")
