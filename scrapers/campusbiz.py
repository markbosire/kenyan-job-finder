"""CampusBiz Careers scraper (WordPress WP Job Manager).

Source: https://campusbiz.co.ke/careers/ (10 latest ``li.job_listing`` cards).
Only public, query-string-free pages under ``/careers/vacancy/`` are fetched.
The careers RSS feed is used as a supplementary/fallback source, filtered to
actual vacancy URLs because it mostly contains scholarships/grants/training.
"""
import logging
import re
import time
import xml.etree.ElementTree as ET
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

_NON_JOB_TITLE_RE = re.compile(
    r"\b(scholarships?|bursar(?:y|ies)|studentships?|"
    r"call\s+for\s+proposals?|funding\s+opportunit(?:y|ies)|"
    r"grant\s+opportunit(?:y|ies)|tenders?)\b",
    re.I,
)
_NON_JOB_ROLE_RE = re.compile(
    r"\b(manager|officer|coordinator|director|assistant|specialist|intern|"
    r"trainee|engineer|developer|analyst|accountant|clerk|technician|"
    r"consultant|head|lead|supervisor|representative|executive|"
    r"administrator|secretary|driver|attendant|cashier|nurse|teacher|"
    r"lecturer|writer|designer)\b",
    re.I,
)
_GRANT_TITLE_RE = re.compile(r"\bgrants?\b", re.I)
_NON_JOB_RSS_CATEGORIES = {
    "grants",
    "scholarships",
    "training",
    "information",
    "bursaries",
    "tenders",
    "funding",
}


class CampusBiz(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://campusbiz.co.ke"
        self.name = "CampusBiz"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_pages = max(
            1,
            int(self.config.get("max_pages", 1)
                if self.config.get("max_pages") is not None else 1),
        )
        self.max_details = max(
            0,
            int(self.config.get("max_details", 30)
                if self.config.get("max_details") is not None else 30),
        )
        self.request_delay = float(self.config.get("request_delay", 0.2) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    # ------------------------------------------------------------------ helpers
    def _listing_url(self, page):
        if page <= 1:
            return f"{self.base_url}/careers/"
        return f"{self.base_url}/careers/page/{page}/"

    def _canonical_url(self, href, base=None):
        """Resolve and reject query-string/off-site URLs (robots disallows /*?)."""
        if not href:
            return ""
        href = href.strip()
        url = urljoin((base or self.base_url + "/"), href)
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return ""
        if parsed.query:
            return ""
        if parsed.netloc.lower() not in ("campusbiz.co.ke", "www.campusbiz.co.ke"):
            return ""
        return parsed._replace(fragment="").geturl()

    @staticmethod
    def _is_non_job(title, classes=None, categories=None):
        title = title or ""
        classes = classes or []
        for cls in classes:
            low = cls.lower()
            if low.startswith((
                "job_listing_category-scholarship",
                "job_listing_category-grant",
                "job_listing_category-bursar",
                "job_listing_category-tender",
                "job_listing_category-funding",
                "job_listing_type-scholarship",
                "job_listing_type-grant",
                "job_listing_type-bursar",
                "job_listing_type-tender",
                "job_listing_type-training",
            )):
                # A real role such as "Grants Manager" can carry a grants
                # category/type; keep it when the title is clearly a job role.
                if _GRANT_TITLE_RE.search(title) and _NON_JOB_ROLE_RE.search(title):
                    continue
                if "scholarship" in low or "bursar" in low:
                    return True
                if "grant" in low and not _NON_JOB_ROLE_RE.search(title):
                    return True
                if "tender" in low or "funding" in low or "training" in low:
                    return True
        cats = {str(c).strip().lower() for c in (categories or []) if str(c).strip()}
        if cats & _NON_JOB_RSS_CATEGORIES:
            return True
        if _NON_JOB_TITLE_RE.search(title):
            return True
        if _GRANT_TITLE_RE.search(title) and not _NON_JOB_ROLE_RE.search(title):
            return True
        return False

    def _job_id(self, url, classes=None):
        for cls in classes or []:
            m = re.match(r"post-(\d+)$", str(cls))
            if m:
                return f"campusbiz-{m.group(1)}"
        m = re.search(r"/vacancy/(\d+)(?:-|/)", urlparse(url).path)
        if m:
            return f"campusbiz-{m.group(1)}"
        return job_id_from_url("campusbiz", url)

    # ------------------------------------------------------------------ parsing
    def _parse_listing(self, soup):
        cards = []
        if soup is None:
            return cards
        for li in soup.select("li.job_listing"):
            link = li.select_one("a[href]")
            if not link:
                continue
            url = self._canonical_url(link.get("href"))
            if not url or "/careers/vacancy/" not in urlparse(url).path:
                continue
            classes = list(li.get("class") or [])
            h3 = li.select_one("h3") or link
            title = clean_html(h3.decode_contents()).replace("\n", " ").strip()
            if not title:
                continue
            categories = [
                c[len("job_listing_category-"):]
                for c in classes
                if c.startswith("job_listing_category-")
            ]
            if self._is_non_job(title, classes, categories):
                lgr.info("CampusBiz: skipping non-job listing %r", title)
                continue
            location_el = li.select_one(".location")
            company_el = li.select_one(".company")
            job_type_el = li.select_one(".job-type")
            cards.append({
                "title": title,
                "url": url,
                "company": company_el.get_text(" ", strip=True) if company_el else "",
                "location": location_el.get_text(" ", strip=True) if location_el else "",
                "job_type": job_type_el.get_text(" ", strip=True) if job_type_el else "",
                "categories": categories,
                "classes": classes,
                "date_posted": "",
                "description": "",
                "from_feed": False,
            })
        return cards

    def _parse_rss(self, content):
        items = []
        try:
            root = ET.fromstring(content)
        except ET.ParseError as e:
            lgr.warning("CampusBiz: RSS parse error: %s", e)
            return items
        for item in root.findall(".//item"):
            title = clean_html(item.findtext("title") or "").replace("\n", " ").strip()
            raw_link = (item.findtext("link") or "").strip()
            url = self._canonical_url(raw_link)
            if not title or not url:
                continue
            if "/careers/vacancy/" not in urlparse(url).path:
                continue
            cats = [
                c.text.strip() for c in item.findall("category")
                if c.text and c.text.strip()
            ]
            if self._is_non_job(title, [], cats):
                continue
            desc = item.findtext("description") or ""
            for child in item:
                if child.tag.endswith("encoded") and child.text:
                    desc = child.text
                    break
            items.append({
                "title": title,
                "url": url,
                "company": "",
                "location": "",
                "job_type": "",
                "categories": cats,
                "classes": [],
                "date_posted": normalize_date(item.findtext("pubDate") or ""),
                "description": clean_html(desc),
                "from_feed": True,
            })
        return items

    @staticmethod
    def _date_from_page(soup):
        if soup is None:
            return ""
        for attr in ("article:published_time", "article:modified_time"):
            meta = (
                soup.find("meta", attrs={"property": attr})
                or soup.find("meta", attrs={"name": attr})
            )
            if meta and meta.get("content"):
                d = normalize_date(meta.get("content"))
                if d:
                    return d
        for time_el in soup.select("time[datetime]"):
            d = normalize_date(time_el.get("datetime"))
            if d:
                return d
        return ""

    def _fetch_detail(self, card):
        job = {
            "title": card["title"],
            "company": card.get("company", ""),
            "location": card.get("location", ""),
            "url": card["url"],
            "date_posted": card.get("date_posted", ""),
            "source": self.name,
            "description": card.get("description", ""),
            "job_id": self._job_id(card["url"], card.get("classes")),
        }
        resp = http_get(card["url"], session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            if not job["description"]:
                job["description"] = card.get("job_type", "")
            return job

        soup = make_soup(resp)
        ld = extract_jobposting_ld(soup)
        if ld:
            title = clean_html(str(ld.get("title") or "")).replace("\n", " ").strip()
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

        # Fallbacks for pages where WP Job Manager JSON-LD is partial/missing.
        if not job["date_posted"]:
            job["date_posted"] = self._date_from_page(soup)
        if not job["title"]:
            h1 = soup.select_one("h1")
            if h1:
                job["title"] = h1.get_text(" ", strip=True)
        if not job["description"]:
            desc_el = (
                soup.select_one(".job_description")
                or soup.select_one(".single_job_listing")
                or soup.select_one(".entry-content")
            )
            if desc_el:
                job["description"] = clean_html(desc_el.decode_contents())
        if not job["description"]:
            job["description"] = card.get("job_type", "")
        return job

    # ------------------------------------------------------------------ scrape
    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        cards_by_url = {}
        order = []
        seen_urls = set()

        # Primary: server-rendered WP Job Manager listing cards.
        for page in range(1, self.max_pages + 1):
            url = self._listing_url(page)
            resp = http_get(url, session=self.session, logger=lgr)
            if self.request_delay:
                time.sleep(self.request_delay)
            soup = make_soup(resp) if resp is not None else None
            page_cards = self._parse_listing(soup)
            if not page_cards:
                lgr.info("CampusBiz: no job cards on listing page %d, stopping", page)
                break
            new_on_page = 0
            for card in page_cards:
                if card["url"] in seen_urls:
                    continue
                seen_urls.add(card["url"])
                new_on_page += 1
                cards_by_url[card["url"]] = card
                order.append(card["url"])
            lgr.info("CampusBiz: listing page %d -> %d new job cards", page, new_on_page)
            if new_on_page == 0:
                break

        # Supplementary: careers RSS (mostly grants/scholarships, only vacancy
        # URLs are kept). Also supplies pubDate if a detail page lacks metadata.
        rss_url = f"{self.base_url}/careers/feed/"
        rss_resp = http_get(rss_url, session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if rss_resp is not None:
            rss_items = self._parse_rss(rss_resp.content)
            lgr.info("CampusBiz: RSS -> %d vacancy items", len(rss_items))
            for item in rss_items:
                if item["url"] in cards_by_url:
                    existing = cards_by_url[item["url"]]
                    if not existing.get("date_posted") and item.get("date_posted"):
                        existing["date_posted"] = item["date_posted"]
                    if not existing.get("description") and item.get("description"):
                        existing["description"] = item["description"]
                    continue
                if item["url"] in seen_urls:
                    continue
                seen_urls.add(item["url"])
                cards_by_url[item["url"]] = item
                order.append(item["url"])
        else:
            lgr.warning("CampusBiz: RSS unavailable; using listing cards only")

        results = []
        detail_count = 0
        for url in order:
            card = cards_by_url[url]
            card_text = " ".join([
                card["title"],
                card.get("company", ""),
                card.get("location", ""),
                card.get("job_type", ""),
                card.get("description", ""),
                " ".join(card.get("categories") or []),
            ])
            if self.keywords and not matches_keywords(card_text, self.keywords):
                continue
            if detail_count < self.max_details:
                job = self._fetch_detail(card)
                detail_count += 1
            else:
                job = {
                    "title": card["title"],
                    "company": card.get("company", ""),
                    "location": card.get("location", ""),
                    "url": card["url"],
                    "date_posted": card.get("date_posted", ""),
                    "source": self.name,
                    "description": card.get("description", "") or card.get("job_type", ""),
                    "job_id": self._job_id(card["url"], card.get("classes")),
                }
            if self._is_non_job(job["title"], card.get("classes"), card.get("categories")):
                continue
            if self.days_limit and job["date_posted"] and not within_days(
                job["date_posted"], self.days_limit
            ):
                continue
            final_text = " ".join([
                job["title"],
                job.get("company", ""),
                job.get("location", ""),
                job.get("description", ""),
                card.get("job_type", ""),
                " ".join(card.get("categories") or []),
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue
            results.append(job)

        self.scrape_data = results
        lgr.info(
            "CampusBiz: %d jobs (%d cards, %d detail fetches)",
            len(results), len(order), detail_count,
        )
        return self.scrape_data
