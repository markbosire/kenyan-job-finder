"""ingoJobs.com scraper: Kenya RSS feed first, then HTML pagination + JSON-LD detail."""
import logging
import time
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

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


class IngoJobs(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://ingojobs.com"
        self.name = "IngoJobs"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_pages = max(0, int(self.config.get("max_pages", 3) if self.config.get("max_pages") is not None else 3))
        self.max_details = max(0, int(self.config.get("max_details", 30) or 30))
        self.request_delay = float(self.config.get("request_delay", 0.2) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    def _parse_rss(self, content):
        items = []
        try:
            root = ET.fromstring(content)
        except ET.ParseError as e:
            lgr.warning("IngoJobs: RSS parse error: %s", e)
            return items
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            if not title or not link:
                continue
            link = urljoin(self.base_url + "/", link)
            pub = item.findtext("pubDate") or ""
            desc = item.findtext("description") or ""
            content_el = item.findtext("{*}encoded")
            if content_el is None:
                for child in item:
                    if child.tag.endswith("encoded") and child.text:
                        content_el = child.text
                        break
            cats = [c.text.strip() for c in item.findall("category") if c.text and c.text.strip()]
            items.append({
                "title": title,
                "url": link,
                "date_posted": normalize_date(pub),
                "description": clean_html(content_el or desc),
                "company": "",
                "location": "",
                "tags": cats,
                "from_feed": True,
            })
        return items

    def _parse_html(self, soup):
        cards = []
        if soup is None:
            return cards
        for card in soup.select(".ijw-job"):
            link = card.select_one(".ijw-job-title h3 a") or card.select_one(".ijw-job-title a") or card.select_one("h3 a")
            if not link or not link.get("href"):
                continue
            url = urljoin(self.base_url + "/", link["href"].strip())
            title = link.get_text(" ", strip=True)
            if not title:
                continue
            employer_el = card.select_one(".ijw-employer")
            company = employer_el.get_text(" ", strip=True) if employer_el else ""
            loc_el = card.select_one(".ijw-job-title p")
            location = loc_el.get_text(" ", strip=True) if loc_el else ""
            times = card.select(".ijw-job-dates time")
            date_posted = ""
            if times:
                first = times[0]
                date_posted = normalize_date(first.get("datetime") or first.get_text(" ", strip=True))
            tags = [t.get_text(" ", strip=True) for t in card.select(".ijw-job-dates .ijw-job-type, .ijw-job-tags .tag") if t.get_text(" ", strip=True)]
            cards.append({
                "title": title,
                "url": url,
                "date_posted": date_posted,
                "description": "",
                "company": company,
                "location": location,
                "tags": tags,
                "from_feed": False,
            })
        return cards

    def _fetch_detail(self, base):
        job = dict(base)
        job.update({
            "source": self.name,
            "job_id": job_id_from_url("ingojobs", base["url"]),
        })
        job.setdefault("description", "")
        job.setdefault("company", "")
        job.setdefault("location", "")
        resp = http_get(base["url"], session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            if not job["description"]:
                job["description"] = " ".join(base.get("tags") or [])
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
            date_posted = normalize_date(ld.get("datePosted"))
            if date_posted:
                job["date_posted"] = date_posted
            desc = clean_html(ld.get("description"))
            if desc:
                job["description"] = desc
        if not job["description"]:
            job["description"] = " ".join(base.get("tags") or [])
        return job

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        results = []
        seen_urls = set()
        detail_count = 0

        def process(base):
            nonlocal detail_count
            pre_text = " ".join([
                base["title"], base.get("company", ""), base.get("location", ""),
                base.get("description", ""), " ".join(base.get("tags") or []),
            ])
            if self.keywords and not matches_keywords(pre_text, self.keywords):
                return
            if self.days_limit and base.get("date_posted") and not within_days(base["date_posted"], self.days_limit):
                return
            if detail_count < self.max_details:
                job = self._fetch_detail(base)
                detail_count += 1
            else:
                job = dict(base)
                job.update({
                    "source": self.name,
                    "job_id": job_id_from_url("ingojobs", base["url"]),
                })
                if not job.get("description"):
                    job["description"] = " ".join(base.get("tags") or [])
            if self.days_limit and job.get("date_posted") and not within_days(job["date_posted"], self.days_limit):
                return
            final_text = " ".join([
                job["title"], job.get("company", ""), job.get("location", ""),
                job.get("description", ""), " ".join(base.get("tags") or []),
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                return
            results.append(job)

        # RSS first (10 latest Kenya jobs)
        rss_url = f"{self.base_url}/country/kenya/feed/"
        rss_resp = http_get(rss_url, session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if rss_resp is not None:
            rss_items = self._parse_rss(rss_resp.content)
            lgr.info("IngoJobs: RSS -> %d items", len(rss_items))
            for item in rss_items:
                if item["url"] in seen_urls:
                    continue
                seen_urls.add(item["url"])
                process(item)
        else:
            lgr.warning("IngoJobs: RSS unavailable; using HTML pages")

        # HTML pages (?job_page=N, 20/page)
        for page in range(1, self.max_pages + 1):
            url = f"{self.base_url}/country/kenya?job_page={page}"
            resp = http_get(url, session=self.session, logger=lgr)
            if self.request_delay:
                time.sleep(self.request_delay)
            soup = make_soup(resp) if resp is not None else None
            cards = self._parse_html(soup)
            if not cards:
                lgr.info("IngoJobs: no cards on HTML page %d, stopping", page)
                break
            lgr.info("IngoJobs: HTML page %d -> %d cards", page, len(cards))
            new_on_page = 0
            for card in cards:
                if card["url"] in seen_urls:
                    continue
                seen_urls.add(card["url"])
                new_on_page += 1
                process(card)
            if new_on_page == 0:
                break

        self.scrape_data = results
        lgr.info("IngoJobs: %d jobs (%d detail fetches)", len(results), detail_count)
        return self.scrape_data
