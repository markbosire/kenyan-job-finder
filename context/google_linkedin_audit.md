# Google Jobs & LinkedIn (JobSpy) Robustness Audit

Date: 2026-12-25  
Environment: `Kenya Job Finder` repo, `.venv/bin/python`, Playwright 1.61.0,
python-jobspy 1.1.82, system Chrome 159 (`/usr/bin/google-chrome`),
Chromium 155 (`/usr/bin/chromium`), Firefox, `xvfb-run`.

All live tests used isolated CDP ports/profiles (`9333`, `9334`, `9340`, `9341`)
and never touched `data/jobs.db`, `data/index.html`, or the app on port 9090.

---

## 1. Google Jobs (`scrapers/google_jobs.py`)

### Before / live test result

Live baseline command (fresh headless Chrome, en-KE locale, Nairobi geo):

```bash
.venv/bin/python - <<'PY'
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(executable_path='/usr/bin/google-chrome', headless=True,
                          args=['--no-sandbox','--disable-blink-features=AutomationControlled'])
    ctx = b.new_context(locale='en-KE', timezone_id='Africa/Nairobi',
                        viewport={'width':1366,'height':900})
    page = ctx.new_page()
    page.goto('https://www.google.com/search?q=software+developer+in+the+last+week&ibp=htl;jobs&hl=en&gl=ke',
              wait_until='domcontentloaded', timeout=45000)
    page.wait_for_timeout(5000)
    print(page.url, page.title())
    b.close()
PY
```

Result: **0 jobs**, redirected to:

```
https://www.google.com/sorry/index?continue=https://www.google.com/search...
```

Page text: *"Our systems have detected unusual traffic from your computer network.
This page checks to see if it's really you sending the requests, and not a robot."*
IP reported by Google: `41.90.181.244`.

Variants tested live, all blocked with the same `/sorry` CAPTCHA page:

- `/usr/bin/google-chrome` headless (with real Chrome UA, `en-KE`, Nairobi geo)
- `/usr/bin/chromium` headless
- `google.co.ke/search?...`
- Headed Chrome under `xvfb-run` with a persistent profile
- Firefox launch attempt (Playwright/session blocked)
- `requests` gets an `enablejs` interstitial that loops; JobSpy's Google scraper also returned 0 rows.

This is an IP-level Google bot block for the test host, not a selector or timeout
problem. Per instructions, no CAPTCHA/login bypass was attempted.

### Live test after changes

```bash
# Direct Playwright launch (no CDP needed)
cd /home/spidey/projects/kenyan-job-finder
timeout 60 env CDP_PORT=9341 .venv/bin/python - <<'PY'
import logging, time
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
from scrapers.google_jobs import GoogleJobs
g = GoogleJobs({'keywords': 'software developer', 'days_limit': 7})
t = time.time(); jobs = g.scrape()
print('LIVE_DIRECT_JOBS', len(jobs), 'ELAPSED', round(time.time()-t, 1))
PY
```

Result: `LIVE_DIRECT_JOBS 0` in ~5–10s, one request only, with explicit warning:

```
Google blocked/unavailable (google_sorry) ... — skipping without attempting CAPTCHA bypass
```

CDP path was also verified with `start_cdp.sh` on isolated port 9333; it connected
to the existing CDP browser and returned gracefully in ~8s (also blocked by IP).

### Synthetic DOM tests (parsing/selector/pagination/date logic)

Because Google returns `/sorry` for this IP, extraction logic was validated against
a local Playwright page fixture covering the current primary DOM and fallback DOM:

- 3/3 cards extracted with `job_id` from `<template id="j...">` (`ABC123`, `OLD999`, `DEF456`)
- Title/company/location/date extracted; `Just posted`, `30+ days ago`, `2 days ago` normalized
- Google redirect apply URL unwrapped: `https://www.google.com/url?q=https://acme.example/careers/123%3Futm%3Dx` → `https://acme.example/careers/123?utm=x`
- `source` parsed from `Apply on Acme Careers`; template description blocks merged
- 7-day filter correctly removed the 30-day-old role (`3 -> 2`)
- Fallback selector test (no `jscontroller="b11o3b"`, template-parent discovery) still extracted all 3 cards
- Empty page returned `[]`; scroll loop exits quickly when no cards exist

### Fixes made (Google Jobs)

- Added direct Playwright launch fallback when CDP is unavailable (system Chrome,
  bundled Playwright fallback, optional headed fallback under `DISPLAY`), while
  keeping CDP/`start_cdp.sh` as primary for logged-in browser sessions.
- CDP now opens its own tab in the existing browser context rather than navigating
  the user's active tab; always closes only its own tab/browser/Playwright in `finally`.
- Added robust Google blocker detection (`/sorry/`, `unusual traffic`, consent wall,
  `enablejs` interstitial). On an IP-wide block it **aborts remaining keyword queries**
  instead of hammering Google 15–21 times.
- Added consent cookies and a non-CAPTCHA consent-button click fallback; headless
  locale `en-KE`, timezone `Africa/Nairobi`, Nairobi geolocation, realistic UA, and
  stealth-ish launch flags. Optional proxy via config `proxy` or `GOOGLE_JOBS_PROXY`.
- Selector drift fixes: fallback card selectors (`div.job_seen_beacon`, `li.iFjolb`,
  and template-parent discovery), fallback title/company/location selectors, and
  line-based text fallback.
- Date handling: supports `Just posted`, `Today`, `Yesterday`, `X+ days ago`,
  minute/hour/day/week/month variants; `days_limit` config now respected (default 7);
  unknown date formats are kept rather than silently dropped; configurable time phrase
  (`24 hours`/`week`/`month`).
- Pagination/scroll: early exit when no cards; scrolls `infinity-scrolling`, feed,
  and `c-wiz` containers; stops after 3 unchanged docid hashes; no caching of empty results.
- Dedupes across keyword queries by `job_id`/`url`; limits default keyword queries to
  15 via configurable `max_keywords`.
- Better fallback listing URL for cards without an apply link:
  `https://www.google.com/search?q=...&ibp=htl;jobs&hl=en&gl=ke&docid=...`
  (the old `google.com/jobs?docid=...` returns 404).
- `check_captcha` in `scrapers/_playwright_common.py`: no longer false-positives on
  the generic word "challenge"; detects specific markers (`recaptcha`, `hcaptcha`,
  `challenge-platform`, `cf-challenge`, `/sorry/index`, unusual-traffic text, etc.).
- `_playwright_common.py`: `CDP_PORT`/`CDP_URL` env-overridable; `ensure_cdp(port=...,
  headless=..., force_restart=False)` reuses an already-running CDP browser instead of
  killing it, defaults to headless when no display, and passes `--user-data-dir`.
- `start_cdp.sh`: added `--user-data-dir` (required by modern Chrome for remote
  debugging, including Chrome 136+/159), env overrides `CHROME_CDP_PORT`,
  `CHROME_CDP_PROFILE`, `CHROME_CDP_HEADLESS`, and stealth/window flags.

### Blockers / recommendations (Google Jobs)

- Current network IP is on Google's `/sorry` blocklist for all Google web searches
  (including google.co.ke, headless/headed Chrome, and plain HTTP requests).
  No CAPTCHA/login bypass was attempted, per policy.
- To get live job counts, run on a residential/Kenyan egress IP, or configure
  `GOOGLE_JOBS_PROXY` to an allowed proxy, or use `start_cdp.sh` with
  `CHROME_CDP_HEADLESS=0` under `xvfb-run` and an authenticated profile.
- When Google returns results on an unblocked IP, existing cache
  (`data/scanned_pages.db`) still skips unchanged keyword pages; set
  `use_cache=False` in config to force a fresh scrape.
- Worth re-running the live test from an unblocked IP to confirm current Google DOM
  class names; fallback selectors and synthetic tests cover the known structure.

---

## 2. LinkedIn via JobSpy (`run.py`)

### Before / live test result

Default JobSpy pipeline (21 default keywords OR-ed, `location="Kenya"`, `days=7`):

```bash
.venv/bin/python - <<'PY'
import run, time
kw = 'software developer,full stack developer,frontend developer,backend developer,cloud engineer,DevOps engineer,site reliability engineer,platform engineer,data engineer,data scientist,AI engineer,machine learning engineer,solutions architect,IT support,junior developer,Python developer,JavaScript developer,Go developer,API developer,ui/ux,flutter developer,mobile developer'
t = time.time(); df = run.run_jobspy_scrapers(kw, 7)
print(len(df), df['job_url'].nunique(), round(time.time()-t, 1))
print('descriptions:', df['description'].notna().sum())
PY
```

Before results:

- **110 rows, 55 unique URLs** (every job duplicated 2× by the `remote=True`/`remote=False` loops)
- **0 non-empty descriptions** (`description` was `NaN`/`None` because `linkedin_fetch_description` was not enabled)
- Elapsed: **66.6s**
- Raw `scrape_jobs(..., location="Kenya")` without the module-level Country patch raised
  `LinkedInException: Invalid country string: 'kenya'`; the patch made it work.
- Direct test of guest endpoint: pages are 10 cards each; for `software developer`
  in Kenya within 7 days there were 39 unique jobs (start 0..30; start 40 empty).
  `is_remote=True` (`f_WT=2`) returned the **identical** result set as `False`.
- A 1.5s inter-page delay produced HTTP 429 on one page; retry cleared quickly.
- Job detail pages (`/jobs/view/{id}`) are publicly accessible and contain
  descriptions (verified on 3 roles: 1.9k–7.6k chars).

### After / live test results

Exact same default-keyword live command (final implementation):

- **51 rows, 51 unique URLs** (live inventory changed slightly between runs; no duplicates)
- JobSpy offset pages: `0,10,20,30,40,50` returned 10,10,10,10,10,5 cards;
  offset 30 had only 6 new (overlap) → deduped; offset 60 was an empty end probe.
- **51/51 descriptions fetched** (mean 5,146 chars, min 1,326, max 12,215)
- Date range: `2026-12-18` … `2026-12-24` (7-day `f_TPR` intact)
- **10 HTTP 429 retries** during detail fetching; all recovered via backoff, 0 missing descriptions
- Elapsed: **103.2s** (previous 66.6s included no detail pages at all; detail enrichment now does 51 extra requests)
- `normalize.merge_and_dedupe([], df)` → 50 normalized jobs (one intentional
  title/company/location duplicate collapsed by existing normalizer)
- Direct fallback test (`_scrape_linkedin_guest_direct`, max 12, descriptions on):
  **12 rows, 12/12 descriptions, 17.6s**, 1 recovered 429.

### Fixes made (LinkedIn / JobSpy)

- Cleaned Kenya patch into `_install_jobspy_kenya_country()` (idempotent, handles
  `kenya`/`ke`, called at import and at start of `run_jobspy_scrapers`).
- Removed duplicate `remote=True`/`remote=False` loop: guest search ignores the
  remote filter for Kenya and returned identical rows. Remote roles are flagged from
  title/location/content instead.
- Pagination now advances in 10-result guest-page steps (`offset=0,10,...,<1000`),
  stops after the first empty page, and retries empty pages once after backoff to
  distinguish end-of-results from a swallowed 429.
- Retries/backoff (exponential + jitter, up to 4 attempts) on LinkedIn search/detail
  requests for 429/403/5xx/999/network errors; per-attempt retries around
  `scrape_jobs` too (JobSpy can raise or return partial/empty on rate limit).
- Dedupe by `job_url`/`id` across pages and calls; caps at configurable
  `max_results=300` and `start<1000`.
- Description enrichment: fetches detail pages for every row with missing
  description, preferring the lighter guest endpoint
  `https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}` and falling back to
  `/jobs/view/{id}`. Extracts clean text from `show-more-less-html__markup`,
  direct apply URL from `code#applyUrl`, and paces requests with 0.5–1.0s jitter.
- Direct LinkedIn guest fallback (`_scrape_linkedin_guest_direct`) if JobSpy is
  unavailable/fails/returns no rows; parses the same card fields and enriches
  descriptions with the same retry logic.
- No user LinkedIn credentials used; all requests are public/guest endpoints.

### Blockers / recommendations (LinkedIn)

- LinkedIn guest endpoint aggressively rate-limits bursts (429), especially detail
  pages; retries work but add latency (103s for 51 jobs). If latency matters, make
  description fetching optional via `fetch_descriptions=False` or run it for recent
  jobs only.
- Search result counts vary by minute (55 vs 51 unique live) and LinkedIn caps
  guest pagination around ~1000 start offset.
- The default 21-keyword `OR` query still returns some broad/non-tech-adjacent roles
  (e.g., internships) because LinkedIn tokenizes OR terms; existing normalization
  and downstream filtering are unchanged. If stricter relevance is desired, split
  into smaller keyword batches or filter client-side.

---

## Files changed (ownership respected)

- `scrapers/google_jobs.py`
- `scrapers/_playwright_common.py`
- `start_cdp.sh`
- `run.py` (JobSpy Kenya patch, LinkedIn helpers, `run_jobspy_scrapers`; no other pipeline functions changed)
- `context/google_linkedin_audit.md` (this file)

Not touched: other `scrapers/*.py`, `app/`, `api.py`, `normalize.py`,
`requirements.txt`, `tests/`, `data/jobs.db`, `data/index.html`.
