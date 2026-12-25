import logging

from myjobmag_client import (BASE_URL, new_session, search_myjobmag,
                             verify_myjobmag_jobs)
from .base import ScraperBase

lgr = logging.getLogger()


class MyJobMag(ScraperBase):
    """Lightweight requests-only MyJobMag search scraper.

    The listing page is server-rendered and already includes title, company,
    date, URL and a description snippet. We therefore avoid browser automation,
    per-job detail fetches and the scanned_pages cache; pagination stops as soon
    as results are exhausted or older than the configured day window.
    """

    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.base_url = BASE_URL
        self.scrape_data = []
        self.name = "MyJobMag"
        self.days_limit = int(self.config.get('days_limit', 0) or 0)
        self.max_pages = max(1, int(self.config.get('myjobmag_max_pages', 2) or 2))
        self.verify_details = bool(self.config.get('myjobmag_verify_details', True))
        self.max_details = int(self.config.get('myjobmag_max_details', 60) or 60)
        self.detail_workers = int(self.config.get('myjobmag_detail_workers', 4) or 4)

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        queries = []
        for query in self.keywords or []:
            query = str(query or "").strip()
            if query and query not in queries:
                queries.append(query)
        if not queries:
            lgr.info("MyJobMag: no search keywords configured")
            return []

        session = new_session()
        seen = {}
        try:
            for query in queries:
                jobs = search_myjobmag(
                    query,
                    max_pages=self.max_pages,
                    days_limit=self.days_limit,
                    session=session,
                    timeout=15,
                    pause=0.15,
                )
                new_count = 0
                for job in jobs:
                    url = job.get("url")
                    if url and url not in seen:
                        seen[url] = job
                        new_count += 1
                lgr.info(
                    f"  MyJobMag '{query}': {len(jobs)} results "
                    f"({new_count} new)"
                )
        finally:
            try:
                session.close()
            except Exception:
                pass

        jobs = list(seen.values())
        if jobs and self.verify_details:
            before = len(jobs)
            jobs = verify_myjobmag_jobs(
                jobs, timeout=15, max_workers=self.detail_workers,
                max_details=self.max_details, log=lgr,
            )
            lgr.info(
                f"MyJobMag: detail checks {before} -> {len(jobs)} active jobs"
            )
        self.scrape_data = jobs
        lgr.info(f"MyJobMag: {len(self.scrape_data)} jobs")
        return self.scrape_data
