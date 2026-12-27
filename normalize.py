import hashlib
import logging
import re
from datetime import datetime
from difflib import SequenceMatcher

lgr = logging.getLogger()

SHARED_FIELDS = ['title', 'company', 'location', 'url', 'date_posted', 'source', 'description', 'job_id', 'direct_url']


def dedup_hash(job):
    key = f"{str(job.get('title', '')).lower()}|{str(job.get('company', '')).lower()}|{str(job.get('location', '')).lower()}"
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


def normalize_jobspy_row(row):
    row = {k: v for k, v in row.items()}
    return {
        'title': str(row.get('title') or ''),
        'company': str(row.get('company') or ''),
        'location': str(row.get('location') or ''),
        'url': str(row.get('job_url') or ''),
        'date_posted': str(row.get('date_posted') or '')[:10],
        'source': f"JobSpy/{str(row.get('site', '')).capitalize()}" if row.get('site') else 'JobSpy',
        'description': str(row.get('description') or ''),
        'job_id': str(row.get('id') or ''),
        'direct_url': str(row.get('job_url_direct') or ''),
    }


def normalize_kenya_row(row):
    return {
        'title': str(row.get('title') or ''),
        'company': str(row.get('company') or ''),
        'location': str(row.get('location') or ''),
        'url': str(row.get('url') or '') or str(row.get('job_link') or ''),
        'date_posted': str(row.get('date_posted') or ''),
        'source': str(row.get('source') or 'Kenya'),
        'description': str(row.get('description') or row.get('desc') or ''),
        'job_id': str(row.get('job_id') or ''),
        'direct_url': str(row.get('direct_url') or row.get('apply_url') or ''),
    }


SKIP_SOURCES = {'bebee', 'cosmoquick'}
SKIP_URLS = {'bebee.com', 'cosmoquick.com'}


def _skip_source(job):
    src = str(job.get('source', '')).lower().strip()
    for skip in SKIP_SOURCES:
        if skip in src:
            return True
    return False


def _skip_url(job):
    url = str(job.get('url', '')).lower().strip()
    for skip in SKIP_URLS:
        if skip in url:
            return True
    return False


def _merge_duplicate_into(target, incoming):
    """Keep the richest fields when the same role appears on multiple boards.

    The first record wins for source/url, but a short card snippet must not
    overwrite a fuller description from another board with the same hash.
    """
    for field in ("title", "company", "location", "description"):
        current = str(target.get(field) or "").strip()
        candidate = str(incoming.get(field) or "").strip()
        if len(candidate) > len(current):
            target[field] = incoming[field]
    for field in ("date_posted", "job_id", "direct_url"):
        if not str(target.get(field) or "").strip() and str(incoming.get(field) or "").strip():
            target[field] = incoming[field]


def _descriptions_look_same(first, second):
    """Conservative check that same-title/location rows are the same posting.

    Exact title/company/location hashes can collide when a company posts
    several different roles with the same generic title (e.g. "Intern" or
    "Executive Assistant"). Merge only when one side is a short card snippet
    or the descriptions substantially overlap; otherwise keep both so the DB
    deduper/LLM relevance stage can judge them.
    """
    a = str(first or "").strip()
    b = str(second or "").strip()
    if not a or not b:
        return True
    if len(a) <= 60 or len(b) <= 60:
        return True
    ta = set(re.findall(r"[a-z0-9]+", a.lower()))
    tb = set(re.findall(r"[a-z0-9]+", b.lower()))
    if not ta or not tb:
        return True
    shared = len(ta & tb)
    if shared / float(len(ta | tb)) >= 0.35:
        return True
    if shared >= 6 and shared / float(min(len(ta), len(tb))) >= 0.65:
        return True
    return SequenceMatcher(None, a[:2500].lower(), b[:2500].lower()).ratio() >= 0.65


def merge_and_dedupe(kenya_jobs, jobspy_jobs):
    buckets = {}
    merged = []

    def add(normalized):
        h = dedup_hash(normalized)
        bucket = buckets.setdefault(h, [])
        for existing in bucket:
            if _descriptions_look_same(existing.get("description"), normalized.get("description")):
                _merge_duplicate_into(existing, normalized)
                return
        bucket.append(normalized)
        merged.append(normalized)

    for job in kenya_jobs:
        if _skip_source(job) or _skip_url(job):
            continue
        add(normalize_kenya_row(job))

    for _, row in jobspy_jobs.iterrows():
        normalized = normalize_jobspy_row(row.to_dict())
        if _skip_source(normalized) or _skip_url(normalized):
            continue
        add(normalized)

    lgr.info(f"Kenya jobs: {len(kenya_jobs)}, JobSpy jobs: {len(jobspy_jobs)}, Merged deduped: {len(merged)}")
    return merged
