"""UNICEF careers scraper (jobs.unicef.org, PageUp ATS).

The site is behind AWS WAF, which answers plain HTTP clients with a 202
JavaScript challenge shell.  A real stealth browser (``nodriver`` Chrome,
optionally under a private Xvfb display) executes the challenge normally and
renders the listing; one browser profile/session is reused for the listing
pages and all job detail pages so the WAF clearance cookie is kept.

Public data only: no login, no CAPTCHA solving.  If the WAF challenge cannot
be cleared, the scraper logs a warning and returns an empty list.

Note: the site's search filter parameter is ``country_codes[]=KE``; the older
``?location=Kenya`` query ignored the filter and returned global jobs.
"""

import json
import logging
import re
import time
from datetime import datetime, timedelta
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .base import ScraperBase
from .stealth_base import StealthSession

lgr = logging.getLogger()


class UNICEF(ScraperBase):
    BASE = "https://jobs.unicef.org"
    SEARCH_URL = "https://jobs.unicef.org/jobs/search?country_codes%5B%5D=KE"
    LIST_SELECTOR = "a[id^='link_job_title_']"
    DETAIL_SELECTOR = 'script[type="application/ld+json"], h1'

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "UNICEF"
        self.scrape_data = []
        try:
            self.days_limit = int(self.config.get("days_limit", 0) or 0)
        except (TypeError, ValueError):
            self.days_limit = 0
        self.stealth_engine = self.config.get("stealth_engine", "auto")
        # Default to headless (works on servers with no display); set
        # stealth_headless=False to opt into a private Xvfb headed fallback.
        self.headless = bool(self.config.get("stealth_headless", True))
        self.use_xvfb = bool(self.config.get("use_xvfb", True))
        self.timeout = float(self.config.get("page_timeout", 45))
        try:
            self.max_pages = max(1, int(self.config.get("max_pages", 10)))
        except (TypeError, ValueError):
            self.max_pages = 10
        try:
            self.request_delay = float(self.config.get("request_delay", 0.4))
        except (TypeError, ValueError):
            self.request_delay = 0.4

    # ------------------------------------------------------------------
    def scrape(self):
        lgr.info("Scraping %s", self.name)
        jobs = []
        try:
            with StealthSession(
                engine=self.stealth_engine,
                headless=self.headless,
                use_xvfb=self.use_xvfb,
                timeout=self.timeout,
            ) as session:
                listings = self._collect_listings(session)
                lgr.info("%s: %d unique listing(s) found", self.name, len(listings))
                seen_ids = set()
                for idx, item in enumerate(listings.values()):
                    job = self._fetch_detail(session, item)
                    if not job:
                        continue
                    jid = job.get("job_id", "")
                    if jid and jid in seen_ids:
                        continue
                    if jid:
                        seen_ids.add(jid)
                    jobs.append(job)
                    if idx + 1 < len(listings) and self.request_delay > 0:
                        time.sleep(self.request_delay)
        except Exception as exc:
            lgr.error("%s: stealth browser failed: %s", self.name, exc)
            jobs = jobs or []

        jobs = self._filter_recent(jobs)
        self.scrape_data = self.filter_by_keywords(jobs)
        lgr.info("%s: %d job(s)", self.name, len(self.scrape_data))
        return self.scrape_data

    # ------------------------------------------------------------------
    def _page_url(self, page):
        if page <= 1:
            return self.SEARCH_URL
        return f"{self.SEARCH_URL}&page={page}"

    def _fetch_listing(self, session, url):
        """Fetch one listing page, retrying once if the WAF shell is returned."""
        last = None
        for attempt in range(2):
            res = session.fetch(url, wait_selector=self.LIST_SELECTOR, timeout=self.timeout)
            last = res
            soup = BeautifulSoup(res.html, "lxml")
            if soup.select(self.LIST_SELECTOR):
                return soup
            if res.blocked or not res.selector_found:
                lgr.warning(
                    "%s: listing attempt %d for %s looked blocked (reason=%s, status=%s)",
                    self.name, attempt + 1, url, res.block_reason or "no jobs rendered", res.status,
                )
                time.sleep(1.0 + attempt)
                continue
            return soup
        return BeautifulSoup(last.html, "lxml") if last else None

    def _collect_listings(self, session):
        listings = {}
        total_pages = 1
        page = 1
        while page <= min(total_pages, self.max_pages):
            url = self._page_url(page)
            lgr.info("%s: listing page %d", self.name, page)
            soup = self._fetch_listing(session, url)
            if soup is None:
                break
            cards = soup.select("article.job-search-results-card-col")
            if not cards:
                cards = [a.find_parent("article") or a.parent for a in soup.select(self.LIST_SELECTOR)]
            found_on_page = 0
            for card in cards:
                if card is None:
                    continue
                a = card.select_one(self.LIST_SELECTOR)
                if not a or not a.get("href"):
                    continue
                href = urljoin(self.BASE, a["href"].strip())
                if href in listings:
                    continue
                loc_el = card.select_one(".job-component-location")
                closing_el = card.select_one(".job-component-closing-at")
                listings[href] = {
                    "url": href,
                    "title": a.get_text(" ", strip=True),
                    "location": " ".join(loc_el.get_text(" ", strip=True).split()) if loc_el else "",
                    "closing": " ".join(closing_el.get_text(" ", strip=True).split()) if closing_el else "",
                }
                found_on_page += 1
            if page == 1:
                text = " ".join(soup.get_text(" ", strip=True).split())
                m = re.search(r"Displaying\s+\d+\s*-\s*\d+\s+of\s+([\d,]+)", text)
                if m:
                    total = int(m.group(1).replace(",", ""))
                    per_page = max(1, found_on_page or 5)
                    total_pages = max(1, (total + per_page - 1) // per_page)
                    lgr.info("%s: %d total Kenya job(s) across %d page(s)", self.name, total, total_pages)
                elif found_on_page == 0:
                    break
            if found_on_page == 0:
                break
            page += 1
            if page <= min(total_pages, self.max_pages) and self.request_delay > 0:
                time.sleep(self.request_delay)
        return listings

    def _fetch_detail(self, session, item):
        url = item["url"]
        base_job = {
            "title": item.get("title", ""),
            "company": "UNICEF",
            "location": item.get("location", ""),
            "url": url,
            "date_posted": "",
            "source": "UNICEF",
            "description": "",
            "job_id": url.rstrip("/").split("/")[-1],
        }
        try:
            res = session.fetch(url, wait_selector=self.DETAIL_SELECTOR, timeout=self.timeout)
        except Exception as exc:
            lgr.warning("%s: detail fetch failed for %s: %s", self.name, url, exc)
            return base_job
        soup = BeautifulSoup(res.html, "lxml")
        posting = self._extract_jobposting(soup)
        if not posting:
            lgr.warning(
                "%s: no JobPosting JSON-LD on %s (blocked=%s reason=%s)",
                self.name, url, res.blocked, res.block_reason or "none",
            )
            return base_job
        job = dict(base_job)
        title = (posting.get("title") or "").strip()
        if title:
            job["title"] = title
        date_posted = (posting.get("datePosted") or "").strip()
        if date_posted:
            job["date_posted"] = date_posted[:10]
        location = self._format_location(posting.get("jobLocation"))
        if location:
            job["location"] = location
        desc = posting.get("description") or ""
        if isinstance(desc, list):
            desc = " ".join(str(x) for x in desc)
        if desc:
            job["description"] = BeautifulSoup(str(desc), "lxml").get_text(" ", strip=True)[:4000]
        ident = posting.get("identifier")
        if isinstance(ident, dict) and ident.get("value"):
            job["job_id"] = str(ident["value"])
        return job

    @staticmethod
    def _extract_jobposting(soup):
        candidates = []
        for tag in soup.select('script[type="application/ld+json"]'):
            raw = tag.string or tag.get_text() or ""
            raw = raw.strip()
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue
            if isinstance(data, list):
                candidates.extend(data)
            elif isinstance(data, dict):
                if isinstance(data.get("@graph"), list):
                    candidates.extend(data["@graph"])
                else:
                    candidates.append(data)
        for data in candidates:
            if not isinstance(data, dict):
                continue
            types = data.get("@type")
            types = types if isinstance(types, list) else [types]
            if any(str(t).lower() == "jobposting" for t in types):
                return data
        return None

    @staticmethod
    def _format_location(job_location):
        if not job_location:
            return ""
        locs = job_location if isinstance(job_location, list) else [job_location]
        parts = []
        for loc in locs:
            if not isinstance(loc, dict):
                continue
            addr = loc.get("address") if isinstance(loc.get("address"), dict) else loc
            locality = addr.get("addressLocality") or ""
            region = addr.get("addressRegion") or ""
            country = addr.get("addressCountry") or ""
            if isinstance(country, dict):
                country = country.get("name") or country.get("@id") or ""
            if not country and loc.get("name"):
                country = loc.get("name")
            bits = []
            for b in (locality, region, country):
                b = str(b or "").strip()
                if b and b not in bits:
                    bits.append(b)
            if bits:
                parts.append(", ".join(bits))
        # De-duplicate while preserving order.
        out = []
        for p in parts:
            if p not in out:
                out.append(p)
        return "; ".join(out)

    def _filter_recent(self, jobs):
        if self.days_limit <= 0:
            return jobs
        cutoff = datetime.now() - timedelta(days=self.days_limit)
        kept = []
        for job in jobs:
            dp = job.get("date_posted") or ""
            if dp:
                try:
                    d = datetime.strptime(dp[:10], "%Y-%m-%d")
                    if d < cutoff:
                        continue
                except ValueError:
                    pass
            kept.append(job)
        lgr.info("%s: date filter (%dd): %d -> %d", self.name, self.days_limit, len(jobs), len(kept))
        return kept
