"""Lightweight provider-native lookups for GoogleJobs ``via <provider>`` rows.

GoogleJobs stores synthesized Google search URLs, not the real posting link.
For a small set of handled providers we can query the provider's own public
search endpoint without a browser and resolve the matching live posting:

- MyJobMag: see ``myjobmag_client.find_myjobmag_job`` / direct_links adapter.
- LinkedIn: guest jobs search (implemented in ``app.direct_links``).
- Jobgether: public ``/astroapi/ai/jobs.json`` JSON search API. Offer pages
  are Cloudflare-protected for bots, so the live API record itself is the
  verification (title, company, postedAt, offer URL).

Unhandled/blocked providers are deliberately left unresolved rather than
guessed or scraped with a bespoke crawler for every web site.
"""
from __future__ import annotations

import logging
import threading
import time

import requests

from posting_validation import companies_compatible, title_similarity

lgr = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 10
JOBGETHER_API = "https://jobgether.com/astroapi/ai/jobs.json"
JOBGETHER_THROTTLE_SECONDS = 0.45

_JOBGETHER_LOCK = threading.Lock()
_JOBGETHER_LAST = 0.0


def _headers():
    return {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }


def _throttle_jobgether(min_interval=JOBGETHER_THROTTLE_SECONDS):
    global _JOBGETHER_LAST
    with _JOBGETHER_LOCK:
        wait = _JOBGETHER_LAST + min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _JOBGETHER_LAST = time.monotonic()


def _get_json(session, url, params, timeout):
    close = session is None
    if close:
        session = requests.Session()
    try:
        _throttle_jobgether()
        for attempt in range(2):
            try:
                resp = session.get(
                    url, params=params, headers=_headers(),
                    timeout=timeout, allow_redirects=True,
                )
            except requests.RequestException:
                return None
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    return None
            if resp.status_code in (429, 502, 503) and attempt == 0:
                time.sleep(1.2)
                continue
            return None
        return None
    finally:
        if close:
            session.close()


def _jobgether_match(job, title, company):
    cand_title = str(job.get("title") or "").strip()
    cand_company = str(job.get("company") or "").strip()
    url = str(job.get("url") or "").strip()
    if not cand_title or not url.startswith(("http://", "https://")):
        return None
    score = title_similarity(title, cand_title)
    if company:
        if not companies_compatible(company, cand_company):
            return None
        min_score = 0.80
    else:
        min_score = 0.92
    if score < min_score:
        return None
    return {
        "url": url,
        "title": cand_title,
        "company": cand_company,
        "posted_at": job.get("postedAt") or "",
        "location": job.get("location") or "",
        "score": round(score, 3),
        "provider": "jobgether",
        "verified": True,
    }


def lookup_jobgether_job(title, company="", timeout=DEFAULT_TIMEOUT, session=None):
    """Find a live Jobgether listing matching title/company via public API.

    Returns a dict with the offer URL and matching metadata, or ``None``.
    The search API returns only live listings; offer pages themselves are
    Cloudflare-protected to automated clients, so the API record is used for
    verification instead of fetching the offer page.
    """
    title = str(title or "").strip()
    company = str(company or "").strip()
    if not title:
        return None
    queries = []
    for kw in (company, f"{title} {company}".strip(), title):
        kw = kw.strip()
        if kw and kw not in queries:
            queries.append(kw)
    own_session = session is None
    if own_session:
        session = requests.Session()
    try:
        for keyword in queries:
            data = _get_json(
                session, JOBGETHER_API,
                {"keyword": keyword, "limit": 25, "page": 1},
                timeout,
            )
            jobs = (data or {}).get("jobs") if isinstance(data, dict) else None
            if not jobs:
                continue
            matches = []
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                match = _jobgether_match(job, title, company)
                if match:
                    matches.append(match)
            if matches:
                return max(
                    matches,
                    key=lambda m: (float(m.get("score") or 0),
                                   str(m.get("posted_at") or "")),
                )
    finally:
        if own_session:
            session.close()
    return None
