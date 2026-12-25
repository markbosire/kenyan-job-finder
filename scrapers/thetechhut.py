"""The Tech Hut scraper.

Sources (public HTML/JSON only, no login, no browser):
- https://thetechhut.co/jobs/      curated opportunity links + live jobs board data
- https://thetechhut.co/remote/    remote-list page (currently a paid-list sales page)
- https://thetechhut.co/data/jobs-board.json
  The JSON file is what /jobs/ loads to render its "Available jobs" list (633 roles
  board-wide at the time of writing). Only Kenya-region roles are kept by default so
  this stays a low-volume, Kenya-relevant source; set ``include_remote=True`` to also
  take roles the site classifies as "Remote".

The static HTML also lists curated internships/graduate schemes/fellowships in
``.direct``; those genuine opportunity/programme pages are included (anchor text,
plus a same-site detail fetch when the link stays on thetechhut.co). Employer
directory groups, nav/footer, social links, promo tiles and the paid FlexJobs
listing are ignored.

robots.txt allows generic crawling but disallows named AI crawlers; a descriptive
browser-like UA with a crawler identifier is used here. Request volume is small
(2 listing pages + 1 JSON + a bounded number of detail fetches).
"""
import hashlib
import json
import logging
import re
import time
from urllib.parse import quote, urljoin, urlparse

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

# Only the curated internship/graduate/fellowship groups are opportunities; the
# other .direct groups are employer career-page directories or FlexJobs (paid ad).
OPPORTUNITY_GROUP_RE = re.compile(
    r"intern|graduate|fellowship|mentor|apprentice|scheme|trainee", re.I
)
EXCLUDED_GROUP_RE = re.compile(
    r"employer|company|companies|bank|insur|job board|across africa", re.I
)
JUNK_URL_RE = re.compile(
    r"(linkedin\.com|twitter\.com|x\.com/|facebook\.com|instagram\.com|"
    r"whatsapp\.com|t\.me/|youtube\.com|flexjobs\.com|"
    r"/advertise|/shop|/cv-pack|/early-access|/recruiters|/prompts|"
    r"/data_privacy_policy|/terms|/data-deletion|/jobs-for-your-community|"
    r"/tools/|/ats-pass/|/events/|/hackathons/|/communities/|/games/|"
    r"/blog/|/apprenticeship/#|mailto:|javascript:)",
    re.I,
)


class TheTechHut(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = "https://thetechhut.co"
        self.name = "The Tech Hut"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.request_delay = float(self.config.get("request_delay", 0.25) or 0)
        self.max_detail_fetches = max(
            0, int(self.config.get("max_detail_fetches",
                                   self.config.get("max_details", 10)) or 10)
        )
        self.include_board_jobs = bool(self.config.get("include_board_jobs", True))
        self.include_remote = bool(self.config.get("include_remote", False))
        self.listing_urls = [
            f"{self.base_url}/jobs/",
            f"{self.base_url}/remote/",
        ]
        self.board_url = f"{self.base_url}/data/jobs-board.json"
        self.session = requests.Session()
        self.scrape_data = []
        self._detail_fetches = 0

    # ------------------------------------------------------------------ helpers
    def _is_same_site(self, url):
        host = (urlparse(url).netloc or "").lower()
        return host in ("thetechhut.co", "www.thetechhut.co")

    @staticmethod
    def _region_from_group(group):
        if re.search(r"remote", group or "", re.I):
            return "Remote"
        if re.search(r"international", group or "", re.I):
            return "International"
        if re.search(r"across africa", group or "", re.I):
            return "Rest of Africa"
        return "Kenya"

    def _can_fetch_detail(self):
        return self._detail_fetches < self.max_detail_fetches

    def _get_detail(self, url):
        """Fetch a same-site detail page once, respecting the fetch budget."""
        if not self._is_same_site(url) or not self._can_fetch_detail():
            return None
        self._detail_fetches += 1
        resp = http_get(url, session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            return None
        return make_soup(resp)

    # ------------------------------------------------------- static HTML links
    def _parse_direct_opportunities(self, soup):
        """Parse curated opportunity links from the listing's .direct markup."""
        out = []
        if soup is None:
            return out
        box = soup.select_one(".direct")
        if box is None:
            return out
        for details in box.select("details"):
            summary = details.find("summary")
            group = summary.get_text(" ", strip=True) if summary else ""
            if group and not OPPORTUNITY_GROUP_RE.search(group):
                continue
            if group and EXCLUDED_GROUP_RE.search(group):
                continue
            region = self._region_from_group(group)
            for a in details.select("li > a[href]"):
                href = (a.get("href") or "").strip()
                if not href or href.startswith("#"):
                    continue
                url = urljoin(self.base_url + "/", href)
                parsed = urlparse(url)
                if parsed.scheme not in ("http", "https"):
                    continue
                if JUNK_URL_RE.search(url):
                    continue
                span = a.find("span")
                desc = span.get_text(" ", strip=True) if span else ""
                # Anchor name is the text outside the description <span>.
                if span is not None:
                    parts = []
                    for child in a.children:
                        if child is span:
                            continue
                        parts.append(child.get_text(" ", strip=True)
                                     if hasattr(child, "get_text") else str(child))
                    title = " ".join(p for p in parts if p).strip()
                else:
                    title = a.get_text(" ", strip=True)
                if not title:
                    continue
                out.append({
                    "title": title,
                    "company": "",
                    "location": region,
                    "url": url,
                    "date_posted": "",
                    "description": desc,
                    "group": group,
                })
        return out

    def _parse_generic_job_links(self, soup, page_url):
        """Fallback for any real job links rendered directly in listing markup.

        Looks only inside main/job-like containers, never nav/footer/social/promo,
        and accepts links that look like individual roles/opportunities.
        """
        out = []
        if soup is None:
            return out
        scope = soup.find("main") or soup
        # Individual role links on the site, or job-card-ish anchors.
        selectors = [
            "a[href*='/jobs/role/']",
            "article.job a[href]",
            ".job a[href]",
            ".job-card a[href]",
            "a.job-tile[href]",
        ]
        seen = set()
        for sel in selectors:
            for a in scope.select(sel):
                href = (a.get("href") or "").strip()
                if not href or href.startswith("#"):
                    continue
                url = urljoin(page_url, href)
                parsed = urlparse(url)
                if parsed.scheme not in ("http", "https"):
                    continue
                if JUNK_URL_RE.search(url) or url in seen:
                    continue
                title = a.get_text(" ", strip=True)
                if not title or len(title) < 3:
                    continue
                if re.search(r"\b(skip to content|privacy|terms|whatsapp|linkedin)\b", title, re.I):
                    continue
                seen.add(url)
                out.append({
                    "title": title,
                    "company": "",
                    "location": "",
                    "url": url,
                    "date_posted": "",
                    "description": "",
                    "group": "",
                })
        return out

    def _build_static_job(self, item):
        slug = job_id_from_url("thetechhut", item["url"])
        # Several programme pages share trailing slugs like /careers/ or /fellowship/,
        # so add a deterministic URL digest to keep the id unique.
        digest = hashlib.sha1(item["url"].encode("utf-8")).hexdigest()[:8]
        job = {
            "title": item["title"],
            "company": item["company"],
            "location": item["location"],
            "url": item["url"],
            "date_posted": "",
            "source": self.name,
            "description": item["description"],
            "job_id": f"{slug}-{digest}",
        }
        if self._is_same_site(item["url"]):
            soup = self._get_detail(item["url"])
            if soup is not None:
                ld = extract_jobposting_ld(soup)
                if ld:
                    title = str(ld.get("title") or "").strip()
                    if title and not job["title"]:
                        job["title"] = title
                    company = org_from_jsonld(ld.get("hiringOrganization"))
                    if company and not job["company"]:
                        job["company"] = company
                    loc = location_from_jsonld(ld.get("jobLocation"))
                    if loc and not job["location"]:
                        job["location"] = loc
                    date = normalize_date(ld.get("datePosted"))
                    if date:
                        job["date_posted"] = date
                    desc = clean_html(ld.get("description"))
                    if desc:
                        job["description"] = desc
                if not job["description"]:
                    meta = soup.find("meta", attrs={"name": "description"})
                    if meta and meta.get("content"):
                        job["description"] = meta.get("content").strip()
        return job

    # --------------------------------------------------------- jobs-board JSON
    def _fetch_board_jobs(self):
        resp = http_get(
            self.board_url,
            headers={"Accept": "application/json"},
            session=self.session,
            logger=lgr,
        )
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            return []
        try:
            data = resp.json()
        except ValueError:
            lgr.warning("The Tech Hut: invalid jobs-board JSON")
            return []
        jobs = data.get("jobs") if isinstance(data, dict) else data
        if not isinstance(jobs, list):
            return []
        lgr.info("The Tech Hut: jobs-board.json -> %d roles", len(jobs))
        return jobs

    def _board_job_to_job(self, raw):
        title = str(raw.get("title") or "").strip()
        company = str(raw.get("company") or "").strip()
        location = str(raw.get("location") or raw.get("where") or "").strip()
        region = str(raw.get("region") or "").strip()
        if not location:
            location = region
        cats = raw.get("cats") or []
        if not isinstance(cats, list):
            cats = [str(cats)]
        excerpt = str(raw.get("excerpt") or "").strip()
        description = excerpt or ", ".join(str(c) for c in cats if c)
        if raw.get("workplace") and raw["workplace"].lower() not in description.lower():
            description = (description + f" Workplace: {raw['workplace']}.").strip()

        url = str(raw.get("url") or "").strip()
        page_slug = str(raw.get("page") or "").strip()
        page_url = ""
        if page_slug:
            page_url = f"{self.base_url}/jobs/role/{quote(page_slug)}/"
        if not url or urlparse(url).scheme not in ("http", "https"):
            url = page_url
        if not url:
            return None

        raw_id = str(raw.get("id") or "").strip()
        if raw_id:
            jid = "thetechhut-" + re.sub(r"[^a-zA-Z0-9_-]+", "-", raw_id).strip("-")
        else:
            jid = job_id_from_url("thetechhut", url)

        job = {
            "title": title,
            "company": company,
            "location": location,
            "url": url,
            "date_posted": normalize_date(raw.get("date")),
            "source": self.name,
            "description": description,
            "job_id": jid,
        }
        # If the board omitted the posted date (or description), the same-site
        # role page carries JobPosting JSON-LD with the missing fields.
        if (not job["date_posted"] or not job["description"]) and page_url and self._can_fetch_detail():
            soup = self._get_detail(page_url)
            if soup is not None:
                ld = extract_jobposting_ld(soup)
                if ld:
                    if not job["date_posted"]:
                        job["date_posted"] = normalize_date(ld.get("datePosted"))
                    desc = clean_html(ld.get("description"))
                    if desc and len(desc) > len(job["description"]):
                        job["description"] = desc
                    if not job["company"]:
                        job["company"] = org_from_jsonld(ld.get("hiringOrganization"))
                    if not job["title"]:
                        job["title"] = str(ld.get("title") or "").strip()
        return job

    # --------------------------------------------------------------- main flow
    def scrape(self):
        lgr.info("Scraping %s", self.name)
        self._detail_fetches = 0
        static_items = []
        seen_static = set()

        for listing_url in self.listing_urls:
            resp = http_get(listing_url, session=self.session, logger=lgr)
            if self.request_delay:
                time.sleep(self.request_delay)
            if resp is None:
                lgr.warning("The Tech Hut: listing failed: %s", listing_url)
                continue
            soup = make_soup(resp)
            lgr.info("The Tech Hut: parsed %s", listing_url)
            for item in (self._parse_direct_opportunities(soup)
                         + self._parse_generic_job_links(soup, listing_url)):
                if item["url"] in seen_static:
                    continue
                seen_static.add(item["url"])
                static_items.append(item)

        # Live individual roles come from the JSON feed the /jobs/ page renders.
        board_items = self._fetch_board_jobs() if self.include_board_jobs else []
        board_candidates = []
        for raw in board_items:
            if not isinstance(raw, dict):
                continue
            region = str(raw.get("region") or "").strip()
            if region == "Kenya":
                pass
            elif self.include_remote and region == "Remote":
                pass
            elif not region and "kenya" in str(raw.get("location") or "").lower():
                pass
            else:
                continue
            title = str(raw.get("title") or "").strip()
            if not title:
                continue
            # Pre-filter on known board text before any detail fetch.
            cats = raw.get("cats")
            cats_text = " ".join(str(c) for c in cats) if isinstance(cats, list) else str(cats or "")
            hay = " ".join([
                title,
                str(raw.get("company") or ""),
                str(raw.get("location") or ""),
                str(raw.get("excerpt") or ""),
                cats_text,
            ])
            if self.keywords and not matches_keywords(hay, self.keywords):
                continue
            board_candidates.append(raw)

        results = []
        seen_urls = set()
        seen_ids = set()

        for raw in board_candidates:
            job = self._board_job_to_job(raw)
            if not job:
                continue
            if job["url"] in seen_urls or job["job_id"] in seen_ids:
                continue
            if job["date_posted"] and self.days_limit and not within_days(
                job["date_posted"], self.days_limit
            ):
                continue
            combined = " ".join([
                job["title"], job["company"], job["location"], job["description"],
            ])
            if self.keywords and not matches_keywords(combined, self.keywords):
                continue
            seen_urls.add(job["url"])
            seen_ids.add(job["job_id"])
            results.append(job)

        for item in static_items:
            if not item["title"]:
                continue
            combined = " ".join([
                item["title"], item["company"], item["location"], item["description"],
            ])
            if self.keywords and not matches_keywords(combined, self.keywords):
                continue
            job = self._build_static_job(item)
            if job["url"] in seen_urls or job["job_id"] in seen_ids:
                continue
            if job["date_posted"] and self.days_limit and not within_days(
                job["date_posted"], self.days_limit
            ):
                continue
            combined = " ".join([
                job["title"], job["company"], job["location"], job["description"],
            ])
            if self.keywords and not matches_keywords(combined, self.keywords):
                continue
            seen_urls.add(job["url"])
            seen_ids.add(job["job_id"])
            results.append(job)

        self.scrape_data = results
        lgr.info(
            "The Tech Hut: %d jobs (%d board candidates, %d static links, "
            "%d detail fetches)",
            len(results), len(board_candidates), len(static_items),
            self._detail_fetches,
        )
        return self.scrape_data
