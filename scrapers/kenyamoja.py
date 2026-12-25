"""KenyaMoja Jobs scraper (public listing HTML + detail JSON-LD)."""
import logging
import time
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


class KenyaMoja(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://www.kenyamoja.com"
        self.name = "KenyaMoja"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_pages = max(1, int(self.config.get("max_pages", 3) or 3))
        self.max_details = max(0, int(self.config.get("max_details", 40) or 40))
        self.request_delay = float(self.config.get("request_delay", 0.2) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    def _parse_listing(self, soup):
        cards = []
        if soup is None:
            return cards
        for row in soup.select("li.JRTGda_row"):
            link = row.select_one(".JRTGda_title a.JRTGda_link") or row.select_one(".JRTGda_title a")
            if not link or not link.get("href"):
                continue
            href = link["href"].strip()
            url = urljoin(self.base_url + "/", href)
            title = link.get_text(" ", strip=True)
            if not title:
                continue
            employer_el = row.select_one(".JRTGda_employer a") or row.select_one(".JRTGda_employer")
            company = employer_el.get_text(" ", strip=True) if employer_el else ""
            facts_el = row.select_one(".JRTGda_facts")
            facts = facts_el.get_text(" ", strip=True) if facts_el else ""
            salary_el = row.select_one(".JRTGda_salary")
            salary = salary_el.get_text(" ", strip=True) if salary_el else ""
            posted_el = row.select_one(".JRTGda_posted")
            posted_text = posted_el.get_text(" ", strip=True) if posted_el else ""
            if not posted_text and row.select_one(".JRTGda_dates"):
                posted_text = row.select_one(".JRTGda_dates").get_text(" ", strip=True)
            location = facts.split(",", 1)[0].strip() if facts else ""
            cards.append({
                "url": url,
                "title": title,
                "company": company,
                "location": location,
                "facts": facts,
                "salary": salary,
                "posted_text": posted_text,
                "listing_date": normalize_date(posted_text),
            })
        return cards

    @staticmethod
    def _format_salary(base_salary):
        if not isinstance(base_salary, dict):
            return ""
        currency = base_salary.get("currency") or ""
        val = base_salary.get("value")
        if isinstance(val, dict):
            min_v = val.get("minValue")
            max_v = val.get("maxValue")
            unit = val.get("unitText") or ""
            if min_v and max_v and min_v != max_v:
                amount = f"{min_v} - {max_v}"
            elif min_v or max_v or val.get("value"):
                amount = str(min_v or max_v or val.get("value"))
            else:
                amount = ""
            if amount:
                return f"Salary: {currency} {amount} {unit}".strip()
        if isinstance(val, (int, float, str)) and str(val).strip():
            return f"Salary: {currency} {val}".strip()
        return ""

    def _fetch_detail(self, card):
        job = {
            "title": card["title"],
            "company": card["company"],
            "location": card["location"],
            "url": card["url"],
            "date_posted": card["listing_date"],
            "source": self.name,
            "description": "",
            "job_id": job_id_from_url("kenyamoja", card["url"]),
        }
        resp = http_get(card["url"], session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            job["description"] = " ".join(p for p in [card["facts"], card["salary"], card["posted_text"]] if p)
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
            job["description"] = clean_html(ld.get("description"))
            salary_text = self._format_salary(ld.get("baseSalary"))
            if salary_text and salary_text.lower() not in job["description"].lower():
                job["description"] = (job["description"] + "\n\n" + salary_text).strip()
        if not job["description"]:
            job["description"] = " ".join(p for p in [card["facts"], card["salary"], card["posted_text"]] if p)
        return job

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        results = []
        seen_urls = set()
        cards = []
        for page in range(1, self.max_pages + 1):
            url = f"{self.base_url}/jobs?page={page}"
            resp = http_get(url, session=self.session, logger=lgr)
            if self.request_delay:
                time.sleep(self.request_delay)
            soup = make_soup(resp) if resp is not None else None
            page_cards = self._parse_listing(soup)
            if not page_cards:
                lgr.info("KenyaMoja: no rows on page %d, stopping", page)
                break
            lgr.info("KenyaMoja: page %d -> %d rows", page, len(page_cards))
            new_on_page = 0
            for card in page_cards:
                if card["url"] in seen_urls:
                    continue
                seen_urls.add(card["url"])
                cards.append(card)
                new_on_page += 1
            if new_on_page == 0:
                break

        detail_count = 0
        for card in cards:
            pre_text = " ".join([
                card["title"], card["company"], card["facts"],
                card["salary"], card["posted_text"],
            ])
            if self.keywords and not matches_keywords(pre_text, self.keywords):
                continue
            if self.days_limit and card["listing_date"] and not within_days(card["listing_date"], self.days_limit):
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
                    "description": " ".join(p for p in [card["facts"], card["salary"]] if p),
                    "job_id": job_id_from_url("kenyamoja", card["url"]),
                }
            if self.days_limit and job["date_posted"] and not within_days(job["date_posted"], self.days_limit):
                continue
            final_text = " ".join([
                job["title"], job["company"], job["location"],
                card["facts"], card["salary"], job["description"],
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue
            results.append(job)

        self.scrape_data = results
        lgr.info("KenyaMoja: %d jobs (%d rows, %d detail fetches)",
                 len(results), len(cards), detail_count)
        return self.scrape_data
