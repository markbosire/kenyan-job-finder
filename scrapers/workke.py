"""work.ke scraper plus small shared helpers for the lightweight HTTP scrapers.

Only public HTML/JSON endpoints are used. No browser/CDP dependency.
"""
import html
import json
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

from .base import ScraperBase

lgr = logging.getLogger()

DESCRIPTIVE_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 "
    "KenyanJobFinder/1.0 (+job aggregator; polite crawler)"
)

DEFAULT_HEADERS = {
    "User-Agent": DESCRIPTIVE_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "en-US,en;q=0.9",
}


def http_get(url, params=None, headers=None, timeout=25, retries=3,
             session=None, logger=None):
    """GET with browser/descriptive UA and backoff retries for 429/5xx."""
    log = logger or lgr
    sess = session or requests.Session()
    req_headers = dict(DEFAULT_HEADERS)
    if headers:
        req_headers.update(headers)
    last_err = None
    for attempt in range(retries):
        try:
            resp = sess.get(url, params=params, headers=req_headers, timeout=timeout)
        except requests.RequestException as e:
            last_err = str(e)
            if attempt < retries - 1:
                wait = min(15, (2 ** attempt) + random.uniform(0, 0.5))
                log.info("GET %s failed (%s); retry %d/%d in %.1fs",
                         url, e, attempt + 1, retries, wait)
                time.sleep(wait)
                continue
            log.warning("GET %s failed after %d attempts: %s", url, retries, e)
            return None

        status = resp.status_code
        if status == 200:
            return resp
        if status == 429 or 500 <= status < 600:
            last_err = f"HTTP {status}"
            if attempt < retries - 1:
                retry_after = resp.headers.get("Retry-After")
                wait = None
                if retry_after:
                    try:
                        wait = float(retry_after)
                    except (TypeError, ValueError):
                        wait = None
                if wait is None:
                    wait = min(20, 2 ** attempt) + random.uniform(0, 0.5)
                wait = max(0.5, min(30, wait))
                log.info("GET %s -> HTTP %s; retry %d/%d in %.1fs",
                         url, status, attempt + 1, retries, wait)
                time.sleep(wait)
                continue
        log.info("GET %s -> HTTP %s (not retrying)", url, status)
        return None
    log.warning("GET %s gave up: %s", url, last_err)
    return None


def make_soup(resp_or_html, parser="lxml"):
    if resp_or_html is None:
        return None
    if hasattr(resp_or_html, "content"):
        content = resp_or_html.content
        return BeautifulSoup(content, parser)
    return BeautifulSoup(resp_or_html, parser)


def clean_html(raw):
    """Turn HTML/JSON-LD description into readable plain text."""
    if not raw:
        return ""
    if not isinstance(raw, str):
        raw = str(raw)
    soup = BeautifulSoup(raw, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(["p", "li", "div", "h1", "h2", "h3", "h4",
                              "h5", "h6", "tr", "ul", "ol"]):
        tag.append("\n")
    text = soup.get_text(" ", strip=False)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    out = []
    blank = False
    for ln in lines:
        if not ln:
            if out and not blank:
                out.append("")
            blank = True
        else:
            out.append(ln)
            blank = False
    return "\n".join(out).strip()


def normalize_date(value):
    """Best-effort date normalisation to YYYY-MM-DD."""
    if not value:
        return ""
    if isinstance(value, (int, float)):
        try:
            ts = value / 1000 if value > 1e11 else value
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            return ""
    s = str(value).strip()
    if not s:
        return ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    low = s.lower()
    now = datetime.now()
    if any(x in low for x in ("just now", "today", "moment ago", "few seconds",
                              "seconds ago", "minutes ago", "minute ago",
                              "hours ago", "hour ago")) and not re.search(r"\d+\s*(?:day|week|month)", low):
        # "5 hours ago" should still be today's date
        return now.strftime("%Y-%m-%d")
    if "yesterday" in low:
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    m = re.search(r"(\d+)\+?\s*(minute|hour|day|week|month|year)s?\s+ago", low)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        if unit == "minute":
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
        return (now - delta).strftime("%Y-%m-%d")
    cleaned = re.sub(
        r"^(?:posted|published|updated|closes?|deadline)\s*[:\-]?\s*",
        "", s, flags=re.I,
    )
    try:
        parsed = date_parser.parse(cleaned, fuzzy=True)
        return parsed.strftime("%Y-%m-%d")
    except (ValueError, TypeError, OverflowError, date_parser.ParserError):
        return ""


def within_days(date_str, days_limit, include_empty=True):
    if not days_limit or days_limit <= 0:
        return True
    if not date_str:
        return include_empty
    try:
        posted = datetime.strptime(str(date_str)[:10], "%Y-%m-%d")
    except ValueError:
        return include_empty
    cutoff = datetime.now() - timedelta(days=int(days_limit))
    return posted >= cutoff


def matches_keywords(text, keywords):
    from relevance import matches_keywords as _rel_matches
    return _rel_matches(text, keywords)


def job_id_from_url(prefix, url):
    path = urlparse(url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1] if path else ""
    if not slug:
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", str(url)).strip("-")[-100:]
    return f"{prefix}-{slug}"


def strip_non_ascii_symbols(text):
    return re.sub(r"[^\x20-\x7E]+", " ", text or "").strip()


def _find_jobposting(node):
    if isinstance(node, dict):
        t = node.get("@type")
        if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
            return node
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in node:
                found = _find_jobposting(node[key])
                if found:
                    return found
    elif isinstance(node, list):
        for item in node:
            found = _find_jobposting(item)
            if found:
                return found
    return None


def extract_jobposting_ld(soup):
    """Return the first JobPosting JSON-LD object from a BeautifulSoup doc."""
    if soup is None:
        return None
    for script in soup.find_all("script", attrs={"type": re.compile("application/ld\\+json", re.I)}):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            # Some pages emit multiple JSON objects/newline-separated JSON
            for chunk in re.split(r"\n(?=\{)", raw):
                try:
                    data = json.loads(chunk)
                except (ValueError, TypeError):
                    continue
                found = _find_jobposting(data)
                if found:
                    return found
            continue
        found = _find_jobposting(data)
        if found:
            return found
    return None


def location_from_jsonld(loc):
    if not loc:
        return ""
    if isinstance(loc, list):
        parts = [location_from_jsonld(x) for x in loc]
        return "; ".join(dict.fromkeys(p for p in parts if p))
    if isinstance(loc, str):
        return loc.strip()
    if not isinstance(loc, dict):
        return ""
    addr = loc.get("address")
    if isinstance(addr, list):
        addr = addr[0] if addr else {}
    if isinstance(addr, dict):
        vals = []
        for key in ("addressLocality", "addressRegion", "addressCountry"):
            val = addr.get(key)
            if isinstance(val, dict):
                val = val.get("name") or val.get("@id") or ""
            if val and str(val).strip():
                vals.append(str(val).strip())
        # Avoid redundant "Nairobi, Nairobi, KE" where region repeats locality
        uniq = []
        for v in vals:
            if v not in uniq:
                uniq.append(v)
        if uniq:
            return ", ".join(uniq)
    if loc.get("name"):
        return str(loc["name"]).strip()
    return ""


def org_from_jsonld(org):
    if not org:
        return ""
    if isinstance(org, list):
        org = org[0] if org else {}
    if isinstance(org, dict):
        return str(org.get("name") or "").strip()
    return str(org).strip()


class WorkKe(ScraperBase):
    """work.ke: public server-rendered job board (tech section + all-jobs fallback)."""

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://work.ke"
        self.name = "Work.ke"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_pages = max(1, int(self.config.get("max_pages", 3) or 3))
        self.max_details = max(0, int(self.config.get("max_details", 40) or 40))
        self.request_delay = float(self.config.get("request_delay", 0.2) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    def _page_url(self, page):
        if page <= 1:
            return f"{self.base_url}/jobs/tech"
        return f"{self.base_url}/jobs/tech/page/{page}"

    def _parse_tiles(self, soup):
        cards = []
        if soup is None:
            return cards
        for tile in soup.select("a.job-tile"):
            href = (tile.get("href") or "").strip()
            if not href:
                continue
            url = urljoin(self.base_url + "/", href)
            parsed = urlparse(url)
            if "/jobs/" not in parsed.path or parsed.path.startswith("/post-a-job"):
                continue
            h3 = tile.find("h3")
            title = ""
            if h3:
                title = (h3.get("title") or h3.get_text(" ", strip=True) or "").strip()
            meta_el = tile.select_one(".job-tile-meta")
            meta = meta_el.get_text(" ", strip=True) if meta_el else ""
            parts = [p.strip() for p in re.split(r"\s*[·•]\s*", meta) if p.strip()]
            company = parts[0] if parts else ""
            location = ", ".join(parts[1:]).strip() if len(parts) > 1 else ""
            tags = [t.get_text(" ", strip=True) for t in tile.select(".job-tile-tags span")]
            deadline_el = tile.select_one(".job-tile-deadline")
            deadline = deadline_el.get_text(" ", strip=True) if deadline_el else ""
            cards.append({
                "url": url,
                "title": title,
                "company": company,
                "location": location,
                "tags": [t for t in tags if t],
                "deadline": deadline,
                "meta": meta,
            })
        return cards

    def _fetch_detail(self, card):
        job = {
            "title": card["title"],
            "company": card["company"],
            "location": card["location"],
            "url": card["url"],
            "date_posted": "",
            "source": self.name,
            "description": "",
            "job_id": job_id_from_url("workke", card["url"]),
        }
        resp = http_get(card["url"], session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            fallback = " ".join(card["tags"])
            if card["deadline"]:
                fallback = (fallback + " " + card["deadline"]).strip()
            job["description"] = fallback
            return job
        soup = make_soup(resp)
        ld = extract_jobposting_ld(soup)
        if ld:
            title = str(ld.get("title") or "").strip()
            if title:
                job["title"] = title
            company = org_from_jsonld(ld.get("hiringOrganization"))
            if company:
                job["company"] = company
            loc = location_from_jsonld(ld.get("jobLocation"))
            if not loc and str(ld.get("jobLocationType") or "").upper() == "TELECOMMUTE":
                loc = "Remote"
            if loc:
                job["location"] = loc
            job["date_posted"] = normalize_date(ld.get("datePosted"))
            desc = clean_html(ld.get("description"))
            if desc:
                job["description"] = desc
        if not job["date_posted"]:
            time_el = soup.select_one("time[datetime]")
            if time_el:
                job["date_posted"] = normalize_date(time_el.get("datetime"))
        if not job["description"]:
            # Some agency listings have no JobPosting JSON-LD; use the visible
            # role description container instead.
            desc_el = soup.select_one(".role-description")
            if desc_el:
                desc = clean_html(str(desc_el))
                if desc:
                    job["description"] = desc
        if not job["description"]:
            fallback_parts = list(card["tags"])
            if card["deadline"]:
                fallback_parts.append(card["deadline"])
            job["description"] = " ".join(p for p in fallback_parts if p).strip()
        return job

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        results = []
        seen_urls = set()
        cards = []
        for page in range(1, self.max_pages + 1):
            target = self._page_url(page)
            resp = http_get(target, session=self.session, logger=lgr)
            if self.request_delay:
                time.sleep(self.request_delay)
            soup = make_soup(resp) if resp is not None else None
            page_cards = self._parse_tiles(soup)
            if not page_cards and page == 1:
                # Fallback for the all-jobs listing if /jobs/tech is unavailable.
                fallback_url = f"{self.base_url}/jobs/page/1"
                lgr.info("work.ke: no tiles on /jobs/tech, trying %s", fallback_url)
                resp = http_get(fallback_url, session=self.session, logger=lgr)
                if self.request_delay:
                    time.sleep(self.request_delay)
                soup = make_soup(resp) if resp is not None else None
                page_cards = self._parse_tiles(soup)
            if not page_cards:
                lgr.info("work.ke: no tiles on page %d, stopping", page)
                break
            lgr.info("work.ke: page %d -> %d tiles", page, len(page_cards))
            for card in page_cards:
                if card["url"] in seen_urls:
                    continue
                seen_urls.add(card["url"])
                cards.append(card)

        detail_count = 0
        for card in cards:
            pre_text = " ".join([
                card["title"], card["company"], card["location"],
                card["meta"], " ".join(card["tags"]),
            ])
            if self.keywords and not matches_keywords(pre_text, self.keywords):
                continue
            if detail_count < self.max_details:
                job = self._fetch_detail(card)
                detail_count += 1
            else:
                job = {
                    "title": card["title"],
                    "company": card["company"],
                    "location": card["location"],
                    "url": card["url"],
                    "date_posted": "",
                    "source": self.name,
                    "description": " ".join(card["tags"]).strip(),
                    "job_id": job_id_from_url("workke", card["url"]),
                }
            if self.days_limit and job["date_posted"] and not within_days(job["date_posted"], self.days_limit):
                continue
            final_text = " ".join([
                job["title"], job["company"], job["location"],
                job["description"], " ".join(card["tags"]),
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue
            results.append(job)

        self.scrape_data = results
        lgr.info("Work.ke: %d jobs (%d cards, %d detail fetches)",
                 len(results), len(cards), detail_count)
        return self.scrape_data
