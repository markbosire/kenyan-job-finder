"""Ashby public job-board API scraper (default: M-KOPA; configurable org tokens)."""
import logging
import time
from urllib.parse import quote

import requests

from .base import ScraperBase
from .workke import (
    clean_html,
    http_get,
    job_id_from_url,
    matches_keywords,
    normalize_date,
    within_days,
)

lgr = logging.getLogger()

DEFAULT_ORGS = [
    {"token": "m-kopa", "label": "M-KOPA", "source": "Ashby/M-KOPA"},
]


class AshbyJobs(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "AshbyJobs"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.request_delay = float(self.config.get("request_delay", 0.2) or 0)
        self.session = requests.Session()
        self.scrape_data = []
        self.orgs = self._resolve_orgs()

    def _resolve_orgs(self):
        raw = None
        for key in ("ashby_orgs", "ashby_tokens", "org_tokens"):
            if self.config.get(key):
                raw = self.config[key]
                break
        if not raw:
            return [dict(o) for o in DEFAULT_ORGS]
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.split(",") if x.strip()]
        if isinstance(raw, dict):
            raw = [dict(v, token=k) if isinstance(v, dict) else {"token": k, "label": str(v)}
                   for k, v in raw.items()]
        if not isinstance(raw, (list, tuple)):
            return [dict(o) for o in DEFAULT_ORGS]
        orgs = []
        defaults_by_token = {o["token"].lower(): o for o in DEFAULT_ORGS}
        for item in raw:
            if isinstance(item, str):
                token = item.strip()
                if not token:
                    continue
                known = defaults_by_token.get(token.lower())
                if known:
                    orgs.append(dict(known))
                else:
                    label = token.upper() if token.lower() == "m-kopa" else token
                    orgs.append({
                        "token": token,
                        "label": label,
                        "source": f"Ashby/{label}",
                    })
            elif isinstance(item, dict):
                token = str(item.get("token") or item.get("org") or item.get("slug") or "").strip()
                if not token:
                    continue
                known = defaults_by_token.get(token.lower(), {})
                label = str(item.get("label") or item.get("name") or known.get("label") or token).strip()
                source = str(item.get("source") or known.get("source") or f"Ashby/{label}").strip()
                orgs.append({"token": token, "label": label, "source": source})
        return orgs or [dict(o) for o in DEFAULT_ORGS]

    @staticmethod
    def _collect_location_values(obj, out):
        if isinstance(obj, str):
            if obj.strip():
                out.append(obj.strip())
        elif isinstance(obj, dict):
            for key in ("location", "name", "addressLocality", "addressRegion",
                        "addressCountry", "country", "city", "fullLocation"):
                if obj.get(key):
                    AshbyJobs._collect_location_values(obj[key], out)
            for key in ("address", "postalAddress", "secondaryLocations"):
                if obj.get(key):
                    AshbyJobs._collect_location_values(obj[key], out)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                AshbyJobs._collect_location_values(item, out)

    def _locations_text(self, job):
        values = []
        for key in ("location", "secondaryLocations", "address"):
            if job.get(key):
                self._collect_location_values(job[key], values)
        return ", ".join(dict.fromkeys(values))

    def _is_kenya(self, job):
        text = self._locations_text(job).lower()
        if "kenya" in text or "nairobi" in text:
            return True
        addr = job.get("address") or {}
        if isinstance(addr, dict):
            postal = addr.get("postalAddress") or {}
            if isinstance(postal, dict) and str(postal.get("addressCountry") or "").upper() == "KE":
                return True
        return False

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        results = []
        for idx, org in enumerate(self.orgs):
            token = org["token"]
            url = f"https://api.ashbyhq.com/posting-api/job-board/{quote(token, safe='')}"
            resp = http_get(url, headers={"Accept": "application/json"},
                            session=self.session, logger=lgr)
            if self.request_delay:
                time.sleep(self.request_delay)
            if resp is None:
                lgr.warning("Ashby/%s: request failed", org.get("label", token))
                continue
            try:
                data = resp.json()
            except ValueError:
                lgr.warning("Ashby/%s: invalid JSON", org.get("label", token))
                continue
            jobs = data.get("jobs") if isinstance(data, dict) else None
            if not isinstance(jobs, list):
                jobs = []
            lgr.info("Ashby/%s: %d jobs listed, filtering Kenya", org.get("label", token), len(jobs))
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                if not self._is_kenya(job):
                    continue
                date_posted = normalize_date(job.get("publishedAt"))
                if self.days_limit and date_posted and not within_days(date_posted, self.days_limit):
                    continue
                title = str(job.get("title") or "").strip()
                if not title:
                    continue
                location = self._locations_text(job)
                if job.get("workplaceType"):
                    location = (location + f" ({job['workplaceType']})").strip()
                desc = (job.get("descriptionPlain") or "").strip()
                if not desc:
                    desc = clean_html(job.get("descriptionHtml"))
                company = str(job.get("company") or org.get("label") or "").strip()
                combined = " ".join([
                    title, company, location, desc,
                    str(job.get("department") or ""), str(job.get("team") or ""),
                    str(job.get("employmentType") or ""),
                ])
                if self.keywords and not matches_keywords(combined, self.keywords):
                    continue
                job_id = str(job.get("id") or "").strip()
                job_url = str(job.get("jobUrl") or job.get("applyUrl") or "").strip()
                if not job_url:
                    job_url = f"https://jobs.ashbyhq.com/{token}/{job_id}"
                if not job_url.startswith("http"):
                    job_url = "https://" + job_url
                results.append({
                    "title": title,
                    "company": company,
                    "location": location,
                    "url": job_url,
                    "date_posted": date_posted,
                    "source": org["source"],
                    "description": desc,
                    "job_id": f"ashby-{token}-{job_id}" if job_id else job_id_from_url(f"ashby-{token}", job_url),
                })
        self.scrape_data = results
        lgr.info("AshbyJobs: %d jobs", len(results))
        return self.scrape_data
