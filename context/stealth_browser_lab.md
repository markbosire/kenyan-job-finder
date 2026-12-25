# Stealth Browser Lab — nodriver / camoufox / Xvfb (2026-12-25)

Scope: test whether a real stealth browser layer can unlock the currently blocked
**UNICEF careers** and **Google Jobs** pages for this host, without touching the
production DB, the app on port 9090, `requirements.txt`, existing scrapers, or the
user's running Chrome/profile. Only these files were created:

- `scrapers/stealth_base.py` — reusable helper (`fetch_html`, `StealthSession`, `fetch_google_jobs`, CLI)
- `scrapers/unicef.py` — working UNICEF scraper (class `UNICEF`)
- `context/stealth_browser_lab.md` — this report

All tests used isolated temporary `user-data-dir`s and a private `Xvfb` display.
The user's Chrome (PID 34767) was never signalled or reused; the existing
Playwright/CDP layer was not modified.

---

## 1. Packages installed (for main to add to requirements if desired)

Installed into `.venv` only (system-site-packages):

| Package | Version | Notes |
|---|---|---|
| `nodriver` | **0.50.99** | Default engine; drives system Chrome via CDP. Pulled `mss 10.2.0`, `deprecated 3.0.1`, `wrapt 2.5.2`. |
| `camoufox` | **0.5.11** | Optional Firefox-based engine. In this release `camoufox` is an alias of **Camoucat** (`camoucore 0.8.3`, `camoucat 0.5.12`); emits a `FutureWarning`. Pulled `httpx`, `anyio`, `rich`, `numpy 2.5.5` (venv-local), `orjson`, etc. |
| `playwright` | 1.61.0 (already present) | Used underneath camoufox. |

Suggested additions (optional, only needed if these modules are imported):
`nodriver==0.50.99`, `camoufox==0.5.11`. No other project file was changed.

### Camoufox browser download note

- `.venv/bin/camoufox fetch` was attempted with a 300 s cap: the current build
  (`camoucat-159.0-beta.48-lin.x86_64.zip`) is **1.34 GB** and did not finish in
  5 min; the command was killed by `timeout` and its empty partial directory removed.
- A previously cached browser build exists at
  `~/.cache/camoufox/browsers/official/158.0.1-beta.41-3f2eb1d0/camoufox-bin`
  (from an earlier environment setup). Calling `camoufox.pkgman.camoufox_path()`
  triggers an automatic re-download because 158 is "outdated" for the installed
  package, so `stealth_base.find_camoufox_executable()` locates the cached binary
  directly and passes it as Playwright `executable_path` — no network, no hang.
- Result: camoufox works in this environment, but on a fresh machine
  `camoufox fetch` needs a long download window (or `STEALTH_CAMOUFOX_PATH`).

---

## 2. API (`scrapers/stealth_base.py`)

```python
from scrapers.stealth_base import fetch_html, StealthSession, fetch_google_jobs

# One-shot fetch: isolated profile, optional selector wait, auto cleanup.
res = fetch_html(
    "https://jobs.unicef.org/jobs/search?country_codes%5B%5D=KE",
    wait_selector="a[id^='link_job_title_']",
    timeout=45,
    use_xvfb=True,
    engine="auto",       # "nodriver" | "camoufox" | "auto"
    headless=False,      # False + use_xvfb=True -> headed Chrome on a private Xvfb
)
print(res.status, res.title, len(res.html), res.blocked, res.block_reason)
print(res.engine, res.mode, res.elapsed, res.selector_found, res.final_url)

# Reuse one browser/profile across pages (one WAF challenge, many fetches).
with StealthSession(engine="nodriver", headless=False, use_xvfb=True) as s:
    listing = s.fetch(listing_url, wait_selector="a[id^='link_job_title_']")
    detail  = s.fetch(job_url, wait_selector='script[type="application/ld+json"]')

# Google Jobs convenience wrapper (no CAPTCHA solving; inspect .blocked)
g = fetch_google_jobs("software developer in the last week", engine="nodriver", headless=False)

# CLI
# .venv/bin/python -m scrapers.stealth_base URL --engine auto --headless \
#     --wait-selector "div.job" [--scroll] [--save-html /tmp/out.html]
```

Behaviour:

- Returns `FetchResult` (`.html`, `.status`, `.title`, `.url`, `.final_url`,
  `.engine`, `.mode`, `.elapsed`, `.blocked`, `.block_reason`, `.selector_found`,
  `.error`; also dict-style `.get()` / `[]`).
- Chrome preference: `STEALTH_CHROME_PATH` / `CHROME_PATH` → `/opt/google/chrome/chrome`
  → `/usr/bin/google-chrome*` → `/usr/bin/chromium*` → PATH lookup.
- Display selection when `headless=False`: Linux + `use_xvfb=True` + `Xvfb` found
  → start a **private Xvfb** on the first free display `:90+` and temporarily export
  `DISPLAY` (works even when `$DISPLAY` is unset; verified with `env -u DISPLAY`);
  else existing `$DISPLAY`; else fall back to headless. Xvfb startup failure also
  falls back to headless with a note in `.error`.
- `engine="auto"` tries nodriver, then camoufox; missing module/binary produces a
  clean `EngineUnavailable`/`FetchError` explaining what to install/run.
- `StealthSession` keeps a nodriver browser on a private asyncio-loop thread (or a
  camoufox browser in-process), closes the browser, removes its temp profile and
  stops its Xvfb on exit.
- `detect_blocker()` reports CAPTCHA/WAF walls (`google_sorry_captcha`,
  `aws_waf_challenge`, `cloudflare_challenge`, `bot_challenge`, …) without solving
  them. WAF script markers only count when visible page text is tiny, because
  passed UNICEF pages still contain `challenge.js` in a script tag.
- Quirk handled: nodriver's `Tab.evaluate(..., return_by_value=True)` returns a
  `RemoteObject` for falsy values (including `false` and `0`); the helper unwraps it.

---

## 3. Live test results

Host: 12 cores, 15 GB RAM, `DISPLAY=:0` present. `mode` column = actual mode used.
"Count" = rendered job cards found in returned HTML.

| Site | Engine | Mode | HTTP status | Count | Time | Notes |
|---|---|---|---:|---:|---:|---|
| example.com | nodriver | headless | 200 | n/a | 1.24 s | Baseline launch/fetch/close OK |
| example.com | nodriver | xvfb | 200 | n/a | 1.79 s | Private Xvfb `:9x`, OK |
| example.com | nodriver | xvfb (DISPLAY unset) | 200 | n/a | 1.69 s | Server no-DISPLAY fallback OK |
| example.com | camoufox | headless | 200 | n/a | 5.34 s | Cached 158 build via `executable_path` |
| example.com | camoufox | xvfb | 200 | n/a | 3.63 s | OK (noisy "Skipping unknown patch" stdout) |
| **UNICEF** listing `?country_codes[]=KE` | nodriver | headless | 202* | **5 cards / 6 total** | 6.4–6.8 s | WAF JS challenge passes in ~4 s, then full page ~220 KB |
| **UNICEF** listing `?country_codes[]=KE` | nodriver | xvfb | 202* | **5 cards / 6 total** | 5.4–5.7 s | Same result under Xvfb |
| **UNICEF** listing `?country_codes[]=KE` | camoufox | headless | 200 | **5 cards** | 12.7 s | Full page ~225 KB |
| **UNICEF** listing `?country_codes[]=KE` | camoufox | xvfb | 202* | **5 cards** | 12.7 s | Full page ~225 KB |
| UNICEF detail page | nodriver | headless | 202* | 1 `JobPosting` JSON-LD | 6.0 s | Full details incl. description, datePosted, identifier |
| **UNICEF full scraper** (`scrapers/unicef.py`) | nodriver | xvfb | 202* | **6 jobs** | 14.8 s | 2 listing pages + 6 detail pages, one session |
| **Google Jobs** `/search?...&ibp=htl;jobs` | nodriver | headless | 200 | **0** | 31.2 s | Redirected to `/sorry/index` CAPTCHA |
| **Google Jobs** | nodriver | xvfb | 200 | **0** | 31.4 s | Redirected to `/sorry/index` CAPTCHA |
| **Google Jobs** | camoufox | headless | 200 | **0** | 27.0 s | Redirected to `/sorry/index` CAPTCHA |
| **Google Jobs** | camoufox | xvfb | 200 | **0** | 27.1 s | Redirected to `/sorry/index` CAPTCHA |
| WhatJobs tech Kenya (`.jobCard`) | nodriver | headless | 200 | **10 cards** | 3.3 s | Plain requests gets **403** (5.5 KB); stealth needed |
| WhatJobs tech Kenya | nodriver | xvfb | 403 (content still rendered) | **10 cards** | 9.8 s | 322 KB page with 10 cards |
| ReliefWeb jobs RSS | nodriver | headless / xvfb | 202 | RSS feed (~233 KB) | 26 s | Plain requests gets 202 + 2.3 KB challenge shell; browser returns valid `<rss>` (selector `item` did not match in HTML parser, so `.selector_found=False`) |
| Jiji jobs | plain requests | — | 200 | n/a | 1.1 s | 255 KB server-rendered; no stealth needed |
| Joballer jobs | plain requests | — | 200 | n/a | 0.2 s | 560 KB; no stealth needed |
| Workday WFP CXS | plain requests | — | 429 | n/a | 0.8 s | Rate-limited; unchanged, not browser-tested |

`*` **UNICEF status 202**: the WAF's first response is 202; after the browser runs
the challenge JS and the page reloads, rendered content is complete. Navigation
Timing still reports the initial 202, so status is informational only. The helper's
blocker check correctly returns `blocked=False` once the listing content exists.

### UNICEF — details and scraper

- Plain `requests`/`curl` to UNICEF returns **202 with a 2.4–7 KB WAF challenge
  shell** (no jobs). The browser executes the challenge normally; it is not solved
  or bypassed by us.
- The earlier candidate URL `?location=Kenya` is **ignored** by the current site:
  it renders all **213 global jobs** (5/page, 43 pages; e.g. Geneva, Budapest,
  Nicaragua). The working filter is **`https://jobs.unicef.org/jobs/search?country_codes%5B%5D=KE`**
  → **"Displaying 1 - 5 of 6 in total"** (page 2 has 1 job).
- `scrapers/unicef.py` (`class UNICEF(ScraperBase)`) opens one `StealthSession`,
  reads listing pages (detects total/pages, stops cleanly), then fetches each
  detail page and parses `JobPosting` JSON-LD. Each job dict has
  `title, company='UNICEF', location, url, date_posted (YYYY-MM-DD), source='UNICEF',
  description (plain text ≤4000 chars), job_id (JSON-LD identifier.value, fallback URL slug)`.
  It falls back to listing title/location/URL if a detail page is blocked and returns
  `[]` with a warning if the browser cannot start. Keyword and `days_limit` filters
  follow the existing scraper contract.
- Live scraper tests (2026-12-25):
  - no keywords, `days_limit=0`, Xvfb → **6 jobs** in 14.8 s (5 posted 2026-12-11..12-22, 1 older 2026-09-21; all Kenya).
  - `keywords='health'`, `days_limit=0`, headless → **2 jobs** in 12.8 s.
  - no keywords, `days_limit=7`, Xvfb → **1 job** in 13.1 s (2026-12-22; the 2026-12-18 job is exactly 7 days old at midnight and is cut by the same cutoff logic as other scrapers).
- `run.py` does **not** yet include UNICEF in `scraper_paths` (not editable in this task).
  To integrate: add `'scrapers.unicef.UNICEF'` to `run_kenya_scrapers` or run
  `UNICEF(config).scrape()` directly. Default is headed Chrome under private Xvfb;
  set config `stealth_headless: True` for headless servers if preferred.

### Google Jobs — blocked for this host IP

- All four engine/mode combinations redirected to
  `https://www.google.com/sorry/index?continue=...` with title containing the
  search URL and 0 job cards. Blocker reason: `google_sorry_captcha`.
- No CAPTCHA was clicked or solved. The time (~27–31 s) is the helper waiting out
  the selector timeout on the CAPTCHA page.
- Conclusion: fresh stealth browsers (nodriver Chrome, camoufox Firefox), headless
  or under Xvfb, do **not** unlock Google Jobs from this host. The existing
  `GoogleJobs` scraper's CDP path (real logged-in/user Chrome) or a different
  network/proxy remains the only realistic route; `fetch_google_jobs()` is available
  for a future non-flagged environment.

### Other bot-challenged sources checked

- **WhatJobs** (`en-ke.whatjobs.com/jobs/technology-in-kenya`): `requests` → 403;
  nodriver (headless or Xvfb) → 10 `.jobCard` results. Good candidate for
  `stealth_base` if added later.
- **ReliefWeb RSS**: `requests` → 202 challenge shell; nodriver returns valid RSS
  (~233 KB) even though status stays 202.
- **Jiji**, **Joballer**: plain HTTP 200 with full server-rendered content; no
  stealth required. **Workday WFP** was 429 (throttling, not a WAF challenge).

---

## 4. Memory / time per launch

Measured with `psutil` summing RSS of the Python process plus all descendants
(browser renderer/GPU/utility/zygote, and our Xvfb) every 50 ms; **shared memory is
double-counted**, so treat these as upper-bound process-tree figures. Test page:
`https://example.com` via `StealthSession`, including launch + fetch + close.

| Engine | Mode | Launch+fetch+close | Peak process-tree RSS | Peak procs |
|---|---|---:|---:|---:|
| nodriver | headless | 1.24 s | ~1,367 MB | 14 |
| nodriver | xvfb | 1.79 s | ~1,710 MB | 16 (incl. Xvfb) |
| camoufox | headless | 5.34 s | ~1,131 MB | 8 |
| camoufox | xvfb | 3.63 s | ~1,284 MB | 9 |

Practical figures: nodriver+Xvfb starts in ~1–2 s; camoufox in ~3–6 s first launch
(faster on warm runs). Full UNICEF scrape (2 listings + 6 details) ≈ 13–15 s,
one browser. Google Jobs failure path ≈ 27–31 s because it waits for cards that
never appear; callers should check `result.blocked` / use a shorter timeout.

## 5. Cleanup verification

After all tests:

- `ps` shows **no** processes matching `stealth_nodriver_*`, `stealth_session_*`,
  `stealth_probe_*`, `camoufox-bin`, or `Xvfb :90..:250`.
- No leftover `/tmp/stealth_nodriver_*`, `/tmp/stealth_session_*`,
  `/tmp/stealth_probe_*`, or `/tmp/stealth_xvfb_*` directories.
- Only pre-existing X sockets `/tmp/.X11-unix/X0`, `X1` remain.
- User's Chrome PID 34767 is still running with the same start time; it was never
  used or signalled.

## 6. Recommendations

1. Use `nodriver` + private `Xvfb` (`headless=False, use_xvfb=True`) as the default
   for WAF-challenged sites on this host: it is the fastest and renders full JS.
   Use `headless=True` only where the site behaves the same (UNICEF does; whatjobs
   also rendered headless).
2. Use one `StealthSession` per scraper run (listing + details); do not create a
   new browser per job — each new profile would repeat the WAF challenge.
3. Add UNICEF to `run_kenya_scrapers` if desired; expect ~15 s per run and 6 Kenya
   jobs at test time. Keep `days_limit` default in mind: most UNICEF posts are
   older than 7 days and will be filtered out by `--days 7`.
4. Do not rely on stealth browsers for Google Jobs here: the IP is CAPTCHA-flagged
   for `/sorry` across Chrome/Firefox, headless/Xvfb. Keep the existing CDP
   approach and treat `google_sorry_captcha` as a stop signal.
5. Document that camoufox's current `camoufox fetch` asset is 1.34 GB; only enable
   it when a recent browser build is already cached, or run the fetch during
   provisioning. Avoid calling `camoufox_path()` at runtime (it can silently start
   that download).
6. Keep concurrency low (1 browser at a time) and retain the small delays between
   detail fetches; these sites are public but rate/WAF-sensitive. Never add CAPTCHA
   solving or login bypass.
