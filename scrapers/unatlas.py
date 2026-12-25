"""UNAtlas (unatlas.org) scraper — UN / NGO jobs in Kenya.

Public server-rendered listing (20 rows/page) with optional JobPosting JSON-LD
on the detail pages. Only public pages are fetched; robots.txt is checked and
crawling is throttled. Reuses the shared HTTP/parsing helpers from workke.py.
"""
import logging
import re
import time
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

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

# Fallback agency names shared inside the .compactJobOrgCell / /job/<org>/<id>.
SLUG_ORG_NAMES = {
    "un_secretariat": "UN Secretariat",
    "wfp": "WFP",
    "unicef": "UNICEF",
    "undp": "UNDP",
    "unops": "UNOPS",
    "unfpa": "UNFPA",
    "iom": "IOM",
    "unhcr": "UNHCR",
    "who": "WHO",
    "fao": "FAO",
    "ifad": "IFAD",
    "unep": "UNEP",
    "unhabitat": "UN-Habitat",
    "ilo": "ILO",
    "unesco": "UNESCO",
    "unwomen": "UN Women",
    "unido": "UNIDO",
    "itu": "ITU",
    "icao": "ICAO",
    "imo": "IMO",
    "wipo": "WIPO",
    "unrwa": "UNRWA",
    "unitar": "UNITAR",
    "unv": "UNV",
    "ohchr": "OHCHR",
    "unocha": "OCHA",
    "unaids": "UNAIDS",
    "uneca": "UNECA",
    "worldbank": "World Bank",
}


def _clean_location(text):
    """Normalise 'Nairobi, Kenya, Kenya' / '., Kenya' style listing values."""
    if not text:
        return ""
    raw = str(text).strip()
    parts = []
    for p in re.split(r"\s*,\s*", raw):
        p = p.strip()
        if not p or p == ".":
            continue
        if p.casefold() in ("kenya", "ke") and "kenya" in [x.casefold() for x in parts]:
            continue
        if p.casefold() == "ke":
            p = "Kenya"
        if p.casefold() in [x.casefold() for x in parts]:
            continue
        parts.append(p)
    return ", ".join(parts)


def _company_name(strong, small, slug):
    strong = (strong or "").strip()
    small = (small or "").strip()
    if strong.casefold() == "un secretariat" and small:
        return small
    if strong:
        return strong
    if small:
        return small
    return SLUG_ORG_NAMES.get((slug or "").lower(), slug or "")


def _unatlas_job_id(url):
    """Deterministic id: unatlas-<org>-<posting id> from the detail URL path."""
    path = urlparse(url).path.strip("/")
    parts = [p for p in path.split("/") if p]
    if parts and parts[0] == "job":
        parts = parts[1:]
    slug = "-".join(parts) if parts else re.sub(r"[^a-zA-Z0-9]+", "-", url).strip("-")
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", slug).strip("-").lower()
    return f"unatlas-{slug}"


class UnAtlas(ScraperBase):
    """Scrape UNAtlas Kenya listings with optional detail-page JSON-LD."""

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://unatlas.org"
        self.list_path = "/un-jobs-in-kenya"
        self.name = "UNAtlas"
        self.days_limit = max(0, int(self.config.get("days_limit", 0) or 0))
        self.max_pages = max(1, int(self.config.get("max_pages", 3)))
        max_details_cfg = self.config.get("max_details", 60)
        self.max_details = max(0, int(60 if max_details_cfg is None else max_details_cfg))
        self.request_delay = max(0.0, float(self.config.get("request_delay", 0.35)))
        detail_delay_cfg = self.config.get("detail_delay", self.request_delay)
        self.detail_delay = max(0.0, float(self.request_delay if detail_delay_cfg is None else detail_delay_cfg))
        self.timeout = float(self.config.get("timeout", 25) or 25)
        self.session = requests.Session()
        self.scrape_data = []
        self._robots = None
        self._load_robots()

    # ------------------------------------------------------------------ robots
    def _load_robots(self):
        robots_url = urljoin(self.base_url + "/", "robots.txt")
        try:
            resp = self.session.get(robots_url, timeout=10)
            if resp.status_code == 200:
                parser = RobotFileParser()
                parser.set_url(robots_url)
                parser.parse(resp.text.splitlines())
                self._robots = parser
                return
        except requests.RequestException as exc:
            lgr.info("UNAtlas: could not load robots.txt (%s); assuming allowed", exc)
        self._robots = None

    def _allowed(self, url):
        if self._robots is None:
            return True
        try:
            return self._robots.can_fetch("KenyanJobFinder", url)
        except Exception:
            return True

    # ------------------------------------------------------------------ listing
    def _page_url(self, page):
        return f"{self.base_url}{self.list_path}?page={int(page)}"

    def _fetch(self, url):
        return http_get(
            url,
            session=self.session,
            timeout=self.timeout,
            logger=lgr,
        )

    def _parse_rows(self, soup):
        cards = []
        if soup is None:
            return cards
        for row in soup.select(".compactJobRow"):
            link = row.select_one("a.compactJobTitleLink")
            if link is None:
                continue
            href = (link.get("href") or "").strip()
            if not href:
                continue
            title = link.get_text(" ", strip=True)
            if not title:
                continue
            url = urljoin(self.base_url + "/", href)
            if "/job/" not in urlparse(url).path:
                continue

            org_el = row.select_one(".compactJobOrgCell")
            strong = ""
            small = ""
            if org_el is not None:
                st = org_el.find("strong")
                sm = org_el.find("small")
                if st is not None:
                    strong = st.get_text(" ", strip=True)
                if sm is not None:
                    small = sm.get_text(" ", strip=True)

            path_parts = [p for p in urlparse(url).path.split("/") if p]
            slug = path_parts[1] if len(path_parts) > 1 else ""
            company = _company_name(strong, small, slug)

            level_el = row.select_one(".compactJobLevel")
            level = level_el.get_text(" ", strip=True) if level_el else ""
            loc_el = row.select_one(".compactJobLocation")
            location = _clean_location(loc_el.get_text(" ", strip=True) if loc_el else "")
            dl_el = row.select_one(".compactDeadline")
            deadline_raw = dl_el.get_text(" ", strip=True) if dl_el else ""
            deadline = normalize_date(deadline_raw) if deadline_raw else ""
            if not deadline:
                deadline = deadline_raw

            cards.append({
                "url": url,
                "title": title,
                "company": company,
                "location": location,
                "level": level,
                "deadline": deadline,
                "slug": slug,
            })
        return cards

    # ------------------------------------------------------------------ detail
    def _fallback_job(self, card):
        bits = []
        if card.get("level"):
            bits.append(f"Level: {card['level']}")
        if card.get("deadline"):
            bits.append(f"Deadline: {card['deadline']}")
        return {
            "title": card["title"],
            "company": card["company"],
            "location": card["location"] or "Kenya",
            "url": card["url"],
            "date_posted": "",
            "source": self.name,
            "description": " | ".join(bits),
            "job_id": _unatlas_job_id(card["url"]),
        }

    def _fetch_detail(self, card):
        job = self._fallback_job(card)
        if not self._allowed(card["url"]):
            lgr.info("UNAtlas: robots disallows detail %s", card["url"])
            return job
        resp = self._fetch(card["url"])
        if self.detail_delay:
            time.sleep(self.detail_delay)
        if resp is None:
            return job
        soup = make_soup(resp)

        ld = extract_jobposting_ld(soup)
        if ld:
            title = str(ld.get("title") or "").strip()
            if title:
                job["title"] = title

            ld_org = org_from_jsonld(ld.get("hiringOrganization"))
            if ld_org and (not job["company"] or job["company"] == card.get("slug")):
                job["company"] = ld_org
            if job["company"]:
                job["company"] = job["company"].strip()

            loc = _clean_location(location_from_jsonld(ld.get("jobLocation")))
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

            deadline = normalize_date(ld.get("validThrough"))
            if deadline and not job["description"]:
                job["description"] = f"Deadline: {deadline}"

        # Some detail pages (e.g. remote UNICEF / UNFPA roles) omit JSON-LD.
        # Fall back to the visible body and the "Application period" facts.
        main_el = soup.select_one(".jobPageMainContent")
        if main_el is not None:
            visible_desc = clean_html(str(main_el))
            if visible_desc and (not ld or not job["description"]):
                job["description"] = visible_desc

        if not job["date_posted"]:
            facts_el = soup.select_one(".jobPageFacts")
            facts_text = facts_el.get_text(" ", strip=True) if facts_el is not None else ""
            m = re.search(
                r"Application period\s*(\d{4}-\d{2}-\d{2})\s*/\s*(\d{4}-\d{2}-\d{2})",
                facts_text,
            )
            if m:
                job["date_posted"] = normalize_date(m.group(1))
            if not job["location"]:
                lm = re.search(r"Location\s+(.+?)\s+Application period", facts_text)
                if lm:
                    job["location"] = _clean_location(lm.group(1))

        if not job["location"]:
            job["location"] = "Kenya"

        # Official application link (e.g. careers.un.org) shown on the detail page.
        apply_url = ""
        btn = soup.select_one("a.jobPageOfficialButton[href]")
        if btn is not None:
            apply_url = (btn.get("href") or "").strip()
        if not apply_url:
            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if href.startswith("http") and "unatlas.org" not in href and "careers.un.org" in href:
                    apply_url = href
                    break
        if apply_url:
            apply_url = urljoin(self.base_url + "/", apply_url)
            if apply_url not in job["description"]:
                job["description"] = (
                    (job["description"] + "\nApply: " + apply_url).strip()
                )

        if not job["description"] and card.get("deadline"):
            job["description"] = f"Deadline: {card['deadline']}"
        return job

    # ------------------------------------------------------------------ scrape
    def scrape(self):
        lgr.info("Scraping %s", self.name)
        cards = []
        seen_urls = set()

        for page in range(1, self.max_pages + 1):
            target = self._page_url(page)
            if not self._allowed(target):
                lgr.info("UNAtlas: robots disallows listing %s, stopping", target)
                break
            resp = self._fetch(target)
            if self.request_delay:
                time.sleep(self.request_delay)
            if resp is None:
                # 404 (past the last page) or 429/5xx after retries: stop softly.
                lgr.info("UNAtlas: page %d unavailable, stopping pagination", page)
                break
            soup = make_soup(resp)
            page_cards = self._parse_rows(soup)
            if not page_cards:
                lgr.info("UNAtlas: page %d had no rows, stopping pagination", page)
                break
            new_count = 0
            for card in page_cards:
                if card["url"] in seen_urls:
                    continue
                seen_urls.add(card["url"])
                cards.append(card)
                new_count += 1
            lgr.info("UNAtlas: page %d -> %d rows (%d new)", page, len(page_cards), new_count)
            if new_count == 0:
                break

        results = []
        detail_count = 0
        # With the default page cap the whole listing fits within the detail
        # budget, so fetch every detail and keyword-filter on full text. Only
        # pre-filter when there are more rows than we can inspect in detail.
        use_prefilter = len(cards) > self.max_details
        for card in cards:
            pre_text = " ".join([
                card["title"], card["company"], card["location"],
                card["level"], card["deadline"],
            ])
            if use_prefilter and self.keywords and not matches_keywords(pre_text, self.keywords):
                continue

            if detail_count < self.max_details:
                job = self._fetch_detail(card)
                detail_count += 1
            else:
                job = self._fallback_job(card)

            if self.days_limit and job["date_posted"]:
                if not within_days(job["date_posted"], self.days_limit):
                    continue

            final_text = " ".join([
                job["title"], job["company"], job["location"], job["description"],
            ])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue
            results.append(job)

        self.scrape_data = results
        lgr.info(
            "UNAtlas: %d jobs (%d listing rows, %d detail fetches)",
            len(results), len(cards), detail_count,
        )
        return self.scrape_data


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(len(UnAtlas({"keywords": "software developer,python,devops,data,engineer", "days_limit": 30}).scrape()))
