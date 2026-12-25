"""Jiji Kenya jobs scraper (public server-rendered listings + detail pages).

Jiji is a classifieds board, so quality is mixed. Listing cards provide title,
price/salary, location, work type and a snippet; detail pages add company,
full description, attributes and the advert date. Only public HTML is used.
"""
import logging
import random
import re
import time
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse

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

_NON_JOB_PATTERNS = (
    r"\b(?:looking|searching|seeking)\s+for\s+(?:a\s+|an\s+)?(?:job|employment|work)\b",
    r"\b(?:need|needs|want|wants)\s+(?:a\s+)?(?:job|employment)\b",
    r"\b(?:hire\s+me|available\s+for\s+work|job\s+seeker|my\s+cv|curriculum\s+vitae)\b",
    r"^(?:for\s+sale|for\s+rent|for\s+lease|wanted\s+to\s+buy)\b",
)

_RELATIVE_RE = re.compile(
    r"(\d+)\+?\s*(minute|hour|day|week|month|year)s?\s+ago", re.I
)


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


class JijiKenya(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://jiji.co.ke"
        self.name = "Jiji Kenya"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_pages = max(1, int(self.config.get("max_pages", 2) or 2))
        self.max_details = max(0, int(self.config.get("max_details", 100) or 100))
        self.request_delay = float(self.config.get("request_delay", 0.5) or 0)
        self.request_jitter = float(self.config.get("request_jitter", 0.25) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    # ------------------------------------------------------------------ dates
    @staticmethod
    def _parse_relative_date(text):
        """Turn Jiji relative ages ("1 day ago", "22/12", "yesterday") into YYYY-MM-DD."""
        if not text:
            return ""
        now = datetime.now()
        low = re.sub(r"\s+", " ", str(text)).strip().lower()
        if not low:
            return ""
        if any(tok in low for tok in (
            "just now", "today", "minute ago", "minutes ago",
            "hour ago", "hours ago", "moment ago", "seconds ago",
        )) and not re.search(r"\d+\s*(?:day|week|month|year)", low):
            return now.strftime("%Y-%m-%d")
        if "yesterday" in low:
            return (now - timedelta(days=1)).strftime("%Y-%m-%d")
        m = _RELATIVE_RE.search(low)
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
        # Jiji sometimes shows a short date such as "22/12" or "22/12/2026".
        m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", low)
        if m:
            day, month = int(m.group(1)), int(m.group(2))
            year = m.group(3)
            if year:
                year = int(year)
                if year < 100:
                    year += 2000
            else:
                year = now.year
            try:
                parsed = datetime(year, month, day)
                if not m.group(3) and parsed.date() > now.date():
                    parsed = parsed.replace(year=year - 1)
                return parsed.strftime("%Y-%m-%d")
            except ValueError:
                pass
        return ""

    def _detail_date(self, soup, region_text):
        # Jiji exposes microdata on the detail page (not JSON-LD). Prefer the
        # authoritative original posting date; fall back to the relative age.
        el = soup.select_one('[itemprop="datePosted"]')
        if el is not None:
            raw = (el.get("content") or el.get_text(" ", strip=True) or "").strip()
            parsed = normalize_date(raw)
            if re.match(r"^\d{4}-\d{2}-\d{2}$", parsed or ""):
                return parsed
        rel = self._parse_relative_date(region_text)
        if rel:
            return rel
        parsed = normalize_date(region_text)
        if re.match(r"^\d{4}-\d{2}-\d{2}$", parsed or ""):
            return parsed
        return ""

    # ---------------------------------------------------------------- parsing
    @staticmethod
    def _ad_id_from_url(url):
        path = urlparse(url).path.rstrip("/")
        m = re.search(r"-([A-Za-z0-9]+)\.html$", path)
        if m:
            return m.group(1)
        slug = path.rsplit("/", 1)[-1]
        return slug[:-5] if slug.endswith(".html") else slug

    @staticmethod
    def _is_non_job(title, url):
        path = urlparse(url).path.lower()
        if "-jobs/" not in path and not path.startswith("/jobs"):
            return True
        title_low = (title or "").strip().lower()
        if not title_low:
            return True
        return any(re.search(pat, title_low, re.I) for pat in _NON_JOB_PATTERNS)

    def _parse_listing(self, soup):
        cards = []
        if soup is None:
            return cards
        for card in soup.select("a.b-list-advert-base"):
            href = (card.get("href") or "").strip()
            if not href:
                continue
            # Drop tracking query params to get the canonical advert URL.
            url = urljoin(self.base_url + "/", href.split("?", 1)[0])
            title_el = card.select_one(".b-list-advert-base__data__title")
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title or self._is_non_job(title, url):
                continue
            price_el = card.select_one(".b-list-advert-base__data__price")
            price = price_el.get_text(" ", strip=True) if price_el else ""
            desc_el = card.select_one(".b-list-advert-base__description-text")
            snippet = desc_el.get_text(" ", strip=True) if desc_el else ""
            if not snippet:
                desc_el = card.select_one(".b-list-advert-base__description")
                snippet = desc_el.get_text(" ", strip=True) if desc_el else ""
            loc_el = card.select_one(".b-list-advert-base__location")
            location = loc_el.get_text(" ", strip=True) if loc_el else ""
            attrs = [
                a.get_text(" ", strip=True)
                for a in card.select(".b-list-advert-base__item-attr")
                if a.get_text(" ", strip=True)
            ]
            cards.append({
                "url": url,
                "title": title,
                "price": price,
                "snippet": snippet,
                "location": location,
                "attrs": attrs,
                "ad_id": self._ad_id_from_url(url),
            })
        return cards

    def _polite_get(self, url):
        resp = http_get(url, session=self.session, logger=lgr)
        if self.request_delay or self.request_jitter:
            wait = self.request_delay + (
                random.uniform(0, self.request_jitter) if self.request_jitter else 0
            )
            if wait > 0:
                time.sleep(wait)
        return resp

    @staticmethod
    def _parse_attrs(soup):
        attrs = {}
        for row in soup.select(".b-render-attr"):
            label_el = row.select_one(".b-render-attr__name")
            if label_el is None:
                continue
            label = label_el.get_text(" ", strip=True).rstrip(":").strip()
            value_el = row.select_one(".b-attr-unit .qa-advert-attribute") or row.select_one(".b-attr-unit")
            if value_el is None:
                continue
            value = value_el.get_text(" ", strip=True)
            if label and value:
                attrs[label] = value
        return attrs

    def _fetch_detail(self, card):
        job = {
            "title": card["title"],
            "company": "",
            "location": card["location"],
            "url": card["url"],
            "date_posted": "",
            "source": self.name,
            "description": "",
            "job_id": f"jiji-{card['ad_id']}" if card.get("ad_id") else job_id_from_url("jiji", card["url"]),
        }
        resp = self._polite_get(card["url"])
        if resp is None:
            job["description"] = " ".join(p for p in [
                card["snippet"],
                f"Salary: {card['price']}" if card["price"] else "",
                ", ".join(card["attrs"]),
                card["location"],
            ] if p)
            return job

        soup = make_soup(resp)
        if soup is None:
            return job

        title_el = soup.select_one("h1.qa-advert-title") or soup.select_one("h1")
        if title_el is not None:
            detail_title = title_el.get_text(" ", strip=True)
            if detail_title:
                job["title"] = detail_title

        org_el = soup.select_one('[itemprop="hiringOrganization"] .qa-advert-attribute')
        company = org_el.get_text(" ", strip=True) if org_el else ""
        attrs = self._parse_attrs(soup)
        if not company:
            company = attrs.get("Company Name", "")
        if company:
            job["company"] = company

        region_el = soup.select_one(".b-advert-info-statistics--region")
        region_text = region_el.get_text(" ", strip=True) if region_el else ""
        loc_el = soup.select_one('[itemprop="jobLocation"] [itemprop="name"]')
        location = ""
        if loc_el is not None:
            location = (loc_el.get("content") or loc_el.get_text(" ", strip=True) or "").strip()
        if not location and region_text:
            # Remove trailing relative age ("Nairobi, Utawala, 1 day ago").
            location = re.sub(
                r",?\s*(?:\d+\+?\s*(?:minute|hour|day|week|month|year)s?\s+ago|"
                r"today|yesterday|\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s*$",
                "", region_text, flags=re.I,
            ).strip(" ,")
        if location:
            job["location"] = location

        job["date_posted"] = self._detail_date(soup, region_text)

        desc_el = (
            soup.select_one(".qa-advert-description")
            or soup.select_one(".b-advert__description-text")
            or soup.select_one(".b-advert__description-wrapper")
        )
        description = clean_html(str(desc_el)) if desc_el is not None else ""
        if not description:
            description = card["snippet"]

        price_el = soup.select_one(".qa-advert-price-view-value") or soup.select_one(".qa-alt-advert-price")
        price = card["price"] or (price_el.get_text(" ", strip=True) if price_el else "")

        extra_lines = []
        for label in (
            "Job Type", "Work Setup", "Career Level", "Application Deadline",
            "Responsibilities", "Requirements & Skills",
            "Minimum Qualification Requirements", "Minimum Experience",
        ):
            val = attrs.get(label)
            if val and val.lower() not in description.lower():
                extra_lines.append(f"{label}: {val}")
        if price and price.lower() not in description.lower():
            extra_lines.append(f"Salary: {price}")

        parts = [p for p in [description, "\n".join(extra_lines)] if p]
        job["description"] = "\n\n".join(parts).strip()
        return job

    # ------------------------------------------------------------------ scrape
    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        results = []
        cards = []
        seen_urls = set()
        seen_listing_keys = set()

        for page in range(1, self.max_pages + 1):
            url = f"{self.base_url}/jobs?page={page}"
            resp = self._polite_get(url)
            soup = make_soup(resp) if resp is not None else None
            page_cards = self._parse_listing(soup)
            if not page_cards:
                lgr.info("Jiji Kenya: no cards on page %d, stopping", page)
                break
            lgr.info("Jiji Kenya: page %d -> %d cards", page, len(page_cards))
            new_on_page = 0
            for card in page_cards:
                if card["url"] in seen_urls:
                    continue
                pre_key = (
                    _norm(card["title"]),
                    _norm(card["location"]),
                    _norm(card["snippet"])[:160],
                )
                if pre_key in seen_listing_keys:
                    continue
                seen_urls.add(card["url"])
                seen_listing_keys.add(pre_key)
                cards.append(card)
                new_on_page += 1
            if new_on_page == 0:
                break

        detail_count = 0
        seen_detail_keys = set()
        for card in cards:
            pre_text = " ".join([
                card["title"], card["snippet"], card["price"],
                card["location"], " ".join(card["attrs"]),
            ])
            if self.keywords and not matches_keywords(pre_text, self.keywords):
                continue

            if detail_count < self.max_details:
                job = self._fetch_detail(card)
                detail_count += 1
            else:
                job = {
                    "title": card["title"],
                    "company": "",
                    "location": card["location"],
                    "url": card["url"],
                    "date_posted": "",
                    "source": self.name,
                    "description": " ".join(p for p in [
                        card["snippet"],
                        f"Salary: {card['price']}" if card["price"] else "",
                        ", ".join(card["attrs"]),
                    ] if p),
                    "job_id": f"jiji-{card['ad_id']}" if card.get("ad_id") else job_id_from_url("jiji", card["url"]),
                }

            if self._is_non_job(job["title"], job["url"]):
                continue
            if self.days_limit and job["date_posted"] and not within_days(job["date_posted"], self.days_limit):
                continue

            final_text = " ".join([
                job["title"], job["company"], job["location"],
                job["description"], card["price"], " ".join(card["attrs"]),
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue

            if job["company"]:
                dedupe_key = (
                    _norm(job["title"]), _norm(job["company"]), _norm(job["location"]),
                )
            else:
                dedupe_key = (
                    _norm(job["title"]), _norm(job["location"]),
                    _norm(job["description"])[:180],
                )
            if dedupe_key in seen_detail_keys:
                lgr.info("Jiji Kenya: skipping duplicate advert %s", job["url"])
                continue
            seen_detail_keys.add(dedupe_key)
            results.append(job)

        self.scrape_data = results
        lgr.info(
            "Jiji Kenya: %d jobs (%d cards, %d detail fetches)",
            len(results), len(cards), detail_count,
        )
        return self.scrape_data
