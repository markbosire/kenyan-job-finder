"""ngos.ke scraper: Kenya NGO RSS feed first, then HTML listing pages + JSON-LD detail."""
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
    strip_non_ascii_symbols,
    within_days,
)

lgr = logging.getLogger()


class NgosKe(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://ngos.ke"
        self.name = "ngos.ke"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_pages = max(0, int(self.config.get("max_pages", 2) if self.config.get("max_pages") is not None else 2))
        self.max_details = max(0, int(self.config.get("max_details", 30) or 30))
        self.request_delay = float(self.config.get("request_delay", 0.2) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    def _parse_rss(self, content):
        items = []
        try:
            root = ET.fromstring(content)
        except ET.ParseError as e:
            lgr.warning("ngos.ke: RSS parse error: %s", e)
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
        for card in soup.select("article.ngosj-card"):
            link = card.select_one("h3 a")
            if not link or not link.get("href"):
                continue
            url = urljoin(self.base_url + "/", link["href"].strip())
            title = link.get_text(" ", strip=True)
            if not title:
                continue
            org_el = card.select_one(".org")
            company = org_el.get_text(" ", strip=True) if org_el else ""
            spans = card.select(".ngosj-meta span")
            location = ""
            posted_text = ""
            tags = []
            for span in spans:
                classes = span.get("class") or []
                text = strip_non_ascii_symbols(span.get_text(" ", strip=True))
                if "ngosj-tag" in classes:
                    if text:
                        tags.append(text)
                    continue
                if not text:
                    continue
                low = text.lower()
                if "posted" in low:
                    posted_text = text
                    continue
                if "closes" in low or "deadline" in low:
                    continue
                if "ok" in classes:
                    continue
                if not location:
                    location = text
            cards.append({
                "title": title,
                "url": url,
                "date_posted": normalize_date(posted_text),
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
            "job_id": job_id_from_url("ngoske", base["url"]),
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
                    "job_id": job_id_from_url("ngoske", base["url"]),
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
        rss_url = f"{self.base_url}/jobs/country/kenya/feed/"
        rss_resp = http_get(rss_url, session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if rss_resp is not None:
            rss_items = self._parse_rss(rss_resp.content)
            lgr.info("ngos.ke: RSS -> %d items", len(rss_items))
            for item in rss_items:
                if item["url"] in seen_urls:
                    continue
                seen_urls.add(item["url"])
                process(item)
        else:
            lgr.warning("ngos.ke: RSS unavailable; using HTML pages")

        # HTML pages (20/page)
        for page in range(1, self.max_pages + 1):
            if page <= 1:
                url = f"{self.base_url}/jobs/country/kenya/"
            else:
                url = f"{self.base_url}/jobs/country/kenya/page/{page}/"
            resp = http_get(url, session=self.session, logger=lgr)
            if self.request_delay:
                time.sleep(self.request_delay)
            soup = make_soup(resp) if resp is not None else None
            cards = self._parse_html(soup)
            if not cards:
                lgr.info("ngos.ke: no cards on HTML page %d, stopping", page)
                break
            lgr.info("ngos.ke: HTML page %d -> %d cards", page, len(cards))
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
        lgr.info("ngos.ke: %d jobs (%d detail fetches)", len(results), detail_count)
        return self.scrape_data
