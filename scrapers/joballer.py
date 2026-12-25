"""Joballer scraper (public listing HTML + sitemap.xml + detail JSON-LD).

Robots for joballer.com allow normal HTML pages and sitemaps, but disallow
``/api/`` and ``*.json$``.  This scraper only fetches ``/jobs``,
``/it-technology-jobs``, ``/sitemap.xml`` and job detail HTML pages; it never
calls the JSON/API endpoints.

Query-string pagination (``/jobs?page=2``) does not advance on Joballer, so
detail URLs are enumerated from the sitemap (191 job URLs at the time of
writing) and merged with the first listing pages, which provide title,
company, location and creation date without extra detail requests.
"""
import logging
import time
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse

import requests

from .base import ScraperBase
from .workke import (
    clean_html,
    extract_jobposting_ld,
    http_get,
    location_from_jsonld,
    make_soup,
    matches_keywords,
    normalize_date,
    org_from_jsonld,
    within_days,
)

lgr = logging.getLogger()

LISTING_URLS = (
    "https://joballer.com/jobs",
    "https://joballer.com/it-technology-jobs",
)
SITEMAP_URL = "https://joballer.com/sitemap.xml"


class Joballer(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://joballer.com"
        self.name = "Joballer"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        # ``max_pages`` / ``max_items`` / ``max_details`` all cap the number of
        # detail fetches (default 30).  Listing pagination is intentionally not
        # used because ?page=2 returns page 1 again.
        limit = None
        for key in ("max_details", "max_items", "max_pages"):
            if self.config.get(key) is not None:
                limit = self.config.get(key)
                break
        if limit is None:
            limit = 30
        self.max_details = max(0, int(limit))
        self.pages = max(1, int(self.config.get("pages", 2) or 2))
        self.request_delay = float(self.config.get("request_delay", 0.35) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    # ------------------------------------------------------------------ guards
    @staticmethod
    def _is_allowed_url(url):
        """Honor the site's robots.txt path restrictions."""
        try:
            path = urlparse(url).path or "/"
        except ValueError:
            return False
        low = path.lower()
        if low.startswith("/api/"):
            return False
        if low.endswith(".json"):
            return False
        if low.startswith(("/admin/", "/private/", "/login", "/post-job")):
            return False
        if low.startswith("/search"):
            return False
        return True

    def _is_job_url(self, url):
        """Job detail URLs are /<company-slug>-vacancies/<job-slug>."""
        if not self._is_allowed_url(url):
            return False
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        if parsed.netloc and parsed.netloc.lower() not in ("joballer.com", "www.joballer.com"):
            return False
        segments = [p for p in parsed.path.split("/") if p]
        return len(segments) == 2

    # --------------------------------------------------------------- extraction
    def _fetch_sitemap(self):
        """Return {detail_url: lastmod_date} from sitemap.xml (and indexes)."""
        result = {}
        seen_sitemaps = set()
        pending = [SITEMAP_URL]
        while pending and len(seen_sitemaps) < 5:
            sm_url = pending.pop(0)
            if sm_url in seen_sitemaps:
                continue
            seen_sitemaps.add(sm_url)
            if not self._is_allowed_url(sm_url):
                continue
            resp = http_get(sm_url, session=self.session, logger=lgr)
            if self.request_delay:
                time.sleep(self.request_delay)
            if resp is None:
                continue
            try:
                root = ET.fromstring(resp.content)
            except ET.ParseError as e:
                lgr.warning("Joballer: sitemap parse error %s: %s", sm_url, e)
                continue

            root_tag = root.tag.rsplit("}", 1)[-1].lower()
            if root_tag == "sitemapindex":
                for sm in root.iter():
                    if sm.tag.rsplit("}", 1)[-1].lower() != "sitemap":
                        continue
                    loc = ""
                    for child in sm:
                        if child.tag.rsplit("}", 1)[-1].lower() == "loc" and child.text:
                            loc = child.text.strip()
                            break
                    if loc and self._is_allowed_url(loc):
                        pending.append(urljoin(self.base_url + "/", loc))
                continue

            for url_el in root.iter():
                if url_el.tag.rsplit("}", 1)[-1].lower() != "url":
                    continue
                loc = ""
                lastmod = ""
                for child in url_el:
                    tag = child.tag.rsplit("}", 1)[-1].lower()
                    if tag == "loc" and child.text:
                        loc = child.text.strip()
                    elif tag == "lastmod" and child.text:
                        lastmod = child.text.strip()
                if not loc:
                    continue
                loc = urljoin(self.base_url + "/", loc)
                if self._is_job_url(loc):
                    result[loc] = normalize_date(lastmod)
        lgr.info("Joballer: sitemap -> %d job URLs", len(result))
        return result

    @staticmethod
    def _title_from_url(url):
        path = urlparse(url).path.rstrip("/")
        slug = path.rsplit("/", 1)[-1] if path else ""
        return slug.replace("-", " ").strip().title()

    @staticmethod
    def _company_from_url(url):
        path = urlparse(url).path.strip("/")
        company_slug = path.split("/", 1)[0] if path else ""
        if company_slug.endswith("-vacancies"):
            company_slug = company_slug[: -len("-vacancies")]
        return company_slug.replace("-", " ").strip().title()

    def _parse_listing(self, soup):
        cards = []
        if soup is None:
            return cards
        for row in soup.select(".jb-row"):
            link = row.select_one(".jb-row-title")
            if link is None or not link.get("href"):
                continue
            href = link["href"].strip()
            url = urljoin(self.base_url + "/", href)
            if not self._is_job_url(url):
                continue
            title = link.get_text(" ", strip=True)
            if not title:
                continue
            company = (row.get("data-company") or "").strip()
            if not company:
                company_el = row.select_one(".jb-row-raise[href]")
                if company_el:
                    company = company_el.get_text(" ", strip=True)
            loc_el = row.select_one("[data-loc]")
            location = ""
            if loc_el:
                location = (loc_el.get("data-loc") or loc_el.get_text(" ", strip=True) or "").strip()
            date_posted = normalize_date(row.get("data-created"))
            if not date_posted:
                time_el = row.select_one("time")
                if time_el:
                    date_posted = normalize_date(time_el.get("datetime") or time_el.get_text(" ", strip=True))
            job_id = (row.get("data-job-id") or "").strip()
            cards.append({
                "url": url,
                "title": title,
                "company": company,
                "location": location,
                "date_posted": date_posted,
                "job_id": job_id,
                "from_listing": True,
            })
        return cards

    def _collect_candidates(self):
        """Merge sitemap URLs with listing cards keyed by canonical URL."""
        sitemap = self._fetch_sitemap()
        candidates = {}

        def ensure(url):
            if url not in candidates:
                candidates[url] = {
                    "url": url,
                    "title": self._title_from_url(url),
                    "company": self._company_from_url(url),
                    "location": "",
                    "date_posted": sitemap.get(url, ""),
                    "job_id": "",
                    "from_listing": False,
                }
            return candidates[url]

        for url, lastmod in sitemap.items():
            entry = ensure(url)
            if lastmod:
                entry["date_posted"] = lastmod

        for index, listing_url in enumerate(LISTING_URLS[: self.pages]):
            if not self._is_allowed_url(listing_url):
                continue
            resp = http_get(listing_url, session=self.session, logger=lgr)
            if self.request_delay:
                time.sleep(self.request_delay)
            if resp is None:
                lgr.info("Joballer: listing unavailable %s", listing_url)
                continue
            soup = make_soup(resp)
            cards = self._parse_listing(soup)
            lgr.info("Joballer: %s -> %d cards", listing_url, len(cards))
            for card in cards:
                entry = ensure(card["url"])
                entry.update({
                    "title": card["title"] or entry["title"],
                    "company": card["company"] or entry["company"],
                    "location": card["location"] or entry["location"],
                    "date_posted": card["date_posted"] or entry["date_posted"],
                    "job_id": card["job_id"] or entry["job_id"],
                    "from_listing": True,
                })
        return candidates

    def _fetch_detail(self, candidate):
        job = {
            "title": candidate["title"],
            "company": candidate["company"],
            "location": candidate["location"],
            "url": candidate["url"],
            "date_posted": candidate["date_posted"],
            "source": self.name,
            "description": "",
            "job_id": candidate.get("job_id") or "",
        }
        if not job["job_id"]:
            job["job_id"] = self._fallback_job_id(candidate["url"])

        if not self._is_allowed_url(candidate["url"]):
            return job
        resp = http_get(candidate["url"], session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            job["description"] = self._fallback_description(candidate)
            return job
        final_url = getattr(resp, "url", "") or candidate["url"]
        if not self._is_job_url(final_url):
            # Stale sitemap entries can redirect to the employer profile page.
            lgr.info("Joballer: %s redirected to non-job page %s; skipping",
                     candidate["url"], final_url)
            return None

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
            if not loc and str(ld.get("jobLocationType") or "").upper() == "TELECOMMUTE":
                loc = "Remote"
            if loc:
                job["location"] = loc
            date_posted = normalize_date(ld.get("datePosted"))
            if date_posted:
                job["date_posted"] = date_posted
            desc = clean_html(ld.get("description"))
            if desc:
                job["description"] = desc
            if not candidate.get("job_id"):
                ident = ld.get("identifier")
                ident_val = ""
                if isinstance(ident, dict):
                    ident_val = str(ident.get("value") or "").strip()
                elif isinstance(ident, str):
                    ident_val = ident.strip()
                if ident_val:
                    job["job_id"] = ident_val

        if not job["description"] and soup is not None:
            meta = soup.select_one('meta[name="description"]')
            if meta and meta.get("content"):
                job["description"] = clean_html(meta.get("content"))
        if not job["description"]:
            job["description"] = self._fallback_description(candidate)
        return job

    @staticmethod
    def _fallback_job_id(url):
        path = urlparse(url).path.rstrip("/")
        slug = path.rsplit("/", 1)[-1] if path else ""
        return f"joballer-{slug}" if slug else ""

    @staticmethod
    def _fallback_description(candidate):
        parts = [candidate.get("company", ""), candidate.get("location", "")]
        return " - ".join(p for p in parts if p).strip()

    # ------------------------------------------------------------------- scrape
    def scrape(self):
        lgr.info("Scraping %s", self.name)
        candidates = self._collect_candidates()
        if not candidates:
            lgr.info("Joballer: no candidates found")
            self.scrape_data = []
            return self.scrape_data

        # Prefer fresh candidates and listing cards with metadata.
        ordered = sorted(
            candidates.values(),
            key=lambda c: (c.get("date_posted") or "", c.get("from_listing", False)),
            reverse=True,
        )

        results = []
        detail_count = 0
        for candidate in ordered:
            if self.days_limit and candidate.get("date_posted") and not within_days(
                candidate["date_posted"], self.days_limit, include_empty=False
            ):
                continue
            pre_text = " ".join([
                candidate.get("title", ""),
                candidate.get("company", ""),
                candidate.get("location", ""),
                candidate.get("url", "").replace("-", " "),
            ])
            if self.keywords and not matches_keywords(pre_text, self.keywords):
                continue
            if detail_count >= self.max_details:
                # Detail fetch cap reached: do not emit unverified stubs for
                # candidates whose description/date we could not inspect.
                break
            job = self._fetch_detail(candidate)
            detail_count += 1
            if job is None:
                continue
            if self.days_limit and job.get("date_posted") and not within_days(
                job["date_posted"], self.days_limit, include_empty=False
            ):
                continue
            final_text = " ".join([
                job.get("title", ""),
                job.get("company", ""),
                job.get("location", ""),
                job.get("description", ""),
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue
            results.append(job)

        self.scrape_data = results
        lgr.info(
            "Joballer: %d jobs (%d candidates, %d detail fetches)",
            len(results), len(candidates), detail_count,
        )
        return self.scrape_data
