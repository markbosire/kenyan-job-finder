"""HumanitaireJobs scraper: single large Kenya listing page + selective detail fetch."""
import logging
import time
from urllib.parse import urljoin

import requests

from .base import ScraperBase
from .workke import (
    clean_html,
    http_get,
    job_id_from_url,
    make_soup,
    matches_keywords,
    normalize_date,
    strip_non_ascii_symbols,
    within_days,
)

lgr = logging.getLogger()


class HumanitaireJobs(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://humanitairejobs.org"
        self.name = "HumanitaireJobs"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_details = max(0, int(self.config.get("max_details", 25) or 25))
        self.request_delay = float(self.config.get("request_delay", 0.25) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    def _parse_cards(self, soup):
        cards = []
        containers = soup.select("article.job")
        if not containers:
            containers = soup.select(".job")
        if not containers:
            containers = []
            for a in soup.select('a[href^="/en/job/"]'):
                parent = a.find_parent(["article", "li", "div"])
                if parent is not None:
                    containers.append(parent)
        seen = set()
        for card in containers:
            link = card.select_one('h3 a[href^="/en/job/"]') or card.select_one('a[href^="/en/job/"]')
            if not link or not link.get("href"):
                continue
            href = link["href"].strip()
            url = urljoin(self.base_url + "/", href)
            if url in seen:
                continue
            seen.add(url)
            title = link.get_text(" ", strip=True)
            if not title:
                continue
            org_el = card.select_one(".job-org")
            company = org_el.get_text(" ", strip=True) if org_el else ""
            posted_el = card.select_one("[data-posted]")
            date_posted = normalize_date(posted_el.get("data-posted")) if posted_el else ""
            location = ""
            for span in card.select(".meta span"):
                if span is org_el or span.find("a", class_="job-org") or (org_el and org_el in span.parents):
                    continue
                if span.get("data-posted") is not None:
                    continue
                text = strip_non_ascii_symbols(span.get_text(" ", strip=True))
                if not text or "posted" in text.lower():
                    continue
                location = text
                break
            tags = [t.get_text(" ", strip=True) for t in card.select(".tags .tag") if t.get_text(" ", strip=True)]
            cards.append({
                "url": url,
                "title": title,
                "company": company,
                "location": location,
                "date_posted": date_posted,
                "tags": tags,
            })
        return cards

    def _fetch_detail(self, base):
        job = dict(base)
        job.update({
            "source": self.name,
            "job_id": job_id_from_url("humanitairejobs", base["url"]),
        })
        resp = http_get(base["url"], session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            job["description"] = " ".join(base.get("tags") or [])
            return job
        soup = make_soup(resp)
        desc = ""
        for selector in ("section.texte-complet", "section.of-annonce", ".texte-complet", ".of-annonce"):
            node = soup.select_one(selector)
            if node:
                desc = clean_html(str(node))
                if desc:
                    break
        if not desc:
            heading = soup.find(string=lambda s: s and "Full job description" in s)
            if heading and heading.parent:
                node = heading.parent.find_next_sibling()
                while node is not None and not desc:
                    if getattr(node, "get_text", None):
                        text = clean_html(str(node))
                        if len(text) > 80:
                            desc = text
                            break
                    node = node.find_next_sibling()
        if desc:
            job["description"] = desc
        else:
            job["description"] = " ".join(base.get("tags") or [])
        return job

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        url = f"{self.base_url}/en/country/kenya"
        resp = http_get(url, session=self.session, logger=lgr)
        if resp is None:
            lgr.warning("HumanitaireJobs: listing fetch failed")
            self.scrape_data = []
            return self.scrape_data
        soup = make_soup(resp)
        cards = self._parse_cards(soup)
        lgr.info("HumanitaireJobs: %d Kenya cards on page", len(cards))
        results = []
        detail_count = 0
        for card in cards:
            pre_text = " ".join([
                card["title"], card["company"], card["location"],
                " ".join(card["tags"]),
            ])
            if self.keywords and not matches_keywords(pre_text, self.keywords):
                continue
            if self.days_limit and card["date_posted"] and not within_days(card["date_posted"], self.days_limit):
                continue
            # If date is unknown but days filter is active, require date to avoid stale cards.
            if self.days_limit and not card["date_posted"]:
                continue
            if detail_count < self.max_details:
                job = self._fetch_detail(card)
                detail_count += 1
            else:
                job = dict(card)
                job.update({
                    "source": self.name,
                    "description": " ".join(card.get("tags") or []),
                    "job_id": job_id_from_url("humanitairejobs", card["url"]),
                })
            if self.days_limit and job["date_posted"] and not within_days(job["date_posted"], self.days_limit):
                continue
            final_text = " ".join([
                job["title"], job.get("company", ""), job.get("location", ""),
                job.get("description", ""), " ".join(card.get("tags") or []),
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue
            results.append(job)

        self.scrape_data = results
        lgr.info("HumanitaireJobs: %d jobs (%d detail fetches)", len(results), detail_count)
        return self.scrape_data
