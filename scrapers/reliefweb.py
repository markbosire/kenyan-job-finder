"""ReliefWeb jobs scraper (conditional source).

ReliefWeb's API v1 was decommissioned (HTTP 410) and API v2 requires an
approved ``appname`` (HTTP 403 otherwise).  The public jobs RSS feed is behind
an AWS WAF JavaScript challenge: plain HTTP clients receive a 202 challenge
shell, while a real stealth browser executes the challenge normally and
renders the full RSS document (serialised inside a ``<pre>`` element).

Strategy:
1. Try API v2 once with an honest appname parameter.  If it is approved/works
   parse the JSON; on 403/error (the normal case) fall through to RSS.
2. Fetch ``https://reliefweb.int/jobs/rss.xml`` with ``scrapers.stealth_base``
   (nodriver, headless by default; optional private Xvfb).  No CAPTCHA solving
   or bypassing is performed; if the challenge is not cleared the scraper logs
   a warning and returns ``[]``.
3. Parse ``<item>`` entries, keep Kenya-relevant jobs (title, country tags or
   description mention Kenya/Nairobi), apply ``days_limit`` (default 30) and
   config keywords.

Public data only.
"""

import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from .base import ScraperBase
from .stealth_base import FetchError, fetch_html

lgr = logging.getLogger()

KENYA_RE = re.compile(r"\b(?:kenya|kenyan|nairobi)\b", re.I)


class ReliefWeb(ScraperBase):
    BASE = "https://reliefweb.int"
    RSS_URL = "https://reliefweb.int/jobs/rss.xml"
    API_V2_URL = "https://api.reliefweb.int/v2/jobs"

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "ReliefWeb"
        self.scrape_data = []
        try:
            # Default to a 30-day window; set days_limit=0 to disable.
            self.days_limit = int(self.config.get("days_limit", 30) or 0)
        except (TypeError, ValueError):
            self.days_limit = 30
        self.appname = str(self.config.get("appname", "kenyan-job-finder") or "kenyan-job-finder")
        self.stealth_engine = self.config.get("stealth_engine", "auto")
        # Headless nodriver is verified to clear the ReliefWeb WAF challenge
        # and avoids spawning an Xvfb display by default.
        self.headless = bool(self.config.get("stealth_headless", True))
        self.use_xvfb = bool(self.config.get("use_xvfb", True))
        try:
            self.timeout = float(self.config.get("page_timeout", 15))
        except (TypeError, ValueError):
            self.timeout = 15.0

    # ------------------------------------------------------------------
    def scrape(self):
        lgr.info("Scraping %s", self.name)

        jobs = self._scrape_api_v2()
        if jobs is None:
            jobs = self._scrape_rss()

        jobs = self._dedupe(jobs)
        kenya_jobs = [j for j in jobs if self._is_kenya_relevant(j)]
        lgr.info("%s: %d total -> %d Kenya-relevant", self.name, len(jobs), len(kenya_jobs))

        recent_jobs = self._filter_recent(kenya_jobs)
        self.scrape_data = self.filter_by_keywords(recent_jobs)
        lgr.info("%s: %d job(s)", self.name, len(self.scrape_data))
        return self.scrape_data

    # ------------------------------------------------------------------
    # API v2 (only succeeds with an approved appname)
    # ------------------------------------------------------------------
    def _scrape_api_v2(self):
        params = {
            "appname": self.appname,
            "limit": 100,
            "sort[]": "date.created:desc",
        }
        try:
            resp = requests.get(self.API_V2_URL, params=params, timeout=12)
        except requests.RequestException as exc:
            lgr.warning("%s: API v2 request failed (%s); using RSS", self.name, exc)
            return None
        if resp.status_code == 403:
            lgr.info("%s: API v2 403 (appname not approved); using RSS", self.name)
            return None
        if resp.status_code != 200:
            lgr.info("%s: API v2 status %s; using RSS", self.name, resp.status_code)
            return None
        try:
            payload = resp.json()
        except ValueError:
            lgr.info("%s: API v2 returned non-JSON; using RSS", self.name)
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            lgr.info("%s: API v2 response had no data list; using RSS", self.name)
            return None
        jobs = []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            job = self._job_from_api(entry)
            if job:
                jobs.append(job)
        return jobs

    def _job_from_api(self, entry):
        title = str(entry.get("title") or "").strip()
        url = str(entry.get("url") or "").strip()
        if not title or not url:
            return None
        url = urljoin(self.BASE + "/", url)

        def _names(value):
            if isinstance(value, list):
                out = []
                for v in value:
                    if isinstance(v, dict):
                        name = v.get("name") or v.get("value") or ""
                        out.append(str(name))
                    else:
                        out.append(str(v))
                return ", ".join(x for x in out if x)
            if isinstance(value, dict):
                return str(value.get("name") or value.get("value") or "")
            return str(value or "")

        company = _names(entry.get("source")) or _names(entry.get("organization"))
        countries = _names(entry.get("country")) or _names(entry.get("primary_country"))
        body = entry.get("body") or entry.get("description") or ""
        if isinstance(body, dict):
            body = body.get("value") or body.get("html") or ""
        description = BeautifulSoup(str(body), "lxml").get_text(" ", strip=True)[:4000]

        date = entry.get("date") if isinstance(entry.get("date"), dict) else {}
        raw_date = date.get("original") or date.get("created") or entry.get("date_posted") or ""
        date_posted = self._normalize_date(raw_date)

        numeric_id = entry.get("id")
        slug = url.rstrip("/").split("/")[-1]
        job_id = f"reliefweb-{numeric_id}" if numeric_id else f"reliefweb-{slug}"
        return {
            "title": title,
            "company": company,
            "location": countries,
            "url": url,
            "date_posted": date_posted,
            "source": self.name,
            "description": description,
            "job_id": job_id,
        }

    # ------------------------------------------------------------------
    # RSS via stealth browser
    # ------------------------------------------------------------------
    def _scrape_rss(self):
        try:
            res = fetch_html(
                self.RSS_URL,
                # "item" never matches (the browser renders the XML inside a
                # <pre> text node), so the helper waits out the timeout while
                # the WAF challenge and feed stream finish.  That is the
                # verified pattern from the stealth lab.
                wait_selector="item",
                timeout=self.timeout,
                engine=self.stealth_engine,
                headless=self.headless,
                use_xvfb=self.use_xvfb,
            )
        except FetchError as exc:
            lgr.warning("%s: stealth fetch failed: %s", self.name, exc)
            return []
        except Exception as exc:
            lgr.warning("%s: stealth fetch error: %s", self.name, exc)
            return []

        xml_text = self._extract_rss_xml(res.html)
        if not xml_text or "<rss" not in xml_text[:2000].lower():
            lgr.warning(
                "%s: RSS not available (status=%s blocked=%s reason=%s len=%d)",
                self.name, res.status, res.blocked, res.block_reason or "none", len(res.html or ""),
            )
            return []

        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            lgr.warning("%s: RSS XML parse error: %s", self.name, exc)
            return []

        items = root.findall(".//item")
        lgr.info("%s: RSS returned %d item(s)", self.name, len(items))
        jobs = []
        for item in items:
            job = self._job_from_rss(item)
            if job:
                jobs.append(job)
        return jobs

    @staticmethod
    def _extract_rss_xml(html):
        if not html:
            return ""
        # Browser renders the XML document as escaped text inside <pre>.
        try:
            soup = BeautifulSoup(html, "lxml")
            pre = soup.find("pre")
            if pre is not None:
                text = pre.get_text()
                if "<rss" in text[:2000].lower():
                    return text.strip()
        except Exception:
            pass
        text = html.strip()
        idx = text.lower().find("<rss")
        if idx > 0:
            # Include an XML declaration just before <rss> if present.
            start = text.rfind("<?xml", 0, idx)
            return text[start if start != -1 else idx:]
        return text

    def _job_from_rss(self, item):
        title = self._child_text(item, "title")
        link = self._child_text(item, "link")
        if not title or not link:
            return None
        url = urljoin(self.BASE + "/", link)
        pub_date = self._child_text(item, "pubDate")
        date_posted = self._normalize_date(pub_date)
        raw_desc = self._child_text(item, "description")
        categories = [
            (child.text or "").strip()
            for child in item
            if child.tag == "category" and (child.text or "").strip()
        ]

        desc_soup = BeautifulSoup(raw_desc or "", "lxml")
        country = ""
        org = ""
        country_el = desc_soup.select_one(".tag.country")
        if country_el is not None:
            country = re.sub(r"^\s*Country:\s*", "", country_el.get_text(" ", strip=True), flags=re.I)
        org_el = desc_soup.select_one(".tag.source")
        if org_el is not None:
            org = re.sub(r"^\s*Organization:\s*", "", org_el.get_text(" ", strip=True), flags=re.I)

        author = self._child_text(item, "author")
        company = author or org
        if not company and len(categories) > 1:
            company = categories[1]
        if not country:
            if categories:
                country = categories[0]
            elif country_el is None:
                m = re.search(r"Country:\s*([^<\n]+)", raw_desc or "", re.I)
                if m:
                    country = m.group(1).strip()

        # Remove tag/date metadata divs before flattening the description body.
        for tag_div in desc_soup.select("div.tag, div.date"):
            tag_div.decompose()
        description = " ".join(desc_soup.get_text(" ", strip=True).split())[:4000]

        numeric_match = re.search(r"/job/(\d+)", url)
        slug = url.rstrip("/").split("/")[-1]
        job_id = f"reliefweb-{numeric_match.group(1)}" if numeric_match else f"reliefweb-{slug}"

        return {
            "title": title,
            "company": company,
            "location": country,
            "url": url,
            "date_posted": date_posted,
            "source": self.name,
            "description": description,
            "job_id": job_id,
        }

    @staticmethod
    def _child_text(item, tag):
        for child in item:
            if child.tag == tag:
                return (child.text or "").strip()
        return ""

    @staticmethod
    def _normalize_date(raw):
        raw = (raw or "").strip()
        if not raw:
            return ""
        try:
            dt = parsedate_to_datetime(raw)
            if dt is not None:
                return dt.strftime("%Y-%m-%d")
        except (TypeError, ValueError, IndexError):
            pass
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw)
        if m:
            return m.group(0)
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%d %b %Y"):
            try:
                return datetime.strptime(raw[:len(fmt) + 8], fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
        return ""

    # ------------------------------------------------------------------
    # Filtering helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _is_kenya_relevant(job):
        text = " ".join(
            str(job.get(k) or "")
            for k in ("title", "location", "description")
        )
        return bool(KENYA_RE.search(text))

    def _filter_recent(self, jobs):
        if self.days_limit <= 0:
            return jobs
        cutoff = datetime.now() - timedelta(days=self.days_limit)
        kept = []
        for job in jobs:
            dp = job.get("date_posted") or ""
            if dp:
                try:
                    d = datetime.strptime(dp[:10], "%Y-%m-%d")
                    if d < cutoff:
                        continue
                except ValueError:
                    pass
            kept.append(job)
        lgr.info(
            "%s: date filter (%dd): %d -> %d",
            self.name, self.days_limit, len(jobs), len(kept),
        )
        return kept

    @staticmethod
    def _dedupe(jobs):
        seen = set()
        out = []
        for job in jobs:
            jid = job.get("job_id", "")
            if jid and jid in seen:
                continue
            if jid:
                seen.add(jid)
            out.append(job)
        return out
