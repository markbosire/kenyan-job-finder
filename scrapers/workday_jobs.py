"""Workday CXS public JSON scraper (WFP, World Vision, FHI 360).

Workday's Candidate Experience Site (CXS) exposes a read-only JSON search
endpoint for each public careers site:

    POST https://{host}/wday/cxs/{tenant}/{site}/jobs

with a body like:
    {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "Kenya"}

Workday rate-limits aggressively (HTTP 429 after a handful of calls from one
IP), so this scraper is deliberately conservative:
  * one page (one POST) per tenant per run by default; ``max_pages`` is capped
    at 2 to stay within the 1-2 requests/tenant guidance
  * 2-5 s delay between tenants
  * limited exponential backoff (honouring Retry-After) on 429/5xx
  * a rate-limited or failing tenant is skipped with a warning; other tenants
    still run and partial results are returned
"""
import hashlib
import json
import logging
import random
import time

import requests

from .base import ScraperBase
from .workke import (
    DEFAULT_HEADERS,
    DESCRIPTIVE_UA,
    matches_keywords,
    normalize_date,
    within_days,
)

lgr = logging.getLogger()

DEFAULT_TENANTS = [
    {
        "key": "wfp",
        "label": "WFP",
        "source": "Workday/WFP",
        "host": "wd3.myworkdaysite.com",
        "tenant": "wfp",
        "site": "job_openings",
        # myworkdaysite.com sites live under /en-US/recruiting/{tenant}/{site}
        "job_base": "https://wd3.myworkdaysite.com/en-US/recruiting/wfp/job_openings",
    },
    {
        "key": "worldvision",
        "label": "World Vision",
        "source": "Workday/World Vision",
        "host": "worldvision.wd1.myworkdayjobs.com",
        "tenant": "worldvision",
        "site": "WorldVisionInternational",
        # myworkdayjobs.com sites live under /en-US/{site}
        "job_base": "https://worldvision.wd1.myworkdayjobs.com/en-US/WorldVisionInternational",
    },
    {
        "key": "fhi",
        "label": "FHI 360",
        "source": "Workday/FHI 360",
        "host": "fhi.wd1.myworkdayjobs.com",
        "tenant": "fhi",
        "site": "FHI_360_External_Career_Portal",
        "job_base": "https://fhi.wd1.myworkdayjobs.com/en-US/FHI_360_External_Career_Portal",
    },
    {
        "key": "unhcr",
        "label": "UNHCR",
        "source": "Workday/UNHCR",
        "host": "unhcr.wd3.myworkdayjobs.com",
        "tenant": "unhcr",
        "site": "External",
        "job_base": "https://unhcr.wd3.myworkdayjobs.com/en-US/External",
    },
    {
        "key": "imf",
        "label": "IMF",
        "source": "Workday/IMF",
        "host": "imf.wd5.myworkdayjobs.com",
        "tenant": "imf",
        "site": "IMF",
        "job_base": "https://imf.wd5.myworkdayjobs.com/en-US/IMF",
        # IMF has no Kenya-based postings in the current public API; fetch its
        # small global board and let keyword matching (title/description) pick
        # relevant roles for the profile.
        "search_text": "",
        "global": True,
    },
]


class WorkdayJobs(ScraperBase):
    """Collect Kenya roles from verified Workday CXS tenants."""

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "Workday"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        # One request per tenant by default; never more than two (rate limits).
        self.max_pages = max(1, min(2, int(self.config.get("max_pages", 1) or 1)))
        self.page_size = max(1, min(20, int(self.config.get("page_size", 20) or 20)))
        self.search_text = str(self.config.get("search_text", "Kenya") or "")
        # Delay between tenants: default 3.5 s (guidance: 2-5 s).
        try:
            self.tenant_delay = float(self.config.get("tenant_delay", 3.5))
        except (TypeError, ValueError):
            self.tenant_delay = 3.5
        if self.tenant_delay < 0:
            self.tenant_delay = 0
        self.max_attempts = max(1, min(3, int(self.config.get("max_attempts", 2) or 2)))
        self.retry_base_delay = float(self.config.get("retry_base_delay", 4.0) or 4.0)
        self.timeout = float(self.config.get("timeout", 25) or 25)
        self.session = requests.Session()
        self.scrape_data = []
        self.tenants = self._resolve_tenants()

    # ------------------------------------------------------------------ config
    def _resolve_tenants(self):
        raw = self.config.get("workday_tenants")
        if not isinstance(raw, list) or not raw:
            return [dict(t) for t in DEFAULT_TENANTS]
        defaults = {t["key"].lower(): t for t in DEFAULT_TENANTS}
        out = []
        for idx, item in enumerate(raw):
            if isinstance(item, str):
                known = defaults.get(item.strip().lower())
                if known:
                    out.append(dict(known))
                continue
            if not isinstance(item, dict):
                continue
            d = dict(item)
            known = defaults.get(str(d.get("key", "")).lower(), {})
            merged = dict(known)
            merged.update({k: v for k, v in d.items() if v not in (None, "")})
            if merged.get("host") and merged.get("tenant") and merged.get("site"):
                merged.setdefault("key", merged["tenant"])
                merged.setdefault("label", merged["key"])
                merged.setdefault("source", f"Workday/{merged['label']}")
                if not merged.get("job_base"):
                    host = merged["host"]
                    if "myworkdaysite.com" in host:
                        merged["job_base"] = (
                            f"https://{host}/en-US/recruiting/"
                            f"{merged['tenant']}/{merged['site']}"
                        )
                    else:
                        merged["job_base"] = f"https://{host}/en-US/{merged['site']}"
                out.append(merged)
            elif idx < len(DEFAULT_TENANTS):
                out.append(dict(DEFAULT_TENANTS[idx]))
        return out or [dict(t) for t in DEFAULT_TENANTS]

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _cxs_url(tenant):
        return (
            f"https://{tenant['host']}/wday/cxs/{tenant['tenant']}/"
            f"{tenant['site']}/jobs"
        )

    @staticmethod
    def _is_kenya(posting):
        """Client-side Kenya filter (Workday search is loose / location-based)."""
        parts = [
            posting.get("locationsText"),
            posting.get("location"),
            posting.get("primaryLocation"),
            posting.get("additionalLocations"),
            posting.get("externalPath"),
        ]
        text = " ".join(str(p) for p in parts if p).lower()
        if "kenya" in text or "nairobi" in text:
            return True
        # Structured fields, when present (e.g. "locationCountry": "KEN").
        try:
            blob = json.dumps(posting, default=str).lower()
        except (TypeError, ValueError):
            return False
        return '"ken"' in blob or '"kenya"' in blob

    @staticmethod
    def _job_identifier(posting):
        bullets = posting.get("bulletFields")
        if isinstance(bullets, list):
            for b in bullets:
                if b and str(b).strip():
                    return str(b).strip()
        for key in ("jobRequisitionId", "requisitionId", "id"):
            val = posting.get(key)
            if val and str(val).strip():
                return str(val).strip()
        ext = str(posting.get("externalPath") or "").strip()
        if ext:
            return ext.rstrip("/").rsplit("/", 1)[-1]
        return str(posting.get("title") or "").strip()

    @staticmethod
    def _job_id(host, identifier):
        digest = hashlib.sha1(f"{host}|{identifier}".encode("utf-8")).hexdigest()[:16]
        return f"workday-{digest}"

    @staticmethod
    def _job_url(tenant, posting):
        base = tenant["job_base"].rstrip("/")
        ext = str(posting.get("externalPath") or "").strip()
        if not ext:
            return base
        if not ext.startswith("/"):
            ext = "/" + ext
        return base + ext

    @staticmethod
    def _description(posting, tenant):
        """Listing data only (no detail fetch, to stay polite/rate-limit safe)."""
        parts = []
        title = str(posting.get("title") or "").strip()
        if title:
            parts.append(title)
        loc = str(posting.get("locationsText") or "").strip()
        if loc:
            parts.append(f"Location: {loc}")
        posted = str(posting.get("postedOn") or "").strip()
        if posted:
            parts.append(posted)
        for key in ("jobFamilyGroup", "jobFamily", "timeType", "remoteType",
                    "startDate", "endDate", "jobRequisitionId"):
            val = posting.get(key)
            if val not in (None, ""):
                parts.append(f"{key}: {val}")
        bullets = posting.get("bulletFields")
        if isinstance(bullets, list):
            for b in bullets:
                if b and str(b).strip():
                    parts.append(str(b).strip())
        if not parts:
            parts.append(tenant.get("label", ""))
        return " — ".join(p for p in parts if p)

    @staticmethod
    def _retry_after_seconds(resp):
        raw = resp.headers.get("Retry-After") if resp is not None else None
        if not raw:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------------ network
    def _post_jobs(self, tenant, payload):
        """POST to CXS with conservative retry/backoff.

        Returns (data_dict_or_None, status_label).  status_label is one of
        ``ok``, ``rate_limited``, ``error``.
        """
        url = self._cxs_url(tenant)
        headers = dict(DEFAULT_HEADERS)
        headers.update({
            "User-Agent": DESCRIPTIVE_UA,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Referer": tenant["job_base"],
            "Origin": f"https://{tenant['host']}",
        })
        last_status = "error"
        for attempt in range(self.max_attempts):
            try:
                resp = self.session.post(
                    url, json=payload, headers=headers, timeout=self.timeout
                )
            except requests.RequestException as exc:
                last_status = "error"
                if attempt < self.max_attempts - 1:
                    wait = min(20.0, self.retry_base_delay * (2 ** attempt)) + random.uniform(0, 0.5)
                    lgr.info("Workday/%s: request error (%s); retry %d/%d in %.1fs",
                             tenant.get("label"), exc, attempt + 1,
                             self.max_attempts, wait)
                    time.sleep(wait)
                    continue
                lgr.warning("Workday/%s: request failed: %s", tenant.get("label"), exc)
                return None, last_status

            status = resp.status_code
            if status == 200:
                try:
                    data = resp.json()
                except ValueError:
                    lgr.warning("Workday/%s: invalid JSON response", tenant.get("label"))
                    return None, "error"
                if not isinstance(data, dict):
                    lgr.warning("Workday/%s: unexpected JSON payload", tenant.get("label"))
                    return None, "error"
                return data, "ok"

            if status == 429 or 500 <= status < 600:
                last_status = "rate_limited" if status == 429 else "error"
                if attempt < self.max_attempts - 1:
                    retry_after = self._retry_after_seconds(resp)
                    if retry_after is not None:
                        wait = max(1.0, min(20.0, retry_after))
                    else:
                        wait = min(20.0, self.retry_base_delay * (2 ** attempt))
                        wait += random.uniform(0, 0.5)
                    lgr.info("Workday/%s: HTTP %s; retry %d/%d in %.1fs",
                             tenant.get("label"), status, attempt + 1,
                             self.max_attempts, wait)
                    time.sleep(wait)
                    continue
                if status == 429:
                    lgr.warning("Workday/%s: rate-limited (HTTP 429); skipping tenant",
                                tenant.get("label"))
                else:
                    lgr.warning("Workday/%s: HTTP %s; skipping tenant",
                                tenant.get("label"), status)
                return None, last_status

            # Other 4xx: do not retry.
            lgr.warning("Workday/%s: HTTP %s (not retrying)", tenant.get("label"), status)
            return None, "error"
        return None, last_status

    # ------------------------------------------------------------------ scrape
    def _fetch_tenant(self, tenant):
        jobs = []
        seen_ids = set()
        search_text = tenant.get("search_text", self.search_text)
        total = None
        offset = 0
        for page in range(1, self.max_pages + 1):
            payload = {
                "appliedFacets": {},
                "limit": self.page_size,
                "offset": offset,
                "searchText": search_text,
            }
            data, status = self._post_jobs(tenant, payload)
            if data is None:
                if status == "rate_limited":
                    lgr.warning("Workday/%s: no results this run (rate-limited)",
                                tenant.get("label"))
                break
            postings = data.get("jobPostings")
            if not isinstance(postings, list):
                lgr.warning("Workday/%s: response has no jobPostings list",
                            tenant.get("label"))
                break
            if total is None:
                total = data.get("total")
                lgr.info("Workday/%s: total %s match(es) for %r",
                         tenant.get("label"), total, search_text)
            lgr.info("Workday/%s: page %d -> %d posting(s)",
                     tenant.get("label"), page, len(postings))
            if not postings:
                break

            for posting in postings:
                if not isinstance(posting, dict):
                    continue
                if not tenant.get("global") and not self._is_kenya(posting):
                    continue
                title = str(posting.get("title") or "").strip()
                if not title:
                    continue
                date_posted = normalize_date(posting.get("postedOn"))
                if self.days_limit and date_posted and not within_days(date_posted, self.days_limit):
                    continue
                location = str(posting.get("locationsText") or "").strip() or "Kenya"
                identifier = self._job_identifier(posting)
                job_id = self._job_id(tenant["host"], identifier)
                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)
                description = self._description(posting, tenant)
                combined = " ".join([title, tenant.get("label", ""), location, description])
                if self.keywords and not matches_keywords(combined, self.keywords):
                    continue
                jobs.append({
                    "title": title,
                    "company": tenant.get("label", ""),
                    "location": location,
                    "url": self._job_url(tenant, posting),
                    "date_posted": date_posted,
                    "source": tenant.get("source", f"Workday/{tenant.get('label', '')}"),
                    "description": description,
                    "job_id": job_id,
                })

            offset += len(postings)
            if len(postings) < self.page_size:
                break
            try:
                if total is not None and offset >= int(total):
                    break
            except (TypeError, ValueError):
                pass
        return jobs

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        results = []
        for idx, tenant in enumerate(self.tenants):
            try:
                tenant_jobs = self._fetch_tenant(tenant)
            except Exception as exc:  # keep partial results if one tenant breaks
                lgr.warning("Workday/%s: unexpected error: %s",
                            tenant.get("label"), exc)
                tenant_jobs = []
            if tenant_jobs:
                lgr.info("Workday/%s: %d Kenya job(s) kept after filters",
                         tenant.get("label"), len(tenant_jobs))
            results.extend(tenant_jobs)
            if idx < len(self.tenants) - 1 and self.tenant_delay:
                time.sleep(self.tenant_delay)
        self.scrape_data = results
        lgr.info("WorkdayJobs: %d jobs", len(results))
        return self.scrape_data
