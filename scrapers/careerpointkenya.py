"""CareerPoint Kenya scraper via public WordPress REST API."""
import logging
import re
import time
from datetime import datetime, timedelta

import requests

from .base import ScraperBase
from .workke import (
    clean_html,
    http_get,
    matches_keywords,
    normalize_date,
    within_days,
)

lgr = logging.getLogger()


class CareerPointKenya(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://www.careerpointkenya.co.ke"
        self.name = "CareerPoint Kenya"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_pages = max(1, int(self.config.get("max_pages", 2) or 2))
        self.per_page = max(1, min(100, int(self.config.get("per_page", 100) or 100)))
        self.request_delay = float(self.config.get("request_delay", 0.25) or 0)
        self.categories = self.config.get("categories")
        self.session = requests.Session()
        self.scrape_data = []

    def _api_params(self, page):
        params = {
            "per_page": self.per_page,
            "page": page,
            "orderby": "date",
            "order": "desc",
            "_fields": "id,date,link,title,excerpt,content",
        }
        if self.days_limit > 0:
            cutoff = datetime.now() - timedelta(days=self.days_limit)
            # One-day buffer; exact days filter is applied below.
            params["after"] = (cutoff - timedelta(days=1)).strftime("%Y-%m-%dT00:00:00")
        if self.categories:
            if isinstance(self.categories, (list, tuple)):
                params["categories"] = ",".join(str(c) for c in self.categories)
            else:
                params["categories"] = str(self.categories)
        return params

    @staticmethod
    def _extract_location(text):
        m = re.search(r"\bLocation\s*[:\-]\s*([^\n<.]{2,70})", text or "", re.I)
        if m:
            loc = m.group(1).strip().rstrip(".")
            loc = re.split(r"\s{2,}", loc)[0].strip()
            return loc[:80]
        return ""

    @staticmethod
    def _extract_company(title, text):
        m = re.search(r"\s+at\s+([A-Z][A-Za-z0-9&.,'() /-]{1,60})$", title or "")
        if m:
            return m.group(1).strip()
        m = re.search(r"\bJob\s+([A-Z][A-Za-z0-9&.' -]{1,50})", title or "")
        if m:
            candidate = re.split(r"\s*\(", m.group(1))[0].strip(" -")
            first_word = candidate.split(" ", 1)[0].lower()
            if first_word not in {
                "opportunities", "opportunity", "vacancy", "vacancies", "alert",
                "recruitment", "opening", "openings", "tips", "application",
                "applications", "advert", "adverts", "description",
            } and candidate:
                return candidate
        return ""

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        results = []
        endpoint = f"{self.base_url}/wp-json/wp/v2/posts"
        for page in range(1, self.max_pages + 1):
            resp = http_get(
                endpoint, params=self._api_params(page),
                headers={"Accept": "application/json"}, session=self.session, logger=lgr,
            )
            if self.request_delay:
                time.sleep(self.request_delay)
            if resp is None:
                lgr.warning("CareerPoint Kenya: request failed on page %d", page)
                break
            try:
                posts = resp.json()
            except ValueError:
                lgr.warning("CareerPoint Kenya: invalid JSON on page %d", page)
                break
            if not isinstance(posts, list) or not posts:
                lgr.info("CareerPoint Kenya: no posts on page %d, stopping", page)
                break
            lgr.info("CareerPoint Kenya: page %d -> %d posts", page, len(posts))
            for post in posts:
                if not isinstance(post, dict):
                    continue
                post_id = post.get("id")
                url = (post.get("link") or "").strip()
                title_html = ((post.get("title") or {}).get("rendered") or "")
                title = clean_html(title_html).replace("\n", " ").strip()
                if not title or not url:
                    continue
                date_posted = normalize_date(post.get("date"))
                if self.days_limit and date_posted and not within_days(date_posted, self.days_limit):
                    continue
                content_html = ((post.get("content") or {}).get("rendered") or "")
                excerpt_html = ((post.get("excerpt") or {}).get("rendered") or "")
                description = clean_html(content_html)
                if not description:
                    description = clean_html(excerpt_html)
                excerpt_text = clean_html(excerpt_html)
                combined = " ".join([title, description, excerpt_text])
                if self.keywords and not matches_keywords(combined, self.keywords):
                    continue
                company = self._extract_company(title, description or excerpt_text)
                location = self._extract_location((excerpt_text + "\n" + description))
                results.append({
                    "title": title,
                    "company": company,
                    "location": location,
                    "url": url,
                    "date_posted": date_posted,
                    "source": self.name,
                    "description": description or excerpt_text,
                    "job_id": f"careerpoint-{post_id}" if post_id is not None else "",
                })
            if len(posts) < self.per_page:
                break

        self.scrape_data = results
        lgr.info("CareerPoint Kenya: %d jobs", len(results))
        return self.scrape_data
