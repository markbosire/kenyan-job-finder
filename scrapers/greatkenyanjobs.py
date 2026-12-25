import logging
import re
from datetime import datetime, timedelta
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from .base import ScraperBase
from .utils import get_job_id

lgr = logging.getLogger()


class GreatKenyanJobs(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = 'https://www.greatkenyanjobs.com'
        self.url = 'https://www.greatkenyanjobs.com/jobs/newest-jobs'
        self.scrape_data = []
        self.name = "GreatKenyanJobs"
        self.days_limit = self.config.get('days_limit', 0)

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        html = self._fetch_page(self.url)
        if not html:
            lgr.error("Failed to fetch GreatKenyanJobs")
            return []

        soup = BeautifulSoup(html, 'lxml')
        links = self._extract_links(soup)
        lgr.info(f"Found {len(links)} job links")

        cutoff = datetime.now() - timedelta(days=self.days_limit) if self.days_limit > 0 else None
        seen = set()
        for job_url in links:
            if job_url in seen:
                continue
            seen.add(job_url)
            job = self._extract_job(job_url)
            if not job:
                continue
            if cutoff and job.get('date_posted'):
                try:
                    d = datetime.strptime(job['date_posted'][:10], '%Y-%m-%d')
                    if d < cutoff:
                        continue
                except ValueError:
                    pass
            self.scrape_data.append(job)

        self.scrape_data = self.filter_by_keywords(self.scrape_data)
        lgr.info(f"GreatKenyanJobs: {len(self.scrape_data)} jobs")
        return self.scrape_data

    def _fetch_page(self, url):
        # Listing and detail pages are server-rendered Joomla HTML.
        return self.send_request(url, 'get')

    def _extract_links(self, soup):
        links = set()
        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/job-detail/' in href or any(kw in href.lower() for kw in ['/job/', '/vacancy/', '/career/', '/position/']):
                links.add(urljoin(self.base_url, href))
        return list(links)

    def _extract_job(self, url):
        html = self._fetch_page(url)
        if not html:
            return None
        soup = BeautifulSoup(html, 'lxml')

        title = ''
        title_el = soup.select_one('[itemprop="title"]')
        if title_el:
            title = title_el.get_text(' ', strip=True)
        if not title:
            h1 = soup.find('h1')
            if h1:
                title = h1.get_text(strip=True)
        if not title and soup.title:
            # Fallback from <title>Job - TITLE job at COMPANY</title>
            m = re.match(r'Job\s*-\s*(.+?)\s+job\s+at\s+(.+)$', soup.title.get_text(strip=True))
            if m:
                title = m.group(1).strip()
        if not title:
            return None

        company = ''
        org_el = soup.select_one('[itemprop="hiringOrganization"]')
        if org_el:
            lines = [ln.strip() for ln in org_el.get_text('\n', strip=True).split('\n') if ln.strip()]
            # First meaningful line that is not a URL
            for ln in lines:
                if not re.match(r'https?://', ln):
                    company = ln
                    break
        if not company:
            name_el = soup.select_one('.jsjobs-company-name')
            if name_el:
                company = name_el.get_text(' ', strip=True)
        if not company and re.search(r'\s+job\s+at\s+', title, re.I):
            company = re.split(r'\s+job\s+at\s+', title, flags=re.I)[-1].strip()
        if not company and ' job at ' in title.lower():
            company = re.split(r'\s+job\s+at\s+', title, flags=re.I)[-1].strip()

        location = ''
        loc_el = soup.select_one('[itemprop="jobLocation"]')
        if loc_el:
            location = ' '.join(loc_el.get_text(' ', strip=True).split())

        date_posted = ''
        date_el = soup.select_one('[itemprop="datePosted"]')
        if date_el:
            raw = date_el.get_text(strip=True)
            m = re.match(r'(\d{4}-\d{2}-\d{2})', raw)
            if m:
                date_posted = m.group(1)
        if not date_posted:
            days_el = soup.select_one('.jsjobs_daysago')
            if days_el:
                text = days_el.get_text(' ', strip=True)
                m = re.search(r'(\d+)\s+Days?\s+Ago', text, re.I)
                if m:
                    d = datetime.now() - timedelta(days=int(m.group(1)))
                    date_posted = d.strftime('%Y-%m-%d')
                elif re.search(r'\btoday\b', text, re.I):
                    date_posted = datetime.now().strftime('%Y-%m-%d')
        if not date_posted:
            m = re.search(r'Date Posted:\s*\w+,\s*(\w+ \d{1,2},? \d{4})', soup.get_text('\n'))
            if m:
                raw = m.group(1).replace(',', '')
                try:
                    date_posted = datetime.strptime(raw, '%B %d %Y').strftime('%Y-%m-%d')
                except ValueError:
                    pass

        desc_el = soup.select_one('[itemprop="description"]')
        if desc_el:
            description = desc_el.get_text(' ', strip=True)[:2000]
        else:
            description = soup.get_text(' ', strip=True)[:1000]

        job_id = ''
        m = re.search(r'-(\d+)(?:/|$)', url)
        if m:
            job_id = m.group(1)
        if not job_id:
            job_id = get_job_id(url, self.name) or ''

        return {
            'title': title, 'company': company, 'location': location,
            'url': url, 'date_posted': date_posted, 'source': self.name,
            'description': description, 'job_id': job_id,
        }
