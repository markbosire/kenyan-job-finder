"""Oracle Recruiting Cloud public JSON API scraper (Safaricom, UNDP, Save the Children, CRS)."""
import json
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

DEFAULT_TENANTS = [
    {
        "key": "safaricom",
        "label": "Safaricom",
        "source": "Oracle/Safaricom",
        "host": "egjd.fa.us6.oraclecloud.com",
        "site": "CX",
    },
    {
        "key": "undp",
        "label": "UNDP",
        "source": "Oracle/UNDP",
        "host": "estm.fa.em2.oraclecloud.com",
        "site": "CX_1",
    },
    {
        "key": "save",
        "label": "Save the Children",
        "source": "Oracle/Save the Children",
        "host": "hcri.fa.em2.oraclecloud.com",
        "site": "CX_1",
    },
    {
        "key": "crs",
        "label": "CRS",
        "source": "Oracle/CRS",
        "host": "eipn.fa.us2.oraclecloud.com",
        "site": "CX_1",
    },
]


class OracleJobs(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "OracleJobs"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.max_details = max(0, int(self.config.get("max_details", 20) or 20))
        self.request_delay = float(self.config.get("request_delay", 0.3) or 0)
        self.session = requests.Session()
        self.scrape_data = []
        tenants = self.config.get("oracle_tenants")
        if isinstance(tenants, list) and tenants:
            resolved = []
            for idx, t in enumerate(tenants):
                if isinstance(t, str):
                    t = dict(DEFAULT_TENANTS[idx % len(DEFAULT_TENANTS)], key=t, source=f"Oracle/{t}",
                             label=t, host=t)
                if not isinstance(t, dict):
                    continue
                d = dict(t)
                d.setdefault("key", d.get("host", f"tenant{idx}").split(".")[0])
                d.setdefault("label", d.get("key"))
                d.setdefault("source", f"Oracle/{d.get('label')}")
                if d.get("host") and d.get("site"):
                    resolved.append(d)
            self.tenants = resolved
        else:
            self.tenants = [dict(t) for t in DEFAULT_TENANTS]

    @staticmethod
    def _requisitions_from_payload(data):
        reqs = []
        if not isinstance(data, dict):
            return reqs
        items = data.get("items") or []
        for item in items:
            if isinstance(item, dict):
                inner = item.get("requisitionList")
                if isinstance(inner, list):
                    reqs.extend(inner)
                elif item.get("Id") and item.get("Title"):
                    reqs.append(item)
        if not reqs and data.get("requisitionList"):
            reqs.extend(data["requisitionList"])
        return reqs

    @staticmethod
    def _is_kenya(req):
        try:
            if str(req.get("PrimaryLocationCountry") or "").upper() == "KE":
                return True
        except Exception:
            pass
        check_fields = [
            req.get("PrimaryLocation"),
            req.get("Location"),
            req.get("workLocation"),
            req.get("secondaryLocations"),
            req.get("otherWorkLocations"),
        ]
        text = " ".join(str(x) for x in check_fields if x)
        low = text.lower()
        if "kenya" in low or "nairobi" in low:
            return True
        # Also catch structured country codes in nested locations.
        try:
            blob = json.dumps(check_fields, default=str)
            if '"KE"' in blob or '"Kenya"' in blob or "kenya" in blob.lower():
                return True
        except (TypeError, ValueError):
            pass
        return False

    @staticmethod
    def _location_text(req):
        loc = str(req.get("PrimaryLocation") or req.get("Location") or "").strip()
        secondary = req.get("secondaryLocations") or []
        names = []
        if isinstance(secondary, list):
            for item in secondary:
                if isinstance(item, dict):
                    val = (item.get("LocationName") or item.get("locationName")
                           or item.get("Name") or item.get("name") or "")
                    if val:
                        names.append(str(val))
                elif isinstance(item, str) and item.strip():
                    names.append(item.strip())
        if not loc and names:
            loc = ", ".join(dict.fromkeys(names))
        return loc

    def _list_url(self, tenant):
        return f"https://{tenant['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"

    def _detail_url(self, tenant):
        return f"https://{tenant['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"

    def _fetch_tenant(self, tenant, detail_budget_left):
        """Return (jobs, detail_fetches_used)."""
        params = {
            "onlyData": "true",
            "expand": "requisitionList.secondaryLocations",
            "finder": f"findReqs;siteNumber={tenant['site']},limit=200,offset=0,sortBy=POSTING_DATES_DESC",
        }
        resp = http_get(self._list_url(tenant), params=params,
                        headers={"Accept": "application/json"}, session=self.session, logger=lgr)
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            lgr.warning("Oracle/%s: list request failed", tenant.get("label"))
            return [], 0
        try:
            data = resp.json()
        except ValueError:
            lgr.warning("Oracle/%s: invalid JSON list response", tenant.get("label"))
            return [], 0
        reqs = self._requisitions_from_payload(data)
        lgr.info("Oracle/%s: %d requisitions listed", tenant.get("label"), len(reqs))
        jobs = []
        used = 0
        for req in reqs:
            if not self._is_kenya(req):
                continue
            req_id = req.get("Id") or req.get("RequisitionId")
            if not req_id:
                continue
            title = str(req.get("Title") or "").strip()
            date_posted = normalize_date(req.get("PostedDate"))
            if self.days_limit and date_posted and not within_days(date_posted, self.days_limit):
                continue
            location = self._location_text(req)
            short_desc = clean_html(req.get("ShortDescriptionStr"))

            description = short_desc
            if used < detail_budget_left:
                detail_params = {
                    "onlyData": "true",
                    "expand": "all",
                    "finder": f'ById;Id="{req_id}",siteNumber={tenant["site"]}',
                }
                dresp = http_get(self._detail_url(tenant), params=detail_params,
                                 headers={"Accept": "application/json"},
                                 session=self.session, logger=lgr)
                used += 1
                if self.request_delay:
                    time.sleep(self.request_delay)
                if dresp is not None:
                    try:
                        ddata = dresp.json()
                    except ValueError:
                        ddata = {}
                    items = ddata.get("items") if isinstance(ddata, dict) else None
                    detail = items[0] if isinstance(items, list) and items else None
                    if isinstance(detail, dict):
                        d_title = str(detail.get("Title") or "").strip()
                        if d_title:
                            title = d_title
                        parts = []
                        for key in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                    "ExternalQualificationsStr"):
                            text = clean_html(detail.get(key))
                            if text:
                                parts.append(text)
                        if parts:
                            description = "\n\n".join(parts)
                        d_date = normalize_date(
                            detail.get("ExternalPostedStartDate") or detail.get("PostedDate")
                        )
                        if d_date:
                            date_posted = d_date
                        d_loc = detail.get("PrimaryLocation")
                        if isinstance(d_loc, str) and d_loc.strip():
                            location = d_loc.strip()

            if self.days_limit and date_posted and not within_days(date_posted, self.days_limit):
                continue
            final_text = " ".join([title, description, location, tenant.get("label", "")])
            if self.keywords and not matches_keywords(final_text, self.keywords):
                continue
            jobs.append({
                "title": title,
                "company": tenant.get("label", ""),
                "location": location,
                "url": (f"https://{tenant['host']}/hcmUI/CandidateExperience/en/sites/"
                        f"{tenant['site']}/job/{req_id}"),
                "date_posted": date_posted,
                "source": tenant["source"],
                "description": description,
                "job_id": f"oracle-{tenant['key']}-{req_id}",
            })
        return jobs, used

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        results = []
        remaining_details = self.max_details
        for idx, tenant in enumerate(self.tenants):
            jobs, used = self._fetch_tenant(tenant, remaining_details)
            remaining_details = max(0, remaining_details - used)
            results.extend(jobs)
            if idx < len(self.tenants) - 1 and self.request_delay:
                time.sleep(self.request_delay)
        self.scrape_data = results
        lgr.info("OracleJobs: %d jobs", len(results))
        return self.scrape_data
