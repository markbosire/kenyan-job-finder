import logging
import re
from datetime import datetime, timedelta
from urllib.parse import quote, urljoin
from bs4 import BeautifulSoup
from .base import ScraperBase
from .scanned_pages import compute_url_hash, is_page_unchanged, mark_page_scanned
from .utils import get_job_id
from relevance import job_matches_query

lgr = logging.getLogger()


class BrighterMonday(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = 'https://www.brightermonday.co.ke'
        self.scrape_data = []
        self.name = "BrighterMonday"
        self.days_limit = self.config.get('days_limit', 0)

    @staticmethod
    def _clean(s):
        return re.sub(r'[^a-z0-9]', '', s.lower())

    def _keyword_filter(self, jobs, query_keywords=None):
        if not self.keywords:
            return jobs
        filtered = [job for job in jobs
                    if job_matches_query(job, self.keywords, title_only=True)]
        if len(jobs) != len(filtered):
            lgr.info(f"  Keyword filter: {len(jobs)} -> {len(filtered)} kept")
        return filtered

    def _search_url(self, keyword, page):
        base = f'{self.base_url}/jobs?q={quote(keyword)}'
        if page <= 1:
            return base
        return f'{base}&page={page}'

    def _parse_date(self, text):
        if not text:
            return None
        text = re.sub(r'\s+', ' ', text.strip()).lower()
        text = re.sub(r'^posted\s+', '', text)
        if not text:
            return None
        today = datetime.now()
        if text in ('today', 'new'):
            return today
        if text == 'yesterday':
            return today - timedelta(days=1)
        m = re.search(r'(\d+)\s+(hour|day|week|month)[s]?\s+ago', text)
        if m:
            num = int(m.group(1))
            unit = m.group(2)
            if unit == 'hour':  return today - timedelta(hours=num)
            if unit == 'day':   return today - timedelta(days=num)
            if unit == 'week':  return today - timedelta(weeks=num)
            if unit == 'month': return today - timedelta(days=num * 30)
        return None

    def _cards(self, soup):
        cards = soup.select('article[data-cy="listing-cards-components"]')
        if cards:
            return cards
        # Legacy layout fallback
        cards = []
        for link in soup.find_all('a', attrs={'data-cy': 'listing-title-link'}):
            parent = link.find_parent('article') or link.find_parent('div')
            if parent:
                cards.append(parent)
        return cards

    def _card_date(self, card):
        for sp in card.find_all('span'):
            t = sp.get_text(' ', strip=True)
            if re.match(r'(?i)^(posted\s+)?(today|yesterday|new|\d+\s+(hour|day|week|month)[s]?\s+ago)$', t):
                return self._parse_date(t)
        # Legacy selector
        for el in card.find_all('p', class_=lambda c: c and 'text-gray-700' in (c or '')):
            d = self._parse_date(el.get_text())
            if d:
                return d
        txt = card.get_text(' ', strip=True)
        m = re.search(r'(?i)(?:posted\s+)?(\d+\s+(?:hour|day|week|month)[s]?\s+ago|today|yesterday)', txt)
        if m:
            return self._parse_date(m.group(0))
        return None

    def _page_all_old(self, soup):
        if self.days_limit <= 0:
            return False
        cutoff = datetime.now() - timedelta(days=self.days_limit)
        cards = self._cards(soup)
        if not cards:
            return True
        saw_date = False
        for card in cards:
            d = self._card_date(card)
            if d is None:
                # Unknown date: cannot safely conclude the page is all old.
                return False
            saw_date = True
            if d >= cutoff:
                return False
        return saw_date

    def _extract_card(self, card):
        link = card.select_one('a[data-cy="listing-title-link"]')
        if not link:
            link = card.find('a', href=True)
        if not link:
            return None
        url = link.get('href', '')
        if not url:
            return None
        if url.startswith('/'):
            url = self.base_url + url
        title = link.get_text(' ', strip=True) or link.get('title', '').strip()
        if not title:
            return None

        # Company: header paragraph next to the title (new layout), or legacy blue text.
        company = ''
        p = card.select_one('h3 + p')
        if p:
            company = p.get_text(' ', strip=True)
        if not company:
            company_el = card.find('p', class_=lambda c: c and 'text-blue-700' in (c or ''))
            if company_el:
                company = company_el.get_text(strip=True)

        # Location: first metadata chip span (e.g. "Nairobi").
        location = ''
        for sp in card.find_all('span'):
            cls = sp.get('class') or []
            if 'gap-1' in cls and 'gap-2' not in cls:
                t = sp.get_text(' ', strip=True)
                if t and not re.match(r'(?i)^(posted|full time|part time|contract|remote|hybrid)', t):
                    location = t
                    break
        if not location:
            flex_div = card.find('div', class_=lambda c: c and 'flex-wrap' in (c or '') and 'mt-3' in (c or ''))
            if flex_div:
                spans = flex_div.find_all('span')
                if spans:
                    location = spans[0].get_text(strip=True)

        d = self._card_date(card)
        date_posted = d.strftime('%Y-%m-%d') if d else ''

        desc_el = card.select_one('[data-cy="description-tile"]') or card.select_one('p.line-clamp-3')
        description = desc_el.get_text(' ', strip=True) if desc_el else ''

        return {
            'title': title, 'company': company, 'location': location,
            'url': url, 'date_posted': date_posted, 'source': self.name,
            'description': description, 'job_id': get_job_id(url, self.name) or '',
        }

    def scrape(self):
        lgr.info(f"Scraping {self.name}")

        seen_urls = {}
        search_terms = self.config.get('brightermonday_search_keywords')
        if search_terms:
            if isinstance(search_terms, str):
                search_terms = search_terms.split(',')
            queries = list(dict.fromkeys(
                str(q).strip() for q in search_terms if str(q).strip()
            ))
        else:
            queries = list(dict.fromkeys(self.keywords)) if self.keywords else []
        # Bound per-keyword pagination; stop after 3 pages without a new
        # query-relevant result.
        try:
            max_pages = int(self.config.get('brightermonday_max_pages', 5) or 5)
        except (TypeError, ValueError):
            max_pages = 5
        max_pages = max(1, min(max_pages, 10))

        for query in queries:
            consecutive_empty_relevant = 0
            for page in range(1, max_pages + 1):
                page_url = self._search_url(query, page)
                html = self.send_request(page_url)
                if not html:
                    break
                soup = BeautifulSoup(html, 'lxml')
                cards = self._cards(soup)
                if not cards:
                    lgr.info(f"  No jobs for '{query}' page {page}")
                    break

                if self.days_limit > 0 and self._page_all_old(soup):
                    lgr.info(f"  All jobs old on '{query}' page {page} \u2014 stopping")
                    break

                page_urls = []
                for card in cards:
                    link = card.select_one('a[data-cy="listing-title-link"]') or card.find('a', href=True)
                    if link and link.get('href'):
                        page_urls.append(urljoin(self.base_url, link['href']))

                url_hash = compute_url_hash(page_urls)
                if is_page_unchanged(self.name, page_url, url_hash):
                    lgr.info(f"  Page {page}: unchanged, skipping")
                    continue
                mark_page_scanned(self.name, page_url, url_hash)

                new_count = 0
                for card in cards:
                    job = self._extract_card(card)
                    if not job:
                        continue
                    # Enforce the local query filter BEFORE accepting/saving;
                    # the site's server-side search is loose (Boat Engineer,
                    # Video Editor, Nurses, etc).
                    if not job_matches_query(job, self.keywords, title_only=True):
                        continue
                    url = job['url']
                    if url in seen_urls:
                        continue
                    if self.days_limit > 0 and job['date_posted']:
                        try:
                            d = datetime.strptime(job['date_posted'], '%Y-%m-%d')
                            if d < datetime.now() - timedelta(days=self.days_limit):
                                continue
                        except ValueError:
                            pass

                    seen_urls[url] = job
                    new_count += 1

                lgr.info(f"  '{query}' page {page}: {len(cards)} items, {new_count} relevant new")
                if new_count == 0:
                    consecutive_empty_relevant += 1
                    if consecutive_empty_relevant >= 3:
                        lgr.info(
                            f"  3 pages with no new relevant jobs for '{query}' — stopping"
                        )
                        break
                else:
                    consecutive_empty_relevant = 0

        self.scrape_data = self._keyword_filter(list(seen_urls.values()))
        lgr.info(f"BrighterMonday: {len(self.scrape_data)} jobs")
        return self.scrape_data
