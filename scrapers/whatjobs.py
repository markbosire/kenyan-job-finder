"""WhatJobs Kenya scraper (en-ke.whatjobs.com).

Plain ``requests`` to the WhatJobs Kenya technology listing returns HTTP 403,
so this scraper uses the reusable stealth browser layer (``nodriver`` Chrome,
optionally under a private Xvfb display) from :mod:`scrapers.stealth_base`.

Each listing card embeds the title, company, location, posted age and the job
snippet/full description, so only the listing page(s) are fetched.  Job detail
paths (``/job/desc/*``) and the ``*.ajax`` / ``pub_api`` endpoints are
robots-disallowed and are never requested.

Pagination is brittle (the rendered second page contains only a couple of
cards), so the scraper caps itself at a couple of pages and stops on empty or
repeated results.  Keyword and ``days_limit`` filters are applied locally.
If the stealth browser is blocked or cannot start, it logs a warning and
returns an empty list.
"""

import logging
import re
import time
from datetime import datetime, timedelta

from bs4 import BeautifulSoup

from .base import ScraperBase
from .stealth_base import StealthSession

lgr = logging.getLogger()


class WhatJobs(ScraperBase):
    BASE = "https://en-ke.whatjobs.com"
    LISTING_PATH = "/jobs/technology-in-kenya"
    SEED_URL = BASE + LISTING_PATH
    LIST_SELECTOR = ".jobCard"

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "WhatJobs"
        self.scrape_data = []
        try:
            self.days_limit = int(self.config.get("days_limit", 0) or 0)
        except (TypeError, ValueError):
            self.days_limit = 0
        self.stealth_engine = self.config.get("stealth_engine", "auto")
        # Default to headless so it works on display-less servers; set
        # stealth_headless=False to opt into a private Xvfb headed fallback.
        self.headless = bool(self.config.get("stealth_headless", True))
        self.use_xvfb = bool(self.config.get("use_xvfb", True))
        try:
            self.timeout = float(self.config.get("page_timeout", 45))
        except (TypeError, ValueError):
            self.timeout = 45.0
        try:
            self.max_pages = max(1, int(self.config.get("max_pages", 2)))
        except (TypeError, ValueError):
            self.max_pages = 2
        self.max_pages = min(self.max_pages, 2)
        try:
            self.request_delay = float(self.config.get("request_delay", 0.75))
        except (TypeError, ValueError):
            self.request_delay = 0.75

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
                jobs = self._collect(session)
        except Exception as exc:
            lgr.error("%s: stealth browser failed: %s", self.name, exc)
            jobs = []

        jobs = self._filter_recent(jobs)
        self.scrape_data = self.filter_by_keywords(jobs)
        lgr.info("%s: %d job(s)", self.name, len(self.scrape_data))
        return self.scrape_data

    # ------------------------------------------------------------------
    def _page_url(self, page):
        if page <= 1:
            return self.SEED_URL
        # The live pagination links use /page-N (the ?page=N query only
        # returned a couple of cards as well and is not used here).
        return f"{self.BASE}{self.LISTING_PATH}/page-{page}"

    def _fetch_cards(self, session, url):
        """Return a list of card elements for *url*, or [] if blocked/empty."""
        last_soup = None
        for attempt in range(2):
            try:
                res = session.fetch(
                    url, wait_selector=self.LIST_SELECTOR, timeout=self.timeout
                )
            except Exception as exc:
                lgr.warning(
                    "%s: listing fetch failed for %s (attempt %d): %s",
                    self.name, url, attempt + 1, exc,
                )
                time.sleep(1.0 + attempt)
                continue
            soup = BeautifulSoup(res.html, "lxml")
            cards = soup.select(self.LIST_SELECTOR)
            if cards:
                return cards
            last_soup = soup
            # If the page rendered and simply has no cards (e.g. page 2 ran
            # out of results), no need to retry.
            if res.selector_found and not res.blocked:
                return []
            lgr.warning(
                "%s: listing attempt %d for %s looked blocked/empty "
                "(reason=%s, status=%s)",
                self.name, attempt + 1, url,
                res.block_reason or "no cards rendered", res.status,
            )
            if attempt == 0:
                time.sleep(1.0 + attempt)
        if last_soup is not None:
            lgr.warning("%s: no listing cards found at %s", self.name, url)
        return []

    def _collect(self, session):
        jobs = []
        seen_ids = set()
        for page in range(1, self.max_pages + 1):
            url = self._page_url(page)
            lgr.info("%s: listing page %d (%s)", self.name, page, url)
            cards = self._fetch_cards(session, url)
            if not cards:
                break
            new_count = 0
            page_ids = set()
            for card in cards:
                job = self._parse_card(card)
                if not job:
                    continue
                jid = job.get("job_id", "")
                if jid and (jid in seen_ids or jid in page_ids):
                    continue
                if jid:
                    page_ids.add(jid)
                    seen_ids.add(jid)
                jobs.append(job)
                new_count += 1
            lgr.info(
                "%s: page %d produced %d new card(s) (%d total)",
                self.name, page, new_count, len(jobs),
            )
            # Stop when a page repeats previous results or yields nothing new.
            if new_count == 0:
                break
            if page < self.max_pages and self.request_delay > 0:
                time.sleep(self.request_delay)
        return jobs

    # ------------------------------------------------------------------
    @staticmethod
    def _clean(text):
        return " ".join((text or "").split()).strip()

    def _parse_card(self, card):
        title_el = card.select_one("h2.jobTitle")
        title = self._clean(title_el.get_text(" ", strip=True)) if title_el else ""
        if not title:
            return None

        location = ""
        company = ""
        for span in card.select(".jobHighLights .ajMetaTag"):
            icon = span.select_one("i")
            icon_classes = " ".join(icon.get("class") or []) if icon else ""
            text = self._clean(span.get_text(" ", strip=True))
            if not text:
                continue
            if "location" in icon_classes:
                if not location:
                    location = text
            elif "companyName" in icon_classes:
                if not company:
                    company = text
            elif span.get("title") and "code" in span.get("title", "").lower():
                if not location:
                    location = text
            elif not location:
                location = text
            elif not company:
                company = text

        posted_el = card.select_one(".postedDate") or card.select_one(".jobNotice")
        posted_text = self._clean(posted_el.get_text(" ", strip=True)) if posted_el else ""

        desc_el = card.select_one(".jDesc")
        description = ""
        if desc_el:
            description = self._clean(desc_el.get_text(" ", strip=True))[:4000]

        job_id = self._extract_job_id(card)
        if not job_id:
            return None

        # WhatJobs has no per-job detail URL (cards expand inline on the
        # listing page; detail paths are robots-disallowed). Link to the live
        # listing with a unique per-card fragment.
        url = f"{self.BASE}{self.LISTING_PATH}#job-{job_id}"
        return {
            "title": title,
            "company": company,
            "location": location,
            "url": url,
            "date_posted": self._parse_posted_date(posted_text),
            "source": "WhatJobs",
            "description": description,
            "job_id": job_id,
        }

    @staticmethod
    def _extract_job_id(card):
        data_id = card.get("data-id")
        if data_id and str(data_id).strip():
            return str(data_id).strip()
        raw = str(card)
        m = re.search(r"/job/(\d+)/", raw)
        if m:
            return m.group(1)
        m = re.search(r"[?&]id=(\d+)", raw)
        if m:
            return m.group(1)
        return ""

    @staticmethod
    def _parse_posted_date(text):
        """Map a relative 'Posted N days ago' string to YYYY-MM-DD."""
        if not text:
            return ""
        low = text.lower()
        # Absolute ISO date if one ever appears in the card.
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", low)
        if m:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        today = datetime.now().date()
        if any(x in low for x in ("just now", "just posted", "today", "moment ago")):
            return today.strftime("%Y-%m-%d")
        if "yesterday" in low:
            return (today - timedelta(days=1)).strftime("%Y-%m-%d")
        m = re.search(
            r"(\d+)\s*\+?\s*(minute|min|hour|hr|day|week|month|year)s?\s+ago",
            low,
        )
        if m:
            amount = int(m.group(1))
            unit = m.group(2)
            if unit in ("minute", "min", "hour", "hr"):
                days = 0
            elif unit == "day":
                days = amount
            elif unit == "week":
                days = amount * 7
            elif unit == "month":
                days = amount * 30
            else:
                days = amount * 365
            return (today - timedelta(days=days)).strftime("%Y-%m-%d")
        return ""

    def _filter_recent(self, jobs):
        if self.days_limit <= 0:
            return jobs
        cutoff = datetime.now().date() - timedelta(days=self.days_limit)
        kept = []
        for job in jobs:
            dp = job.get("date_posted") or ""
            if dp:
                try:
                    d = datetime.strptime(dp[:10], "%Y-%m-%d").date()
                    if d < cutoff:
                        continue
                except ValueError:
                    pass
            kept.append(job)
        lgr.info(
            "%s: date filter (%dd): %d -> %d",
            self.name, self.days_limit, len(jobs), len(kept),
        )
        return kept
