"""One Acre Fund careers scraper (public listing HTML + selective vacancy detail fetch)."""
import json
import logging
import re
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
    within_days,
)

lgr = logging.getLogger()


class OneAcreFund(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://oneacrefund.org"
        self.name = "One Acre Fund"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_details = max(0, int(self.config.get("max_details", 15) or 15))
        self.request_delay = float(self.config.get("request_delay", 0.25) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    def _parse_cards(self, soup):
        cards = []
        if soup is None:
            return cards
        seen = set()
        for card in soup.select(".c-card"):
            link = card.select_one('a[href^="/vacancies/"]')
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
            country_el = card.select_one(".c-card__meta-item--country")
            country = country_el.get_text(" ", strip=True) if country_el else ""
            desc_el = card.select_one(".c-card__description")
            snippet = clean_html(desc_el.decode_contents()) if desc_el else ""
            meta_items = [m.get_text(" ", strip=True) for m in card.select(".c-card__meta-item") if m.get_text(" ", strip=True)]
            cards.append({
                "url": url,
                "title": title,
                "country": country,
                "snippet": snippet,
                "meta": "; ".join(meta_items),
            })
        return cards

    @staticmethod
    def _extract_date_from_detail(soup):
        # Check article metadata / JSON-LD if present (currently usually absent).
        for attr in ("article:published_time", "article:modified_time"):
            meta = soup.find("meta", attrs={"property": attr}) or soup.find("meta", attrs={"name": attr})
            if meta and meta.get("content"):
                d = normalize_date(meta.get("content"))
                if d:
                    return d
        for time_el in soup.select("time[datetime]"):
            d = normalize_date(time_el.get("datetime"))
            if d:
                return d
        for script in soup.find_all("script", attrs={"type": re.compile("application/ld\\+json", re.I)}):
            raw = script.string or script.get_text() or ""
            try:
                data = json.loads(raw)
            except (ValueError, TypeError):
                continue
            stack = [data]
            while stack:
                node = stack.pop()
                if isinstance(node, dict):
                    for key in ("datePosted", "datePublished"):
                        if node.get(key):
                            d = normalize_date(node[key])
                            if d:
                                return d
                    stack.extend(node.values())
                elif isinstance(node, list):
                    stack.extend(node)
        return ""

    def _fetch_detail(self, card):
        job = {
            "title": card["title"],
            "company": "One Acre Fund",
            "location": "Kenya",
            "url": card["url"],
            "date_posted": "",
            "source": self.name,
            "description": card["snippet"],
            "job_id": job_id_from_url("oneacrefund", card["url"]),
        }
        resp = http_get(card["url"], session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            return job
        soup = make_soup(resp)
        if soup is None:
            return job
        node = (soup.select_one("article .o-content-from-editor")
                or soup.select_one("main .o-content-from-editor")
                or soup.select_one(".o-content-from-editor")
                or soup.select_one("article")
                or soup.select_one("main"))
        desc = clean_html(str(node)) if node else ""
        short_el = soup.select_one(".c-single-header__short-description")
        short = clean_html(short_el.decode_contents()) if short_el else ""
        if desc and short and short.lower() not in desc.lower():
            desc = short + "\n\n" + desc
        if desc and len(desc) > len(card["snippet"]):
            job["description"] = desc
        elif card["snippet"]:
            job["description"] = card["snippet"]
        date_posted = self._extract_date_from_detail(soup)
        if date_posted:
            job["date_posted"] = date_posted
        # Location from detail meta list if present ("Location Kenya").
        loc_dt = None
        for dt in soup.select("dt"):
            if "location" in dt.get_text(" ", strip=True).lower():
                loc_dt = dt.find_next_sibling("dd")
                break
        if loc_dt:
            loc_text = loc_dt.get_text(" ", strip=True)
            if loc_text:
                job["location"] = loc_text
        return job

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        url = f"{self.base_url}/careers/job-openings"
        resp = http_get(url, session=self.session, logger=lgr)
        if resp is None:
            lgr.warning("One Acre Fund: listing fetch failed")
            self.scrape_data = []
            return self.scrape_data
        soup = make_soup(resp)
        cards = self._parse_cards(soup)
        lgr.info("One Acre Fund: %d vacancy cards listed", len(cards))
        results = []
        detail_count = 0
        for card in cards:
            if "kenya" not in card["country"].lower():
                continue
            pre_text = " ".join([card["title"], card["country"], card["snippet"], card["meta"]])
            if self.keywords and not matches_keywords(pre_text, self.keywords):
                continue
            if detail_count < self.max_details:
                job = self._fetch_detail(card)
                detail_count += 1
            else:
                job = {
                    "title": card["title"],
                    "company": "One Acre Fund",
                    "location": card["country"] or "Kenya",
                    "url": card["url"],
                    "date_posted": "",
                    "source": self.name,
                    "description": card["snippet"],
                    "job_id": job_id_from_url("oneacrefund", card["url"]),
                }
            if self.days_limit and job["date_posted"] and not within_days(job["date_posted"], self.days_limit):
                continue
            final_text = " ".join([
                job["title"], job["company"], job["location"],
                job["description"], card["snippet"],
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue
            results.append(job)

        self.scrape_data = results
        lgr.info("One Acre Fund: %d Kenya jobs (%d detail fetches)",
                 len(results), detail_count)
        return self.scrape_data
