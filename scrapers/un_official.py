"""Official UN / global organisation job sources (public APIs and HTML).

Sources in this module:
* UN Careers (careers.un.org public JSON API; also UNEP/OCHA/OHCHR/UN-Habitat/UNODC)
* ITC (same UN Careers API filtered to International Trade Centre)
* UN Volunteers / UVP (app.unv.org public DOA search JSON)
* SuccessFactors career sites: ILO, UNESCO, ITU, UNIDO (public RSS feeds)
* Taleo career sites: FAO, WHO, IAEA, WIPO (public job-board search JSON)
* UNOPS careers (public server-rendered search/detail HTML)
* UNAIDS e-recruitment XML feeds
* IFAD e-recruitment (maintenance-aware PeopleSoft HTML fallback)

Only public endpoints are used; no login, cookies, or CAPTCHA solving.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests
from bs4 import BeautifulSoup

from .base import ScraperBase
from .un_common import (
    is_kenya_or_remote,
    mentions_kenya,
    select_jobs,
)
from .workke import (
    DEFAULT_HEADERS,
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

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _browser_headers(extra=None):
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if extra:
        headers.update(extra)
    return headers


def _short_hash(value, length=16):
    return hashlib.sha1(str(value).encode("utf-8")).hexdigest()[:length]


def _strip_query(url):
    try:
        parts = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        return str(url or "")


def _title_case_location(value):
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    if text.isupper():
        return text.title()
    return text


# ============================================================================
# UN Careers + ITC (careers.un.org public API)
# ============================================================================
DEPT_LABELS = {
    "United Nations Environment Programme": "UNEP",
    "United Nations Human Settlements Programme": "UN-Habitat",
    "Office of the High Commissioner for Human Rights": "OHCHR",
    "Office for the Coordination of Humanitarian Affairs": "OCHA",
    "United Nations Office on Drugs and Crime": "UNODC",
    "United Nations Office at Nairobi": "UNON",
    "International Trade Centre": "ITC",
    "United Nations Secretariat": "UN Secretariat",
}


class _UNCareersAPI(ScraperBase):
    API_URL = "https://careers.un.org/api/public/opening/jo/list/filteredV2/en"

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.timeout = float(self.config.get("timeout", 35) or 35)
        try:
            self.max_global = max(0, int(self.config.get("max_global", 25)))
        except (TypeError, ValueError):
            self.max_global = 25
        self.session = requests.Session()
        self.scrape_data = []

    def _fetch_listings(self):
        headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://careers.un.org",
            "Referer": "https://careers.un.org/jobs",
        }
        items = []
        page = 0
        total = None
        while page < 5:
            payload = {
                "filterConfig": {"jle": [], "jc": []},
                "pagination": {
                    "page": page,
                    "itemPerPage": 500,
                    "sortBy": "startDate",
                    "sortDirection": -1,
                },
            }
            try:
                resp = self.session.post(
                    self.API_URL, headers=headers, json=payload, timeout=self.timeout
                )
            except requests.RequestException as exc:
                lgr.warning("%s: UN Careers API request failed: %s", self.name, exc)
                break
            if resp.status_code != 200:
                lgr.warning("%s: UN Careers API HTTP %s", self.name, resp.status_code)
                break
            try:
                data = (resp.json() or {}).get("data") or {}
            except ValueError:
                lgr.warning("%s: UN Careers API returned invalid JSON", self.name)
                break
            page_items = data.get("list") or []
            if total is None:
                total = data.get("count")
            items.extend(page_items)
            if not page_items:
                break
            if total is not None and len(items) >= int(total):
                break
            page += 1
        return items

    @staticmethod
    def _dept_name(job):
        dept = job.get("dept")
        if isinstance(dept, dict):
            return str(dept.get("name") or "").strip()
        if isinstance(dept, list):
            for item in dept:
                if isinstance(item, dict) and item.get("name"):
                    return str(item["name"]).strip()
        return ""

    @staticmethod
    def _locations(job):
        out = []
        for item in job.get("dutyStation") or []:
            if isinstance(item, dict):
                value = item.get("description") or item.get("name") or ""
            else:
                value = item
            value = _title_case_location(value)
            if value and value not in out:
                out.append(value)
        return "; ".join(out)

    def _parse_job(self, job, *, source, prefix, company, url_base):
        job_id_raw = job.get("jobId")
        title = str(job.get("jobTitle") or job.get("postingTitle") or "").strip()
        if not job_id_raw or not title:
            return None
        job_id = str(job_id_raw)
        desc = clean_html(job.get("jobDescription") or "")
        deadline = normalize_date(job.get("endDate"))
        date_posted = normalize_date(job.get("startDate"))
        meta = []
        if deadline:
            meta.append(f"Application deadline: {deadline}")
        dept = self._dept_name(job)
        if dept:
            meta.append(f"Department: {dept}")
        level = job.get("jobLevel")
        if level:
            meta.append(f"Level: {level}")
        jf = job.get("jf")
        if isinstance(jf, dict) and jf.get("Name"):
            meta.append(f"Job family: {jf.get('Name')}")
        description = "\n".join(meta)
        if desc:
            description = (description + "\n\n" + desc).strip()
        return {
            "title": title,
            "company": company,
            "location": self._locations(job),
            "url": url_base.format(job_id=job_id),
            "date_posted": date_posted,
            "source": source,
            "description": description[:8000],
            "job_id": f"{prefix}-{job_id}",
        }


class UNCareers(_UNCareersAPI):
    def __init__(self, config=None):
        super().__init__(config)
        self.name = "UNCareers"

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        items = self._fetch_listings()
        jobs = []
        for item in items:
            if not isinstance(item, dict):
                continue
            dept = self._dept_name(item)
            if dept == "International Trade Centre":
                # Dedicated ITC source handles these to avoid duplicate rows.
                continue
            company = DEPT_LABELS.get(dept, dept or "United Nations")
            job = self._parse_job(
                item,
                source="UN Careers",
                prefix="un-careers",
                company=company,
                url_base="https://careers.un.org/jobSearchDescription/{job_id}?language=en",
            )
            if job:
                jobs.append(job)
        lgr.info("UN Careers: %d open listing(s) parsed", len(jobs))
        self.scrape_data = select_jobs(
            jobs,
            self.keywords,
            self.days_limit,
            include_global_title_matches=True,
            max_global=self.max_global,
            source_name="UN Careers",
            logger=lgr,
        )
        lgr.info("UN Careers: %d job(s)", len(self.scrape_data))
        return self.scrape_data


class ITCJobs(_UNCareersAPI):
    """International Trade Centre roles (published via UN Careers API)."""

    def __init__(self, config=None):
        super().__init__(config)
        self.name = "ITC"

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        items = self._fetch_listings()
        jobs = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if self._dept_name(item) != "International Trade Centre":
                continue
            job = self._parse_job(
                item,
                source="ITC",
                prefix="itc",
                company="International Trade Centre",
                url_base="https://careers.un.org/jobSearchDescription/{job_id}?language=en",
            )
            if job:
                jobs.append(job)
        # ITC has only a handful of open roles globally; keep keyword-matched
        # roles even when based outside Kenya.
        self.scrape_data = select_jobs(
            jobs,
            self.keywords,
            self.days_limit,
            assume_kenya=True,
            max_global=200,
            source_name="ITC",
            logger=lgr,
        )
        lgr.info("ITC: %d job(s)", len(self.scrape_data))
        return self.scrape_data


# ============================================================================
# UN Volunteers (app.unv.org public DOA JSON API)
# ============================================================================
class UNVolunteers(ScraperBase):
    BASE_URL = "https://app.unv.org"
    SEARCH_URL = "https://app.unv.org/api/doa/doa/SearchDoaAsyncByAzureCognitive"
    DETAIL_URL = "https://app.unv.org/api/doa/doa/{id}"

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "UNVolunteers"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.timeout = float(self.config.get("timeout", 30) or 30)
        self.max_details = max(0, int(self.config.get("max_details", 15) or 15))
        try:
            self.max_global = max(0, int(self.config.get("max_global", 20)))
        except (TypeError, ValueError):
            self.max_global = 20
        self.session = requests.Session()
        self.scrape_data = []

    @staticmethod
    def _label(value):
        if isinstance(value, dict):
            for key in ("label", "shortDescription", "longDescription", "name"):
                val = value.get(key)
                if val:
                    return str(val).strip()
            inner = value.get("value")
            if isinstance(inner, dict):
                return str(inner.get("code") or "").strip()
            return ""
        return str(value or "").strip()

    @staticmethod
    def _clean(value):
        text = str(value or "")
        text = text.replace("\u200b", "").replace("\ufeff", "")
        if "<" in text and ">" in text:
            text = clean_html(text)
        return " ".join(text.split())

    def _location(self, record):
        country = self._label(record.get("country"))
        stations = []
        for item in record.get("dutyStations") or []:
            label = self._label(item)
            if label and label not in stations:
                stations.append(label)
        work = self._label(record.get("workLocation"))
        vtype = self._label(record.get("volunteerType"))
        if work and work.lower() in ("remote", "home based", "home-based"):
            # Remote National UN Volunteer assignments are tied to the
            # volunteer's country of nationality; only treat them as local
            # for Kenya. International remote roles stay open globally.
            if vtype.lower() == "national" and country and country.lower() != "kenya":
                return f"{country} (National)"
            return f"Remote - {country}" if country else "Remote"
        bits = []
        if stations:
            bits.append(", ".join(stations))
        if country and (not stations or country.lower() not in [s.lower() for s in stations]):
            bits.append(country)
        return ", ".join(bits)

    def _description(self, record):
        parts = []
        host = record.get("hostEntity")
        if isinstance(host, dict) and host.get("name"):
            parts.append(f"Host entity: {host.get('name')}")
        for label, key in (
            ("Volunteer type", "volunteerType"),
            ("Category", "categoryName"),
            ("Work arrangement", "workArrangement"),
            ("Assignment duration", "assignmentDuration"),
            ("Work location", "workLocation"),
            ("SDG", "sdgType"),
        ):
            val = self._label(record.get(key))
            if val and val != "-":
                parts.append(f"{label}: {val}")
        areas = []
        for item in record.get("expertiseAreas") or []:
            label = self._label(item)
            if label and label != "-" and label not in areas:
                areas.append(label)
        if areas:
            parts.append("Areas of expertise: " + ", ".join(areas))
        deadline = normalize_date(record.get("sourcingEndDate"))
        if deadline:
            parts.append(f"Application deadline: {deadline}")
        duration = record.get("duration")
        if duration:
            try:
                days = int(duration)
                parts.append(f"Duration: {days} day(s)")
            except (TypeError, ValueError):
                pass
        head = "\n".join(parts)

        detail_parts = []
        for key, label in (
            ("context", "Context"),
            ("taskDescription", "Task description"),
            ("oportunityTasks", "Tasks"),
            ("requiredEducation", "Required education"),
            ("requiredExperience", "Required experience (years)"),
            ("requiredSkillExperience", "Required skills and experience"),
            ("competency", "Competencies"),
            ("livingConditions", "Living conditions"),
            ("additionalEligibilityCriteria", "Additional eligibility criteria"),
            ("organizationMission", "Organization mission"),
        ):
            raw = record.get(key)
            if raw in (None, "", [], {}):
                continue
            if isinstance(raw, dict):
                raw = self._label(raw) or raw.get("description") or ""
            text = self._clean(raw)
            if text:
                detail_parts.append(f"{label}: {text}")
        body = "\n\n".join(detail_parts)
        return (head + ("\n\n" + body if body else "")).strip()[:8000]

    def _fetch_all(self):
        headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "application/json",
            "Content-Type": "application/json-patch+json",
            "Origin": "https://app.unv.org",
            "Referer": "https://app.unv.org/",
        }
        records = []
        skip = 0
        take = 200
        total = None
        while len(records) < 1200:
            try:
                resp = self.session.post(
                    self.SEARCH_URL, headers=headers,
                    json={"take": take, "skip": skip}, timeout=self.timeout,
                )
            except requests.RequestException as exc:
                lgr.warning("UN Volunteers: search request failed: %s", exc)
                break
            if resp.status_code != 200:
                lgr.warning("UN Volunteers: search HTTP %s", resp.status_code)
                break
            try:
                value = (resp.json() or {}).get("value") or {}
            except ValueError:
                lgr.warning("UN Volunteers: invalid JSON response")
                break
            batch = value.get("result") or []
            if total is None:
                total = value.get("total")
                lgr.info("UN Volunteers: %s assignment(s) listed", total)
            if not batch:
                break
            records.extend(batch)
            skip += len(batch)
            if total is not None and len(records) >= int(total):
                break
        return records

    def _fetch_detail(self, rec_id):
        try:
            resp = self.session.get(
                self.DETAIL_URL.format(id=rec_id),
                headers={"User-Agent": BROWSER_UA, "Accept": "application/json",
                         "Referer": "https://app.unv.org/"},
                timeout=self.timeout,
            )
            if resp.status_code == 200:
                data = (resp.json() or {}).get("value")
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return None

    def _parse_record(self, rec, detail=None):
        merged = dict(rec)
        if isinstance(detail, dict):
            merged.update(detail)
        rid = merged.get("id") or merged.get("doaRequestNo")
        title = self._clean(merged.get("name"))
        if not rid or not title:
            return None
        host = merged.get("hostEntity")
        company = ""
        if isinstance(host, dict):
            company = str(host.get("name") or "").strip()
        company = company or "United Nations Volunteers"
        location = self._location(merged)
        description = self._description(merged)
        # Add a clear youth-volunteer eligibility note if the posting itself
        # mentions the UN Youth Volunteer age range (18-29).
        blob = f"{title} {description}"
        if re.search(r"\byouth\s+volunteer\b|18\s*[-\u2013]\s*29|ages?\s+18", blob, re.I):
            if "18" not in description or "29" not in description:
                description = (description + "\n\nUN Youth Volunteer assignments are generally for ages 18-29.").strip()[:8000]
        return {
            "title": title,
            "company": company,
            "location": location,
            "url": f"https://app.unv.org/opportunities/{rid}",
            "date_posted": normalize_date(merged.get("publishDate")),
            "source": "UN Volunteers",
            "description": description,
            "job_id": f"unv-{rid}",
        }

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        records = self._fetch_all()
        jobs = []
        seen = set()
        detail_count = 0
        for rec in records:
            if not isinstance(rec, dict):
                continue
            rid = rec.get("id") or rec.get("doaRequestNo")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            base_job = self._parse_record(rec)
            if not base_job:
                continue
            # Only enrich keyword-matched or local candidates, bounded.
            blob = f"{base_job['title']} {base_job['description']}"
            candidate = (
                not self.keywords
                or matches_keywords(blob, self.keywords)
                or is_kenya_or_remote(base_job.get("location"))
            )
            detail = None
            if candidate and detail_count < self.max_details:
                detail = self._fetch_detail(rid)
                detail_count += 1
                if detail:
                    enriched = self._parse_record(rec, detail=detail)
                    if enriched:
                        base_job = enriched
            jobs.append(base_job)
        lgr.info("UN Volunteers: %d assignment(s) parsed (%d detail fetches)",
                 len(jobs), detail_count)
        self.scrape_data = select_jobs(
            jobs,
            self.keywords,
            self.days_limit,
            include_global_title_matches=True,
            max_global=self.max_global,
            source_name="UN Volunteers",
            logger=lgr,
        )
        lgr.info("UN Volunteers: %d job(s)", len(self.scrape_data))
        return self.scrape_data


# ============================================================================
# SuccessFactors career sites (RSS)
# ============================================================================
class SuccessFactorsJobsBase(ScraperBase):
    BASE_URL = ""
    ORG_NAME = ""
    SOURCE_NAME = ""
    JOB_ID_PREFIX = "sf"

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = self.SOURCE_NAME or self.__class__.__name__
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.timeout = float(self.config.get("timeout", 35) or 35)
        try:
            self.max_global = max(0, int(self.config.get("max_global", 20)))
        except (TypeError, ValueError):
            self.max_global = 20
        self.session = requests.Session()
        self.scrape_data = []

    @staticmethod
    def _rss_location(title, desc_text):
        m = re.search(r"\(([^()]{2,90})\)\s*$", str(title or "").strip())
        if m:
            candidate = m.group(1).strip()
            if not re.search(r"\b(?:position|positions|internship|interns?|months?|years?|re-?advertisement|multiple)\b", candidate, re.I):
                return candidate
        m2 = re.search(
            r"(?:Duty\s+Station|Location|Lieu\s+d['’]affectation|Lugar\s+de\s+destino)"
            r"\s*[:\-]?\s*([^\n]{2,110})",
            desc_text or "", re.I,
        )
        if m2:
            value = re.split(
                r"\s{2,}|(?:Contract\s+type|Job\s+ID|Department|Organization\s+Unit|"
                r"Application\s+deadline|Grade|Duration|Type\s+of\s+contract)\b",
                m2.group(1), maxsplit=1, flags=re.I,
            )[0].strip(" \t,;:-")
            return value
        return ""

    def _parse_rss(self, content):
        jobs = []
        try:
            root = ET.fromstring(content)
        except ET.ParseError as exc:
            lgr.warning("%s: RSS parse error: %s", self.name, exc)
            return jobs
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            if not title or not link:
                continue
            url = _strip_query(link)
            raw_desc = item.findtext("description") or ""
            desc_text = clean_html(raw_desc)
            pub = item.findtext("pubDate") or ""
            location = self._rss_location(title, desc_text)
            m = re.search(r"/job/[^/]+/(\d+)", url)
            job_id = m.group(1) if m else _short_hash(url)
            description = desc_text[:8000]
            if location:
                description = f"Location: {location}\n{description}".strip()
            jobs.append({
                "title": title,
                "company": self.ORG_NAME,
                "location": location,
                "url": url,
                "date_posted": normalize_date(pub),
                "source": self.SOURCE_NAME,
                "description": description[:8000],
                "job_id": f"{self.JOB_ID_PREFIX}-{job_id}",
            })
        return jobs

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        url = f"{self.BASE_URL.rstrip('/')}/services/rss/job/?rows=500"
        try:
            resp = self.session.get(
                url, headers={**DEFAULT_HEADERS, "Accept": "application/rss+xml, application/xml, text/xml, */*"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            lgr.warning("%s: RSS request failed: %s", self.name, exc)
            self.scrape_data = []
            return self.scrape_data
        if resp.status_code != 200:
            lgr.warning("%s: RSS HTTP %s", self.name, resp.status_code)
            self.scrape_data = []
            return self.scrape_data
        jobs = self._parse_rss(resp.content)
        lgr.info("%s: %d RSS item(s) parsed", self.name, len(jobs))
        self.scrape_data = select_jobs(
            jobs,
            self.keywords,
            self.days_limit,
            include_global_title_matches=True,
            max_global=self.max_global,
            source_name=self.name,
            logger=lgr,
        )
        lgr.info("%s: %d job(s)", self.name, len(self.scrape_data))
        return self.scrape_data


class ILOJobs(SuccessFactorsJobsBase):
    BASE_URL = "https://jobs.ilo.org"
    ORG_NAME = "International Labour Organization"
    SOURCE_NAME = "ILO"
    JOB_ID_PREFIX = "ilo"


class UNESCOJobs(SuccessFactorsJobsBase):
    BASE_URL = "https://careers.unesco.org"
    ORG_NAME = "UNESCO"
    SOURCE_NAME = "UNESCO"
    JOB_ID_PREFIX = "unesco"


class ITUJobs(SuccessFactorsJobsBase):
    BASE_URL = "https://jobs.itu.int"
    ORG_NAME = "International Telecommunication Union"
    SOURCE_NAME = "ITU"
    JOB_ID_PREFIX = "itu"


class UNIDOJobs(SuccessFactorsJobsBase):
    BASE_URL = "https://careers.unido.org"
    ORG_NAME = "United Nations Industrial Development Organization"
    SOURCE_NAME = "UNIDO"
    JOB_ID_PREFIX = "unido"


# ============================================================================
# Taleo career sites (FAO, WHO, IAEA, WIPO)
# ============================================================================
TALEO_COUNTRY_CODES = {
    "AT": "Austria", "CH": "Switzerland", "IT": "Italy", "KE": "Kenya",
    "US": "United States", "GB": "United Kingdom", "FR": "France",
    "DE": "Germany", "TH": "Thailand", "PH": "Philippines", "IN": "India",
    "EG": "Egypt", "JO": "Jordan", "LB": "Lebanon", "ZA": "South Africa",
    "ET": "Ethiopia", "TZ": "Tanzania", "UG": "Uganda", "RW": "Rwanda",
    "SO": "Somalia", "SD": "Sudan", "SS": "South Sudan", "NG": "Nigeria",
    "GH": "Ghana", "SN": "Senegal", "CI": "Côte d'Ivoire", "ML": "Mali",
    "ZW": "Zimbabwe", "ZM": "Zambia", "MW": "Malawi", "MZ": "Mozambique",
    "CD": "DR Congo", "CG": "Congo", "CM": "Cameroon", "CF": "Central African Republic",
    "TD": "Chad", "NE": "Niger", "BF": "Burkina Faso", "BJ": "Benin",
    "TG": "Togo", "LR": "Liberia", "SL": "Sierra Leone", "GM": "Gambia",
    "GW": "Guinea-Bissau", "GN": "Guinea", "CV": "Cape Verde",
    "AE": "United Arab Emirates", "SA": "Saudi Arabia", "QA": "Qatar",
    "KW": "Kuwait", "OM": "Oman", "BH": "Bahrain", "IQ": "Iraq",
    "IR": "Iran", "PK": "Pakistan", "BD": "Bangladesh", "NP": "Nepal",
    "LK": "Sri Lanka", "CN": "China", "JP": "Japan", "KR": "Korea",
    "ID": "Indonesia", "MY": "Malaysia", "VN": "Vietnam", "KH": "Cambodia",
    "LA": "Laos", "MM": "Myanmar", "AU": "Australia", "NZ": "New Zealand",
    "CA": "Canada", "MX": "Mexico", "BR": "Brazil", "AR": "Argentina",
    "CL": "Chile", "CO": "Colombia", "PE": "Peru", "BO": "Bolivia",
    "EC": "Ecuador", "VE": "Venezuela", "PA": "Panama", "CR": "Costa Rica",
    "HN": "Honduras", "GT": "Guatemala", "SV": "El Salvador", "NI": "Nicaragua",
    "DO": "Dominican Republic", "HT": "Haiti", "JM": "Jamaica", "CU": "Cuba",
    "TR": "Türkiye", "SY": "Syria", "YE": "Yemen", "PS": "Palestine",
    "AF": "Afghanistan", "UA": "Ukraine", "BY": "Belarus", "RU": "Russia",
    "PL": "Poland", "RO": "Romania", "BG": "Bulgaria", "RS": "Serbia",
    "BA": "Bosnia and Herzegovina", "MK": "North Macedonia", "AL": "Albania",
    "GR": "Greece", "ES": "Spain", "PT": "Portugal", "NL": "Netherlands",
    "BE": "Belgium", "LU": "Luxembourg", "DK": "Denmark", "SE": "Sweden",
    "NO": "Norway", "FI": "Finland", "IE": "Ireland", "IS": "Iceland",
    "CZ": "Czechia", "SK": "Slovakia", "HU": "Hungary", "SI": "Slovenia",
    "HR": "Croatia", "LT": "Lithuania", "LV": "Latvia", "EE": "Estonia",
}


class TaleoJobsBase(ScraperBase):
    HOST = ""
    ORG_NAME = ""
    SOURCE_NAME = ""
    JOB_ID_PREFIX = "taleo"
    GLOBAL_FULLTEXT = False
    PORTALS = []  # list of dicts: url_code, portal

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = self.SOURCE_NAME or self.__class__.__name__
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.timeout = float(self.config.get("timeout", 30) or 30)
        self.request_delay = float(self.config.get("request_delay", 0.2) or 0)
        self.max_pages = max(1, int(self.config.get("max_pages", 5) or 5))
        self.max_details = max(0, int(self.config.get("max_details", 30) or 30))
        try:
            self.max_global = max(0, int(self.config.get("max_global", 15)))
        except (TypeError, ValueError):
            self.max_global = 15
        self.session = requests.Session()
        self.scrape_data = []

    def _search_url(self, portal):
        return (f"{self.HOST}/careersection/rest/jobboard/searchjobs"
                f"?lang=en&portal={portal['portal']}")

    def _headers(self, portal):
        return {
            "User-Agent": BROWSER_UA,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "en-US",
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{self.HOST}/careersection/{portal['url_code']}/jobsearch.ftl",
            "Origin": self.HOST,
            "tz": "GMT+03:00",
            "tzname": "Africa/Nairobi",
            "sec-ch-ua": '"Google Chrome";v="159", "Not/A)Brand";v="8", "Chromium";v="159"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Linux"',
        }

    @staticmethod
    def _search_payload(page=1):
        return {
            "multilineEnabled": False,
            "sortingSelection": {
                "sortBySelectionParam": "3",
                "ascendingSortingOrder": "false",
            },
            "fieldData": {"fields": {"KEYWORD": "", "LOCATION": ""}, "valid": True},
            "filterSelectionParam": {"searchFilterSelections": [
                {"id": "POSTING_DATE", "selectedValues": []},
                {"id": "LOCATION", "selectedValues": []},
                {"id": "JOB_FIELD", "selectedValues": []},
                {"id": "JOB_TYPE", "selectedValues": []},
                {"id": "JOB_SCHEDULE", "selectedValues": []},
                {"id": "JOB_LEVEL", "selectedValues": []},
            ]},
            "advancedSearchFiltersSelectionParam": {"searchFilterSelections": [
                {"id": "LOCATION", "selectedValues": []},
                {"id": "JOB_FIELD", "selectedValues": []},
                {"id": "JOB_NUMBER", "selectedValues": []},
                {"id": "EMPLOYEE_STATUS", "selectedValues": []},
                {"id": "STUDY_LEVEL", "selectedValues": []},
                {"id": "WILL_TRAVEL", "selectedValues": []},
            ]},
            "pageNo": page,
        }

    @staticmethod
    def _format_location(raw):
        text = " ".join(str(raw or "").split())
        if not text:
            return ""
        parts = [p.strip() for p in text.split("-") if p.strip()]
        if len(parts) >= 2:
            country = parts[0]
            if len(country) <= 3 and country.isupper():
                country = TALEO_COUNTRY_CODES.get(country.upper(), country)
            city = parts[-1]
            if city.lower() == country.lower() and len(parts) > 1:
                city = parts[-2]
            elif len(parts) >= 3 and parts[-2].lower() == city.lower():
                # e.g. Austria-Vienna-Vienna-IAEA Headquarters
                city = parts[1]
            if city and city.lower() == country.lower():
                return country
            if city:
                return f"{city}, {country}"
        return text

    def _parse_location_column(self, value):
        raw = str(value or "").strip()
        if not raw:
            return ""
        locs = []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    locs = [self._format_location(x) for x in parsed if str(x).strip()]
            except ValueError:
                locs = [self._format_location(raw.strip("[]\""))]
        else:
            locs = [self._format_location(raw)]
        return "; ".join(dict.fromkeys(x for x in locs if x))

    @staticmethod
    def _extract_detail_description(html):
        if not html:
            return ""
        soup = BeautifulSoup(html, "lxml")
        hidden = soup.find("input", {"name": "initialHistory"})
        pieces = []
        if hidden is not None:
            value = hidden.get("value") or ""
            # Encoded HTML fragments live between !|! delimiters.
            for match in re.finditer(r"(?:%3C[^!]*)+", value):
                chunk = match.group(0)
                if len(chunk) < 12:
                    continue
                try:
                    decoded = urllib.parse.unquote(chunk)
                except Exception:
                    continue
                decoded = decoded.replace("\\:", ":").replace("\\-", "-")
                if "<" not in decoded:
                    continue
                if re.match(r"^\s*<script", decoded, re.I):
                    continue
                text = clean_html(decoded)
                if text:
                    pieces.append(text)
        if pieces:
            # Keep order, remove exact repeats.
            seen = set()
            ordered = []
            for p in pieces:
                key = p[:200]
                if key in seen:
                    continue
                seen.add(key)
                ordered.append(p)
            return "\n\n".join(ordered)[:8000]
        # Fallback: visible page text.
        for sel in ("#requisitionDescriptionInterface", ".requisitionDescription", "main", "body"):
            node = soup.select_one(sel)
            if node is not None:
                txt = clean_html(str(node))
                if txt:
                    return txt[:8000]
        return ""

    def _fetch_detail(self, portal, job_id):
        url = (f"{self.HOST}/careersection/{portal['url_code']}/"
               f"jobdetail.ftl?job={job_id}&lang=en")
        try:
            resp = self.session.get(
                url,
                headers={
                    "User-Agent": BROWSER_UA,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": f"{self.HOST}/careersection/{portal['url_code']}/jobsearch.ftl",
                    "tz": "GMT+03:00",
                    "tzname": "Africa/Nairobi",
                },
                timeout=self.timeout,
            )
        except requests.RequestException:
            return "", ""
        if resp.status_code != 200:
            return "", ""
        desc = self._extract_detail_description(resp.text)
        location = ""
        try:
            soup = BeautifulSoup(resp.text, "lxml")
            hidden = soup.find("input", {"name": "initialHistory"})
            raw = (hidden.get("value") or "") if hidden is not None else ""
            matches = re.findall(r"!\|!([A-Z]{2}-[A-Za-z0-9 ,.()/–-]{2,80})!\|!", raw)
            if matches:
                location = self._format_location(matches[0])
        except Exception:
            location = ""
        return desc, location

    def _list_portal(self, portal):
        base_jobs = []
        total = None
        for page in range(1, self.max_pages + 1):
            try:
                resp = self.session.post(
                    self._search_url(portal), headers=self._headers(portal),
                    json=self._search_payload(page), timeout=self.timeout,
                )
            except requests.RequestException as exc:
                lgr.warning("%s/%s: search request failed: %s",
                            self.name, portal.get("url_code"), exc)
                break
            if resp.status_code != 200:
                lgr.warning("%s/%s: search HTTP %s",
                            self.name, portal.get("url_code"), resp.status_code)
                break
            try:
                data = resp.json() or {}
            except ValueError:
                lgr.warning("%s/%s: invalid JSON", self.name, portal.get("url_code"))
                break
            reqs = data.get("requisitionList") or []
            paging = data.get("pagingData") or {}
            if total is None:
                total = paging.get("totalCount")
                lgr.info("%s/%s: %s listing(s)",
                         self.name, portal.get("url_code"), total)
            if not reqs:
                break
            for req in reqs:
                job = self._parse_listing_row(portal, req)
                if job:
                    base_jobs.append(job)
            page_size = int(paging.get("pageSize") or len(reqs) or 25)
            if len(base_jobs) >= int(total or 0) or len(reqs) < page_size:
                break
            if self.request_delay:
                time.sleep(self.request_delay)
        return base_jobs

    def _parse_listing_row(self, portal, req):
        if not isinstance(req, dict):
            return None
        job_id = str(req.get("jobId") or "").strip()
        cols = req.get("column") or []
        title = str(cols[0] if cols else "").strip()
        if not job_id or not title:
            return None
        location = ""
        deadline_raw = ""
        contract = ""
        if len(cols) >= 3:
            loc_val = cols[1]
            if str(loc_val).strip().startswith("["):
                location = self._parse_location_column(loc_val)
                deadline_raw = cols[2]
            else:
                # WIPO-style columns: [title, contract type, closing date]
                contract = str(loc_val or "").strip()
                deadline_raw = cols[2]
        elif len(cols) == 2:
            deadline_raw = cols[1]
        deadline = normalize_date(str(deadline_raw or "").split(",")[0].strip())
        url = (f"{self.HOST}/careersection/{portal['url_code']}/"
               f"jobdetail.ftl?job={job_id}&lang=en")
        meta = []
        if location:
            meta.append(f"Location: {location}")
        if contract:
            meta.append(f"Contract type: {contract}")
        if deadline:
            meta.append(f"Application deadline: {deadline}")
        ref = req.get("contestNo")
        if ref:
            meta.append(f"Reference: {ref}")
        description = "\n".join(meta)
        return {
            "title": title,
            "company": self.ORG_NAME,
            "location": location,
            "url": url,
            "date_posted": "",
            "source": self.SOURCE_NAME,
            "description": description,
            "job_id": f"{self.JOB_ID_PREFIX}-{job_id}",
            "_portal": portal,
            "_job_id": job_id,
        }

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        jobs = []
        seen = set()
        detail_count = 0
        kws = self.keywords
        for portal in self.PORTALS:
            listings = self._list_portal(portal)
            # Prefer local jobs first, then global title matches.
            for job in listings:
                jid = job.get("job_id")
                if jid in seen:
                    continue
                seen.add(jid)
                title = job.get("title") or ""
                location = job.get("location") or ""
                local = is_kenya_or_remote(location) or mentions_kenya(title)
                title_match = bool(kws) and matches_keywords(title, kws)
                should_detail = (
                    local or title_match
                    or (self.GLOBAL_FULLTEXT and detail_count < self.max_details)
                    or (not kws and local)
                )
                if should_detail and detail_count < self.max_details:
                    detail, detail_location = self._fetch_detail(portal, job["_job_id"])
                    detail_count += 1
                    if detail:
                        prefix = job.get("description") or ""
                        job["description"] = (prefix + "\n\n" + detail).strip()[:8000]
                    if detail_location and not job.get("location"):
                        job["location"] = detail_location
                    if self.request_delay:
                        time.sleep(self.request_delay)
                elif kws and not local and not title_match:
                    continue
                job.pop("_portal", None)
                job.pop("_job_id", None)
                jobs.append(job)
        lgr.info("%s: %d listing(s) parsed (%d detail fetches)",
                 self.name, len(jobs), detail_count)
        self.scrape_data = select_jobs(
            jobs,
            self.keywords,
            self.days_limit,
            assume_kenya=self.GLOBAL_FULLTEXT,
            include_global_title_matches=True,
            max_global=self.max_global,
            source_name=self.name,
            logger=lgr,
        )
        lgr.info("%s: %d job(s)", self.name, len(self.scrape_data))
        return self.scrape_data


class FAOJobs(TaleoJobsBase):
    HOST = "https://jobs.fao.org"
    ORG_NAME = "Food and Agriculture Organization of the United Nations"
    SOURCE_NAME = "FAO"
    JOB_ID_PREFIX = "fao"
    PORTALS = [{"url_code": "fao_external", "portal": "8105120163"}]


class WHOJobs(TaleoJobsBase):
    HOST = "https://careers.who.int"
    ORG_NAME = "World Health Organization"
    SOURCE_NAME = "WHO"
    JOB_ID_PREFIX = "who"
    PORTALS = [{"url_code": "ex", "portal": "101430233"}]


class IAEAJobs(TaleoJobsBase):
    HOST = "https://iaea.taleo.net"
    ORG_NAME = "International Atomic Energy Agency"
    SOURCE_NAME = "IAEA"
    JOB_ID_PREFIX = "iaea"
    PORTALS = [{"url_code": "ex", "portal": "8105100373"}]


class WIPOJobs(TaleoJobsBase):
    HOST = "https://wipo.taleo.net"
    ORG_NAME = "World Intellectual Property Organization"
    SOURCE_NAME = "WIPO"
    JOB_ID_PREFIX = "wipo"
    GLOBAL_FULLTEXT = True
    PORTALS = [
        {"url_code": "wp_2_pd", "portal": "42105027338"},
        {"url_code": "wp_2_gs", "portal": "42205027338"},
        {"url_code": "wp_2_no", "portal": "44105027338"},
    ]


# ============================================================================
# UNOPS (server-rendered careers marketplace)
# ============================================================================
class UNOPSJobs(ScraperBase):
    BASE_URL = "https://careers.unops.org"
    SEARCH_URL = "https://careers.unops.org/careersmarketplace/SearchJobs"

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "UNOPS"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.timeout = float(self.config.get("timeout", 25) or 25)
        self.request_delay = float(self.config.get("request_delay", 0.1) or 0)
        self.max_pages = max(1, int(self.config.get("max_pages", 18) or 18))
        self.max_details = max(0, int(self.config.get("max_details", 30) or 30))
        self.workers = max(1, min(6, int(self.config.get("workers", 5) or 5)))
        try:
            self.max_global = max(0, int(self.config.get("max_global", 15)))
        except (TypeError, ValueError):
            self.max_global = 15
        self.session = requests.Session()
        self.scrape_data = []

    def _headers(self):
        return _browser_headers()

    @staticmethod
    def _parse_card(article):
        link = article.select_one("h3 a[href]") or article.select_one("a.toggle[href]")
        if link is None:
            # find first JobDetail link
            for a in article.find_all("a", href=True):
                if "JobDetail" in a["href"]:
                    link = a
                    break
        if link is None:
            return None
        href = link.get("href") or ""
        if "JobDetail" not in href:
            return None
        url = urllib.parse.urljoin("https://careers.unops.org", href)
        title = link.get_text(" ", strip=True)
        if not title:
            return None
        loc_el = article.select_one(".list-item-Duty\\ Station, .list-item-DutyStation")
        if loc_el is None:
            loc_el = article.select_one("span[class*='Duty Station']")
        location = loc_el.get_text(" ", strip=True) if loc_el else ""
        level_el = article.select_one("span[class*='Seniority Level']")
        level = level_el.get_text(" ", strip=True) if level_el else ""
        closing_el = article.select_one(".list-item-posted")
        closing = closing_el.get_text(" ", strip=True) if closing_el else ""
        body_el = article.select_one(".article__content")
        snippet = clean_html(str(body_el)) if body_el else ""
        card_text = " ".join(article.get_text(" ", strip=True).split())
        return {
            "title": title,
            "url": url,
            "location": location,
            "level": level,
            "closing": closing,
            "snippet": snippet,
            "card_text": card_text,
        }

    def _parse_detail(self, url, card):
        try:
            resp = self.session.get(url, headers=self._headers(), timeout=self.timeout)
        except requests.RequestException:
            resp = None
        if resp is None or resp.status_code != 200:
            return self._fallback_job(card)
        soup = BeautifulSoup(resp.content, "lxml")
        fields = {}
        for row in soup.select(".article__content__view__field"):
            label_el = row.select_one(".article__content__view__field__label")
            value_el = row.select_one(".article__content__view__field__value")
            if label_el is None or value_el is None:
                continue
            label = " ".join(label_el.get_text(" ", strip=True).split()).rstrip(":")
            value = " ".join(value_el.get_text(" ", strip=True).split())
            if label and value and label not in fields:
                fields[label] = value
        title = fields.get("Position Title") or card.get("title") or ""
        location = fields.get("Duty Station(s)") or card.get("location") or ""
        date_posted = normalize_date(fields.get("Posting Start Date"))
        deadline = normalize_date(fields.get("Posting End Date") or card.get("closing"))
        section_texts = []
        for sec in soup.select("article, details"):
            text = clean_html(str(sec))
            if not text:
                continue
            label = sec.get_text(" ", strip=True)[:120]
            if sec.name == "article" and "article--details" in (sec.get("class") or []):
                # include section headings only once via details/heading text
                pass
            if len(text) > 20 and text not in section_texts:
                section_texts.append(text)
        # Flatten all article/detail content in document order.
        main = soup.select_one("main") or soup
        body_text = clean_html(str(main))
        meta = []
        for key in ("Job Family", "Duty Station(s)", "Seniority Level",
                    "ICS Level", "Contract Type", "Posting Start Date",
                    "Posting End Date", "Duration"):
            val = fields.get(key)
            if val:
                meta.append(f"{key}: {val}")
        description = "\n".join(meta)
        if body_text:
            description = (description + "\n\n" + body_text).strip()
        jid = self._job_id_from_url(url)
        return {
            "title": title,
            "company": "UNOPS",
            "location": location,
            "url": url,
            "date_posted": date_posted,
            "source": "UNOPS",
            "description": description[:8000],
            "job_id": f"unops-{jid}",
            "deadline": deadline,
        }

    @staticmethod
    def _job_id_from_url(url):
        path = urllib.parse.urlparse(url).path.rstrip("/")
        slug = path.rsplit("/", 1)[-1] if path else ""
        return slug or _short_hash(url)

    def _fallback_job(self, card):
        meta = [f"Location: {card.get('location')}"] if card.get("location") else []
        if card.get("level"):
            meta.append(f"Seniority Level: {card.get('level')}")
        if card.get("closing"):
            meta.append(f"Closing date: {card.get('closing')}")
        desc = "\n".join(meta)
        if card.get("snippet"):
            desc = (desc + "\n\n" + card["snippet"]).strip()
        return {
            "title": card.get("title") or "",
            "company": "UNOPS",
            "location": card.get("location") or "",
            "url": card.get("url") or "",
            "date_posted": "",
            "source": "UNOPS",
            "description": desc[:8000],
            "job_id": f"unops-{self._job_id_from_url(card.get('url') or '')}",
        }

    def _fetch_page(self, page):
        offset = (page - 1) * 6
        params = {} if page == 1 else {"jobOffset": offset}
        try:
            resp = requests.get(
                self.SEARCH_URL, params=params, headers=self._headers(),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            lgr.warning("UNOPS: listing page %d failed: %s", page, exc)
            return None
        if resp.status_code != 200:
            if page == 1:
                lgr.warning("UNOPS: search HTTP %s", resp.status_code)
            return None
        return resp

    def _parse_page_cards(self, resp):
        out = []
        if resp is None:
            return out
        soup = BeautifulSoup(resp.content, "lxml")
        for art in soup.select("article.article--result"):
            card = self._parse_card(art)
            if card:
                out.append(card)
        return out

    def _fetch_detail_job(self, card):
        return self._parse_detail(card["url"], card)

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        first = self._fetch_page(1)
        if first is None:
            self.scrape_data = []
            return self.scrape_data
        cards = []
        seen = set()
        for card in self._parse_page_cards(first):
            if card["url"] not in seen:
                seen.add(card["url"])
                cards.append(card)
        soup = BeautifulSoup(first.content, "lxml")
        text = " ".join(soup.get_text(" ", strip=True).split())
        m = re.search(r"of\s+(\d+)\s+results", text)
        total_pages = self.max_pages
        if m:
            total = int(m.group(1))
            total_pages = min(self.max_pages, max(1, (total + 5) // 6))
        if total_pages > 1:
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                futures = {
                    pool.submit(self._fetch_page, page): page
                    for page in range(2, total_pages + 1)
                }
                page_cards = {}
                for fut in as_completed(futures):
                    page = futures[fut]
                    page_cards[page] = self._parse_page_cards(fut.result())
                for page in range(2, total_pages + 1):
                    for card in page_cards.get(page, []):
                        if card["url"] in seen:
                            continue
                        seen.add(card["url"])
                        cards.append(card)
        lgr.info("UNOPS: %d listing card(s) parsed from %d page(s)",
                 len(cards), total_pages)

        candidates = []
        for card in cards:
            text = f"{card.get('title','')} {card.get('level','')} " \
                   f"{card.get('snippet','')} {card.get('card_text','')}"
            if self.keywords and not matches_keywords(text, self.keywords):
                continue
            candidates.append(card)
        jobs = [None] * len(candidates)
        detail_limit = min(len(candidates), self.max_details)
        if detail_limit:
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                futures = {
                    pool.submit(self._fetch_detail_job, candidates[idx]): idx
                    for idx in range(detail_limit)
                }
                for fut in as_completed(futures):
                    idx = futures[fut]
                    try:
                        jobs[idx] = fut.result()
                    except Exception as exc:
                        lgr.info("UNOPS: detail failed for %s: %s",
                                 candidates[idx].get("url"), exc)
                        jobs[idx] = self._fallback_job(candidates[idx])
        for idx in range(detail_limit, len(candidates)):
            jobs[idx] = self._fallback_job(candidates[idx])
        lgr.info("UNOPS: %d candidate detail/card job(s)", len(jobs))
        self.scrape_data = select_jobs(
            jobs,
            self.keywords,
            self.days_limit,
            include_global_title_matches=False,
            max_global=self.max_global,
            source_name="UNOPS",
            logger=lgr,
        )
        lgr.info("UNOPS: %d job(s)", len(self.scrape_data))
        return self.scrape_data


# ============================================================================
# UNAIDS e-recruitment XML feeds
# ============================================================================
class UNAIDSJobs(ScraperBase):
    FEEDS = [
        "https://erecruit.unaids.org/xml/xml_unaids_ppub.asp",
        "https://erecruit.unaids.org/xml/xml_unaids_gpub.asp",
        "https://erecruit.unaids.org/xml/xml_unaids_iship.asp",
    ]

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "UNAIDS"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.timeout = float(self.config.get("timeout", 20) or 20)
        self.max_global = max(0, int(self.config.get("max_global", 15) or 15))
        self.session = requests.Session()
        self.scrape_data = []

    @staticmethod
    def _parse_feed(content):
        jobs = []
        try:
            root = ET.fromstring(content)
        except ET.ParseError:
            return jobs
        for item in root.findall(".//JobPositionInformation"):
            def child(tag):
                node = item.find(tag)
                return (node.text or "").strip() if node is not None else ""
            title = child("JobPositionTitle")
            rel_url = child("JobPositionURL")
            if not title:
                continue
            url = urllib.parse.urljoin("https://erecruit.unaids.org/public/", rel_url)
            grade = child("JobPositionGrade")
            contract = child("JobPositionContractType")
            duty = child("JobPositionDutyStation")
            closing_raw = child("JobPositionClosingDate")
            closing = normalize_date(closing_raw)
            meta = []
            if grade:
                meta.append(f"Grade: {grade}")
            if contract:
                meta.append(f"Contract type: {contract}")
            if duty:
                meta.append(f"Duty station: {duty}")
            if closing:
                meta.append(f"Application deadline: {closing}")
            jid = rel_url or _short_hash(url)
            m = re.search(r"(?:jobinfo_uid_c|id)=(\d+)", rel_url, re.I)
            if m:
                jid = m.group(1)
            jobs.append({
                "title": title,
                "company": "UNAIDS",
                "location": duty,
                "url": url,
                "date_posted": "",
                "source": "UNAIDS",
                "description": "\n".join(meta),
                "job_id": f"unaids-{jid}",
            })
        return jobs

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        jobs = []
        seen = set()
        for feed in self.FEEDS:
            try:
                resp = self.session.get(feed, headers=_browser_headers(), timeout=self.timeout)
            except requests.RequestException as exc:
                lgr.warning("UNAIDS: feed request failed %s: %s", feed, exc)
                continue
            if resp.status_code != 200:
                lgr.info("UNAIDS: feed %s HTTP %s", feed, resp.status_code)
                continue
            feed_jobs = self._parse_feed(resp.content)
            for job in feed_jobs:
                if job["url"] in seen:
                    continue
                seen.add(job["url"])
                jobs.append(job)
        lgr.info("UNAIDS: %d feed item(s) parsed", len(jobs))
        self.scrape_data = select_jobs(
            jobs,
            self.keywords,
            self.days_limit,
            assume_kenya=True,
            max_global=200,
            source_name="UNAIDS",
            logger=lgr,
        )
        lgr.info("UNAIDS: %d job(s)", len(self.scrape_data))
        return self.scrape_data


# ============================================================================
# IFAD e-recruitment (maintenance-aware)
# ============================================================================
class IFADJobs(ScraperBase):
    LIST_URL = ("https://job.ifad.org/psc/IFHRPRDE/CAREERS/JOBS/c/"
                "HRS_HRAM_FL.HRS_CG_SEARCH_FL.GBL?Action=U")

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "IFAD"
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        self.timeout = float(self.config.get("timeout", 20) or 20)
        self.max_global = max(0, int(self.config.get("max_global", 15) or 15))
        self.session = requests.Session()
        self.scrape_data = []

    @staticmethod
    def _is_maintenance(html):
        text = str(html or "").lower()
        return (
            "scheduled maintenance" in text
            or "temporarily unavailable" in text
            or "maintenance window" in text
            or "system is temporarily unavailable" in text
        )

    @staticmethod
    def _parse_jobs(html):
        soup = BeautifulSoup(html, "lxml")
        jobs = []
        seen = set()
        for a in soup.find_all("a", href=True):
            href = a.get("href") or ""
            if "JobOpeningId=" not in href:
                continue
            url = urllib.parse.urljoin("https://job.ifad.org", href)
            title = " ".join(a.get_text(" ", strip=True).split())
            if not title:
                continue
            m = re.search(r"JobOpeningId=(\d+)", href)
            jid = m.group(1) if m else _short_hash(url)
            if jid in seen:
                continue
            seen.add(jid)
            row = a.find_parent("tr") or a.find_parent("li") or a.parent
            row_text = " ".join(row.get_text(" ", strip=True).split()) if row else title
            jobs.append({
                "title": title,
                "company": "International Fund for Agricultural Development",
                "location": "",
                "url": url,
                "date_posted": "",
                "source": "IFAD",
                "description": row_text[:4000],
                "job_id": f"ifad-{jid}",
            })
        return jobs

    def scrape(self):
        lgr.info("Scraping %s", self.name)
        try:
            resp = self.session.get(self.LIST_URL, headers=_browser_headers(), timeout=self.timeout)
        except requests.RequestException as exc:
            lgr.warning("IFAD: request failed: %s", exc)
            self.scrape_data = []
            return self.scrape_data
        if resp.status_code != 200:
            lgr.warning("IFAD: portal returned HTTP %s (possibly maintenance/bot block); skipping",
                        resp.status_code)
            self.scrape_data = []
            return self.scrape_data
        if self._is_maintenance(resp.text):
            lgr.warning("IFAD: e-recruitment portal is under scheduled maintenance; skipping")
            self.scrape_data = []
            return self.scrape_data
        jobs = self._parse_jobs(resp.text)
        lgr.info("IFAD: %d listing rows parsed", len(jobs))
        self.scrape_data = select_jobs(
            jobs,
            self.keywords,
            self.days_limit,
            assume_kenya=True,
            max_global=200,
            source_name="IFAD",
            logger=lgr,
        )
        lgr.info("IFAD: %d job(s)", len(self.scrape_data))
        return self.scrape_data
