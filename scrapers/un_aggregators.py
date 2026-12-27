"""Unofficial UN / global job aggregator scrapers.

Sources:
* UNjobs (unjobs.org Kenya duty-station pages + detail pages)
* UNjobnet (unjobnet.org Kenya country listing + JSON-LD detail)
* unvacancies.org (public /api/v1/jobs JSON API filtered to Kenya)
* UNTalent (untalent.org Kenya listing + JSON-LD detail)
* Impactpool (impactpool.org Kenya work-location filter + detail pages)

All sources are public; no login or CAPTCHA bypass is attempted.  Listings are
scoped to Kenya and detail fetches are capped to keep each cron batch fast.
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup

from .base import ScraperBase
from .un_common import select_jobs
from .workke import (
    clean_html,
    extract_jobposting_ld,
    http_get,
    location_from_jsonld,
    make_soup,
    matches_keywords,
    normalize_date,
    org_from_jsonld,
)

lgr = logging.getLogger()

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "en-US,en;q=0.9",
}


def _clean(text):
    return " ".join(str(text or "").split())


def _slug_job_id(prefix, url):
    path = urllib.parse.urlparse(url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1] if path else ""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", slug).strip("-")
    return f"{prefix}-{slug}" if slug else f"{prefix}-{abs(hash(url))}"


class _AggregatorBase(ScraperBase):
    SOURCE_NAME = ""

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = self.SOURCE_NAME or self.__class__.__name__
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.timeout = float(self.config.get("timeout", 25) or 25)
        self.request_delay = float(self.config.get("request_delay", 0.15) or 0)
        self.max_pages = max(1, int(self.config.get("max_pages", 10) or 10))
        self.max_details = max(0, int(self.config.get("max_details", 20) or 20))
        self.detail_workers = max(1, min(6, int(self.config.get("detail_workers", 4) or 4)))
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.scrape_data = []

    def _get(self, url, *, params=None, headers=None, timeout=None, session=None):
        merged = dict(HEADERS)
        if headers:
            merged.update(headers)
        return http_get(
            url,
            params=params,
            headers=merged,
            session=session,
            timeout=timeout or self.timeout,
            logger=lgr,
        )

    def _build_jobs(self, candidates, parse_fn, fallback_fn):
        """Fetch detail pages in parallel (bounded), preserving card order."""
        if not candidates:
            return []
        jobs = [None] * len(candidates)
        detail_limit = min(len(candidates), self.max_details)

        def fetch_one(index):
            card = candidates[index]
            # Each worker uses its own short-lived session.
            resp = self._get(card["url"], session=None)
            html = resp.text if resp is not None else ""
            try:
                return parse_fn(html, card)
            except Exception as exc:
                lgr.info("%s: detail parse failed for %s: %s",
                         self.name, card.get("url"), exc)
                return fallback_fn(card)

        if detail_limit > 0:
            with ThreadPoolExecutor(max_workers=self.detail_workers) as pool:
                futures = {
                    pool.submit(fetch_one, idx): idx
                    for idx in range(detail_limit)
                }
                for fut in as_completed(futures):
                    idx = futures[fut]
                    try:
                        jobs[idx] = fut.result()
                    except Exception:
                        jobs[idx] = fallback_fn(candidates[idx])
        for idx in range(detail_limit, len(candidates)):
            jobs[idx] = fallback_fn(candidates[idx])
        return jobs


# ============================================================================
# UNjobs.org
# ============================================================================
class UNjobs(_AggregatorBase):
    SOURCE_NAME = "UNjobs"
    BASE = "https://unjobs.org"
    LIST_URL = "https://unjobs.org/duty_stations/kenya"

    def __init__(self, config=None):
        super().__init__(config)
        self.max_pages = max(1, int(self.config.get("max_pages", 11) or 11))
        self.max_details = max(0, int(self.config.get("max_details", 25) or 25))

    def _listing_url(self, page):
        return self.LIST_URL if page <= 1 else f"{self.LIST_URL}/{page}"

    def _parse_listing(self, soup):
        cards = []
        if soup is None:
            return cards
        for job_div in soup.select("div.job"):
            a = job_div.select_one("a.jtitle[href]")
            if a is None:
                continue
            href = (a.get("href") or "").strip()
            if "/vacancies/" not in href:
                continue
            url = urllib.parse.urljoin(self.BASE, href)
            title = _clean(a.get_text(" ", strip=True))
            if not title:
                continue
            time_el = job_div.find("time")
            date_posted = ""
            if time_el is not None:
                raw_date = time_el.get("datetime") or time_el.get_text(" ", strip=True)
                date_posted = normalize_date(raw_date)
            # Organisation line sits between title and the Updated timestamp.
            org = ""
            for line in job_div.get_text("\n", strip=True).splitlines():
                line = _clean(line)
                if not line or line == title:
                    continue
                if line.lower().startswith(("updated:", "deadline", "closes")):
                    continue
                if line.lower().startswith("apply"):
                    continue
                org = line
                break
            jid = href.rstrip("/").rsplit("/", 1)[-1]
            cards.append({
                "title": title,
                "url": url,
                "company": org,
                "date_posted": date_posted,
                "job_id": f"unjobs-{jid}",
                "location": "Kenya",
                "source": "UNjobs",
            })
        return cards

    @staticmethod
    def _parse_detail(html, card):
        job = dict(card)
        soup = make_soup(html) if html else None
        if soup is None:
            return job
        fp = soup.select_one(".fp-snippet")
        desc = clean_html(str(fp)) if fp is not None else ""
        if not desc:
            body = soup.select_one("main") or soup.select_one("body")
            desc = clean_html(str(body)) if body is not None else ""
        # Sidebar metadata (Organization/Country/City/Office).
        meta = {}
        for li in soup.select("li.list-group-item"):
            text = _clean(li.get_text(" ", strip=True))
            if ":" not in text:
                continue
            label, value = text.split(":", 1)
            label = label.strip().lower()
            value = value.strip()
            if label in ("organization", "country", "city", "office"):
                meta[label] = value
        if meta.get("organization"):
            job["company"] = meta["organization"]
        loc_bits = []
        for key in ("city", "country"):
            val = meta.get(key)
            if val and val not in loc_bits:
                loc_bits.append(val)
        if loc_bits:
            job["location"] = ", ".join(loc_bits)
        deadline_m = re.search(r"DEADLINE FOR APPLICATIONS\s*(.+)", desc, re.I)
        if deadline_m:
            prefix = f"Application deadline: {deadline_m.group(1).strip()[:160]}\n"
            desc = prefix + desc
        job["description"] = desc[:8000]
        return job

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        cards = []
        seen = set()
        for page in range(1, self.max_pages + 1):
            resp = self._get(self._listing_url(page))
            if resp is None:
                break
            page_cards = self._parse_listing(make_soup(resp))
            if not page_cards:
                break
            new_count = 0
            for card in page_cards:
                if card["url"] in seen:
                    continue
                seen.add(card["url"])
                cards.append(card)
                new_count += 1
            if new_count == 0:
                break
            if self.request_delay:
                time.sleep(self.request_delay)
        lgr.info("UNjobs: %d Kenya listing(s)", len(cards))

        candidates = []
        for card in cards:
            if self.keywords and not matches_keywords(
                f"{card['title']} {card.get('company','')}", self.keywords
            ):
                continue
            candidates.append(card)
        jobs = self._build_jobs(
            candidates,
            self._parse_detail,
            lambda card: dict(card, description=card.get("company", "")),
        )
        lgr.info("UNjobs: %d candidate detail/card job(s) (%d details)",
                 len(jobs), min(len(candidates), self.max_details))
        self.scrape_data = select_jobs(
            jobs, self.keywords, self.days_limit,
            assume_kenya=True, source_name="UNjobs", logger=lgr,
        )
        lgr.info("UNjobs: %d job(s)", len(self.scrape_data))
        return self.scrape_data


# ============================================================================
# UNjobnet.org
# ============================================================================
class UNJobnet(_AggregatorBase):
    SOURCE_NAME = "UNJobnet"
    BASE = "https://www.unjobnet.org"
    LIST_URL = "https://www.unjobnet.org/countries/kenya/jobs"

    def __init__(self, config=None):
        super().__init__(config)
        self.max_pages = max(1, int(self.config.get("max_pages", 12) or 12))
        self.max_details = max(0, int(self.config.get("max_details", 25) or 25))

    def _parse_listing(self, soup):
        cards = []
        if soup is None:
            return cards
        for card in soup.select("div.job"):
            a = card.select_one('a[href^="/jobs/detail/"]')
            if a is None:
                continue
            href = (a.get("href") or "").strip()
            url = urllib.parse.urljoin(self.BASE, href)
            title = _clean(a.get_text(" ", strip=True))
            if not title:
                continue
            org = ""
            org_a = card.select_one('a.link-dark[href^="/organizations/"]')
            if org_a is None:
                for cand in card.select('a[href^="/organizations/"]'):
                    if _clean(cand.get_text(" ", strip=True)):
                        org_a = cand
                        break
            if org_a is not None:
                org = _clean(org_a.get_text(" ", strip=True))
            loc_parts = []
            for ca in card.select('a[href^="/countries/"]'):
                t = _clean(ca.get_text(" ", strip=True))
                if t and t not in loc_parts:
                    loc_parts.append(t)
            location = ", ".join(loc_parts)
            if not location:
                # fallback: country name in card text
                m = re.search(r"\(([^)]+)\)", card.get_text(" ", strip=True))
                location = m.group(1) if m else "Kenya"
            card_text = _clean(card.get_text(" ", strip=True))
            job_id = _slug_job_id("unjobnet", url)
            cards.append({
                "title": title,
                "url": url,
                "company": org,
                "location": location,
                "card_text": card_text,
                "job_id": job_id,
                "source": "UNJobnet",
            })
        return cards

    @staticmethod
    def _parse_detail(html, card):
        job = dict(card)
        soup = make_soup(html) if html else None
        if soup is None:
            job["description"] = card.get("card_text", "")
            return job
        dp = extract_jobposting_ld(soup)
        if dp:
            title = _clean(dp.get("title"))
            if title:
                job["title"] = title
            desc = clean_html(dp.get("description"))
            if desc:
                job["description"] = desc[:8000]
            company = org_from_jsonld(dp.get("hiringOrganization"))
            if company:
                job["company"] = company
            loc = location_from_jsonld(dp.get("jobLocation"))
            if loc:
                job["location"] = loc
            date_posted = normalize_date(dp.get("datePosted"))
            if date_posted:
                job["date_posted"] = date_posted
            source_org = dp.get("hiringOrganization")
            if isinstance(source_org, dict) and source_org.get("sameAs"):
                job["company_url"] = source_org.get("sameAs")
            ident = dp.get("identifier")
            if isinstance(ident, dict) and ident.get("value"):
                job["job_id"] = f"unjobnet-{ident['value']}"
        if not job.get("description"):
            job["description"] = card.get("card_text", "")
        return job

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        cards = []
        seen = set()
        for page in range(1, self.max_pages + 1):
            params = None if page == 1 else {"page": page}
            resp = self._get(self.LIST_URL, params=params)
            if resp is None:
                break
            page_cards = self._parse_listing(make_soup(resp))
            if not page_cards:
                break
            new_count = 0
            for card in page_cards:
                if card["url"] in seen:
                    continue
                seen.add(card["url"])
                cards.append(card)
                new_count += 1
            if new_count == 0:
                break
            if self.request_delay:
                time.sleep(self.request_delay)
        lgr.info("UNJobnet: %d Kenya listing(s)", len(cards))

        candidates = []
        for card in cards:
            text = f"{card['title']} {card.get('company','')} {card.get('card_text','')}"
            if self.keywords and not matches_keywords(text, self.keywords):
                continue
            candidates.append(card)
        jobs = self._build_jobs(
            candidates,
            self._parse_detail,
            lambda card: dict(card, description=card.get("card_text", "")),
        )
        lgr.info("UNJobnet: %d candidate detail/card job(s) (%d details)",
                 len(jobs), min(len(candidates), self.max_details))
        self.scrape_data = select_jobs(
            jobs, self.keywords, self.days_limit,
            assume_kenya=True, source_name="UNJobnet", logger=lgr,
        )
        lgr.info("UNJobnet: %d job(s)", len(self.scrape_data))
        return self.scrape_data


# ============================================================================
# unvacancies.org public JSON API
# ============================================================================
class UNVacancies(_AggregatorBase):
    SOURCE_NAME = "UNVacancies"
    API_URL = "https://unvacancies.org/api/v1/jobs"
    DETAIL_URL = "https://unvacancies.org/api/v1/jobs/by-slug"

    def __init__(self, config=None):
        super().__init__(config)
        self.max_pages = max(1, int(self.config.get("max_pages", 3) or 3))
        self.max_details = max(0, int(self.config.get("max_details", 25) or 25))

    def _list_params(self, page):
        return {
            "organization_scope": "un_system",
            "sort": "newest",
            "page": page,
            "per_page": 100,
            "location": "Kenya",
        }

    @staticmethod
    def _job_from_api(entry):
        if not isinstance(entry, dict):
            return None
        title = _clean(entry.get("title"))
        slug = str(entry.get("slug") or "").strip()
        if not title or not slug:
            return None
        jid = entry.get("id") or entry.get("external_id") or slug
        location = (_clean(entry.get("primary_location"))
                    or _clean(entry.get("location_raw"))
                    or _clean(entry.get("country")) or "Kenya")
        meta = []
        for label, key in (
            ("Organization", "organization_name"),
            ("Grade", "grade"),
            ("Contract type", "contract_type"),
            ("Seniority", "seniority_level"),
            ("Job family", "job_family"),
            ("Experience (years)", "experience_years"),
            ("Duration", "duration"),
        ):
            val = _clean(entry.get(key))
            if val and val.lower() != "none":
                meta.append(f"{label}: {val}")
        deadline = normalize_date(entry.get("deadline") or entry.get("deadline_at"))
        if deadline:
            meta.append(f"Application deadline: {deadline}")
        summary = _clean(entry.get("summary") or entry.get("seo_description"))
        desc = "\n".join(meta)
        if summary:
            desc = (desc + "\n\n" + summary).strip()
        return {
            "title": title,
            "company": _clean(entry.get("organization_name")) or "United Nations",
            "location": location,
            "url": f"https://unvacancies.org/jobs/{slug}",
            "date_posted": normalize_date(entry.get("posted_at")),
            "source": "UNVacancies",
            "description": desc[:8000],
            "job_id": f"unvacancies-{jid}",
            "_slug": slug,
            "_summary": summary,
        }

    def _enrich(self, job):
        resp = self._get(
            self.DETAIL_URL,
            params={"slug": job["_slug"]},
            headers={"Accept": "application/json"},
            session=None,
        )
        if resp is None:
            return job
        try:
            data = resp.json()
        except ValueError:
            return job
        if not isinstance(data, dict):
            return job
        enriched = dict(job)
        detail_desc = clean_html(data.get("description") or "")
        if detail_desc:
            enriched["description"] = detail_desc[:8000]
        if data.get("organization_name"):
            enriched["company"] = _clean(data.get("organization_name"))
        loc = (_clean(data.get("primary_location"))
               or _clean(data.get("location_raw")))
        if loc:
            enriched["location"] = loc
        if data.get("posted_at"):
            enriched["date_posted"] = normalize_date(data.get("posted_at"))
        source_url = _clean(data.get("source_url"))
        if source_url and "Apply:" not in enriched["description"]:
            enriched["description"] = (
                enriched["description"] + f"\nSource: {source_url}"
            )[:8000]
        return enriched

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        entries = []
        total = None
        for page in range(1, self.max_pages + 1):
            resp = self._get(
                self.API_URL, params=self._list_params(page),
                headers={"Accept": "application/json"},
            )
            if resp is None:
                break
            try:
                data = resp.json()
            except ValueError:
                break
            batch = data.get("jobs") or []
            if total is None:
                total = data.get("total")
                lgr.info("UNVacancies: %s Kenya job(s)", total)
            if not batch:
                break
            entries.extend(batch)
            if total is not None and len(entries) >= int(total):
                break
            if len(entries) >= 300:
                break
            if self.request_delay:
                time.sleep(self.request_delay)

        jobs = []
        seen = set()
        enrich_indices = []
        for entry in entries:
            job = self._job_from_api(entry)
            if not job:
                continue
            key = job["url"]
            if key in seen:
                continue
            seen.add(key)
            search_text = " ".join([
                job["title"], job["company"], job["location"],
                job.get("_summary", ""), job["description"],
            ])
            if (not self.keywords or matches_keywords(search_text, self.keywords))                     and len(enrich_indices) < self.max_details:
                enrich_indices.append(len(jobs))
            jobs.append(job)

        def enhance(job):
            enriched = self._enrich(job)
            enriched.pop("_slug", None)
            enriched.pop("_summary", None)
            return enriched

        if enrich_indices:
            with ThreadPoolExecutor(max_workers=self.detail_workers) as pool:
                futures = {
                    pool.submit(enhance, jobs[idx]): idx for idx in enrich_indices
                }
                for fut in as_completed(futures):
                    idx = futures[fut]
                    try:
                        jobs[idx] = fut.result()
                    except Exception:
                        pass
        for job in jobs:
            job.pop("_slug", None)
            job.pop("_summary", None)
        lgr.info("UNVacancies: %d candidate job(s) (%d detail fetches)",
                 len(jobs), len(enrich_indices))
        self.scrape_data = select_jobs(
            jobs, self.keywords, self.days_limit,
            assume_kenya=True, source_name="UNVacancies", logger=lgr,
        )
        lgr.info("UNVacancies: %d job(s)", len(self.scrape_data))
        return self.scrape_data


# ============================================================================
# UNTalent.org
# ============================================================================
class UNTalent(_AggregatorBase):
    SOURCE_NAME = "UNTalent"
    BASE = "https://untalent.org"
    LIST_URL = "https://untalent.org/jobs/in-anything/contract-all/kenya"

    def __init__(self, config=None):
        super().__init__(config)
        # UNTalent returns hundreds of (often older) Kenya listings; cap the
        # newest pages per run so a 30-minute cron stays fast.
        self.max_pages = max(1, int(self.config.get("max_pages", 4) or 4))
        self.max_details = max(0, int(self.config.get("max_details", 15) or 15))

    def _parse_listing(self, soup):
        cards = []
        if soup is None:
            return cards
        for card in soup.select(".job-card"):
            a = card.select_one(".job-title a[href]") or card.select_one("a[href*='/jobs/']")
            if a is None:
                continue
            href = (a.get("href") or "").strip()
            url = urllib.parse.urljoin(self.BASE, href)
            title = _clean(a.get_text(" ", strip=True))
            if not title or "/jobs/" not in url:
                continue
            org = ""
            org_link = card.select_one(".organisation div a[href], .organisation a[href]")
            if org_link is not None:
                org = _clean(org_link.get_text(" ", strip=True))
            if not org:
                org_el = card.select_one(".organisation")
                org = _clean(org_el.get_text(" ", strip=True)) if org_el else ""
            loc_el = card.select_one(".locations")
            location = _clean(loc_el.get_text(" ", strip=True)) if loc_el else ""
            tags = [_clean(t.get_text(" ", strip=True)) for t in card.select(".tags .tag")]
            card_text = _clean(card.get_text(" ", strip=True))
            cards.append({
                "title": title,
                "url": url,
                "company": org,
                "location": location or "Kenya",
                "tags": tags,
                "card_text": card_text,
                "job_id": _slug_job_id("untalent", url),
                "source": "UNTalent",
            })
        return cards

    @staticmethod
    def _parse_detail(html, card):
        job = dict(card)
        soup = make_soup(html) if html else None
        if soup is None:
            job["description"] = card.get("card_text", "")
            return job
        dp = extract_jobposting_ld(soup)
        if dp:
            title = _clean(dp.get("title"))
            if title:
                job["title"] = title
            desc = _clean(dp.get("description"))
            if desc:
                job["description"] = desc[:8000]
            date_posted = normalize_date(dp.get("datePosted"))
            if date_posted:
                job["date_posted"] = date_posted
            deadline = normalize_date(dp.get("validThrough"))
            if deadline:
                job["description"] = (
                    f"Application deadline: {deadline}\n{job.get('description','')}"
                )[:8000]
            loc = location_from_jsonld(dp.get("jobLocation"))
            if loc:
                job["location"] = loc
            # JSON-LD hiringOrganization is often the parent UN body; prefer
            # the more specific listing organisation when present.
            if not job.get("company"):
                org = org_from_jsonld(dp.get("hiringOrganization"))
                if org:
                    job["company"] = org
        if not job.get("description"):
            job["description"] = card.get("card_text", "")
        return job

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        cards = []
        seen = set()
        for page in range(1, self.max_pages + 1):
            params = None if page == 1 else {"page": page}
            resp = self._get(self.LIST_URL, params=params)
            if resp is None:
                break
            page_cards = self._parse_listing(make_soup(resp))
            if not page_cards:
                break
            new_count = 0
            for card in page_cards:
                if card["url"] in seen:
                    continue
                seen.add(card["url"])
                cards.append(card)
                new_count += 1
            if new_count == 0:
                break
            if self.request_delay:
                time.sleep(self.request_delay)
        lgr.info("UNTalent: %d Kenya listing(s) from first %d page(s)",
                 len(cards), self.max_pages)

        candidates = []
        for card in cards:
            text = f"{card['title']} {card.get('company','')} {card.get('location','')} " \
                   f"{' '.join(card.get('tags') or [])} {card.get('card_text','')}"
            if self.keywords and not matches_keywords(text, self.keywords):
                continue
            candidates.append(card)
        jobs = self._build_jobs(
            candidates,
            self._parse_detail,
            lambda card: dict(card, description=card.get("card_text", "")),
        )
        lgr.info("UNTalent: %d candidate detail/card job(s) (%d details)",
                 len(jobs), min(len(candidates), self.max_details))
        self.scrape_data = select_jobs(
            jobs, self.keywords, self.days_limit,
            assume_kenya=True, source_name="UNTalent", logger=lgr,
        )
        lgr.info("UNTalent: %d job(s)", len(self.scrape_data))
        return self.scrape_data


# ============================================================================
# Impactpool.org
# ============================================================================
class Impactpool(_AggregatorBase):
    SOURCE_NAME = "Impactpool"
    BASE = "https://www.impactpool.org"
    SEARCH_URL = "https://www.impactpool.org/search"
    KENYA_ID = "115"

    def __init__(self, config=None):
        super().__init__(config)
        self.max_pages = max(1, int(self.config.get("max_pages", 5) or 5))
        self.max_details = max(0, int(self.config.get("max_details", 25) or 25))

    def _parse_listing(self, soup):
        cards = []
        if soup is None:
            return cards
        for card in soup.select("div.job"):
            a = card.select_one('a[href^="/jobs/"]')
            if a is None:
                continue
            href = (a.get("href") or "").strip()
            url = urllib.parse.urljoin(self.BASE, href)
            title_el = card.select_one("h3")
            title = _clean(title_el.get_text(" ", strip=True)) if title_el else _clean(a.get_text(" ", strip=True))
            if not title:
                continue
            texts = []
            for el in card.select(".ip-typography"):
                t = _clean(el.get_text(" ", strip=True))
                if t and t != title and t not in texts:
                    texts.append(t)
            company = texts[0] if texts else ""
            location = texts[1] if len(texts) > 1 else ""
            contract_type = texts[2] if len(texts) > 2 else ""
            card_text = _clean(card.get_text(" ", strip=True))
            jid = href.rstrip("/").rsplit("/", 1)[-1]
            cards.append({
                "title": title,
                "url": url,
                "company": company,
                "location": location or "Kenya",
                "contract_type": contract_type,
                "card_text": card_text,
                "job_id": f"impactpool-{jid}",
                "source": "Impactpool",
            })
        return cards

    @staticmethod
    def _parse_detail(html, card):
        job = dict(card)
        soup = make_soup(html) if html else None
        if soup is None:
            job["description"] = card.get("card_text", "")
            return job
        desc_el = soup.select_one("#job-description")
        desc = ""
        if desc_el is not None:
            # Title/header/apply text is inside #job-description on Impactpool;
            # clean_html keeps the readable summary + full description.
            desc = clean_html(str(desc_el))
        if not desc:
            main = soup.select_one("main") or soup
            desc = clean_html(str(main))
        title_tag = soup.title.get_text(" ", strip=True) if soup.title else ""
        if title_tag and " | " in title_tag:
            left, right = title_tag.split(" | ", 1)
            if left.strip():
                job["title"] = left.strip()
            if right.strip() and not job.get("company"):
                job["company"] = right.strip()
        # Try explicit application deadline label.
        m = re.search(r"Application deadline:\s*([^\n]+)", desc, re.I)
        if m:
            deadline = normalize_date(m.group(1))
            if deadline:
                desc = f"Application deadline: {deadline}\n{desc}"
        job["description"] = desc[:8000]
        return job

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        cards = []
        seen = set()
        for page in range(1, self.max_pages + 1):
            params = {
                "q": "",
                "wl[]": self.KENYA_ID,
                "per_page": 40,
                "page": page,
            }
            resp = self._get(self.SEARCH_URL, params=params)
            if resp is None:
                break
            page_cards = self._parse_listing(make_soup(resp))
            if not page_cards:
                break
            new_count = 0
            for card in page_cards:
                if card["url"] in seen:
                    continue
                seen.add(card["url"])
                cards.append(card)
                new_count += 1
            if new_count == 0:
                break
            if self.request_delay:
                time.sleep(self.request_delay)
        lgr.info("Impactpool: %d Kenya listing(s)", len(cards))

        candidates = []
        for card in cards:
            text = f"{card['title']} {card.get('company','')} {card.get('location','')} " \
                   f"{card.get('card_text','')}"
            if self.keywords and not matches_keywords(text, self.keywords):
                continue
            candidates.append(card)
        jobs = self._build_jobs(
            candidates,
            self._parse_detail,
            lambda card: dict(card, description=card.get("card_text", "")),
        )
        lgr.info("Impactpool: %d candidate detail/card job(s) (%d details)",
                 len(jobs), min(len(candidates), self.max_details))
        self.scrape_data = select_jobs(
            jobs, self.keywords, self.days_limit,
            assume_kenya=True, source_name="Impactpool", logger=lgr,
        )
        lgr.info("Impactpool: %d job(s)", len(self.scrape_data))
        return self.scrape_data
