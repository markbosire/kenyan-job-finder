"""Lightweight MyJobMag search client (requests + BeautifulSoup only).

Used by the MyJobMag scraper and by GoogleJobs link resolution. Keeps the
request footprint small: one search request per page, date-aware pagination
stop, no browser, no per-page cache database, and no per-job detail fetches.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from urllib.parse import quote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.myjobmag.co.ke"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}

_WS_RE = re.compile(r"\s+")
_JOB_PATH_RE = re.compile(r"^/job/([^/]+?)/?$")
_TITLE_AT_COMPANY_RE = re.compile(r"^(.*?)\s+at\s+(.+)$", re.I)


def clean_text(value):
    return _WS_RE.sub(" ", str(value or "")).strip()


def new_session():
    session = requests.Session()
    session.headers.update(REQUEST_HEADERS)
    return session


def _get(session, url, timeout=15, retries=2):
    last_error = None
    for attempt in range(max(1, retries + 1)):
        try:
            resp = session.get(url, timeout=timeout)
            if resp.status_code == 200 and resp.text:
                return resp.text
            if resp.status_code in (429, 500, 502, 503, 504):
                last_error = f"http_{resp.status_code}"
            else:
                return None
        except requests.RequestException as exc:
            last_error = exc.__class__.__name__
        if attempt < retries:
            time.sleep(0.6 * (attempt + 1))
    return None


def parse_listing_date(date_text, now=None):
    """Parse MyJobMag listing dates like '10 December' or '10 Dec 2026'."""
    raw = clean_text(date_text)
    if not raw:
        return None
    now = now or datetime.now()
    raw = re.sub(r"^(?:posted\s+)", "", raw, flags=re.I)
    # ISO date fallback.
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    for fmt in ("%d %B %Y", "%d %b %Y", "%d %B", "%d %b"):
        try:
            value = raw if "%Y" in fmt else f"{raw} {now.year}"
            target_fmt = fmt if "%Y" in fmt else (fmt + " %Y")
            parsed = datetime.strptime(value, target_fmt)
        except ValueError:
            continue
        if "%Y" not in fmt:
            if parsed > now + timedelta(days=60):
                parsed = parsed.replace(year=now.year - 1)
        return parsed
    return None


def date_to_iso(date_text, now=None):
    parsed = parse_listing_date(date_text, now=now)
    if parsed:
        return parsed.strftime("%Y-%m-%d")
    return clean_text(date_text)


def _company_from_item(item, title):
    logo = item.select_one(".job-logo img[alt]")
    if logo and clean_text(logo.get("alt")):
        return clean_text(logo.get("alt"))
    link = item.select_one('.job-logo a[href*="/jobs-at/"]')
    if link:
        slug = urlparse(urljoin(BASE_URL, link.get("href") or "")).path
        slug = slug.rsplit("/jobs-at/", 1)[-1].strip("/")
        if slug:
            return slug.replace("-", " ").title()
    match = _TITLE_AT_COMPANY_RE.match(clean_text(title))
    return match.group(2).strip() if match else ""


def _location_from_item(item):
    text = clean_text(item.get_text(" ", strip=True))
    match = re.search(r"\bLocation\s*[:\-]\s*([A-Za-z][A-Za-z ,/()-]{1,60})",
                      text, re.I)
    if match:
        return clean_text(match.group(1))
    return ""


def _is_expired_item(item, item_text):
    classes = " ".join(item.get("class") or []).lower()
    if "expired" in classes or "closed" in classes:
        return True
    badge = item.select_one(
        ".job-expired, .expired, [class*='expired'], [class*='closed']")
    if badge is not None and re.search(r"\bexpired\b|\bclosed\b",
                                       badge.get_text(" ", strip=True), re.I):
        return True
    return bool(re.search(r"\b(?:job\s+)?expired\b", item_text[:180], re.I))


def parse_search_html(html, now=None, base_url=BASE_URL):
    """Parse a MyJobMag search results page into a compact dict."""
    soup = BeautifulSoup(html or "", "lxml")
    jobs = []
    page_dates = []
    for item in soup.select("li.job-list-li"):
        classes = item.get("class") or []
        if "search-close-note" in classes:
            # Results after this separator are related filler, not matches.
            break
        link = item.select_one("h2 a[href]")
        if not link:
            continue
        href = (link.get("href") or "").strip()
        if not href:
            continue
        url = urljoin(base_url, href)
        path = urlparse(url).path
        match = _JOB_PATH_RE.match(path)
        if not match:
            continue
        title = clean_text(link.get_text(" ", strip=True))
        if not title:
            continue
        item_text = clean_text(item.get_text(" ", strip=True))
        date_text = clean_text(
            (item.select_one("#job-date") or {}).get_text(" ", strip=True)
            if item.select_one("#job-date") else ""
        )
        parsed_date = parse_listing_date(date_text, now=now)
        if parsed_date:
            page_dates.append(parsed_date)
        desc_el = item.select_one(".job-desc")
        description = clean_text(desc_el.get_text(" ", strip=True)) if desc_el else ""
        company = _company_from_item(item, title)
        location = _location_from_item(item)
        jobs.append({
            "title": title,
            "company": company,
            "location": location,
            "url": url,
            "date_posted": parsed_date.strftime("%Y-%m-%d") if parsed_date else "",
            "source": "MyJobMag",
            "description": description,
            "job_id": match.group(1),
            "expired": _is_expired_item(item, item_text),
        })

    next_url = ""
    for a in soup.find_all("a", href=True):
        href = a.get("href") or ""
        if ("currentpage=" in href or re.search(r"/search/\d+", href)) \
                and not next_url:
            next_url = urljoin(base_url, href)
            break
    return {
        "jobs": jobs,
        "page_dates": page_dates,
        "has_more": bool(next_url),
        "next_url": next_url,
    }


def search_myjobmag(query, max_pages=2, days_limit=0, session=None,
                    timeout=15, pause=0.25, now=None):
    """Search MyJobMag lightly and return job dicts.

    Stops when a page has no jobs, when pagination ends, or when a date-sorted
    page is already entirely older than ``days_limit``. No detail-page fetches.
    """
    query = clean_text(query)
    if not query:
        return []
    max_pages = max(1, int(max_pages or 1))
    own_session = session is None
    if own_session:
        session = new_session()
    now = now or datetime.now()
    cutoff = None
    if days_limit and int(days_limit) > 0:
        cutoff = datetime.combine(
            (now - timedelta(days=int(days_limit))).date(),
            datetime.min.time(),
        )
    found = []
    seen = set()
    try:
        for page in range(1, max_pages + 1):
            url = (
                f"{BASE_URL}/search?q={quote(query)}"
                f"&currentpage={page}"
            )
            html = _get(session, url, timeout=timeout)
            if not html:
                break
            parsed = parse_search_html(html, now=now)
            page_jobs = parsed["jobs"] or []
            if not page_jobs:
                break
            added = 0
            fresh_on_page = 0
            for job in page_jobs:
                if job.get("expired"):
                    continue
                if job["url"] in seen:
                    continue
                seen.add(job["url"])
                if cutoff is not None and job.get("date_posted"):
                    try:
                        dt = datetime.strptime(job["date_posted"], "%Y-%m-%d")
                    except ValueError:
                        dt = None
                    if dt is not None and dt < cutoff:
                        continue
                found.append(job)
                added += 1
                fresh_on_page += 1
            dates = parsed["page_dates"]
            # Search results are newest-first. If the whole page (or its
            # tail in date-descending order) is older than the cutoff, deeper
            # pages cannot contribute fresh jobs.
            if cutoff is not None and dates:
                if all(d < cutoff for d in dates):
                    break
                if len(dates) == len(page_jobs) and all(
                        dates[i] >= dates[i + 1]
                        for i in range(len(dates) - 1)
                ) and dates[-1] < cutoff:
                    break
            if not parsed["has_more"]:
                break
            if added == 0 and fresh_on_page == 0 and page >= max_pages:
                break
            if pause and page < max_pages:
                time.sleep(pause)
    finally:
        if own_session:
            session.close()
    return found



_JOB_EXPIRED_PAGE_RE = re.compile(
    r"(?:oops!?\s+it\s+seems\s+this\s+job\b[^.]{0,90}\bhas\s+expired\b|"
    r"\bthis\s+job\b[^.]{0,90}\bhas\s+expired\b|"
    r"\bjob\b[^.]{0,90}\bhas\s+expired\b|"
    r"\bthis\s+listing\b[^.]{0,70}\bhas\s+expired\b|"
    r"\bno\s+longer\s+accepts?\s+applications\b|"
    r"\bapplications?\s+(?:have|has)\s+closed\b)",
    re.I,
)
_JOB_NOT_FOUND_RE = re.compile(r"^job\s+not\s+found\b|job\s+not\s+found", re.I)


def _jsonld_jobposting(html):
    soup = BeautifulSoup(html or "", "lxml")
    for script in soup.find_all(
            "script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            obj = stack.pop()
            if isinstance(obj, dict):
                typ = obj.get("@type")
                types = typ if isinstance(typ, list) else [typ]
                if any(str(x).lower() == "jobposting" for x in types if x):
                    return obj, soup
                stack.extend(obj.values())
            elif isinstance(obj, list):
                stack.extend(obj)
    return None, soup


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
        return addr.strip()
    return clean_text(loc.get("name"))


def _jsonld_company(obj):
    org = obj.get("hiringOrganization")
    if isinstance(org, dict):
        return clean_text(org.get("name"))
    if isinstance(org, str):
        return clean_text(org)
    return ""


def _html_to_description(value):
    raw = str(value or "")
    if not raw.strip():
        return ""
    soup = BeautifulSoup(raw, "lxml")
    text = soup.get_text("\n", strip=True)
    lines = [clean_text(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _parse_datetime(value):
    if not value:
        return None
    raw = str(value).strip()
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(raw[:10] if fmt == "%Y-%m-%d" else raw,
                                     fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def parse_detail_html(html, url="", now=None):
    """Extract expiry/status + optional full fields from a job detail page."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    obj, soup = _jsonld_jobposting(html)
    info = {
        "expired": False,
        "missing": False,
        "title": "",
        "company": "",
        "location": "",
        "description": "",
        "date_posted": "",
        "valid_through": "",
        "url": url,
    }
    page_title = clean_text(soup.title.get_text(" ", strip=True)) if soup.title else ""
    page_text = clean_text(soup.get_text(" ", strip=True))
    if _JOB_NOT_FOUND_RE.search(page_title) or _JOB_NOT_FOUND_RE.search(page_text[:300]):
        info["missing"] = True
        info["expired"] = True
        return info
    if _JOB_EXPIRED_PAGE_RE.search(page_text):
        info["expired"] = True
    if obj:
        info["title"] = clean_text(obj.get("title"))
        info["company"] = _jsonld_company(obj)
        info["location"] = _jsonld_location(obj)
        info["description"] = _html_to_description(obj.get("description"))
        posted = _parse_datetime(obj.get("datePosted"))
        if posted:
            info["date_posted"] = posted.date().isoformat()
        valid = _parse_datetime(obj.get("validThrough"))
        if valid:
            info["valid_through"] = valid.date().isoformat()
            if valid < now:
                info["expired"] = True
    # Detail pages state "Expires: ..." even when JSON-LD is absent.
    if not info["expired"]:
        m = re.search(r"\bExpires\s*:\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})",
                      page_text, re.I)
        if m:
            parsed = _parse_datetime(clean_text(m.group(1)))
            if parsed:
                info["valid_through"] = parsed.date().isoformat()
                if parsed < now:
                    info["expired"] = True
    return info


def verify_myjobmag_jobs(jobs, session=None, timeout=15, max_workers=4,
                         max_details=60, now=None, log=None):
    """Check detail pages for shortlisted MyJobMag jobs.

    Drops expired/not-found listings and fills full description, location and
    cleaner title/company/date from JobPosting data. Keeps the listing record
    if a detail request transiently fails.
    """
    jobs = list(jobs or [])
    if not jobs:
        return []
    now = now or datetime.now(timezone.utc)
    # Prioritize newest, cap detail checks to stay light.
    jobs_sorted = sorted(jobs, key=lambda j: j.get("date_posted") or "",
                         reverse=True)
    cap = max(1, int(max_details or 60))
    shortlist = jobs_sorted[:cap]
    rest = jobs_sorted[len(shortlist):]

    # Each worker uses its own session for thread safety.
    def _one(job):
        url = job.get("url")
        if not url:
            return job, None
        sess = new_session()
        try:
            html = _get(sess, url, timeout=timeout)
            if not html:
                return job, None
            return job, parse_detail_html(html, url=url, now=now)
        finally:
            sess.close()

    verified = []
    with ThreadPoolExecutor(max_workers=max(1, int(max_workers or 1))) as pool:
        futures = [pool.submit(_one, job) for job in shortlist]
        results = {}
        for fut in as_completed(futures):
            try:
                original, info = fut.result()
            except Exception:
                continue
            results[original.get("url")] = (original, info)
    for job in shortlist:
        original, info = results.get(job.get("url"), (job, None))
        if info:
            if info.get("expired") or info.get("missing"):
                if log:
                    log.info("MyJobMag: skipping expired job %s", job.get("url"))
                continue
            merged = dict(original)
            for key in ("title", "company", "location",
                        "description", "date_posted"):
                if info.get(key):
                    merged[key] = info[key]
            merged["expired"] = False
            verified.append(merged)
        else:
            verified.append(dict(original))
    verified.extend(dict(job) for job in rest)
    return verified

def _norm(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _title_base(title):
    raw = clean_text(title)
    match = _TITLE_AT_COMPANY_RE.match(raw)
    return match.group(1).strip() if match else raw


def _company_compatible(query_company, candidate_company, title):
    q = _norm(query_company)
    if not q:
        return True
    c = _norm(candidate_company)
    title_match = _TITLE_AT_COMPANY_RE.match(clean_text(title))
    t_company = _norm(title_match.group(2)) if title_match else ""
    for value in (c, t_company):
        if not value:
            continue
        if q == value or q in value or value in q:
            return True
        q_tokens = set(q.split())
        v_tokens = set(value.split())
        if q_tokens and v_tokens and q_tokens.issubset(v_tokens):
            return True
    return False


def find_myjobmag_job(title, company="", session=None, timeout=15, now=None):
    """Find the best MyJobMag job page for a GoogleJobs title+company."""
    title = clean_text(title)
    company = clean_text(company)
    if not title:
        return None
    own_session = session is None
    if own_session:
        session = new_session()
    try:
        queries = []
        if company:
            queries.append(f"{title} {company}")
        queries.append(title)
        candidates = []
        seen = set()
        for query in queries:
            url = f"{BASE_URL}/search?q={quote(query)}"
            html = _get(session, url, timeout=timeout)
            if not html:
                continue
            parsed = parse_search_html(html, now=now)
            for job in parsed["jobs"]:
                if job["url"] in seen:
                    continue
                seen.add(job["url"])
                candidates.append(job)
            if candidates:
                break
        if not candidates:
            return None
        wanted_title = _norm(_title_base(title))
        best = None
        best_score = 0.0
        for job in candidates:
            if not _company_compatible(company, job.get("company") or "",
                                       job.get("title") or ""):
                continue
            candidate_title = _norm(_title_base(job.get("title") or ""))
            score = SequenceMatcher(None, wanted_title, candidate_title).ratio()
            if wanted_title and candidate_title and (
                    wanted_title in candidate_title
                    or candidate_title in wanted_title):
                score = max(score, 0.92)
            if score > best_score:
                best_score = score
                best = job
            if score >= 0.999:
                break
        if best is not None and best_score >= 0.80:
            return best
        return None
    finally:
        if own_session:
            session.close()


def main():
    parser = argparse.ArgumentParser(
        description="Lightweight MyJobMag search (requests only, no scraper bloat)")
    parser.add_argument("query", nargs="+", help="Search keywords")
    parser.add_argument("--pages", type=int, default=1,
                        help="Maximum search result pages (default 1)")
    parser.add_argument("--days", type=int, default=0,
                        help="Only keep jobs posted within N days (0 = all)")
    parser.add_argument("--json", action="store_true", help="Print JSON")
    args = parser.parse_args()
    query = " ".join(args.query)
    jobs = search_myjobmag(query, max_pages=args.pages,
                           days_limit=args.days)
    if args.json:
        print(json.dumps(jobs, indent=2, ensure_ascii=False))
    else:
        print(f"{len(jobs)} MyJobMag jobs for {query!r}")
        for job in jobs:
            print(f"- {job['title']} | {job['company']} | "
                  f"{job['date_posted']} | {job['url']}")


if __name__ == "__main__":
    main()
