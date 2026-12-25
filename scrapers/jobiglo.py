import html as html_lib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from urllib.parse import quote

from bs4 import BeautifulSoup, NavigableString, Tag

from .base import ScraperBase
from .scanned_pages import compute_url_hash, is_page_unchanged, mark_page_scanned
from relevance import job_matches_query

lgr = logging.getLogger()


def _walk_json(obj):
    yield obj
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk_json(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_json(value)


def _norm_space(value):
    return re.sub(r"\s+", " ", html_lib.unescape(str(value or ""))).strip()


def _is_jobposting_type(value):
    if isinstance(value, str):
        return value.lower() == "jobposting"
    if isinstance(value, list):
        return any(_is_jobposting_type(v) for v in value)
    return False


def _extract_jobposting(soup):
    for script in soup.find_all(
        "script", attrs={"type": re.compile(r"ld\+json", re.I)}
    ):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for obj in _walk_json(data):
            if isinstance(obj, dict) and _is_jobposting_type(obj.get("@type")):
                return obj
    return None


def _render_list(list_tag, depth=0):
    lines = []
    for li in list_tag.find_all("li", recursive=False):
        nested = li.find_all(["ul", "ol"], recursive=False)
        parts = []
        for child in li.children:
            if isinstance(child, Tag) and child.name in ("ul", "ol"):
                continue
            if isinstance(child, Tag):
                parts.append(child.get_text(" ", strip=True))
            elif isinstance(child, NavigableString):
                parts.append(str(child))
        text = _norm_space(" ".join(parts))
        if text:
            lines.append(("  " * depth) + "• " + text)
        for sub in nested:
            lines.extend(_render_list(sub, depth + 1))
    return lines


def _render_prose(container):
    """Turn a Jobiglo description container into readable plain text."""
    blocks = []

    def walk(node):
        for child in node.children:
            if isinstance(child, NavigableString):
                text = _norm_space(str(child))
                if text:
                    blocks.append(text)
            elif isinstance(child, Tag):
                name = child.name.lower()
                if name in ("script", "style", "svg", "noscript", "button", "form"):
                    continue
                if name in ("h1", "h2", "h3", "h4", "h5", "h6", "p"):
                    text = _norm_space(child.get_text(" ", strip=True))
                    if text:
                        blocks.append(text)
                elif name in ("ul", "ol"):
                    lines = _render_list(child)
                    if lines:
                        blocks.append("\n".join(lines))
                elif name == "li":
                    text = _norm_space(child.get_text(" ", strip=True))
                    if text:
                        blocks.append("• " + text)
                elif name == "br":
                    continue
                else:
                    walk(child)

    walk(container)
    return "\n\n".join(b for b in blocks if b).strip()


def _find_description_container(soup):
    for heading in soup.find_all(["h2", "h3"]):
        text = _norm_space(heading.get_text(" ", strip=True)).lower()
        if "job description" not in text:
            continue
        sibling = heading.find_next_sibling()
        while sibling is not None:
            if isinstance(sibling, Tag):
                classes = sibling.get("class") or []
                if any("prose" in str(c) for c in classes):
                    return sibling
                prose = sibling.find(
                    class_=lambda c: c and any("prose" in x for x in (c if isinstance(c, list) else [c]))
                )
                if prose:
                    return prose
            sibling = sibling.find_next_sibling()
    return soup.select_one("main .prose") or soup.select_one(".prose")


def _location_from_posting(posting):
    locations = posting.get("jobLocation")
    places = locations if isinstance(locations, list) else [locations]
    for place in places:
        if not isinstance(place, dict):
            if isinstance(place, str) and place.strip():
                return _norm_space(place)
            continue
        address = place.get("address")
        if isinstance(address, list):
            address = address[0] if address else {}
        if isinstance(address, dict):
            parts = []
            for key in ("addressLocality", "addressRegion", "addressCountry"):
                value = address.get(key)
                if isinstance(value, dict):
                    value = value.get("name")
                value = _norm_space(value)
                if value and value not in parts:
                    parts.append(value)
            if parts:
                return ", ".join(parts)
        elif isinstance(address, str) and address.strip():
            return _norm_space(address)
        name = _norm_space(place.get("name"))
        if name:
            return name
    location_type = _norm_space(posting.get("jobLocationType"))
    if location_type:
        if "tele" in location_type.lower():
            return "Remote"
        return location_type
    return ""


def _company_from_posting(posting):
    org = posting.get("hiringOrganization")
    if isinstance(org, list):
        org = org[0] if org else {}
    if isinstance(org, dict):
        return _norm_space(org.get("name") or org.get("legalName"))
    if isinstance(org, str):
        return _norm_space(org)
    return ""


def _date_from_posting(posting):
    raw = posting.get("datePosted")
    if isinstance(raw, list):
        raw = raw[0] if raw else ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", _norm_space(raw))
    return m.group(1) if m else ""


def parse_job_detail(html):
    """Parse a public Jobiglo detail page.

    Returns a dict with available keys: ``description``, ``location``,
    ``company``, ``date_posted``, ``title``.  Description text prefers the
    rendered ``.prose`` block (with headings and bullets preserved) and falls
    back to the JobPosting JSON-LD description.
    """
    result = {}
    if not html:
        return result
    soup = BeautifulSoup(html, "lxml")
    posting = _extract_jobposting(soup)
    description = ""
    container = _find_description_container(soup)
    if container is not None:
        description = _render_prose(container)
    if not description and posting:
        raw = posting.get("description") or ""
        if isinstance(raw, list):
            raw = " ".join(str(x) for x in raw)
        text = html_lib.unescape(str(raw))
        if "<" in text and ">" in text:
            description = _render_prose(BeautifulSoup(text, "lxml"))
        else:
            description = _norm_space(text)
    if description:
        result["description"] = description
    if posting:
        location = _location_from_posting(posting)
        if location:
            result["location"] = location
        company = _company_from_posting(posting)
        if company:
            result["company"] = company
        date_posted = _date_from_posting(posting)
        if date_posted:
            result["date_posted"] = date_posted
        title = _norm_space(posting.get("title") or posting.get("name"))
        if title:
            result["title"] = title
    return result


class Jobiglo(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = 'https://ke.jobiglo.com'
        self.scrape_data = []
        self.name = "Jobiglo"
        self.days_limit = self.config.get('days_limit', 0)

    def _search_url(self, keyword, page):
        slug = re.sub(r'\s+', '-', keyword.strip().lower())
        base = f'{self.base_url}/{slug}-jobs?city=Nairobi&sort=date'
        if page <= 1:
            return base
        return f'{base}&page={page}'

    def _parse_date(self, text):
        if not text:
            return None
        text = text.strip()
        today = datetime.now()
        if text.lower() == 'new':
            return today
        m = re.match(r'(\d+)\s+(hour|day|week|month)[s]?\s+ago', text, re.I)
        if m:
            num = int(m.group(1))
            unit = m.group(2).lower()
            if unit == 'hour':   return today - timedelta(hours=num)
            if unit == 'day':    return today - timedelta(days=num)
            if unit == 'week':   return today - timedelta(weeks=num)
            if unit == 'month':  return today - timedelta(days=num * 30)
        return None

    def _page_all_old(self, soup):
        if self.days_limit <= 0:
            return False
        cutoff = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=self.days_limit)
        cards = soup.find_all('div', class_=lambda c: c and 'rounded-xl' in (c or '') and 'shadow-sm' in (c or '') and 'p-5' in (c or ''))
        if not cards:
            return True
        for card in cards:
            date_el = card.find('span', class_=lambda c: c and 'text-xs' in (c or '') and 'text-gray-400' in (c or ''))
            if date_el:
                d = self._parse_date(date_el.get_text())
                if d and d.replace(hour=0, minute=0, second=0, microsecond=0) >= cutoff:
                    return False
                continue
            if card.find('span', string='New'):
                return False
        return True

    @staticmethod
    def parse_job_detail(html):
        return parse_job_detail(html)

    def _enrich_records(self, records):
        """Fetch detail pages and fill descriptions/location/company."""
        if not records:
            return records
        try:
            workers = int(self.config.get('jobiglo_detail_workers', 4) or 4)
        except (TypeError, ValueError):
            workers = 4
        workers = max(1, min(workers, 8))

        def enrich(record):
            html = self.send_request(record['url'], retries=2)
            if not html:
                return False
            detail = parse_job_detail(html)
            if not detail:
                return False
            if detail.get('description'):
                record['description'] = detail['description']
            for field in ('location', 'company', 'date_posted', 'title'):
                if detail.get(field) and not str(record.get(field) or '').strip():
                    record[field] = detail[field]
            return bool(detail.get('description'))

        filled = 0
        with ThreadPoolExecutor(max_workers=min(workers, len(records))) as pool:
            futures = [pool.submit(enrich, record) for record in records]
            for fut in as_completed(futures):
                try:
                    if fut.result():
                        filled += 1
                except Exception as exc:
                    lgr.debug("Jobiglo detail fetch error: %s", exc)
        lgr.info(f"Jobiglo: detail descriptions {filled}/{len(records)}")
        return records

    def scrape(self):
        lgr.info(f"Scraping {self.name}")

        seen_urls = {}
        queries = list(dict.fromkeys(self.keywords)) if self.keywords else []
        queries = list(dict.fromkeys(queries))
        # Hard cap per keyword: search pages repeat generic listings and can
        # otherwise loop for 99 pages x every keyword.
        try:
            max_pages = int(self.config.get('jobiglo_max_pages', 5) or 5)
        except (TypeError, ValueError):
            max_pages = 5
        max_pages = max(1, min(max_pages, 10))

        for query in queries:
            consecutive_zero = 0
            for page in range(1, max_pages + 1):
                page_url = self._search_url(query, page)
                html = self.send_request(page_url)
                if not html:
                    break
                soup = BeautifulSoup(html, 'lxml')
                cards = soup.find_all('div', class_=lambda c: c and 'rounded-xl' in (c or '') and 'shadow-sm' in (c or '') and 'p-5' in (c or ''))
                if not cards:
                    lgr.info(f"  No jobs for '{query}' page {page}")
                    break

                if self.days_limit > 0 and self._page_all_old(soup):
                    lgr.info(f"  All jobs old on '{query}' page {page} \u2014 stopping")
                    break

                page_urls = []
                for card in cards:
                    a = card.find('h3')
                    if a:
                        link = a.find('a')
                        if link and link.get('href'):
                            page_urls.append(link['href'])

                url_hash = compute_url_hash(page_urls)
                if is_page_unchanged(self.name, page_url, url_hash):
                    lgr.info(f"  Page {page}: unchanged, skipping")
                    consecutive_zero += 1
                    if consecutive_zero >= 2:
                        lgr.info(f"  2 consecutive unchanged pages \u2014 stopping")
                        break
                    continue
                else:
                    consecutive_zero = 0
                mark_page_scanned(self.name, page_url, url_hash)

                new_count = 0
                for card in cards:
                    h3 = card.find('h3')
                    if not h3:
                        continue
                    a = h3.find('a')
                    if not a:
                        continue
                    url = a.get('href', '')
                    if not url or url in seen_urls:
                        continue

                    title = a.get_text(strip=True)
                    if not title:
                        continue

                    company_el = card.find('p', class_=lambda c: c and 'text-gray-500' in (c or ''))
                    company = company_el.get_text(strip=True) if company_el else ''

                    date_el = card.find('span', class_=lambda c: c and 'text-xs' in (c or '') and 'text-gray-400' in (c or ''))
                    date_posted = ''
                    if date_el:
                        d = self._parse_date(date_el.get_text())
                        if d:
                            date_posted = d.strftime('%Y-%m-%d')
                            if self.days_limit > 0 and d.replace(hour=0, minute=0, second=0, microsecond=0) < datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=self.days_limit):
                                continue
                    elif card.find('span', string='New'):
                        date_posted = datetime.now().strftime('%Y-%m-%d')

                    m = re.search(r'-j-([a-z0-9]+)$', url)
                    job_id = m.group(1) if m else url.rstrip('/').rsplit('/', 1)[-1]
                    record = {
                        'title': title, 'company': company, 'location': '',
                        'url': url, 'date_posted': date_posted, 'source': self.name,
                        'description': '', 'job_id': job_id,
                    }
                    if self.keywords and not job_matches_query(
                            record, self.keywords, title_only=True):
                        continue
                    seen_urls[url] = record
                    new_count += 1

                lgr.info(f"  '{query}' page {page}: {len(cards)} items, {new_count} new")
                if new_count == 0:
                    consecutive_zero += 1
                    if consecutive_zero >= 2:
                        lgr.info(f"  2 consecutive pages with 0 new jobs for '{query}' \u2014 stopping")
                        break
                else:
                    consecutive_zero = 0

        records = list(seen_urls.values())
        records = self._enrich_records(records)
        self.scrape_data = self.filter_by_keywords(records)
        lgr.info(f"Jobiglo: {len(self.scrape_data)} jobs")
        return self.scrape_data
