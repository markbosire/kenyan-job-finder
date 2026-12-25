# MyJobMag Scraper / Lightweight Search Client

**Files**: `scrapers/myjobmag.py`, `myjobmag_client.py`  
**Class**: `MyJobMag(ScraperBase)`  
**Source site**: [myjobmag.co.ke](https://www.myjobmag.co.ke)

## Why the old scraper returned 0 jobs
`scrapers/myjobmag.py` used the shared `scanned_pages` page-hash cache and did
`continue` on an unchanged page **before parsing it**. Because the DB is rebuilt
each run and cached hashes persist, page 1 was skipped and the next page was
empty, producing 0 jobs (`data/cron.log`: `Two consecutive unchanged pages — stopping`
then `MyJobMag: 0 jobs`). The old scraper also walked up to 100 pages per keyword,
parsed `search-close-note` related filler as real jobs, did not stop on the date
cutoff, and never checked expired listings.

## Current design (requests + BeautifulSoup only, no browser/CDP)
- `myjobmag_client.py` is a small shared client used by both the scraper and
  GoogleJobs link resolution. It has no dependency on Playwright, JobSpy,
  `scanned_pages`, or per-page cache DB.
- Search URL: `https://www.myjobmag.co.ke/search?q={keyword}&currentpage={page}`
  (server-rendered HTML, ~70–95KB per request).
- Card parsing:
  - Real cards: `li.job-list-li` with `h2 a[href^="/job/"]`.
  - **Stop parsing at `li.search-close-note`** — everything after it is related
    filler, not a match.
  - Skip empty/ad placeholder `li.job-list-li` with no `h2`.
  - Title + URL from the `h2 a`; company from `.job-logo img[alt]` (fallback
    `/jobs-at/` slug); date from `#job-date` (`DD Month`, year inferred);
    description snippet from `.job-desc`; `job_id` = URL slug.
- Pagination is capped (`myjobmag_max_pages`, default 2) and stops when:
  - no real cards / no next page,
  - every card date on a page is older than the `--days` cutoff, or
  - a date-descending page's tail is already older than the cutoff.
  Most daily keyword searches need only page 1 (1 request per keyword).
- **Expiry verification** (`myjobmag_verify_details`, default on):
  - Only shortlisted/in-window unique candidates (max 30) are detail-fetched
    (4 workers, ~1 request per candidate). Not a full-detail crawl.
  - Drops pages with "Oops! It seems this job ... has expired", "job has
    expired", `Job Not Found`, or JSON-LD `validThrough` in the past.
  - Enriches active jobs from JSON-LD: clean title, company, location, full
    description and `datePosted`.
  - If a detail request transiently fails, the listing row is kept.
- `find_myjobmag_job(title, company)` does one search page lookup for GoogleJobs
  rows whose `location` says `via MyJobMag`, then matches title/company
  (including title variants such as parenthetical suffixes).
- On-demand CLI:
  ```bash
  python myjobmag_client.py "software developer" --pages 1 --days 30
  python myjobmag_client.py "python" --json
  ```
- Sync into the app DB without running the full multi-source pipeline:
  ```bash
  python maintenance.py --sync-myjobmag --keywords "software developer,python" --days 30
  ```
  (`run.py` already includes `scrapers.myjobmag.MyJobMag` in the normal scrape list.)

## Notes
- MyJobMag `robots.txt` disallows `/?*` and `/search/jobs?*`; keep search volume
  light and on-demand/daily, not aggressive crawling.
- Search results include expired cards without visible expiry badges; detail
  verification handles actual expiry. Search pages are relevance/date ordered;
  `currentpage=99` returns HTTP 200 with no cards.
- `context/myjobmag.md` older notes about `#adbox`, "first 3 keywords", CDP
  requirement and unlimited 100-page pagination were stale.
