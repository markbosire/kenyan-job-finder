# Wueh!

Aggregates tech/professional jobs from Kenyan job boards, ATS feeds and LinkedIn into one SQLite database, with a Flask web app for accounts, per-user application tracking, job detail pages and AI-generated application kits (ATS-friendly CV and cover letter as PDF or editable DOCX, plus application email).

## Stack

- **Web**: Flask + Flask-Login + waitress, session auth (scrypt password hashes)
- **DB**: SQLite (WAL mode) at `data/jobs.db`
- **Scraping**: requests/BeautifulSoup/lxml + public RSS/JSON/ATS APIs, short-lived headless Playwright for Google Jobs (no persistent CDP needed), JobSpy + LinkedIn guest endpoints, `nodriver` headless (private Xvfb optional) for WAF-protected UNICEF/WhatJobs/ReliefWeb, optional `camoufox`
- **AI**: Gemini (primary) → Groq → OpenRouter free tiers with SQLite-backed rate limiting and caching; `fpdf2` for PDFs and `python-docx` for editable DOCX downloads

## Setup

```bash
git clone https://github.com/markbosire/kenyan-job-finder.git jobscraper
cd jobscraper

python3 -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\activate

pip install --upgrade pip
pip install --only-binary :all: -r requirements.txt
playwright install chromium            # only needed for Google Jobs Playwright fallback

# System browser required for Playwright/nodriver (Debian/Ubuntu example)
sudo apt update && sudo apt install -y chromium-browser xvfb
```

Copy `.env.example` to `.env`, fill in keys, and lock it down:

```bash
cp .env.example .env
chmod 600 .env
```

Required env vars:

- `SECRET_KEY` — long random string for Flask sessions (`python -c "import secrets; print(secrets.token_hex(32))"`)
- `GEMINI_API_KEY`, optional `GROQ_API_KEY`, optional `OPENROUTER_API_KEY` — free-tier AI keys
- `SESSION_COOKIE_SECURE=1` when serving over HTTPS

`app/ai.py` loads `.env` from the repo root. When launching the server manually you can also `set -a; . ./.env; set +a` before `python api.py`.

## Run

```bash
# 1. Scrape jobs into ./data/jobs.db
python run.py --days 30
python run.py --keywords "software developer,python,devops" --days 30
python run.py --skip-jobspy        # Kenyan sources only
python run.py --skip-kenya         # LinkedIn/JobSpy only
python run.py --nontech --keywords "sales,marketing,accountant" --days 30

# Per-user lookup + feed distribution (also scheduled every 6h)
.venv/bin/python user_cron.py --dry-run   # preview matches, no writes
.venv/bin/python user_cron.py             # lookup + distribute
.venv/bin/python user_cron.py --skip-lookup  # redistribute existing pool only

# 2. Start web app (loads .env; set SECRET_KEY in environment or source .env)
set -a; . ./.env; set +a
python api.py --port 9090

# 3. Tests
.venv/bin/python -m pytest -q
```

Open http://127.0.0.1:9090 — you will be redirected to sign in/register.

## CI/CD & deployment

- **CI** (`.github/workflows/ci.yml`): on pushes/PRs to `master`, installs `requirements.txt` on Python 3.13 and runs `python -m pytest -q`.
- **Deploy** (`.github/workflows/deploy.yml`): after a successful CI run on `master` (or manual `workflow_dispatch`), rsyncs the application over SSH to the OCI Always Free server and runs `deploy/remote_deploy.sh`.
- `deploy/remote_deploy.sh` installs/updates the Python venv, refreshes dependencies from `requirements.txt`, installs/restarts the `deploy/wueh.service` systemd unit (`api.py --host 0.0.0.0 --port 80`), installs npm packages + the local Baileys WhatsApp sender (`deploy/wueh-whatsapp.service` on `127.0.0.1:3010`), installs `/etc/cron.d/wueh` from `deploy/wueh.cron` (**separate 30-minute job-rotation cron `job_cron.sh` plus frequency-specific WhatsApp alert cron entries matching the profile UI settings**), and verifies `http://127.0.0.1/api/health`.
- Local secrets/state are never synced: `.env`, `data/jobs.db*`, `data/scanned_pages.db*`, `data/generated/`, logs and `output/` are excluded; the server keeps its own `.env` and database. `.env` must exist in the deploy directory before the first deploy.
- Required GitHub repository secrets: `OCI_HOST`, `OCI_USER`, `OCI_SSH_KEY` (dedicated deploy private key); optional `OCI_PORT` (default 22). Optional repository variable: `DEPLOY_PATH` (default `/opt/wueh`).
- Server prerequisites: Oracle Linux/Ubuntu user with passwordless sudo, `rsync`, Python 3.10+ and `python3 -m venv`; the deployed service needs outbound/inbound access for the web app when Cloudflare origin routing is added.

## Accounts & auth

- `POST /api/auth/register` `{email, password, name?}` — creates account and signs in (201)
- `POST /api/auth/login` `{email, password}` — signs in
- `POST /api/auth/logout` — signs out
- `GET /api/auth/me` — current user or 401
- `GET /api/health` — public health check

Auth uses Werkzeug scrypt hashes and a 30-day `HttpOnly`, `SameSite=Lax` cookie (`kjf_session`). No email verification/notification flows by design. All other `/api/*` routes return JSON `401` when signed out. Each account has its own `job_status` rows (`applied`, `bookmarked`, `ignored`); the legacy global status table is migrated to the earliest user if present and older per-user tables are migrated to allow `bookmarked`.

## Profile & onboarding

Every account must complete `/profile` before the jobs home (`/`), sources page (`/sources`) or job APIs unlock. Incomplete users are redirected to `/profile`; `/api/jobs`, `/api/status`, `/api/sources`, `/api/saved-searches`, `/job`, `/api/jobs/generate`, and artifacts return `403 {"needs_profile": true}` until complete.

The profile has four required sections (completion requires at least one item in each):

- **Job experience** — repeatable entries: job title, company, location, start/end dates, current-role flag, description.
- **Skills** — tag list (e.g. Python, Flask, SQL).
- **Jobs you want searched** — desired job titles/keywords that will drive per-user queries.
- **Job levels** — fixed options used in queries: `Internship`, `Entry level`, `Junior`, `Mid level`, `Senior`, `Lead / Principal`, `Manager`, `Director / Executive`.
- Optional basics: full name, headline, location, phone, summary.

API:

- `GET /profile` — profile page (login required)
- `GET /api/profile` → `{profile: {...}, options: {job_levels: [...]}}` (`profile.completed`, `profile.missing`)
- `PUT`/`POST /api/profile` — replace profile/experiences/skills transactionally; validates and returns `{ok, profile, completed, missing, redirect}` where `redirect` is `/` once complete else `/profile`.

Data layer (`app/profile.py` + `app/db.py`): `user_profiles(user_id PK, full_name, headline, location, phone, summary, desired_jobs JSON, job_levels JSON, timestamps)`, `user_experiences(...)` and `user_skills(...)` ordered lists. The per-user cron uses `desired_jobs` + `job_levels` to look up and distribute each account's feed; jobs home/UI stays gated until a complete profile exists.

### Per-user feed & cron

**Scheduled per-user full-source scrape rotation**: `job_cron.sh` runs via `/etc/cron.d/wueh` every 30 minutes (`*/30 * * * *`) and calls `user_search.py --rotation --batch-size 8` (configurable via `SEARCH_ROTATION_BATCH_SIZE`) under its own flock lock. It only updates the jobs pool/feeds and never sends WhatsApp messages. Each complete profile advances its own cursor in the `search_rotation` table: Grace’s cleaned list of **209** titles is searched 8 titles per run (27 runs to cover all 209; cursor wraps), while small profiles (Mark’s 3 titles) search all their titles every run. Cursors advance only when that profile’s run succeeds; failed/timeout batches retry next slot. It launches **one independent subprocess per complete user, in parallel** (`--workers 2` by default), each running the full `run.py` pipeline with **every source** (all Kenya scrapers + JobSpy/LinkedIn, merge, semantic relevance, date verification) using only its own batch keywords — users never share search terms. Each worker logs to `data/user_search_user_<id>.log`; the parent merges scraped jobs into the pool, enriches new URLs (links/methods), and redistributes feeds. `user_cron.py` remains as a lightweight manual MyJobMag+BrighterMonday helper; it is no longer in the 30-minute cron.

For each account with a complete profile:
1. **Independent full scrape batch**: rotation mode passes the next batch of titles (default **8**, `--batch-size`, stored per-user in `search_rotation.cursor`) to dedicated all-source `run.py --keywords-file ... --dump-json ...` subprocesses; all 51 configured sources (31 Kenyan/ATS + 20 UN/global direct + aggregator) and JobSpy/LinkedIn run for that user with only that batch’s keywords. Non-rotation runs still support `--max-keywords N`, `--keywords "a,b"`, `--keywords-file list.json`, `--days 45`, `--user-id N`, `--no-parallel`. Grace’s profile was cleaned from **267 → 209 search titles** by collapsing level/seniority and spelling/word-order variants (58 redundant titles removed across 35 groups: Policy Analyst/Officer/Assistant/Associate/Intern → Policy, Communications Assistant/Intern/Officer → Communications, etc.). `python user_search.py --rotation --dry-run` shows each profile’s next batch. The lightweight `user_cron.py` helper remains available for manual MyJobMag+BrighterMonday spot lookups.
2. **Store + enrich**: verified new postings are upserted into the shared `jobs` pool; direct-link resolution and application-method detection run only for those new URLs (`resolve_database_links(urls=...)`, `enrich_database_methods(urls=...)`).
3. **Distribute**: after the parallel scrapes finish, active/listable pool jobs that pass semantic relevance for the user's profile and their `job_levels` are written to `user_jobs(user_id, url, matched_keyword, delivered_at, first_delivered_at, is_new)`. Stale/unmatched rows are removed from the user's feed; expired/removed/unlinked GoogleJobs stay hidden. The first run backfills existing matches silently; newly discovered/matched jobs get `is_new=1` for the dashboard **New** meta marker until the next run.
4. **Observability**: each per-user run is logged in `user_lookup_runs(id, user_id, started_at, finished_at, status, keywords_json, levels_json, lookups_json, fetched, new_jobs, matched, delivered, new_delivered, removed, error)`. `GET /api/feed/runs` returns the current user's latest 20 runs, feed readiness, and feed count.

Once a user has a successful (`status='ok'`) run, `GET /api/jobs` and `GET /api/sources` are scoped to their `user_jobs` feed plus any explicit `job_status` Applied/Ignored rows (so tracked jobs stay visible while active). Before the first run, the dashboard falls back to the global active pool so new accounts can browse immediately. `GET /api/jobs` adds `feed_ready`, `matched_keyword`, `delivered_at`, `first_delivered_at`, and `is_new`.

Full-source scheduled CLI: `python user_search.py [--db ./data/jobs.db] [--rotation] [--batch-size 8] [--days 45] [--max-keywords 20] [--workers 2] [--user-id N] [--keywords-file kw.json] [--skip-verify] [--skip-enrich] [--no-parallel] [--dry-run]`. The 30-minute cron advances `--rotation` batches until every cleaned title has been searched, then wraps around. Lightweight helper CLI: `python user_cron.py [--user-id N] [--skip-lookup] [--dry-run]`. Local and production runs verified the full loop: the research profile now has **267 desired titles** (original 127 + 49 internship/role variants + 50 political/diplomatic/security/sales/marketing titles + 41 administrative, office, secretarial, records and support titles). A curated lightweight sweep previously added 62 jobs; the new **all-source `user_search.py` run** for Grace executed every source (31 Kenya scrapers + JobSpy/LinkedIn) with her own 20 spread keywords in an isolated subprocess: 450 Kenya + 50 LinkedIn jobs -> 28 relevant -> 26 verified -> **24 new stored**, link/method enriched, yielding an 88-job feed before dedupe (now **68 unique jobs** after cross-board duplicate merging) across BrighterMonday, MyJobMag, Jobiglo, KenyaMoja, Fuzu and LinkedIn, including Sales & Business Development, Operations & Admin, and the earlier 12 internships. Browser-dependent sources (GoogleJobs/UNICEF/WhatJobs/ReliefWeb) failed on the first OCI run before Playwright Chromium was installed; Chromium is now installed at the OCI host and `STEALTH_CHROME_PATH`/`CHROME_PATH` point at it, while all other sources were invoked normally. Keyword yield/strategy notes are in `context/research_search_notes.md`.

### WhatsApp job alerts & notification settings

- **Profile settings** (`app/profile.py` + `/profile`): each account can set a WhatsApp phone number (stored E.164-like, e.g. `+254793521690`), an alert frequency (default **When a job is posted**; alternatives: every hour, every 2 hours, every 6 hours, twice a day, daily), job levels to alert on (default **Entry level + Internship**), and **alert job types** (multi-select from the profile's job-type taxonomy). The default alert job types focus on **International Relations, Research & Policy, Programme Management, Monitoring & Evaluation, ESG & Sustainability, Climate & Environment, Governance & Compliance, and Development & Trade**. Leaving the phone blank disables alerts; empty alert levels or job types skip alerts for that user. `user_profiles` stores `whatsapp_phone`, `alert_frequency`, `alert_levels`, `alert_job_types`, and `alerts_started_at` (activation baseline so pre-existing feed jobs aren't spammed).
- **Sender engine** (`whatsapp_notify.py`): runs on the frequency-specific alert crons (not the job-update cron). It only considers active visible jobs in the user's feed added since `alerts_started_at` (`user_jobs.first_delivered_at`), excludes applied/ignored jobs and already-sent jobs, filters by both the profile's alert levels and alert job types (classified with the same profile taxonomy as the UI), and enforces the frequency interval (for interval modes, accumulated eligible jobs are sent when due). Sent/failed attempts are tracked in `whatsapp_notifications` with a unique `(user_id, job_url)`; failures retry on later checks.
- **Message format**: a text-readable job card with title, company, location, posted date, level, type, source, application method, matched role, short description snippet, and finally `View job details: https://wueh.top/job?url=...` (URL-encoded job detail page link at the end).
- **WhatsApp server** (`whatsapp/server.js`): local-only Node/Baileys service adapted from `/home/spidey/projects/faceswap/wa-stickify`, using direct user JIDs (`<number>@s.whatsapp.net`) instead of groups. It exposes `GET http://127.0.0.1:3010/health`, `GET /qr` (pairing ASCII when disconnected), and `POST /send` (`{"to": "+254...", "text": "..."}`; optional `Authorization: Bearer $WHATSAPP_SEND_TOKEN`). Auth persists in `data/whatsapp_auth/wueh-notify` (git/deploy-excluded).
- **Pairing a sender in production**: after deploy start/watch the service logs with `sudo journalctl -u wueh-whatsapp -f` (or `curl -s http://127.0.0.1:3010/qr`), scan the QR in WhatsApp → **Linked devices** (the service refreshes the QR every ~30s when unpaired), then confirm `curl -s http://127.0.0.1:3010/health` reports `"connected": true`. Test a send with `cd /opt/wueh && .venv/bin/python whatsapp_notify.py --test-to +254793521690 --test-text "Wueh! WhatsApp alerts connected."` and preview eligible jobs with `--dry-run`.
- **Cron**: `/etc/cron.d/wueh` keeps job updates and alerts separate:
  - `*/30 * * * *` → `job_cron.sh` (full-source `user_search.py --rotation --batch-size 8`; job/feed updates only; never sends WhatsApp).
  - WhatsApp alert cron entries mirror the UI frequency setting and call `whatsapp_cron.sh <frequency>` → `whatsapp_notify.py --frequency <frequency>` (only users whose profile has that frequency are processed):
    - `on_post` — `25,55 * * * *` (matches the 30-minute job-search cadence, offset so feeds are updated first)
    - `hourly` — `0 * * * *`
    - `every_2h` — `5 */2 * * *`
    - `every_6h` — `10 */6 * * *`
    - `twice_daily` — `15 5,17 * * *` (08:15 & 20:15 EAT)
    - `daily` — `20 5 * * *` (08:20 EAT)
  - `whatsapp_notify.py` still enforces phone, alert levels, activation baseline, applied/ignored/sent exclusions and the frequency interval (with a 120s grace for schedule boundaries). `user_search.sh` and local `cron.sh` contain no WhatsApp sending.

## Job pages & AI application kit

Every job card opens `/job?url=<job url>` (login required) when clicked, via its **More details** button, or via the title. The detail page shows the full description, an application-method badge with a short detection note, **Generate CV** (scrolls to and runs the AI kit) and **Go to posting** (opens the resolved direct posting URL when available), plus the **Generate CV, cover letter & email** kit button.

- Candidate profile: generated documents use the **logged-in user's saved profile** (name, headline, contact email/phone/location, summary, experience, skills, desired roles/levels). `app/candidate_profile.py` converts the stored profile into the prompt/CV shape; no hardcoded demo candidate is used. Volunteer roles are split into the separate volunteer section, and `generated_documents.profile_fingerprint` combines the profile hash with `ai.PROMPT_VERSION` so cached kits invalidate when either the profile or prompt rules change.
- One AI call produces: tailored ATS-friendly CV content, tailored cover letter, and a short application email saying the CV and cover letter are attached.
- **ATS tailoring**: the model extracts 10-15 keywords from the target job title/posting (or standard role vocabulary when the scraped posting is brief) and curates `cv.headline`, `cv.summary`, `cv.skills` and `cv.experience` bullets to mirror them. For example, business/policy research experience can be framed as market research, business analysis, insights and stakeholder engagement for a sales or market-research role. It may reorder and reframe real experience and transferable skill labels, but never changes employers, job titles, dates/durations or years of experience and never invents metrics, tools, credentials or duties. The saved profile headline/summary are not copied verbatim; the CV and cover-letter header use the tailored target-job headline. Under Skills, the prompt requires **at least 6 grouped ATS skill lines** (6-8) and `app/cv.py` splits grouped lines when needed so generated CVs always show at least 6 skill bullets.
- **Volunteering stays out of Work Experience**: the AI system/user prompt explicitly forbids placing volunteering, volunteer roles, community service or unpaid activities under `cv.experience`; they go only in the separate `cv.volunteer` / **Volunteer Experience** section. `app/cv.py` normalizes that section into text/PDF and has a safety net that moves generic misplaced `Volunteer` entries out of Experience (without moving paid roles such as `Volunteer Coordinator`).
- `fpdf2` renders single-column, selectable-text, no-tables/graphics PDFs (Helvetica, Latin-1 sanitised) under `data/generated/user_<uid>/<hash>/cv.pdf` and `cover_letter.pdf`.
- **Editable DOCX downloads**: the same CV and cover-letter content can be downloaded as Word `.docx` files built on demand from the stored document text with `python-docx` (so older cached kits work too). The job page shows **Download CV DOCX** and **Download cover letter DOCX** links beside the PDF links.
- Results are cached per `(user, job)`; clicking **Regenerate** sends `force: true` to create a new version (counts against quota).
- Endpoints:
  - `GET /job?url=...` — job detail page
  - `POST /api/jobs/generate` `{url, force?}` → `{ok, cached, cv:{text,pdf_url,docx_url}, cover_letter:{text,pdf_url,docx_url}, email:{subject,body}, provider, model, generated_at, limits:{user_remaining_today}}`
  - `GET /api/jobs/artifacts/<id>/cv.pdf`, `/cover_letter.pdf`, `/cv.docx`, `/cover_letter.docx` — owner-only downloads (DOCX is editable Word format)
- Existing dashboard routes: `GET /api/jobs`, `GET /api/status`, `POST /api/status` (`{url, status}` where status is `applied`/`bookmarked`/`ignored`/null), `PUT /api/status`, `DELETE /api/status/<url>`.

### Direct posting links (server-side cache)

Aggregator search/detail pages often add a hop before the employer/ATS posting. `app/direct_links.py` resolves the most direct **public** posting URL and caches it on the job row:

- `jobs.direct_url`, `jobs.direct_url_status`, `jobs.direct_url_resolved_at` (added by `init_db_conn` migration).
- **Paginated dashboard API / loading UX**: the jobs home now requests one page at a time from `GET /api/jobs?page=1&per_page=20&include_facets=1` and receives `{jobs, pagination, counts, feed_ready, facets?}`. Filters (`tab`, `q`, `source`, `location`, `date`, `level`, `type`, `method`) are applied server-side and only the 20-row page is serialized (including application-method analysis/classification); tab counts and source/level/type facets are computed separately from lightweight SQL. The legacy unpaginated `GET /api/jobs` list shape is preserved for API compatibility/tests. The frontend renders immediate shimmering skeleton cards and loading pills on first paint/page/filter changes, debounces search typing, aborts stale requests with `AbortController`, and refreshes counts/pagination without loading the entire pool at once.
- `GET /api/jobs` exposes `direct_url`, `direct_url_status`, `direct_url_resolved`, and `direct_url_usable`; the job detail **Go to posting** button opens `direct_url` only when usable and verified. Search-engine result URLs (synthesized GoogleJobs links) are never rendered as **Go to posting**; unresolved rows show **Posting link unavailable**, expired pages show **Posting expired**, and removed pages show **Posting removed**. Rows marked `expired` or `removed` are excluded from `/api/jobs` and from `/api/sources` counts (they remain in SQLite for history and direct `/job?url=...` detail links still show the expired/removed notice without **Go to posting**). **GoogleJobs rows without a resolved real posting link** (unresolved or blocked; their stored URL is only a synthesized Google search URL) are also excluded from the list and source counts; they remain unresolved/blocked in SQLite and still retry on the provider cooldown, so they reappear only if a real posting link is resolved.
- Extraction: public HTTP fetch only (no logins, cookies, CAPTCHA solving or paywall bypass), then `JobPosting` JSON-LD (`url`/`sameAs`/`applyUrl`/`potentialAction`), embedded `applyUrl`/`direct_url` keys, meta-refresh/canonical/og:url, and apply/original-posting anchor text with redirect-wrapper unwrapping, tracking-param stripping, and up to 2 public hops. Same-host `/apply-now/<id>` links (MyJobMag) are followed to their external employer/ATS destination. Social/share/auth/signup links and maps/search pages are ignored. LinkedIn uses its public guest `jobPosting` endpoint; ATS hosts (Greenhouse, Ashby, Workday, Taleo, BambooHR, careers-page, etc.) are treated as terminal.
- Statuses: `resolved` (external direct URL cached and verified active), `direct` (stored URL is already the posting; fallback), `login_required`, `blocked` (401/403/429/bot), `unresolved` (Google Jobs search URL or no verified link), `expired` (real posting page found but expired), `removed` (404/410/missing/mismatched posting), `error`.
- **Source patterns** (`source_patterns.py`): every source is classified by its actual nature before classifying application method — `platform_aggregator` (BrighterMonday: in-site apply flow; readable in-site apply control/form → Online form, listing link is the posting), `external_aggregator` (Jobwebkenya, CorporateStaffing, Work.ke, WorkAfro, HumanitaireJobs, KenyaMoja, ngos.ke: wrapper points to employer/ATS target; classify from the resolved external page, never from wrapper decoy widgets/buttons), `mixed_aggregator` (MyJobMag, Jobiglo: quick-apply and external hops), `platform_or_external` (Fuzu), `ats_platform` (Ashby, Greenhouse, Taleo, CSOD, Workday, Zoho, BambooHR, ApplicantPro, ADP, etc.), `direct_posting` (employer/company page), `linkedin`, and `google_index`. A resolved external target host overrides the source pattern for classification.
- **Posting existence verification** (`posting_validation.py`): candidate pages are fetched and checked for HTTP status, challenge/blocked shells, `Job not found`/removed text, expired text/JSON-LD `validThrough` in the past, Taleo `unavailablerequisition` pages, and title/company match (with company alias/suffix tolerance and title containment). Resolver validation runs on cross-source matches, provider lookups, description apply links, followed ATS targets, and expiration is also checked when fetching pages (including cross-host redirects) through `resolve_job_link`. Expired/missing candidates become `expired`/`removed` instead of active Go-to-posting links; dead external targets (e.g. MyJobMag → unavailable Taleo requisition) mark the row instead of caching a broken link.
- **Google Jobs follow-through** (all stored GoogleJobs URLs are synthesized Google search URLs): resolver checks in order:
  1. exact normalized `(title, company)` cross-source match (validated active),
  2. handled provider-native lookups for `via MyJobMag` (lightweight MyJobMag search, then follow `/apply-now/<id>` to Taleo/CSOD/etc.), `via LinkedIn` (public guest jobs search + page validation), and `via Jobgether` (public `/astroapi/ai/jobs.json` JSON API live record; offer pages are Cloudflare-protected to bots),
  3. apply-context URLs from the full GoogleJobs description (e.g. `hub.safaristem.com/careers/apply/...`),
  4. fuzzy cross-source matching requiring company compatibility plus title containment/similarity (catches variants like `Fullstack Developer` / `Britam` → Jobiglo `Fullstack Developer (Flutter, Next.js, Go, Python)` / `Britam`, Palladium International / Palladium: Make It Possible, Airtel Africa / Airtel, etc.).
  Provider search results are throttled and unresolved Google search rows are retried after a 7-day cooldown (`direct_url_search_checked_at`, reset by `--force-links`) so dead/blocked providers do not burn requests every cron run. Unhandled or Cloudflare/JS-blocked providers stay unresolved instead of being guessed or crawled with a bespoke scraper; no synthesized Google search URL is ever shown as **Go to posting**.
- Fresh results are cached (`direct_url_resolved_at`) and skipped for 14 days (blocked/error retried after 1 day); `--force-links` re-resolves.
- Jobiglo is an active source again: its public job page exposes an outbound **Apply now** link, so the resolver caches that final external destination (e.g. CampusBiz, CorporateStaffing/Palladium CSOD, BrighterMonday, LinkedIn, ATS portals) instead of sending users to the Jobiglo page first; only pages with no external link remain Jobiglo fallbacks.
- CLI: `python maintenance.py --resolve-links [--force-links] [--link-source Source] [--link-limit N] [--workers 6] [--dry-run]`. `run.py` runs it after storing jobs and `cron.sh` also runs it daily. Application-method detection then uses these resolved URLs (`--detect-methods`).
- Production pool after the 2026-12-27 auto-dedupe cleanup: **321 stored jobs across 12 sources; 212 listed** after hiding expired/removed/unlinked GoogleJobs rows; the two complete profiles have distributed feeds of **62** and **68 jobs**. Link resolution statuses: **85 resolved, 71 direct, 17 expired, 4 removed, 4 blocked, 82 unresolved**, and 58 not yet resolved/unset (some provider/ATS checks vary run-to-run with rate limiting). GoogleJobs unresolved rows without a real posting link stay hidden and show Posting link unavailable; validated cross-source/fuzzy matches, LinkedIn guest lookups, Jobgether API and MyJobMag lookups populate the rest.

**Login boundary:** the resolver does not store or replay user login sessions/cookies for third-party sites. Where a source gates apply links behind an account (e.g. BrighterMonday/Fuzu/LinkedIn sign-in), it marks the result and falls back to the public posting URL rather than bypassing the gate.

### Application-method detection (server-side cache)

`app/application_method.py` determines how each posting accepts applications from **actual evidence** instead of guessing from a phrase list or source name:

- **Public posting pages + apply links**: visits the stored/resolved posting URL (and original source page when distinct), follows application links/buttons/iframes up to 2 hops, and inspects JobPosting JSON-LD, forms, mailto links, apply controls and embedded state (`applyUrl`, `external_url`, etc.).
- **Structured HTML signals**: application forms are recognized by their fields (CV/resume upload, cover letter, name/email/phone) plus apply context; newsletter, search, login, question and CV-only talent-pool forms are ignored. Apply buttons/links pointing to sign-in portals still count as an online application channel. Links and forms inside related-jobs widgets, sidebars, modals and site chrome are excluded.
- **Description/text signals**: application-purpose sentences are analyzed for explicit email instructions (email address in apply context, `mailto:`, subject-line/CV-by-email instructions), online form/portal/link instructions, and explicit **mixed** offers (`careers page or by email`). Questions, privacy/GDPR, accessibility/accommodation, fraud and advertising/promo notices, and “will be contacted only through email” notices are excluded.
- **Obfuscated emails & expired pages**: Cloudflare Email Protection (`data-cfemail` / `/cdn-cgi/l/email-protection`) addresses are decoded before analysis. Expired/unavailable pages and bot challenge pages are skipped with status notes instead of being treated as live application evidence.
- **Outcomes**: `email` (**Email CV**), `form` (**Online form**), `mixed` (**Email or online**) and `unknown` (**Not specified**). Unknown is reported honestly when neither the posting/links nor its description contains usable evidence. Explicit employer email instructions stay primary over generic board/ATS decoy forms (both channels remain in stored evidence). Wrapper-page decoy forms/apply buttons are discarded when an external apply target is present; wrapper email/mixed instructions are kept. JS-only shells (`#app`/`#root`/Next/Nuxt/loading/script-only with no readable server text) contribute no page evidence; if enabled, candidate URLs are followed to readable target pages instead. Rows already marked `expired` or `removed` by posting validation skip classification and stay **Not specified** with the expiry/removal note.
- **Cache columns** on `jobs`: `application_method`, `application_method_confidence`, `application_method_evidence` (JSON with evidence list, scores, inspected URLs, fetch errors/notes), `application_method_checked_at`, `application_method_fingerprint` (SHA-256 of title/description/url/direct URL/status). Fresh cached rows are skipped for 14 days (unknown retried after 2 days); description/direct-link changes invalidate the fingerprint automatically.
- **API**: `GET /api/jobs` and `/job` expose `application_method`, `application_method_label`, `application_method_confidence`, `application_method_evidence`, `application_method_tooltip`, `application_method_checked_at` and `application_method_fresh`. Reads fall back to fast description-only analysis if a row has not been enriched yet (no network in web requests).
- **Source-nature flowchart**: platform aggregators applying on their own site → **Online form** (link is that listing); aggregator listings exposing external apply links → follow the real target and classify from readable target HTML only (form vs email); a listing that explicitly instructs applying by email (including on an aggregator wrapper page, even alongside an external widget) → **Email CV**/mixed evidence is preserved; a JS-only/unreadable page, hidden/offsite destination, blocked target, or unresolved link → **Not specified** rather than guessing. JSON-LD/apply URLs from a JS shell remain follow candidates, but no method is inferred from the shell itself.
- **LinkedIn / platform-native apply controls**: raw HTML is checked for platform apply markers before modal wrappers are pruned. LinkedIn `apply-link-onsite` → **Online form** (Easy Apply/onsite) evidence; `apply-link-offsite` points to an external destination, so any exposed external apply link is followed and checked for a readable form/email, while a hidden/JS-only destination → **Not specified** (tooltip explains the offsite destination is not exposed). Dismiss/join modal links are ignored. LinkedIn requests are throttled, guest lookups spaced (~2.8s), 429s retried with public-page fallback, and still-blocked rows remain honestly **Not specified** with a “Posting page unavailable (blocked/rate-limited)” tooltip.
- **Cache fingerprint/version**: fingerprint includes a `DETECTOR_VERSION` constant plus title/description/url/direct URL/status so classifier changes invalidate stale cached results. Expired/unavailable notes also surface as “Posting appears expired or unavailable” in the unknown tooltip.
- **Batch CLI / pipeline**: `python maintenance.py --detect-methods [--force-methods] [--method-source Source] [--method-limit N] [--method-workers 6] [--dry-run]`. `run.py` and `cron.sh` run it after direct-link resolution. Production pool after dedupe cleanup: **321 stored jobs (212 listed; feeds of 62 and 68 jobs)** (`DETECTOR_VERSION 2026-12-25.5`): **16 Email CV, 3 Email or online, 101 Online form, 201 Not specified** (expired/removed rows are left Not specified). Provider/ATS reachability and 429s can vary counts run-to-run.

### Jobs dashboard, filters & saved searches

- **Jobs home (`/`)** contains only the job tracker tabs, filters, and results. Tabs are **All Jobs** (unstatused), **Bookmarked Jobs** (placed between All Jobs and Applied Jobs), **Applied Jobs**, and **Ignored Jobs** with live counts. Each job card is clickable (whole row, title, and **More details** button) to open `/job?url=...`; the card keeps **Bookmark**, **Applied** and **Ignore** toggles as separate actions. Job detail carries **Generate CV** and **Go to posting** instead of the card, and shows the Bookmarked/Applied/Ignored badge.
- **Filters**: search, source, location, **date posted** (`Any time`, `Last 1 day`, `Last 3 days`, `Last 1 week`, `Last 2 weeks`, `Last 1 month`, `Older than 1 month`), **job level**, **job type**, and **application method** (`All methods`, `Email CV`, `Online form`, `Email or online`, `Not specified`). On mobile (≤700px) the filters are hidden behind a **Filters** button that opens them in a slide-in side panel with active-filter badge, backdrop/Escape close, and a **Show N jobs** button.
- **Pagination**: results are paginated **20 jobs per page** with Prev/Next, numbered pages with ellipses, and a `Showing X–Y of N jobs` summary (no infinite scroll). Changing filters/tabs resets to page 1; paging scrolls back to the results header. `job_level` and `job_type` are derived per job in `app/classification.py`; tech profiles get Backend, Frontend, Full Stack, Mobile, DevOps / Cloud, Data, AI / ML, QA / Testing, Security, IT Support, Design / UX, Product / Project, Software Engineering, Other, while policy/research profiles get Research & Policy, Politics & Elections, Programme Management, International Relations, Monitoring & Evaluation, ESG & Sustainability, Climate & Environment, Communications & Advocacy, Marketing & Social Media, Governance & Compliance, Security & Intelligence, Humanitarian & Refugee, Gender & Inclusion, Development & Trade, Sales & Business Development, Customer Service & Success, Administrative & Office Support, Records & Information Management, HR, Procurement & Logistics, Operations & Admin, Other. Application methods come from the cached evidence detector in `app/application_method.py`. All are included in `GET /api/jobs`; cards show a tag with a hover reason and the detail page shows the method badge plus a short detection note. `Email CV` includes mixed email/online postings and `Online form` includes mixed postings; `Email or online` shows only mixed ones.
- **Remembered filters**: filter state is synced to URL query params (`tab`, `q`, `source`, `location`, `level`, `type`, `method`) while on the jobs page, and distinct active queries are saved server-side so they can be restored from the **Remembered searches** chips (including across browsers). A fresh visit to `/` (for example after using the Sources page and clicking the home logo) starts with clean filters instead of restoring old localStorage filters. Dashboard HTML and job API responses send `Cache-Control: no-store` so deploys are not masked by stale browser/API caches.
- **MyJobMag source**: fixed `scrapers/myjobmag.py` + new lightweight `myjobmag_client.py` (requests/BeautifulSoup only; no browser, no `scanned_pages` cache, stop at `search-close-note` filler, date-stop pagination capped at 2 pages/keyword, stop-on-expired detail checks only for shortlisted candidates with max 60). The old scraper returned 0 on repeat runs because cached page 1 was skipped before parsing and it included related filler after `search-close-note`. On-demand CLI: `python myjobmag_client.py "software developer" --pages 1 --days 30 [--json]` (1 search request by default); sync into the app DB without running the full pipeline: `python maintenance.py --sync-myjobmag [--keywords "..."] [--days 30] [--myjobmag-max-pages 2] [--skip-myjobmag-details]`; `run.py`/`cron.sh` continue to include MyJobMag in the normal scrape when run.
  - `GET /api/saved-searches` → `{searches: [{id, label, query, created_at, updated_at}]}`
  - `POST /api/saved-searches` with filter JSON (e.g. `{q, source, location, date, level, type, method, tab}`) — upserts the normalized query; `method` is `email`, `form`, `mixed` or `unknown`; empty/all-default queries are rejected.
  - `DELETE /api/saved-searches/<id>` — forget a saved search (owner only).
  - Table: `saved_searches(id, user_id, label, query_json, created_at, updated_at, UNIQUE(user_id, query_json))`, pruned to the 12 most recent per user.
- **Sources page (`/sources`)**: shows the sources in the latest run — total/earliest/latest run stats, per-source job totals + share bars, applied/ignored counts for the user, posted-date ranges, and a **View jobs** link that opens `/?source=<name>`. The **LATEST RUN** timestamp comes from the user's most recent `user_lookup_runs` check (falling back to job `last_seen` if no run exists) and is displayed in Nairobi **EAT** (`run_at_eat` in `GET /api/sources`, alongside raw `run_at`). JSON equivalent: `GET /api/sources` → `{summary: {...}, sources: [...]}`.
- **UI**: grid/bordered theme with inline SVG icons, refreshed sage palette, coloured job meta chips (company/location/date/level/type/source), status-coloured tabs and buttons, and the same icon/colour treatment on profile, job detail, sources, login, and register pages.

### AI provider hierarchy & free-tier limits

Provider order: **Gemini (primary) → Groq (fallback 1) → OpenRouter (fallback 2)**, with model fallbacks inside Gemini and OpenRouter. Only free-tier, no-credit-card keys/accounts were used. Paid models such as `gemini-4-carbon` and `gemini-4-neon` are deliberately never used.

| Priority | Provider | Default models (in order) | Free-tier limits enforced |
|---|---|---|---|
| 1 | Gemini | `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` → `gemini-4-hydrogen` (`thinkingLevel=low`) | Flash-Lite models: **15 RPM, 250K TPM, 500 RPD each**; Hydrogen: **5 RPM, 250K TPM, 20 RPD**; RPD resets midnight America/Los_Angeles |
| 2 | Groq | `openai/gpt-oss-120b` | **10 RPM, 8K TPM, 100 RPD, 200K TPD**; UTC day |
| 3 | OpenRouter | `nvidia/nemotron-3.5-super-vl:free` → `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` → `recursive/flint-v1.1:free` | **20 RPM, 50 RPD** (free models, key cap $1); UTC day |

Gemma 4 (`gemma-4-31b-it`, 30 RPM / 16K TPM / 14,400 RPD free) is still supported via `GEMINI_MODEL=gemma-4-31b-it`, but was not reliable (503 high-demand / upstream 429) so it is opt-in rather than default. Default usable capacity is ~**1,170 RPD** (Gemini 1,020 + Groq 100 + OpenRouter 50); the default per-user cap is **250 generations/day**, so two active users can use up to ~500/day while leaving provider headroom. Request timeout is 60s.

The limiter in `app/db.py` / `app/ai.py` reserves every attempt in `ai_usage` before calling a provider and enforces **rolling 60-second RPM and TPM** plus **daily RPD/TPD windows** (using provider-specific day boundaries and actual/estimated token counts), not just daily requests. Exhausted/429 models are skipped and the next fallback is tried; if all are exhausted the API returns `429` JSON. Per-user cap defaults to **250 generations per UTC day** (`AI_DAILY_LIMIT_PER_USER`). Overrides: `GEMINI_MODEL`, `GEMINI_FALLBACK_MODELS`, `GEMINI_RPM/TPM/RPD/TPD`, `GROQ_MODEL`, `GROQ_RPM/TPM/RPD/TPD`, `OPENROUTER_MODEL`, `OPENROUTER_FALLBACK_MODELS`, `OPENROUTER_RPM/TPM/RPD/TPD` (see `.env.example`).

## Scrapers

All scrapers run headless on a server with **no persistent CDP Chrome and no desktop display required**. Most use plain HTTP (requests + BeautifulSoup) or public RSS/JSON APIs; Google Jobs launches a short-lived headless Playwright browser per run, LinkedIn uses JobSpy + guest endpoints, and UNICEF/WhatJobs/ReliefWeb use headless `nodriver` (private Xvfb optional via `stealth_headless=False`, never the user's real display). No login/paywall/CAPTCHA bypass is attempted.

| Source | Method | Notes |
|---|---|---|
| GoogleJobs | Playwright headless | Short-lived local headless browser per run, no CDP/debug port required; consent/date/scroll/pagination/fallback selectors. Host IP may get Google `/sorry` block (0 jobs gracefully); works when IP is not flagged |
| Fuzu | requests/BS4 | Server-rendered search; date/keyword filters |
| MyJobMag | requests/BS4 | Lightweight `myjobmag_client` search, date-stop pagination, detail expiry/location/description verification on shortlisted jobs |
| CorporateStaffing | requests/BS4 | Category crawl, job-post filtering |
| JobWebKenya | requests/BS4 | Keyword search, date-stop pagination |
| CodingKenya | requests/BS4 | Plain listings + local filtering, skip expired |
| PigiaMe | requests/BS4 | New `tw-sr-card` layout |
| Jobiglo | requests/BS4 | Capped 5 pages/keyword + stop after 2 zero-new pages; fetches detail pages for full descriptions, location, company from JSON-LD/prose |
| GreatKenyanJobs | requests/BS4 | `/jobs/newest-jobs` + `itemprop` detail parsing |
| BrighterMonday | requests/BS4 | New `article[data-cy="listing-cards-components"]` markup |
| Work.ke | requests/BS4 | `/jobs/tech` pages + JSON-LD detail |
| KenyaMoja | requests/BS4 | `li.JRTGda_row`, JSON-LD detail |
| ngos.ke | RSS/BS4 | Kenya feed + HTML cards |
| CareerPoint Kenya | WP REST API | Recent posts + keyword/date filter |
| HumanitaireJobs | requests/BS4 | Single Kenya page, 210 roles cached per run |
| OracleJobs | JSON API | Safaricom, UNDP, Save the Children, CRS Oracle Recruiting Cloud (keyless) |
| AshbyJobs | JSON API | M-KOPA public job board (keyless) |
| IngoJobs | RSS/BS4 | Kenya RSS/paginated cards |
| SmartRecruiters | JSON API | Amref Health Africa, PSI/HealthXPartners (keyless) |
| OneAcreFund | requests/BS4 | Kenya-tagged vacancies |
| UNICEF | nodriver headless | `country_codes[]=KE`, WAF cleared by real browser, ~14s, 6 Kenya jobs live (private Xvfb optional) |
| WorkdayJobs | JSON API | WFP, World Vision, FHI 360 CXS POST; throttled 3.5s/tenant, retries 429, partial results allowed; 4 broad live |
| UNAtlas | requests/BS4 | `.compactJobRow` + JSON-LD details; 27 keyword / 44 broad live |
| Joballer | requests/BS4 | sitemap enumeration (191 jobs, no `/api` per robots); 14 keyword / 26 broad live |
| PSC Kenya | requests/BS4 | `ActiveJobsAdverts.aspx` table + detail GET URL; 4 keyword / 59 broad live |
| Jiji Kenya | requests/BS4 | `/jobs?page=N` cards + detail dates; 2 keyword / 36 broad live, filters stale at detail |
| WhatJobs | nodriver + Xvfb | Listing cards only (detail paths robots-disallowed); 3 keyword / 12 broad live |
| The Tech Hut | requests/BS4 + JSON | Kenya filter on `jobs-board.json` + curated opportunities; 19 keyword / 56 broad live |
| WorkAfro | requests/BS4 | work.ke-style tiles + JSON-LD; 12 keyword / 67 broad live (deduped against work.ke) |
| CampusBiz | requests/BS4 | `/careers/` `li.job_listing` + detail JSON-LD, filters non-vacancies; 10 broad / 1 `technician` live |
| ReliefWeb | API/RSS + nodriver | API v2 requires approved appname (403); stealth RSS works, Kenya filter; 3 Kenya live, 16.6s |
| UN Careers (`UNCareers`) | JSON API | careers.un.org public listings API; covers UNEP/OCHA/OHCHR/UN-Habitat/UNODC/UNON etc.; Kenya/remote + capped global title matches |
| ITC (`ITCJobs`) | JSON API | Same UN Careers API filtered to `International Trade Centre` (7 live roles) |
| UN Volunteers (`UNVolunteers`) | JSON API | app.unv.org public DOA search + `/api/doa/doa/{id}` details; Kenya/remote + capped global title matches; notes 18–29 Youth Volunteer eligibility when mentioned |
| ILO / UNESCO / ITU / UNIDO (`*Jobs`) | SuccessFactors RSS | Public `/services/rss/job/?rows=500` feeds; full descriptions, location from title/description |
| FAO / WHO / IAEA / WIPO (`*Jobs`) | Taleo JSON API | Public `/careersection/rest/jobboard/searchjobs` + job detail pages; WIPO merges PD/GS/NPO portals; hidden initialHistory HTML decoded |
| UNOPS (`UNOPSJobs`) | requests/BS4 | Server-rendered `SearchJobs` 6/page (currently 105 roles) + detail fields/sections, parallel fetches |
| UNAIDS (`UNAIDSJobs`) | XML feeds | `erecruit.unaids.org/xml/xml_unaids_{ppub,gpub,iship}.asp`; empty feeds handled cleanly |
| IFAD (`IFADJobs`) | PeopleSoft HTML | Wired for `job.ifad.org`; current portal is in scheduled maintenance until 4 Jan 2027 and returns 403 from servers, so it logs and skips gracefully |
| World Bank (`WorldBankJobs`) | Cornerstone JSON | Public token from careers shell + `rec-job-search/external/jobs`; full descriptions, Kenya/remote + capped global title matches |
| OracleJobs (extended) | JSON API | Adds IOM, UN Women, UNFPA, WMO, ICAO tenants (UNDP already included); remote/home-based opt-in; parallel per-tenant fetches |
| WorkdayJobs (extended) | JSON API | Adds UNHCR (`unhcr.wd3.myworkdayjobs.com/External`) and IMF (`imf.wd5.myworkdayjobs.com/IMF`, global small board) |
| UNjobs / UNJobnet / UNVacancies / UNTalent / Impactpool | HTML/JSON APIs | Kenya-scoped unofficial UN aggregators; listing+detail parsers, detail caps/parallel fetches; UNVacancies uses public `/api/v1/jobs?location=Kenya`; Impactpool uses `wl[]=115`; UNTalent caps newest pages due high historical volume |
| JobSpy LinkedIn | python-jobspy + guest API | 51 unique live jobs with descriptions, 429 backoff, guest detail enrichment |

Blocked/spam sources (`bebee`, `cosmoquick`) are filtered in `normalize.py`; `run.py` upserts into SQLite with WAL + busy timeout and source-scoped `job_id` dedup. In-memory dedupe groups by title/company/location but now only merges when descriptions overlap or one is a short card snippet (merging the richest fields); distinct roles sharing generic titles are kept for the DB/LLM stages. DB dedupe canonicalization preserves job-id fragments (e.g. WhatJobs `#job-<id>`) so different jobs on a single listing page are not collapsed. All vetted source candidates from `context/source_candidates.md` are now wired (31 Kenyan/ATS scrapers + 20 UN/global direct/aggregator scrapers + LinkedIn). New global sources use `scrapers/un_common.py` selection: Kenya/remote roles match on title+description; a capped number of global roles match when the title matches the profile search titles; aggregator Kenya pages are already location-scoped. Verify live notes are in `context/un_global_sources.md`.

**Pipeline runtime:** the default 22 keywords over 51 sources + LinkedIn takes several minutes (longer with `--days 30`; sources with detail fetches/caps like UNAtlas, Jiji, Workday, ReliefWeb, UNICEF are the slowest). Google Jobs may legitimately return 0 when the host IP is CAPTCHA-blocked; see `context/google_linkedin_audit.md`, `context/scraper_audit_existing_boards.md`, `context/new_sources_audit.md`, `context/stealth_browser_lab.md`, `context/source_candidates.md` for live-test evidence and blockers. Default stale cutoff is **30 days** (`--days 30`).

**Semantic relevance gate (LLM):** boards' own searches are loose (BrighterMonday returned Boat Engineer, Video Editor, Nurses, Teachers for tech queries), but title-only keyword matching also drops legitimate jobs whose titles are generic (e.g. `Intern`, `Assistant`, `Graduate Trainee`) with the actual role described in the posting, or titles that use related role families/synonyms. `app/job_relevance.py` now sends the candidate's structured profile plus batches of structured job data (`title`, `company`, `location`, `source`, `posted`, derived `level`, short `description`) through the configured AI provider chain (Gemini → Groq → OpenRouter) and requires strict JSON relevance decisions per job id. The runtime prompt judges title **and** description semantically, treats broader occupation families as in-scope, and rejects clearly unrelated occupations or clear seniority mismatches. Decisions are cached in the `job_relevance` table keyed by `(user_id, job_url)` with profile fingerprint, job fingerprint and prompt version, so recurring 30-minute checks only classify new/changed jobs; profile edits invalidate stale decisions. The full-source per-user scrape worker (`run.py --profile-file ... --profile-user-id ...`), lightweight lookups (`user_cron.py`) and feed distribution (`app/user_jobs.py` plus the existing `job_levels` gate) all use this semantic matcher. If an AI provider fails, the affected batch falls back to the deterministic title matcher (`relevance.py`) so a scrape never stalls; setting `AI_RELEVANCE_ENABLED=0` forces the legacy deterministic path. `maintenance.py --prune-irrelevant` protects `job_relevance` positive rows, per-user feed rows, profile matches, statuses and generated documents. `normalize.merge_and_dedupe` keeps the richest description/fields when merging real same-hash duplicates and no longer collapses distinct roles whose descriptions differ; query term-based filtering remains available for standalone CLI runs. Legacy shared query relevance (`relevance.py`) remains for standalone `run.py --keywords ...` without a profile and as fallback.

## Date verification & pool maintenance (non-LLM)

**Detail-page follow-through on every scrape** (`run.py` → `maintenance.verify_jobs`):
- Every merged job URL is fetched (concurrently, HTTP with retries; LinkedIn uses the public guest `jobPosting` endpoint) and the actual posting date is extracted from `JobPosting` JSON-LD `datePosted`, microdata `itemprop="datePosted"`, embedded JSON `datePosted`, or LinkedIn's relative posted text. Web-page `datePublished` metadata is deliberately ignored.
- The real date overwrites the listing/summary date and sets `date_verified=1`, `date_source`, and `verified_at`. Jobs whose actual date is older than `--days` are dropped before storage. Unverifiable pages keep their listing date and are flagged `date_verified=0` (e.g. Google Jobs panel URLs, some Work.ke pages, LinkedIn 429s). Use `--skip-verify` to disable for a run.
- Live run on the current pool: 96 checked, 57 verified, 34 dates corrected, 0 stale; unverified were Google panels (26), Work.ke (5), LinkedIn (8). Default staleness cutoff is now **30 days** (`--days 30`).

**Duplicate vs repost cleanup** (`python maintenance.py --dedupe`):
- **Automatic after every job run**: `run.py`, `user_search.py` (after the parent stores the union of user scrapes, before enrichment/distribution), and `user_cron.py` all run `dedupe_database()` automatically after storing jobs. `cron.sh` also keeps an explicit `maintenance.py --dedupe` pass. Duplicate rows are merged immediately instead of waiting for a manual cleanup.
- **Title normalization**: strips punctuation, HTML entities and `&`, expands abbreviations (`mt`→Mount, `sr`→Senior, etc.), handles plural stemming, `Fullstack`/`Full-Stack`, `Backend`/`Front-End`/`DevOps`, `L2`/`Tier 2`/`Level 2`, board decorations (`Role at Company`, `Job Company`, `Application`, `NGO Job`), compensation badges `(200K)`, and meta parentheticals (`(Multiple Roles and Seniority Levels)`, `(Remote)`, `(Kenya-based)` with evidence).
- **Company aliases**: ignores legal/noise suffixes and generic descriptors so `Palladium International` / `Palladium Group` / `Palladium: Make It Possible` resolve together; matches acronyms (`CITAM` ↔ Christ Is the Answer Ministries, `DTB` ↔ Diamond Trust Bank, `WUSC/EUMC`, `UNEP`, `NTT`); detects publisher/placeholder company columns (`ReliefWeb`, `Confidential`, source board names like `BrighterMonday`) by checking which company actually dominates the descriptions.
- **Guardrails against over-merging**: grade suffixes (`Engineer II` vs `III`, `P3` vs `NOD`) conflict; differently qualified roles (`Business Solutions Architect - Finance` vs `- Loyalty and CRM`, `Research Assistant - Governance` vs `- Macroeconomics`) stay separate; plain-vs-qualified titles (`Sales Associate` vs `Sales Associate - Fashion Retail`, `Fullstack Developer` vs `(Flutter, Next.js, Go, Python)`) require the qualifier to be supported by the description/role overlap; shared truncated boilerplate cannot confirm a weak title match; remote/country-wide/multi-location rows (`Remote, EMEA`, `Kenya (+182 others)`) are compatible with city rows but distinct cities (`Nairobi` vs `Kisumu`) are not.
- **Description matching**: normalized 4-gram Jaccard/containment, bounded SequenceMatcher, role-content token containment, and near-identical description override only when one company label clearly dominates the text (for mislabelled aggregator/publisher rows).
- Jobs posted within **21 days** of each other (`--repost-window-days`) are merged into the most complete/verified record; user `job_status`, `user_jobs` feed membership, `generated_documents`, and `ai_usage` are migrated to the survivor so applied/bookmarked/ignored state and generated kits are preserved. The same role reappearing **outside** the window is treated as a valid **repost** and kept as a separate listing.
- Current live pool cleanup (2026-12-27): **415 stored jobs → 58 duplicate clusters / 94 rows merged → 321 remaining** (1 repost pair kept); manual options:

```bash
python maintenance.py --dedupe --dry-run          # preview clusters
python maintenance.py --dedupe                    # merge duplicates, keep reposts
python maintenance.py --prune-irrelevant          # remove non-query jobs (protects user-tracked/CV jobs)
python maintenance.py --verify-dates --days 30      # re-check dates in existing DB
python maintenance.py --verify-dates --days 30 --prune-stale   # also delete stale rows
python maintenance.py --detect-methods              # detect/cache email vs online-form methods
python maintenance.py --detect-methods --force-methods   # re-check all cached methods
python maintenance.py --sync-myjobmag --keywords "software developer" --days 30
python maintenance.py --all --days 30
```

The automatic post-run pass keeps this pool clean on every scrape; user feeds and statuses survive merges unchanged.

## DB schema

`data/jobs.db` (WAL): `users`; `user_profiles` / `user_experiences` / `user_skills`; `saved_searches`; `user_jobs` / `user_lookup_runs` (per-user distributed feed + cron run logs); `jobs(url, ..., job_id, date_verified, date_source, verified_at, direct_url*, application_method*, application_method_evidence, application_method_checked_at, application_method_fingerprint)`; per-user `job_status(status IN ('applied','bookmarked','ignored'))`; `generated_documents`; `ai_usage`; plus `data/scanned_pages.db`. Details in `app/db.py` / README sections above.

## Project structure

```
kenyan-job-finder/
├── api.py                  # Flask + waitress entrypoint
├── run.py                  # scrape → normalize → verify dates → store pipeline
├── maintenance.py          # date/dedupe/direct-link/method/MyJobMag sync CLI
├── user_search.py          # per-user independent full-source parallel scrape runner
├── user_search.sh          # manual full-source rotation wrapper (logs to data/user_search.log)
├── user_cron.py            # lightweight manual MyJobMag+BrighterMonday lookup helper
├── user_cron.sh            # lightweight helper wrapper (data/user_cron.log)
├── myjobmag_client.py      # lightweight MyJobMag search/lookup/detail-expiry client
├── provider_lookups.py     # public provider lookups for GoogleJobs (Jobgether API, ...)
├── posting_validation.py   # posting identity/expiry/removal/challenge validation
├── source_patterns.py      # source-nature registry (platform/external/ATS/LinkedIn/...)
├── normalize.py            # merge/dedupe + blocked source/URL filters
├── app/
│   ├── __init__.py         # app factory, LoginManager, sessions
│   ├── auth.py             # register/login/logout/me
│   ├── profile.py          # profile data layer/validation + /profile + /api/profile + gate
│   ├── classification.py   # derives job_level + job_type for filters
│   ├── application_method.py # evidence-based application-method detector + page/link cache
│   ├── direct_links.py     # public direct-posting URL resolver + SQLite cache
│   ├── saved_searches.py   # per-user remembered filter queries
│   ├── routes.py           # pages, sources, jobs/status, saved searches, job detail, AI generate, artifacts
│   ├── db.py               # shared SQLite schema/migrations + AI rate limiter queries
│   ├── ai.py               # Gemini→Groq→OpenRouter client, prompt, quotas, cache
│   ├── cv.py               # ATS CV & cover letter text/PDF rendering (fpdf2)
│   ├── candidate_profile.py# builds AI/CV candidate context from logged-in profile
│   └── templates/          # login.html, register.html, profile.html, job.html, sources.html (jobs home is data/index.html)
├── scrapers/               # 21 source scrapers + base/utils/stealth_base
├── tests/                  # auth, profile, sources/filters, application-method detector, AI/rate-limit, maintenance tests
├── context/                # scraper research/audit/lab reports
├── data/                   # jobs.db, generated PDFs, scanned_pages.db (gitignored)
├── requirements.txt
└── .env.example
```

## Limitations / notes

- Google Jobs is currently IP-blocked (`/sorry` CAPTCHA) on this host for headless Chrome, headed Chrome under Xvfb, camoufox and requests. The scraper handles this gracefully; use an unblocked/residential egress or `GOOGLE_JOBS_PROXY` where appropriate. No CAPTCHA bypass is implemented. Because stored GoogleJobs URLs are synthesized Google search pages, link resolution uses cross-source exact/fuzzy matching, description apply URLs and handled provider lookups (MyJobMag, LinkedIn guest search, Jobgether API); unmatched rows show Posting link unavailable rather than a dead Google link. Other providers (BeBee, Expertini, Great Kenya Jobs, Jobfern, WhatJobs, KaziPilot, Opportunihub, Cazini, Scrums, etc.) are intentionally not all chased; blocked/dead ones remain unresolved (or expired/removed when verified). MyJobMag `robots.txt` disallows `/?*` and `/search/jobs?*`, so its client stays low-volume/on-demand only.
- UNICEF requires a real browser (`nodriver`) and system Chrome/Chromium; Xvfb is started automatically when no display is available. Camoufox is optional (large browser download) and not required.
- Generated documents use the logged-in user's saved profile and should still be reviewed before sending. No email is sent automatically — the app returns the email subject/body for you to send with the PDF/DOCX attachments.
- Free-tier quotas can change; the defaults above were verified against live provider endpoints/docs on 2026-12-25 and are env-overridable.
