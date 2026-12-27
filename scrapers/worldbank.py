"""World Bank Group careers scraper (Cornerstone OnDemand public career site).

The public career site embeds a short-lived player token in its HTML shell.
The same origin exposes a read-only jobs search endpoint used by the site:
``POST https://us.api.csod.com/rec-job-search/external/jobs``.  No login or
private data is used; this mirrors a normal browser visit to the public site.
"""
from __future__ import annotations

import logging
import re
import time

import requests

from .base import ScraperBase
from .un_common import select_jobs
from .workke import clean_html, normalize_date

lgr = logging.getLogger()

COUNTRY_NAMES = {
    "KE": "Kenya", "UG": "Uganda", "TZ": "Tanzania", "RW": "Rwanda",
    "ET": "Ethiopia", "SO": "Somalia", "SS": "South Sudan", "SD": "Sudan",
    "US": "United States", "GB": "United Kingdom", "CH": "Switzerland",
    "FR": "France", "IT": "Italy", "DE": "Germany", "BE": "Belgium",
    "AT": "Austria", "NL": "Netherlands", "SE": "Sweden", "IN": "India",
    "ZA": "South Africa", "GH": "Ghana", "NG": "Nigeria", "EG": "Egypt",
    "AE": "United Arab Emirates", "SG": "Singapore", "JP": "Japan",
    "KR": "Korea", "CN": "China", "BR": "Brazil", "MX": "Mexico",
    "AR": "Argentina", "CO": "Colombia", "PE": "Peru", "CA": "Canada",
    "AU": "Australia", "PK": "Pakistan", "BD": "Bangladesh",
    "ID": "Indonesia", "PH": "Philippines", "TH": "Thailand",
    "VN": "Vietnam", "TR": "Türkiye", "UA": "Ukraine", "PL": "Poland",
}


class WorldBankJobs(ScraperBase):
    HOME_URL = "https://worldbankgroup.csod.com/ux/ats/careersite/1/home?c=worldbankgroup"
    SEARCH_URL = "https://us.api.csod.com/rec-job-search/external/jobs"
    JOB_URL = ("https://worldbankgroup.csod.com/ux/ats/careersite/1/"
               "home/requisition/{rid}?c=worldbankgroup")

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "WorldBank"
        self.source_name = "World Bank"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.timeout = float(self.config.get("timeout", 25) or 25)
        self.request_delay = float(self.config.get("request_delay", 0.25) or 0)
        try:
            self.max_global = max(0, int(self.config.get("max_global", 20)))
        except (TypeError, ValueError):
            self.max_global = 20
        self.session = requests.Session()
        self.scrape_data = []

    def _headers(self):
        return {
            "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            "Accept-Language": "en-US,en;q=0.9",
        }

    def _get_token(self):
        resp = self.session.get(
            self.HOME_URL,
            headers={**self._headers(), "Accept": "text/html"},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            return ""
        m = re.search(r'"token"\s*:\s*"([^"]+)"', resp.text or "")
        return m.group(1) if m else ""

    @staticmethod
    def _location_text(locations):
        parts = []
        for loc in locations or []:
            if not isinstance(loc, dict):
                continue
            city = str(loc.get("city") or "").strip()
            country = str(loc.get("country") or "").strip()
            country_name = COUNTRY_NAMES.get(country.upper(), country)
            bits = [b for b in (city, country_name) if b]
            if bits:
                text = ", ".join(bits)
                if text not in parts:
                    parts.append(text)
        return "; ".join(parts)

    def _parse_requisition(self, item):
        if not isinstance(item, dict):
            return None
        rid = item.get("requisitionId")
        title = str(item.get("displayJobTitle") or "").strip()
        if not rid or not title:
            return None
        location = self._location_text(item.get("locations"))
        desc = clean_html(item.get("externalDescription") or "")
        deadline = normalize_date(item.get("postingExpirationDate"))
        if deadline:
            desc = f"Application deadline: {deadline}\n{desc}".strip()
        if location:
            desc = f"Location: {location}\n{desc}".strip()
        return {
            "title": title,
            "company": "World Bank Group",
            "location": location,
            "url": self.JOB_URL.format(rid=rid),
            "date_posted": normalize_date(item.get("postingEffectiveDate")),
            "source": self.source_name,
            "description": desc[:8000],
            "job_id": f"worldbank-{rid}",
        }

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        token = self._get_token()
        if not token:
            lgr.warning("World Bank: could not obtain public career-site token")
            self.scrape_data = []
            return self.scrape_data

        body = {
            "careerSiteId": 1,
            "careerSitePageId": 1,
            "pageNumber": 1,
            "pageSize": 100,
            "cultureId": 1,
            "searchText": "",
            "cultureName": "en-US",
            "states": [],
            "countryCodes": [],
            "cities": [],
            "placeID": "",
            "radius": None,
            "postingsWithinDays": None,
            "customFieldCheckboxKeys": [],
            "customFieldDropdowns": [],
            "customFieldRadios": [],
        }
        headers = {
            **self._headers(),
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "CSOD-Accept-Language": "en-US",
            "Origin": "https://worldbankgroup.csod.com",
            "Referer": self.HOME_URL,
        }

        jobs = []
        page = 1
        total = None
        while page <= 5:
            body["pageNumber"] = page
            try:
                resp = self.session.post(
                    self.SEARCH_URL, headers=headers, json=body, timeout=self.timeout
                )
            except requests.RequestException as exc:
                lgr.warning("World Bank: search request failed: %s", exc)
                break
            if resp.status_code == 401:
                # Refresh the short-lived public player token once and retry.
                refreshed = self._get_token()
                if refreshed:
                    token = refreshed
                    headers["Authorization"] = f"Bearer {token}"
                    try:
                        resp = self.session.post(
                            self.SEARCH_URL, headers=headers, json=body,
                            timeout=self.timeout,
                        )
                    except requests.RequestException as exc:
                        lgr.warning("World Bank: retry failed: %s", exc)
                        break
            if resp.status_code != 200:
                lgr.warning("World Bank: search HTTP %s (token may have expired)", resp.status_code)
                break
            try:
                data = (resp.json() or {}).get("data") or {}
            except ValueError:
                lgr.warning("World Bank: invalid JSON response")
                break
            reqs = data.get("requisitions") or []
            if total is None:
                total = data.get("totalCount")
                lgr.info("World Bank: %s requisition(s) listed", total)
            for item in reqs:
                job = self._parse_requisition(item)
                if job:
                    jobs.append(job)
            if not reqs or len(jobs) >= int(total or 0):
                break
            page += 1
            if self.request_delay:
                time.sleep(self.request_delay)

        self.scrape_data = select_jobs(
            jobs,
            self.keywords,
            self.days_limit,
            include_global_title_matches=True,
            max_global=self.max_global,
            source_name="World Bank",
            logger=lgr,
        )
        lgr.info("World Bank: %d job(s)", len(self.scrape_data))
        return self.scrape_data
