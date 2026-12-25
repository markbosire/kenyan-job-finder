import logging
import re
from datetime import datetime, timedelta
from bs4 import BeautifulSoup
from .base import ScraperBase
from .scanned_pages import compute_url_hash, is_page_unchanged, mark_page_scanned

lgr = logging.getLogger()


class CodingKenya(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = 'https://codingkenya.com'
        self.scrape_data = []
        self.name = "CodingKenya"
        self.days_limit = self.config.get('days_limit', 0)

    def _page_url(self, num):
        base = f'{self.base_url}/jobs/'
        if num <= 1:
            return base
        return f'{base}page/{num}/'

    def _fetch_page(self, url):
        # The listing is server-rendered. The old ?posted_before= query param now
        # returns 502 from the site, so we fetch plain paginated pages and filter locally.
        return self.send_request(url, 'get')

    def _parse_date(self, item):
        t = item.find('time')
        if t and t.get('datetime'):
            raw = t['datetime'][:10]
            try:
                return datetime.strptime(raw, '%Y-%m-%d')
            except ValueError:
                pass
        return None

    def _job_id(self, url):
        m = re.search(r'[?&]p=(\d+)', url)
        if m:
            return m.group(1)
        path = url.split('?', 1)[0].rstrip('/')
        return path.rsplit('/', 1)[-1] if path else ''

    def scrape(self):
        lgr.info(f"Scraping {self.name}")

        seen_urls = {}
        cutoff = datetime.now() - timedelta(days=self.days_limit) if self.days_limit > 0 else None
        for page in range(1, 100):
            page_url = self._page_url(page)
            html = self._fetch_page(page_url)
            if not html:
                break
            soup = BeautifulSoup(html, 'lxml')
            items = soup.find_all('li', class_='job_listing')
            if not items:
                lgr.info(f"  No jobs on page {page}")
                break

            # Drop expired listings and, if requested, listings older than days_limit.
            usable = []
            for item in items:
                classes = item.get('class') or []
                if 'status-expired' in classes:
                    continue
                d = self._parse_date(item)
                if cutoff is not None and d is not None and d < cutoff:
                    continue
                usable.append(item)

            if not usable:
                lgr.info(f"  All jobs expired/old on page {page} \u2014 stopping")
                break

            page_urls = []
            for item in usable:
                a = item.find('a', href=True)
                if a and a.get('href'):
                    page_urls.append(a['href'])

            url_hash = compute_url_hash(page_urls)
            if is_page_unchanged(self.name, page_url, url_hash):
                lgr.info(f"  Page {page}: unchanged, skipping")
                continue
            mark_page_scanned(self.name, page_url, url_hash)

            new_count = 0
            for item in usable:
                a = item.find('a', href=True)
                if not a:
                    continue
                url = a.get('href', '')
                if not url or url in seen_urls:
                    continue

                title_el = item.find('h3', class_='job-listing-loop-job__title')
                title = title_el.get_text(strip=True) if title_el else ''
                if not title:
                    continue

                company = ''
                company_div = item.find('div', class_='company')
                if company_div:
                    strong = company_div.find('strong')
                    if strong:
                        company = strong.get_text(strip=True)
                if not company:
                    img = item.find('img', class_='company_logo')
                    if img and img.get('alt'):
                        company = img['alt'].strip()

                loc_el = item.find('div', class_='job-location')
                location = loc_el.get_text(strip=True) if loc_el else ''

                d = self._parse_date(item)
                date_posted = d.strftime('%Y-%m-%d') if d else ''

                seen_urls[url] = {
                    'title': title, 'company': company, 'location': location,
                    'url': url, 'date_posted': date_posted, 'source': self.name,
                    'description': '', 'job_id': self._job_id(url),
                }
                new_count += 1

            lgr.info(f"  Page {page}: {len(items)} items, {len(usable)} usable, {new_count} new")

        self.scrape_data = list(seen_urls.values())
        lgr.info(f"CodingKenya: {len(self.scrape_data)} jobs")
        return self.scrape_data
