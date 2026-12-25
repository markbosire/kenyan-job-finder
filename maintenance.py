#!/usr/bin/env python3
"""Lightweight non-LLM job pool maintenance.

Two deterministic tasks:
1. Detail-page date verification: follow each job URL, extract the real posted
   date from JobPosting JSON-LD / itemprop / embedded JSON / LinkedIn guest
   page, update jobs, and optionally prune stale listings.
2. Query relevance pruning: remove pool jobs whose titles do not match the
   query keywords (protects user-tracked/generated-document jobs).
3. Similar-job cleanup: cluster near-identical jobs within a repost window and
   merge duplicates (preserving user statuses/documents). Postings that recur
   outside the repost window are treated as valid reposts and kept.

Usage:
    python maintenance.py --verify-dates --days 30 [--prune-stale] [--workers 8]
    python maintenance.py --prune-irrelevant [--keywords "..."] [--dry-run]
    python maintenance.py --dedupe [--repost-window-days 21] [--dry-run]
    python maintenance.py --resolve-links [--force-links] [--dry-run]
    python maintenance.py --detect-methods [--force-methods] [--dry-run]
    python maintenance.py --sync-myjobmag [--keywords "..."] [--days 30]
    python maintenance.py --all --days 30
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

from app.db import get_db, init_db_conn
from app.application_method import enrich_database_methods
from app.direct_links import resolve_database_links
from relevance import DEFAULT_KEYWORDS, filter_relevant_database

lgr = logging.getLogger()

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 12
DEFAULT_WORKERS = 6
DEFAULT_REPOST_WINDOW_DAYS = 21

ISO_DATE_RE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})")
REL_RE = re.compile(
    r"(?:reposted\s+)?(\d+)\s*\+?\s*(minute|min|hour|day|week|month|year)s?\s+ago",
    re.I,
)
TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "gclid", "fbclid", "mc_cid", "mc_eid", "ref",
}


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

def _now():
    return datetime.now()


def parse_relative_date(text, now=None):
    """Parse phrases like '2 days ago', 'yesterday', '30+ days ago'."""
    if not text:
        return None
    now = now or _now()
    s = html_lib.unescape(str(text)).strip().lower()
    if not s:
        return None
    m = REL_RE.search(s)
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        if unit.startswith("min"):
            delta = timedelta(minutes=n)
        elif unit == "hour":
            delta = timedelta(hours=n)
        elif unit == "day":
            delta = timedelta(days=n)
        elif unit == "week":
            delta = timedelta(weeks=n)
        elif unit == "month":
            delta = timedelta(days=n * 30)
        else:
            delta = timedelta(days=n * 365)
        return (now - delta).date()
    if "just posted" in s or "today" in s or "just now" in s or s == "new":
        return now.date()
    if "yesterday" in s:
        return (now - timedelta(days=1)).date()
    return None


def parse_date_value(value, now=None):
    """Return a date object from ISO/RFC/relative values, else None."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Epoch seconds or milliseconds.
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    text = html_lib.unescape(str(value)).strip()
    if not text:
        return None
    m = ISO_DATE_RE.match(text)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            pass
    rel = parse_relative_date(text, now=now)
    if rel:
        return rel
    try:
        from dateutil import parser as dateparser

        dt = dateparser.parse(text, fuzzy=False)
        if dt:
            return dt.date()
    except Exception:
        pass
    return None


def parse_date_str(value):
    d = parse_date_value(value)
    return d.strftime("%Y-%m-%d") if d else ""


# ---------------------------------------------------------------------------
# Detail-page date extraction
# ---------------------------------------------------------------------------

def _walk_json(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_json(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_json(v)


def _jsonld_blocks(html):
    for m in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    ):
        raw = (m.group(1) or "").strip()
        raw = re.sub(r"^\s*(?:<!--|<!\[CDATA\[)", "", raw)
        raw = re.sub(r"(?:-->|\]\]>)\s*$", "", raw)
        if not raw:
            continue
        try:
            yield json.loads(raw)
        except Exception:
            pass
            # Continue to next block; some sites emit invalid JSON-LD.


def _extract_jobposting_jsonld(html):
    for data in _jsonld_blocks(html):
        for obj in _walk_json(data):
            t = obj.get("@type")
            types = t if isinstance(t, list) else [t]
            if any(str(x).lower() == "jobposting" for x in types if x):
                return obj
    # Broken JSON-LD fallback: only inside a block mentioning JobPosting.
    for m in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    ):
        block = m.group(1) or ""
        if "jobposting" not in block.lower():
            continue
        dm = re.search(r'["\']datePosted["\']\s*:\s*["\']([^"\']+)', block, re.I)
        if dm:
            return {"datePosted": dm.group(1)}
    return None


def _jsonld_location(obj):
    loc = obj.get("jobLocation")
    if isinstance(loc, list):
        loc = loc[0] if loc else None
    if not isinstance(loc, dict):
        return ""
    addr = loc.get("address")
    if isinstance(addr, dict):
        parts = [
            addr.get("addressLocality"),
            addr.get("addressRegion"),
            addr.get("addressCountry"),
        ]
        if isinstance(parts[2], dict):
            parts[2] = parts[2].get("name")
        return ", ".join(str(p).strip() for p in parts if p)
    if isinstance(addr, str):
        return addr
    name = loc.get("name")
    return str(name) if name else ""


def _jsonld_company(obj):
    org = obj.get("hiringOrganization")
    if isinstance(org, dict):
        return str(org.get("name") or "")
    if isinstance(org, str):
        return org
    return ""


def extract_detail_info(html, now=None):
    """Extract actual posting date + optional metadata from a job detail page."""
    info = {
        "date_posted": "",
        "date_source": "",
        "title": "",
        "company": "",
        "location": "",
        "valid_through": "",
    }
    if not html:
        return info
    now = now or _now()

    jobposting = _extract_jobposting_jsonld(html)
    if jobposting:
        d = parse_date_value(jobposting.get("datePosted"), now=now)
        if d:
            info["date_posted"] = d.strftime("%Y-%m-%d")
            info["date_source"] = "jsonld_jobposting"
        info["title"] = str(jobposting.get("title") or "").strip()
        info["company"] = _jsonld_company(jobposting).strip()
        info["location"] = _jsonld_location(jobposting).strip()
        vt = parse_date_value(jobposting.get("validThrough"), now=now)
        if vt:
            info["valid_through"] = vt.strftime("%Y-%m-%d")
        if info["date_posted"]:
            return info

    # Microdata itemprop="datePosted" (content attr or inner text).
    m = re.search(
        r'<[^>]+itemprop=["\']datePosted["\'][^>]*content=["\']([^"\']+)',
        html,
        re.I,
    )
    if not m:
        m = re.search(
            r'<[^>]+itemprop=["\']datePosted["\'][^>]*>([^<]+)<',
            html,
            re.I | re.S,
        )
    if m:
        d = parse_date_value(m.group(1), now=now)
        if d:
            info["date_posted"] = d.strftime("%Y-%m-%d")
            info["date_source"] = "itemprop_datePosted"
            return info

    # Embedded JSON in scripts: "datePosted": "..." (e.g. BrighterMonday).
    for pat in (
        r'["\']datePosted["\']\s*:\s*["\']([^"\']+)["\']',
        r'\\"datePosted\\"\s*:\s*\\"([^"\\]+)\\"',
    ):
        m = re.search(pat, html, re.I)
        if m:
            d = parse_date_value(m.group(1), now=now)
            if d:
                info["date_posted"] = d.strftime("%Y-%m-%d")
                info["date_source"] = "embedded_datePosted"
                return info

    return info


def _is_linkedin_job_url(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return "linkedin.com" in host and "/jobs/" in (urlparse(url).path or "")


def _linkedin_guest_url(url):
    m = re.search(r"(?:/jobs/view/|/jobPosting/)(\d+)", url or "")
    if not m:
        return None
    return f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}"


def _extract_linkedin_relative_date(html, now=None):
    if not html:
        return None, ""
    m = re.search(
        r'class=["\'][^"\']*posted-time-ago__text[^"\']*["\'][^>]*>\s*([^<]+?)\s*<',
        html,
        re.I | re.S,
    )
    if not m:
        m = re.search(r"(?:reposted\s+)?\d+\s*\+?\s*(?:minute|hour|day|week|month)s?\s+ago", html, re.I)
        if m:
            text = m.group(0)
        else:
            return None, ""
    else:
        text = m.group(1)
    d = parse_relative_date(text, now=now)
    if d:
        return d, f"linkedin_relative:{text.strip()[:40]}"
    return None, ""


def _fetch(url, timeout=DEFAULT_TIMEOUT, session=None):
    sess = session or requests
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    return sess.get(url, headers=headers, timeout=timeout, allow_redirects=True)


def verify_job_detail(job, timeout=DEFAULT_TIMEOUT, now=None, session=None,
                      retry_delay=0.8):
    """Fetch a job's detail URL and return a copy with verification fields.

    Never raises; failures set date_verified=0 and a diagnostic date_source.
    """
    now = now or _now()
    out = dict(job)
    verified_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out["date_verified"] = 0
    out["date_source"] = ""
    out["verified_at"] = verified_at
    url = str(job.get("url") or "").strip()
    if not url:
        out["date_source"] = "missing_url"
        return out

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()

    # Google Jobs fallback URLs are search panels with no server-rendered job
    # detail; they cannot yield a per-job date via HTTP.
    if "google." in host and parsed.path in ("/search", "/jobs"):
        out["date_source"] = "google_panel_no_detail"
        return out

    fetch_url = url
    is_linkedin = _is_linkedin_job_url(url)
    if is_linkedin:
        guest = _linkedin_guest_url(url)
        if guest:
            fetch_url = guest
        try:
            time.sleep(0.15)
        except Exception:
            pass

    status = 0
    html = ""
    last_err = ""
    for attempt in range(2):
        try:
            resp = _fetch(fetch_url, timeout=timeout, session=session)
            status = int(resp.status_code)
            if status == 200 and resp.text:
                html = resp.text
                break
            last_err = f"http_{status}"
            if status in (401, 403, 404, 410, 451):
                break
            if status == 429 or 500 <= status < 600:
                if attempt == 0:
                    time.sleep(retry_delay)
                    continue
                break
            break
        except requests.Timeout:
            last_err = "timeout"
            if attempt == 0:
                time.sleep(0.3)
                continue
            break
        except requests.RequestException as exc:
            last_err = f"error_{exc.__class__.__name__}"
            if attempt == 0:
                time.sleep(0.3)
                continue
            break

    # LinkedIn guest page has relative "X hours ago" timestamps.
    if is_linkedin and html:
        d, source = _extract_linkedin_relative_date(html, now=now)
        if d:
            out["date_posted"] = d.strftime("%Y-%m-%d")
            out["date_verified"] = 1
            out["date_source"] = source
            return out

    info = extract_detail_info(html, now=now) if html else {}
    # Only enrich missing title/company/location from JobPosting data.
    for field in ("title", "company", "location"):
        if not str(out.get(field) or "").strip() and info.get(field):
            out[field] = info[field]

    if info.get("date_posted"):
        out["date_posted"] = info["date_posted"]
        out["date_verified"] = 1
        out["date_source"] = info["date_source"]
    else:
        out["date_source"] = last_err or "no_date_on_detail"
    return out


def verify_jobs(jobs, days_limit=0, max_workers=DEFAULT_WORKERS,
                timeout=DEFAULT_TIMEOUT, now=None, log=None):
    """Verify each job's detail URL in parallel.

    Returns (kept_jobs, stats). Jobs whose (verified or listed) posting date is
    older than days_limit are dropped. Unverified jobs keep their listing date
    and are flagged date_verified=0.
    """
    log = log or lgr
    now = now or _now()
    jobs = list(jobs or [])
    stats = {
        "total": len(jobs),
        "verified": 0,
        "date_updated": 0,
        "unverified": 0,
        "stale_dropped": 0,
    }
    if not jobs:
        return [], stats

    results = [None] * len(jobs)

    def _one(idx, job):
        try:
            return idx, verify_job_detail(job, timeout=timeout, now=now)
        except Exception as exc:  # defensive: never kill the pipeline
            out = dict(job)
            out["date_verified"] = 0
            out["date_source"] = f"verify_error_{exc.__class__.__name__}"
            out["verified_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return idx, out

    workers = max(1, min(int(max_workers or DEFAULT_WORKERS), 12, len(jobs)))
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_one, i, j) for i, j in enumerate(jobs)]
            for fut in as_completed(futures):
                i, res = fut.result()
                results[i] = res
    except Exception as exc:
        log.warning("detail verification pool failed (%s); keeping unverified list", exc)
        results = [dict(j) for j in jobs]

    cutoff = None
    if days_limit and int(days_limit) > 0:
        cutoff = (now - timedelta(days=int(days_limit))).date()

    kept = []
    for original, res in zip(jobs, results):
        if res is None:
            res = dict(original)
        old_date = str(original.get("date_posted") or "")
        new_date = str(res.get("date_posted") or "")
        if res.get("date_verified"):
            stats["verified"] += 1
            if new_date and new_date[:10] != old_date[:10]:
                stats["date_updated"] += 1
        else:
            stats["unverified"] += 1
        d = parse_date_value(res.get("date_posted"), now=now)
        if cutoff is not None and d is not None and d < cutoff:
            stats["stale_dropped"] += 1
            continue
        kept.append(res)

    log.info(
        "Detail verification: %d checked, %d verified (%d dates corrected), "
        "%d unverified, %d stale dropped",
        stats["total"], stats["verified"], stats["date_updated"],
        stats["unverified"], stats["stale_dropped"],
    )
    return kept, stats


# ---------------------------------------------------------------------------
# Similarity / dedupe (non-LLM)
# ---------------------------------------------------------------------------

COMPANY_NOISE = {
    "ltd", "limited", "plc", "inc", "incorporated", "llc", "llp", "co",
    "company", "corp", "corporation", "group", "the", "kenya", "africa",
    "ke", "east", "holdings", "solar",
}


def _clean_text(value):
    text = html_lib.unescape(str(value or ""))
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&[a-z]+;", " ", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_title(title):
    return _clean_text(title)


def normalize_company(company):
    tokens = [t for t in _clean_text(company).split() if t not in COMPANY_NOISE]
    return " ".join(tokens) or _clean_text(company)


def normalize_location(location):
    return " ".join(t for t in _clean_text(location).split() if t not in {"kenya", "ke"})


def canonical_url(url):
    try:
        p = urlparse(str(url or "").strip())
        query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                 if k.lower() not in TRACKING_PARAMS]
        path = (p.path or "").rstrip("/")
        host = (p.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return urlunparse(("https" if p.scheme in ("http", "https") else p.scheme,
                           host, path, "", urlencode(query), ""))
    except Exception:
        return str(url or "").strip()


def _norm_description(desc):
    return _clean_text(desc)


def _ngrams(tokens, n=4):
    if len(tokens) < n:
        return {" ".join(tokens)} if tokens else set()
    return {" ".join(tokens[i:i + n]) for i in range(len(tokens) - n + 1)}


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def _ratio(a, b):
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _locations_compatible(a, b):
    a, b = normalize_location(a), normalize_location(b)
    if not a or not b:
        return True
    if a == b or a in b or b in a:
        return True
    ta, tb = set(a.split()), set(b.split())
    return bool(ta & tb)


def _companies_match(a, b):
    if not a or not b:
        return True  # unknown company: rely on title/description
    if a == b or a in b or b in a:
        return True
    return _ratio(a, b) >= 0.86


def _titles_match(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    if a in b or b in a:
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        if len(shorter) >= 12 and len(shorter) / max(1, len(longer)) >= 0.78:
            return True
    return _ratio(a, b) >= 0.92


def _descriptions_match(a, b):
    if not a or not b:
        return None  # unavailable
    if a == b:
        return True
    ta, tb = a.split(), b.split()
    j = _jaccard(_ngrams(ta), _ngrams(tb))
    if j >= 0.42:
        return True
    # Compare bounded prefixes for long descriptions.
    return _ratio(a[:2500], b[:2500]) >= 0.68


def _days_between(a, b):
    da = parse_date_value(a)
    db = parse_date_value(b)
    if not da or not db:
        return None
    return abs((da - db).days)


def classify_pair(a, b, repost_window_days=DEFAULT_REPOST_WINDOW_DAYS):
    """Return 'duplicate', 'repost', or None for two job dicts."""
    ua, ub = canonical_url(a.get("url")), canonical_url(b.get("url"))
    if ua and ub and ua == ub:
        return "duplicate"

    # Dates: if both known and far apart, it's a repost (keep both).
    gap = _days_between(a.get("date_posted"), b.get("date_posted"))
    if gap is None:
        gap = _days_between(a.get("first_seen"), b.get("first_seen"))

    ta, tb = normalize_title(a.get("title")), normalize_title(b.get("title"))
    if not _titles_match(ta, tb):
        return None
    ca, cb = normalize_company(a.get("company")), normalize_company(b.get("company"))
    if not _companies_match(ca, cb):
        return None
    if not _locations_compatible(a.get("location"), b.get("location")):
        return None

    da, db = _norm_description(a.get("description")), _norm_description(b.get("description"))
    desc_match = _descriptions_match(da, db)
    if desc_match is False:
        return None
    if desc_match is None:
        # Missing/short description: require very close title + known company.
        if not (_ratio(ta, tb) >= 0.95 and (ca or cb)):
            return None
    elif not desc_match:
        return None

    if gap is not None and gap > int(repost_window_days):
        return "repost"
    return "duplicate"


def _survivor_score(job):
    desc_len = len(str(job.get("description") or ""))
    verified = int(job.get("date_verified") or 0)
    # Prefer verified date, then most complete description, then earliest date.
    d = parse_date_value(job.get("date_posted"))
    date_key = d.toordinal() if d else 99999999
    return (
        1 if verified else 0,
        1 if str(job.get("url") or "").startswith("http") else 0,
        desc_len,
        -date_key,  # earlier date wins ties
    )


def _combine_jobs(survivor, duplicates):
    out = dict(survivor)
    for field in ("title", "company", "location", "description", "source", "job_id",
                  "direct_url", "direct_url_status", "direct_url_resolved_at"):
        if not str(out.get(field) or "").strip():
            for dup in duplicates:
                val = str(dup.get(field) or "").strip()
                if val:
                    out[field] = dup[field]
                    break
    # Prefer verified dates; otherwise keep the earliest non-empty date.
    verified_dates = [str(d.get("date_posted")) for d in [survivor] + duplicates
                      if int(d.get("date_verified") or 0) and d.get("date_posted")]
    if verified_dates:
        out["date_posted"] = min(verified_dates)
        out["date_verified"] = 1
        src = next((d.get("date_source") for d in [survivor] + duplicates
                    if int(d.get("date_verified") or 0) and d.get("date_posted")), None)
        if src:
            out["date_source"] = src
    else:
        dates = [str(d.get("date_posted")) for d in [survivor] + duplicates
                 if str(d.get("date_posted") or "").strip()]
        if dates and not str(out.get("date_posted") or "").strip():
            out["date_posted"] = min(dates)
        out["date_verified"] = 0
    seen = [str(d.get("first_seen")) for d in [survivor] + duplicates
            if str(d.get("first_seen") or "").strip()]
    if seen:
        out["first_seen"] = min(seen)
    seen_last = [str(d.get("last_seen")) for d in [survivor] + duplicates
                 if str(d.get("last_seen") or "").strip()]
    if seen_last:
        out["last_seen"] = max(seen_last)
    return out


def find_duplicate_clusters(jobs, repost_window_days=DEFAULT_REPOST_WINDOW_DAYS):
    """Return (clusters, repost_pairs) for a list of job dicts.

    Each cluster is a list of job dicts with len >= 2 (duplicates).
    """
    jobs = list(jobs or [])
    n = len(jobs)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    matched = [False] * n
    repost_pairs = []
    for i in range(n):
        a = jobs[i]
        for j in range(i + 1, n):
            b = jobs[j]
            verdict = classify_pair(a, b, repost_window_days=repost_window_days)
            if verdict == "duplicate":
                union(i, j)
                matched[i] = matched[j] = True
            elif verdict == "repost":
                repost_pairs.append((a, b))

    groups = {}
    for i, flag in enumerate(matched):
        if flag:
            groups.setdefault(find(i), []).append(jobs[i])
    clusters = [g for g in groups.values() if len(g) >= 2]
    return clusters, repost_pairs


def _migrate_duplicate(conn, survivor_url, dup_url):
    # Move user statuses where the survivor has no status yet.
    rows = conn.execute(
        "SELECT user_id, status, updated_at FROM job_status WHERE url = ?",
        (dup_url,),
    ).fetchall()
    for row in rows:
        user_id = row[0] if not hasattr(row, "keys") else row["user_id"]
        status = row[1] if not hasattr(row, "keys") else row["status"]
        updated_at = row[2] if not hasattr(row, "keys") else row["updated_at"]
        exists = conn.execute(
            "SELECT 1 FROM job_status WHERE user_id = ? AND url = ?",
            (user_id, survivor_url),
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO job_status (user_id, url, status, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (user_id, survivor_url, status, updated_at),
            )
    conn.execute("DELETE FROM job_status WHERE url = ?", (dup_url,))

    # Preserve per-user distributed feed membership across dedupe merges.
    feed_rows = conn.execute(
        "SELECT user_id, matched_keyword, delivered_at, first_delivered_at, is_new "
        "FROM user_jobs WHERE url = ?",
        (dup_url,),
    ).fetchall()
    for row in feed_rows:
        user_id = row[0] if not hasattr(row, "keys") else row["user_id"]
        keyword = row[1] if not hasattr(row, "keys") else row["matched_keyword"]
        delivered_at = row[2] if not hasattr(row, "keys") else row["delivered_at"]
        first_at = row[3] if not hasattr(row, "keys") else row["first_delivered_at"]
        is_new = row[4] if not hasattr(row, "keys") else row["is_new"]
        exists = conn.execute(
            "SELECT 1 FROM user_jobs WHERE user_id = ? AND url = ?",
            (user_id, survivor_url),
        ).fetchone()
        if not exists:
            conn.execute(
                """
                INSERT INTO user_jobs
                    (user_id, url, matched_keyword, delivered_at,
                     first_delivered_at, is_new)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, survivor_url, keyword, delivered_at, first_at,
                 int(is_new or 0)),
            )
    conn.execute("DELETE FROM user_jobs WHERE url = ?", (dup_url,))

    # Move generated application kits if survivor has none for that user.
    docs = conn.execute(
        "SELECT id, user_id FROM generated_documents WHERE job_url = ?",
        (dup_url,),
    ).fetchall()
    for row in docs:
        doc_id = row[0] if not hasattr(row, "keys") else row["id"]
        user_id = row[1] if not hasattr(row, "keys") else row["user_id"]
        exists = conn.execute(
            "SELECT id FROM generated_documents WHERE user_id = ? AND job_url = ?",
            (user_id, survivor_url),
        ).fetchone()
        if exists:
            conn.execute("DELETE FROM generated_documents WHERE id = ?", (doc_id,))
        else:
            conn.execute(
                "UPDATE generated_documents SET job_url = ? WHERE id = ?",
                (survivor_url, doc_id),
            )
    conn.execute("UPDATE ai_usage SET job_url = ? WHERE job_url = ?",
                 (survivor_url, dup_url))


def dedupe_database(db_path, repost_window_days=DEFAULT_REPOST_WINDOW_DAYS,
                    dry_run=False, log=None):
    """Merge near-duplicate jobs in the DB; preserve reposts outside window."""
    log = log or lgr
    db_path = os.path.abspath(db_path)
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        rows = conn.execute(
            "SELECT url, title, company, location, date_posted, source, "
            "description, first_seen, last_seen, job_id, date_verified, "
            "date_source, verified_at FROM jobs"
        ).fetchall()
        jobs = [dict(r) for r in rows]
        clusters, repost_pairs = find_duplicate_clusters(
            jobs, repost_window_days=repost_window_days
        )
        stats = {
            "examined": len(jobs),
            "clusters": len(clusters),
            "removed": 0,
            "statuses_moved": 0,
            "reposts_kept": len(repost_pairs),
        }
        if not dry_run:
            pass
        # Count statuses that will move + apply each cluster.
        for cluster in clusters:
            ordered = sorted(cluster, key=_survivor_score, reverse=True)
            survivor, duplicates = ordered[0], ordered[1:]
            merged = _combine_jobs(survivor, duplicates)
            log.info(
                "Duplicate cluster: keeping %s (%s); merging %d: %s",
                survivor.get("title"), survivor.get("source"), len(duplicates),
                ", ".join(str(d.get("source")) for d in duplicates),
            )
            if dry_run:
                stats["removed"] += len(duplicates)
                continue
            # Apply field updates, migrate child rows, delete duplicates.
            conn.execute(
                """UPDATE jobs SET title=?, company=?, location=?, date_posted=?,
                   source=?, description=?, first_seen=?, last_seen=?, job_id=?,
                   date_verified=?, date_source=?, verified_at=?,
                   direct_url=?, direct_url_status=?, direct_url_resolved_at=?
                   WHERE url=?""",
                (
                    merged.get("title", ""), merged.get("company", ""),
                    merged.get("location", ""), merged.get("date_posted", ""),
                    merged.get("source", ""), merged.get("description", ""),
                    merged.get("first_seen"), merged.get("last_seen"),
                    merged.get("job_id"), int(merged.get("date_verified") or 0),
                    merged.get("date_source"), merged.get("verified_at"),
                    merged.get("direct_url"), merged.get("direct_url_status"),
                    merged.get("direct_url_resolved_at"),
                    survivor["url"],
                ),
            )
            for dup in duplicates:
                moved = conn.execute(
                    "SELECT COUNT(*) FROM job_status WHERE url = ?",
                    (dup["url"],),
                ).fetchone()[0]
                stats["statuses_moved"] += int(moved or 0)
                _migrate_duplicate(conn, survivor["url"], dup["url"])
                conn.execute("DELETE FROM jobs WHERE url = ?", (dup["url"],))
                stats["removed"] += 1
            if not dry_run:
                conn.commit()
        return stats
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Database-wide date verification CLI
# ---------------------------------------------------------------------------

def verify_database(db_path, days_limit=0, prune_stale=False,
                    max_workers=DEFAULT_WORKERS, timeout=DEFAULT_TIMEOUT,
                    log=None):
    log = log or lgr
    db_path = os.path.abspath(db_path)
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        rows = conn.execute(
            "SELECT url, title, company, location, date_posted, source, "
            "description, first_seen, last_seen, job_id, date_verified, "
            "date_source, verified_at FROM jobs"
        ).fetchall()
        jobs = [dict(r) for r in rows]
        verified_jobs, stats = verify_jobs(
            jobs, days_limit=0, max_workers=max_workers,
            timeout=timeout, log=log,
        )
        for job in verified_jobs:
            conn.execute(
                """UPDATE jobs SET date_posted=?, date_verified=?, date_source=?,
                   verified_at=?, title=?, company=?, location=? WHERE url=?""",
                (
                    job.get("date_posted", ""), int(job.get("date_verified") or 0),
                    job.get("date_source"), job.get("verified_at"),
                    job.get("title", ""), job.get("company", ""),
                    job.get("location", ""), job["url"],
                ),
            )
        now = _now()
        cutoff = (now - timedelta(days=int(days_limit))).date() if days_limit else None
        stale_urls = []
        if cutoff is not None:
            for job in verified_jobs:
                d = parse_date_value(job.get("date_posted"))
                if d is not None and d < cutoff:
                    stale_urls.append(job["url"])
        stats["stale_found"] = len(stale_urls)
        if prune_stale and stale_urls:
            for url in stale_urls:
                conn.execute("DELETE FROM jobs WHERE url = ?", (url,))
            stats["stale_pruned"] = len(stale_urls)
        conn.commit()
        return stats
    finally:
        conn.close()


def sync_myjobmag_database(db_path, keywords=DEFAULT_KEYWORDS, days_limit=30,
                           max_pages=2, verify_details=True, dry_run=False,
                           log=None):
    """Search MyJobMag lightly and upsert the active results into the DB."""
    log = log or lgr
    from run import store_in_sqlite
    from scrapers.myjobmag import MyJobMag
    from relevance import filter_relevant_jobs

    scraper = MyJobMag({
        "keywords": keywords,
        "days_limit": days_limit,
        "myjobmag_max_pages": max_pages,
        "myjobmag_verify_details": verify_details,
    })
    jobs = scraper.scrape()
    jobs, relevance = filter_relevant_jobs(jobs, keywords, log=log)
    stats = {
        "scraped": len(jobs),
        "keywords": str(keywords),
        "days": int(days_limit),
        "relevance": relevance,
        "dry_run": bool(dry_run),
    }
    if not dry_run and jobs:
        store_in_sqlite(jobs, db_path)
    return stats


def main():
    parser = argparse.ArgumentParser(description="Job pool maintenance")
    parser.add_argument("--db", default="./data/jobs.db")
    parser.add_argument("--verify-dates", action="store_true",
                        help="Follow detail URLs and verify actual posted dates")
    parser.add_argument("--dedupe", action="store_true",
                        help="Merge near-duplicate jobs (reposts kept)")
    parser.add_argument("--resolve-links", action="store_true",
                        help="Resolve and cache direct public posting URLs")
    parser.add_argument("--force-links", action="store_true",
                        help="Re-resolve direct links even if cached")
    parser.add_argument("--link-source", default=None,
                        help="Limit --resolve-links to one source name")
    parser.add_argument("--link-limit", type=int, default=None,
                        help="Limit --resolve-links to N jobs")
    parser.add_argument("--link-workers", type=int, default=DEFAULT_WORKERS,
                        help="Workers for --resolve-links")
    parser.add_argument("--detect-methods", action="store_true",
                        help="Detect/cache application methods (email vs online form)")
    parser.add_argument("--force-methods", action="store_true",
                        help="Re-check application methods even if cached")
    parser.add_argument("--method-source", default=None,
                        help="Limit --detect-methods to one source name")
    parser.add_argument("--method-limit", type=int, default=None,
                        help="Limit --detect-methods to N jobs")
    parser.add_argument("--method-workers", type=int, default=DEFAULT_WORKERS,
                        help="Workers for --detect-methods")
    parser.add_argument("--sync-myjobmag", action="store_true",
                        help="Search MyJobMag lightly and upsert matching jobs")
    parser.add_argument("--myjobmag-max-pages", type=int, default=2,
                        help="Max MyJobMag search result pages per keyword")
    parser.add_argument("--skip-myjobmag-details", action="store_true",
                        help="Skip MyJobMag detail-page expiry verification")
    parser.add_argument("--prune-irrelevant", action="store_true",
                        help="Delete jobs whose titles do not match --keywords")
    parser.add_argument("--keywords", default=DEFAULT_KEYWORDS,
                        help="Comma-separated query keywords for relevance pruning")
    parser.add_argument("--all", action="store_true",
                        help="Prune irrelevant, verify dates, then dedupe")
    parser.add_argument("--days", type=int, default=30,
                        help="Staleness window for --verify-dates (default 30)")
    parser.add_argument("--prune-stale", action="store_true",
                        help="Delete jobs verified older than --days")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--repost-window-days", type=int,
                        default=DEFAULT_REPOST_WINDOW_DAYS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    do_prune = args.prune_irrelevant or args.all
    do_verify = args.verify_dates or args.all
    do_dedupe = args.dedupe or args.all
    do_links = args.resolve_links or args.all
    do_methods = args.detect_methods or args.all
    do_myjobmag = args.sync_myjobmag
    if not (do_verify or do_dedupe or do_prune or do_links or do_methods
            or do_myjobmag):
        parser.print_help()
        return

    if do_prune:
        stats, removed, protected = filter_relevant_database(
            args.db, args.keywords, dry_run=args.dry_run, log=lgr,
        )
        print("Relevance prune:", json.dumps(stats, sort_keys=True))
        print(f"Relevance prune rows: would_remove={removed} protected_kept={protected}")
    if do_verify:
        stats = verify_database(
            args.db, days_limit=args.days,
            prune_stale=args.prune_stale, max_workers=args.workers,
            log=lgr,
        )
        print("Date verification:", json.dumps(stats, sort_keys=True))
    if do_dedupe:
        stats = dedupe_database(
            args.db, repost_window_days=args.repost_window_days,
            dry_run=args.dry_run, log=lgr,
        )
        print("Dedupe:", json.dumps(stats, sort_keys=True))
    if do_links:
        stats = resolve_database_links(
            args.db, force=args.force_links, dry_run=args.dry_run,
            max_workers=args.link_workers, source=args.link_source,
            limit=args.link_limit, log=lgr,
        )
        print("Direct links:", json.dumps(stats, sort_keys=True))
    if do_methods:
        stats = enrich_database_methods(
            args.db, force=args.force_methods, dry_run=args.dry_run,
            source=args.method_source, limit=args.method_limit,
            max_workers=args.method_workers, log=lgr,
        )
        print("Application methods:", json.dumps(stats, sort_keys=True))
    if do_myjobmag:
        stats = sync_myjobmag_database(
            args.db, keywords=args.keywords, days_limit=args.days,
            max_pages=args.myjobmag_max_pages,
            verify_details=not args.skip_myjobmag_details,
            dry_run=args.dry_run, log=lgr,
        )
        print("MyJobMag sync:", json.dumps(stats, sort_keys=True))


if __name__ == "__main__":
    main()
