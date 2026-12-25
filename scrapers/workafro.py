"""WorkAfro scraper (public server-rendered listing + detail JSON-LD).

WorkAfro mirrors work.ke's job-tile/slug layout; it uses ``a.jrow`` tiles
(including occasional direct ATS links) and paginated listing pages under
``/remote-jobs-in-kenya/page/N/``. Only public HTML is fetched.
"""
import logging
import time
from urllib.parse import urljoin, urlparse

import requests

from .base import ScraperBase
from .workke import (
    clean_html,
    extract_jobposting_ld,
    http_get,
    job_id_from_url,
    location_from_jsonld,
    make_soup,
    matches_keywords,
    normalize_date,
    org_from_jsonld,
    within_days,
)

lgr = logging.getLogger()


class WorkAfro(ScraperBase):
    """WorkAfro: Kenya remote-jobs listing with JSON-LD JobPosting details."""

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://workafro.com"
        self.name = "WorkAfro"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_pages = max(1, int(self.config.get("max_pages", 5) or 5))
        self.max_details = max(0, int(self.config.get("max_details", 40) or 40))
        self.request_delay = float(self.config.get("request_delay", 0.2) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    def _page_url(self, page):
        if page <= 1:
            return f"{self.base_url}/remote-jobs-in-kenya/"
        return f"{self.base_url}/remote-jobs-in-kenya/page/{page}/"

    @staticmethod
    def _is_internal_job(url):
        parsed = urlparse(url)
        host = (parsed.netloc or "").lower()
        return (host == "workafro.com" or host.endswith(".workafro.com")) \
            and "/jobs/" in parsed.path \
            and not parsed.path.startswith("/post-a-job")

    def _parse_tiles(self, soup):
        cards = []
        if soup is None:
            return cards
        for tile in soup.select("a.jrow, a.job-tile"):
            href = (tile.get("href") or "").strip()
            if not href:
                continue
            url = urljoin(self.base_url + "/", href)
            parsed = urlparse(url)
            if not parsed.scheme.startswith("http"):
                continue
            internal = self._is_internal_job(url)
            if not internal:
                # Keep direct ATS tiles shown on the Kenya listing, but ignore
                # unrelated in-site links that are not job detail pages.
                if parsed.netloc.lower().endswith("workafro.com"):
                    continue
            h3 = tile.find("h3")
            title_el = tile.select_one(".jt") or h3
            if title_el is not None:
                title = (title_el.get("title") or title_el.get_text(" ", strip=True) or "").strip()
            else:
                title = ""
            if not title:
                continue
            company_el = tile.select_one(".jc-co")
            company = company_el.get_text(" ", strip=True) if company_el else ""
            tags = [t.get_text(" ", strip=True) for t in tile.select(".jtags .tag")]
            if not tags:
                tags = [t.get_text(" ", strip=True) for t in tile.select(".job-tile-tags span")]
            tags = [t for t in tags if t]
            location = tags[0].replace(" · ", ", ").strip() if tags else ""
            date_el = tile.select_one(".jdate") or tile.select_one(".job-tile-deadline")
            date_text = date_el.get_text(" ", strip=True) if date_el else ""
            cards.append({
                "url": url,
                "title": title,
                "company": company,
                "location": location,
                "tags": tags,
                "date_text": date_text,
                "listing_date": normalize_date(date_text),
                "internal": internal,
            })
        return cards

    def _fallback_description(self, card):
        return " ".join(card["tags"]).strip()

    def _fetch_detail(self, card):
        job = {
            "title": card["title"],
            "company": card["company"],
            "location": card["location"],
            "url": card["url"],
            "date_posted": card["listing_date"],
            "source": self.name,
            "description": "",
            "job_id": job_id_from_url("workafro", card["url"]),
        }
        if not card["internal"]:
            job["description"] = self._fallback_description(card)
            return job
        resp = http_get(card["url"], session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            job["description"] = self._fallback_description(card)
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
            if loc:
                job["location"] = loc
            elif not job["location"] and str(ld.get("jobLocationType") or "").upper() == "TELECOMMUTE":
                job["location"] = "Remote"
            date_posted = normalize_date(ld.get("datePosted"))
            if date_posted:
                job["date_posted"] = date_posted
            desc = clean_html(ld.get("description"))
            if desc:
                job["description"] = desc
        if not job["date_posted"]:
            time_el = soup.select_one("time[datetime]")
            if time_el:
                job["date_posted"] = normalize_date(time_el.get("datetime"))
        if not job["description"]:
            desc_el = soup.select_one(".role-description")
            if desc_el:
                job["description"] = clean_html(str(desc_el))
        if not job["description"]:
            job["description"] = self._fallback_description(card)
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
            if not page_cards:
                lgr.info("WorkAfro: no tiles on page %d, stopping", page)
                break
            new_on_page = 0
            for card in page_cards:
                if card["url"] in seen_urls:
                    continue
                seen_urls.add(card["url"])
                cards.append(card)
                new_on_page += 1
            lgr.info("WorkAfro: page %d -> %d tiles (%d new)", page, len(page_cards), new_on_page)
            if new_on_page == 0:
                break

        detail_count = 0
        for card in cards:
            pre_text = " ".join([
                card["title"], card["company"], card["location"],
                " ".join(card["tags"]),
            ])
            if self.keywords and not matches_keywords(pre_text, self.keywords):
                continue
            if self.days_limit and card["listing_date"] \
                    and not within_days(card["listing_date"], self.days_limit):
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
                    "date_posted": card["listing_date"],
                    "source": self.name,
                    "description": self._fallback_description(card),
                    "job_id": job_id_from_url("workafro", card["url"]),
                }
            if self.days_limit and job["date_posted"] \
                    and not within_days(job["date_posted"], self.days_limit):
                continue
            final_text = " ".join([
                job["title"], job["company"], job["location"],
                job["description"], " ".join(card["tags"]),
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue
            results.append(job)

        self.scrape_data = results
        lgr.info("WorkAfro: %d jobs (%d tiles, %d detail fetches)",
                 len(results), len(cards), detail_count)
        return self.scrape_data
