"""PSC Kenya (Public Service Commission) active adverts scraper.

Public listing: https://psckjobs.go.ke/ActiveJobsAdverts.aspx
The listing is an ASP.NET WebForms table whose "Advert Details" links use
__doPostBack. The postback resolves to the public detail page
https://psckjobs.go.ke/AdvertDetailsExt.aspx?kpx=<advert_no>&kpage=ActiveAdverts.aspx,
which is also reachable directly with a plain GET. By default this scraper only
fetches the listing (one request) and builds descriptions from the table row.
Optional detail enrichment can be enabled with config {"max_details": N}.
"""
import logging
import re
import time
from datetime import datetime
from urllib.parse import quote

import requests

from .base import ScraperBase
from .workke import (
    http_get,
    make_soup,
    matches_keywords,
    normalize_date,
    within_days,
)

lgr = logging.getLogger()

LISTING_URL = "https://psckjobs.go.ke/ActiveJobsAdverts.aspx"
DETAIL_URL = (
    "https://psckjobs.go.ke/AdvertDetailsExt.aspx"
    "?kpx={advert}&kpage=ActiveAdverts.aspx"
)
COMPANY = "Public Service Commission Kenya"
SOURCE = "PSC Kenya"

HEADER_TO_FIELD = {
    "advert number": "advert_no",
    "position": "title",
    "job scale": "scale",
    "ministry": "ministry",
    "number of vacancies": "vacancies",
    "years of experience required": "experience",
    "advert category": "category",
    "advert date": "open_date",
    "advert close date": "close_date",
}
DEFAULT_COLUMNS = {
    "advert_no": 1,
    "title": 2,
    "scale": 3,
    "ministry": 4,
    "vacancies": 5,
    "experience": 6,
    "category": 7,
    "open_date": 8,
    "close_date": 9,
}


def _clean_text(value):
    return " ".join(str(value or "").split())


def _clean_multiline(value):
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    out = []
    blank = False
    for ln in lines:
        if not ln:
            if out and not blank:
                out.append("")
            blank = True
        else:
            out.append(ln)
            blank = False
    return "\n".join(out).strip()


class PSCKenya(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = SOURCE
        self.base_url = "https://psckjobs.go.ke"
        self.listing_url = LISTING_URL
        self.days_limit = int(self.config.get("days_limit", 0) or 0)
        # Default 0 keeps a run to a single polite listing request.
        self.max_details = max(0, int(self.config.get("max_details", 0) or 0))
        self.request_delay = float(self.config.get("request_delay", 0.25) or 0)
        self.session = requests.Session()
        self.scrape_data = []

    @staticmethod
    def _parse_date(value):
        """Parse PSC dd-mm-yyyy (or dd/mm/yyyy) dates to YYYY-MM-DD."""
        if not value:
            return ""
        s = _clean_text(value)
        m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$", s)
        if m:
            day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                return datetime(year, month, day).strftime("%Y-%m-%d")
            except ValueError:
                pass
        return normalize_date(s)

    @staticmethod
    def _make_job_id(advert_no):
        slug = re.sub(r"[^A-Za-z0-9]+", "-", _clean_text(advert_no)).strip("-")
        return f"psc-{slug}" if slug else ""

    @staticmethod
    def _detail_url(advert_no):
        return DETAIL_URL.format(advert=quote(_clean_text(advert_no), safe="/"))

    @classmethod
    def _parse_listing(cls, soup):
        """Parse the active adverts DataGrid into row dicts."""
        if soup is None:
            return []
        table = soup.find("table", id="DataGrid2")
        if table is None:
            for candidate in soup.find_all("table"):
                if "advert number" in candidate.get_text(" ", strip=True).lower():
                    table = candidate
                    break
        if table is None:
            return []

        rows = table.find_all("tr")
        if not rows:
            return []

        columns = dict(DEFAULT_COLUMNS)
        start = 0
        header_cells = rows[0].find_all(["th", "td"], recursive=False)
        header_keys = [_clean_text(c.get_text(" ", strip=True)).lower() for c in header_cells]
        if any(k in HEADER_TO_FIELD for k in header_keys):
            for idx, key in enumerate(header_keys):
                field = HEADER_TO_FIELD.get(key)
                if field:
                    columns[field] = idx
            start = 1

        parsed = []
        for tr in rows[start:]:
            cells = tr.find_all(["td", "th"], recursive=False)
            texts = [_clean_text(c.get_text(" ", strip=True)) for c in cells]
            if len(texts) <= max(columns.values()):
                continue

            def cell(field):
                idx = columns[field]
                return texts[idx] if idx < len(texts) else ""

            advert_no = cell("advert_no")
            title = cell("title")
            if not advert_no or not title:
                continue
            if not re.match(r"^\d+\s*/\s*\d{4}$", advert_no):
                continue
            parsed.append({
                "advert_no": advert_no,
                "title": title,
                "scale": cell("scale"),
                "ministry": cell("ministry"),
                "vacancies": cell("vacancies"),
                "experience": cell("experience"),
                "category": cell("category"),
                "open_date": cell("open_date"),
                "close_date": cell("close_date"),
            })
        return parsed

    def _row_to_job(self, row):
        title = row.get("title") or ""
        advert_no = row.get("advert_no") or ""
        if not title or not advert_no:
            return None
        open_date = self._parse_date(row.get("open_date"))
        close_date = self._parse_date(row.get("close_date"))

        lines = [
            f"Position: {title}",
            f"Advert Number: {advert_no}",
        ]
        if row.get("scale"):
            lines.append(f"Job Scale: {row['scale']}")
        if row.get("ministry"):
            lines.append(f"Ministry/Organisation: {row['ministry']}")
        if row.get("vacancies"):
            lines.append(f"Number of Vacancies: {row['vacancies']}")
        if row.get("experience"):
            lines.append(f"Years of Experience Required: {row['experience']}")
        if row.get("category"):
            lines.append(f"Advert Category: {row['category']}")
        if open_date or row.get("open_date"):
            lines.append(f"Advert Date: {open_date or row['open_date']}")
        if close_date or row.get("close_date"):
            lines.append(f"Advert Close Date: {close_date or row['close_date']}")

        return {
            "title": title,
            "company": COMPANY,
            "location": "Kenya",
            "url": self._detail_url(advert_no),
            "date_posted": open_date,
            "source": SOURCE,
            "description": "\n".join(lines),
            "job_id": self._make_job_id(advert_no),
        }

    @staticmethod
    def _input_value(soup, name):
        el = soup.find("input", attrs={"name": name})
        return _clean_text(el.get("value")) if el else ""

    @staticmethod
    def _textarea_value(soup, name):
        el = soup.find("textarea", attrs={"name": name})
        if el is None:
            el = soup.find(attrs={"name": name})
        if el is None:
            return ""
        return _clean_multiline(el.get_text())

    @staticmethod
    def _checked_radio(soup, name):
        for el in soup.find_all("input", attrs={"name": name}):
            if el.has_attr("checked"):
                return _clean_text(el.get("value"))
        return ""

    @staticmethod
    def _input_value_by_prefix(soup, prefix):
        prefix = prefix.lower()
        for el in soup.find_all("input"):
            name = (el.get("name") or el.get("id") or "").lower()
            if name.startswith(prefix):
                return _clean_text(el.get("value"))
        return ""

    @classmethod
    def _extract_detail_fields(cls, soup):
        """Extract advert details from the AdvertDetailsExt.aspx form."""
        if soup is None:
            return {}
        return {
            "advert_no": cls._input_value(soup, "lbladvert"),
            "title": cls._input_value(soup, "txtareaofspeciality"),
            "scale": cls._input_value(soup, "txtjobscale"),
            "ministry": cls._input_value(soup, "lblvote"),
            "vacancies": cls._input_value(soup, "txtnumberofinterns"),
            "area_of_study": (
                cls._textarea_value(soup, "lblareaofstudy")
                or cls._input_value(soup, "lblareaofstudy")
            ),
            "award_level": cls._input_value(soup, "txtAwardLevel"),
            "terms": cls._input_value(soup, "txtTOS"),
            "years": cls._input_value(soup, "txtnoofyears"),
            "serving_only": cls._checked_radio(soup, "optforservingofficers"),
            "requirements": cls._textarea_value(soup, "txtrequirements"),
            "duties": cls._textarea_value(soup, "txtduties"),
            "open_date": cls._input_value_by_prefix(soup, "advertdate"),
            "close_date": cls._input_value_by_prefix(soup, "advertclosedate"),
        }

    def _fetch_detail(self, job):
        resp = http_get(
            job["url"],
            session=self.session,
            logger=lgr,
            headers={"Referer": self.listing_url},
        )
        if self.request_delay:
            time.sleep(self.request_delay)
        if resp is None:
            lgr.info("PSC Kenya: detail fetch failed for %s", job.get("job_id"))
            return None
        soup = make_soup(resp)
        if soup is None:
            return None
        return self._extract_detail_fields(soup)

    def _apply_detail(self, job, detail):
        if not detail:
            return job
        extras = []
        if detail.get("area_of_study"):
            extras.append(f"Area of Study: {detail['area_of_study']}")
        if detail.get("award_level"):
            extras.append(f"Minimum Award Requirement: {detail['award_level']}")
        if detail.get("terms"):
            extras.append(f"Terms of Service: {detail['terms']}")
        if detail.get("serving_only"):
            serving = "Yes" if detail["serving_only"].upper() == "Y" else "No"
            extras.append(f"For Serving Officers Only: {serving}")
        if detail.get("requirements"):
            extras.append("Requirements for Appointment:\n" + detail["requirements"])
        if detail.get("duties"):
            extras.append("Duties and Responsibilities:\n" + detail["duties"])
        if extras:
            base = job.get("description", "")
            job["description"] = (base + "\n\n" + "\n".join(extras)).strip()
        if not job.get("date_posted"):
            open_date = self._parse_date(detail.get("open_date"))
            if open_date:
                job["date_posted"] = open_date
        return job

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        resp = http_get(self.listing_url, session=self.session, logger=lgr)
        if resp is None:
            lgr.warning("PSC Kenya: listing fetch failed")
            self.scrape_data = []
            return self.scrape_data

        soup = make_soup(resp)
        rows = self._parse_listing(soup)
        lgr.info("PSC Kenya: %d active advert rows parsed", len(rows))

        candidates = []
        seen = set()
        old_skipped = 0
        keyword_skipped = 0
        for row in rows:
            job = self._row_to_job(row)
            if not job:
                continue
            jid = job["job_id"]
            if jid and jid in seen:
                continue
            if jid:
                seen.add(jid)
            if self.days_limit and not within_days(job["date_posted"], self.days_limit):
                old_skipped += 1
                continue
            searchable = f"{job['title']} {job['description']}"
            if self.keywords and not matches_keywords(searchable, self.keywords):
                keyword_skipped += 1
                continue
            candidates.append(job)

        results = []
        detail_count = 0
        for job in candidates:
            if detail_count < self.max_details:
                detail = self._fetch_detail(job)
                detail_count += 1
                if detail:
                    self._apply_detail(job, detail)
                    if self.days_limit and not within_days(job["date_posted"], self.days_limit):
                        old_skipped += 1
                        continue
            results.append(job)

        self.scrape_data = results
        lgr.info(
            "PSC Kenya: %d listing rows -> %d filtered matches "
            "(%d skipped by days_limit=%d, %d skipped by keywords); "
            "%d details fetched; %d returned",
            len(rows), len(candidates), old_skipped, self.days_limit,
            keyword_skipped, detail_count, len(results),
        )
        return self.scrape_data
