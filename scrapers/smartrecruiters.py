"""SmartRecruiters public postings API scraper (Amref Health Africa, PSI/HealthXPartners)."""
import logging
import time

import requests

from .base import ScraperBase
from .workke import (
    clean_html,
    http_get,
    matches_keywords,
    normalize_date,
    within_days,
)

lgr = logging.getLogger()

DEFAULT_COMPANIES = [
    {
        "token": "AmrefHealthAfrica4",
        "source": "SmartRecruiters/Amref",
        "label": "Amref Health Africa",
    },
    {
        "token": "HealthXPartners",
        "source": "SmartRecruiters/PSI",
        "label": "HealthX Partners (PSI)",
    },
]


class SmartRecruiters(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "SmartRecruiters"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_pages = max(1, int(self.config.get("max_pages", 2) or 2))
        self.max_details = max(0, int(self.config.get("max_details", 30) or 30))
        self.request_delay = float(self.config.get("request_delay", 0.25) or 0)
        self.session = requests.Session()
        self.scrape_data = []
        self.companies = self._resolve_companies()

    def _resolve_companies(self):
        raw = None
        for key in ("smartrecruiters_companies", "sr_companies", "companies"):
            if self.config.get(key):
                raw = self.config[key]
                break
        if not raw:
            return [dict(c) for c in DEFAULT_COMPANIES]
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.split(",") if x.strip()]
        if not isinstance(raw, (list, tuple)):
            return [dict(c) for c in DEFAULT_COMPANIES]
        defaults = {c["token"].lower(): c for c in DEFAULT_COMPANIES}
        out = []
        for item in raw:
            if isinstance(item, str):
                token = item.strip()
                if not token:
                    continue
                known = defaults.get(token.lower())
                if known:
                    out.append(dict(known))
                else:
                    out.append({
                        "token": token,
                        "source": f"SmartRecruiters/{token}",
                        "label": token,
                    })
            elif isinstance(item, dict):
                token = str(item.get("token") or item.get("company") or "").strip()
                if not token:
                    continue
                known = defaults.get(token.lower(), {})
                label = str(item.get("label") or item.get("name") or known.get("label") or token).strip()
                source = str(item.get("source") or known.get("source") or f"SmartRecruiters/{token}").strip()
                out.append({"token": token, "source": source, "label": label})
        return out or [dict(c) for c in DEFAULT_COMPANIES]

    @staticmethod
    def _is_kenya(posting):
        loc = posting.get("location") or {}
        if not isinstance(loc, dict):
            return "kenya" in str(loc).lower() or "nairobi" in str(loc).lower()
        country = str(loc.get("country") or "").strip().lower()
        if country in ("ke", "kenya"):
            return True
        full = str(loc.get("fullLocation") or "").lower()
        if "kenya" in full or "nairobi" in full:
            return True
        return False

    @staticmethod
    def _location_text(posting):
        loc = posting.get("location") or {}
        if isinstance(loc, dict):
            full = str(loc.get("fullLocation") or "").strip()
            if full:
                return full
            parts = [str(loc.get(k) or "").strip() for k in ("city", "region", "country")]
            parts = [p for p in parts if p and p.lower() not in ("ke", "kenya")]
            if parts:
                return ", ".join(parts) + ", Kenya"
        return "Kenya"

    def _listing_text(self, posting):
        location = self._location_text(posting)
        parts = [
            str(posting.get("name") or ""),
            location,
            str(posting.get("refNumber") or ""),
        ]
        for key in ("department", "function", "industry", "typeOfEmployment", "experienceLevel"):
            obj = posting.get(key)
            if isinstance(obj, dict):
                parts.append(str(obj.get("label") or ""))
            elif obj:
                parts.append(str(obj))
        cf = posting.get("customField")
        if isinstance(cf, list):
            for field in cf:
                if isinstance(field, dict) and field.get("value"):
                    parts.append(str(field.get("value")))
        return " ".join(p for p in parts if p)

    def _fetch_detail(self, token, posting_id):
        url = f"https://api.smartrecruiters.com/v1/companies/{token}/postings/{posting_id}"
        resp = http_get(url, headers={"Accept": "application/json"},
                        session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            return {}
        try:
            data = resp.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _detail_description(detail):
        job_ad = detail.get("jobAd") if isinstance(detail, dict) else None
        sections = job_ad.get("sections") if isinstance(job_ad, dict) else None
        parts = []
        if isinstance(sections, dict):
            for key in ("companyDescription", "jobDescription", "qualifications",
                        "additionalInformation"):
                sec = sections.get(key)
                if isinstance(sec, dict):
                    text = clean_html(sec.get("text"))
                    if text:
                        parts.append(text)
            for key, sec in sections.items():
                if key in ("companyDescription", "jobDescription", "qualifications",
                           "additionalInformation"):
                    continue
                if isinstance(sec, dict):
                    text = clean_html(sec.get("text"))
                    if text:
                        parts.append(text)
        elif isinstance(sections, list):
            for sec in sections:
                if isinstance(sec, dict):
                    text = clean_html(sec.get("text"))
                    if text:
                        parts.append(text)
        return "\n\n".join(parts)

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        results = []
        detail_count = 0
        for idx, company in enumerate(self.companies):
            token = company["token"]
            list_url = f"https://api.smartrecruiters.com/v1/companies/{token}/postings"
            offset = 0
            total_fetched = 0
            total_found = None
            for page in range(1, self.max_pages + 1):
                params = {"limit": 100, "offset": offset}
                resp = http_get(list_url, params=params,
                                headers={"Accept": "application/json"},
                                session=self.session, logger=lgr)
                if self.request_delay:
                    time.sleep(self.request_delay)
                if resp is None:
                    lgr.warning("SmartRecruiters/%s: list request failed", company["source"])
                    break
                try:
                    data = resp.json()
                except ValueError:
                    lgr.warning("SmartRecruiters/%s: invalid JSON list", company["source"])
                    break
                content = data.get("content") if isinstance(data, dict) else None
                if not isinstance(content, list) or not content:
                    break
                if total_found is None:
                    total_found = data.get("totalFound")
                lgr.info("SmartRecruiters/%s: page %d -> %d postings",
                         company["source"], page, len(content))
                for posting in content:
                    if not isinstance(posting, dict):
                        continue
                    posting_id = posting.get("id")
                    if not posting_id or not self._is_kenya(posting):
                        continue
                    date_posted = normalize_date(posting.get("releasedDate"))
                    if self.days_limit and date_posted and not within_days(date_posted, self.days_limit):
                        continue
                    title = str(posting.get("name") or "").strip()
                    if not title:
                        continue
                    location = self._location_text(posting)
                    listing_text = self._listing_text(posting)
                    description = ""
                    url = ""
                    if detail_count < self.max_details:
                        detail = self._fetch_detail(token, posting_id)
                        detail_count += 1
                        if detail:
                            description = self._detail_description(detail)
                            title = str(detail.get("name") or title).strip()
                            d_date = normalize_date(detail.get("releasedDate"))
                            if d_date:
                                date_posted = d_date
                            d_company = detail.get("company")
                            if isinstance(d_company, dict) and d_company.get("name"):
                                listing_text += " " + str(d_company.get("name"))
                            if detail.get("postingUrl"):
                                url = str(detail["postingUrl"]).strip()
                    if not url:
                        url = f"https://jobs.smartrecruiters.com/{token}/{posting_id}"
                    company_name = company.get("label", "")
                    c_obj = posting.get("company")
                    if isinstance(c_obj, dict) and c_obj.get("name"):
                        company_name = str(c_obj["name"]).strip()
                    if self.days_limit and date_posted and not within_days(date_posted, self.days_limit):
                        continue
                    combined = " ".join([title, company_name, location, listing_text, description])
                    if self.keywords and not matches_keywords(combined, self.keywords):
                        continue
                    results.append({
                        "title": title,
                        "company": company_name,
                        "location": location,
                        "url": url,
                        "date_posted": date_posted,
                        "source": company["source"],
                        "description": description or listing_text,
                        "job_id": f"smartrecruiters-{token}-{posting_id}",
                    })
                total_fetched += len(content)
                if len(content) < 100:
                    break
                if total_found is not None and total_fetched >= int(total_found or 0):
                    break
                offset += 100
            if idx < len(self.companies) - 1 and self.request_delay:
                time.sleep(self.request_delay)

        self.scrape_data = results
        lgr.info("SmartRecruiters: %d jobs (%d detail fetches)", len(results), detail_count)
        return self.scrape_data
