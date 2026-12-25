"""Headless-by-default checks for server/no-display deployments."""
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scrapers import stealth_base  # noqa: E402
from scrapers.unicef import UNICEF  # noqa: E402
from scrapers.whatjobs import WhatJobs  # noqa: E402
from scrapers.reliefweb import ReliefWeb  # noqa: E402


def test_stealth_helper_defaults_to_headless():
    assert inspect.signature(stealth_base.fetch_html).parameters["headless"].default is True
    assert inspect.signature(stealth_base.StealthSession.__init__).parameters["headless"].default is True


def test_stealth_scrapers_default_to_headless():
    for cls in (UNICEF, WhatJobs, ReliefWeb):
        scraper = cls({"keywords": "", "days_limit": 0})
        assert scraper.headless is True, cls.__name__
        # Can still opt into Xvfb/headed fallback explicitly.
        manual = cls({"keywords": "", "days_limit": 0, "stealth_headless": False})
        assert manual.headless is False, cls.__name__
