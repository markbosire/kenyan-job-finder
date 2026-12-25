# Kenya Job Source Candidates (tech / professional)

Research date: **2026-12-25** (~00:15–00:45 UTC). Scope: find *new* legitimate, public job sources for
tech/professional roles in Kenya. Only this file was written; no code, DB, UI, or scrapers changed.
Evidence was collected with `curl`/Python `urllib` + a desktop Chrome UA; counts are point-in-time.

Already covered (do not re-add): GoogleJobs, Fuzu, MyJobMag, CorporateStaffing, JobWebKenya,
CodingKenya, PigiaMe, Jobiglo, GreatKenyanJobs, BrighterMonday, and JobSpy (LinkedIn/Glassdoor/ZipRecruiter/
Bayt/Naukri/BDJobs). JobSpy and the aggregators in `report.py` were treated as covered.

---

## Top 10 by value + feasibility

| Rank | Source | Type | Kenya roles seen | Best access | Seed |
|---|---|---|---|---|---|
| 1 | **work.ke** | General/tech board, links to official employer applications | 114 tech / 1,907 all | `requests` + BS4 | https://work.ke/jobs/tech |
| 2 | **KenyaMoja Jobs** | General board, salary in JSON-LD | 20/page × 90 pages | `requests` + BS4 | https://www.kenyamoja.com/jobs |
| 3 | **ngos.ke** | NGO/UN aggregator | 526 | **RSS** or BS4 | https://ngos.ke/jobs/country/kenya/feed/ |
| 4 | **CareerPoint Kenya** | General board (strong historical IT/NGO/banking volume) | 1,841 IT posts (all-time); feed active | **WordPress REST API** | https://www.careerpointkenya.co.ke/wp-json/wp/v2/posts |
| 5 | **Humanitaires Jobs** | NGO/UN aggregator | 210 on one page | BS4 / RSS filter | https://humanitairejobs.org/en/country/kenya |
| 6 | **Oracle Recruiting Cloud API** | Official ATS API (Safaricom, UNDP, Save the Children, CRS) | 2 + 1 + 6 + 8 | **JSON API, no key** | see details below |
| 7 | **Ashby posting API (M-KOPA)** | Official ATS API, strong tech roles | 15 (47 total) | **JSON API, no key** | https://api.ashbyhq.com/posting-api/job-board/m-kopa |
| 8 | **ingojobs.com** | NGO/UN aggregator | 20/page | RSS / BS4 | https://ingojobs.com/country/kenya/feed/ |
| 9 | **SmartRecruiters API (Amref, PSI)** | Official ATS API | 5 + 4 | **JSON API, no key** | https://api.smartrecruiters.com/v1/companies/AmrefHealthAfrica4/postings?limit=100 |
| 10 | **One Acre Fund careers** | Official employer careers page | 15 (48 total) | `requests` + BS4 | https://oneacrefund.org/careers/job-openings |

Why these: #1/#2 give broad local volume with little anti-bot friction; #3–#5 add NGO/UN coverage where Kenya
has unusually many professional roles; #6–#9 are official, keyless JSON feeds that are cheap and stable; #10 is
a high-quality employer page. `requests`/RSS/API is enough for all ten. No Playwright is needed for the top 10.

---

## All vetted candidates

`robots` = observed `robots.txt` status for the relevant paths (not legal advice; re-check before production).

| # | Source | Seed / endpoint | HTTP + sample (2026-12-25) | robots / auth / anti-bot | Recommended extraction |
|---|---|---|---|---|---|
| 1 | work.ke | https://work.ke/jobs/tech · `/jobs/page/N` | 200, 201,900 B, 29 `a.job-tile`, 4 tech pages (114 roles), 64 all-jobs pages (1,907) | Allow `/`; no login; no bot challenge seen; server-rendered | `requests` + BS4; sitemap/JSON-LD optional |
| 2 | KenyaMoja | https://www.kenyamoja.com/jobs?page=N | 200, 218,753 B, 20 `li.JRTGda_row` per page; 90 pages; detail has `JobPosting` JSON-LD incl. KES salary | `Allow /`, disallow `/api`, `/me`, `/auth`, `/sign-in`; no login | BS4 list; JSON-LD on detail optional |
| 3 | ngos.ke | https://ngos.ke/jobs/country/kenya · `/feed/` | 200, 158,466 B, 20 `article.ngosj-card` per page; 526 Kenya jobs; RSS 200; detail has `JobPosting` LD | WP robots (blocks only uploads/admin); open | **RSS first**; HTML fallback |
| 4 | CareerPoint Kenya | WP REST `/wp-json/wp/v2/posts` · `/feed/` | 200; `/jobs/` 241,636 B; REST 200; IT cat 61 = 1,841; feed 200; latest post 2026-12-03 | Minimal robots (only uploads/wpforms); no auth | WP REST JSON; filter recent + keywords |
| 5 | Humanitaires Jobs | https://humanitairejobs.org/en/country/kenya | 200, 799,545 B, 210 `a[href^="/en/job/"]` on one page; RSS `/en/rss.xml` 200, 60 items (global) | `Allow /`; disallows `/data/`, `/cv/`, profile pages | BS4 single page (cache it) |
| 6 | Oracle Recruiting Cloud | `https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?...` | 200 JSON; 4 tenants verified (see below) | No robots file; keyless public careers API; no WAF | JSON list + detail endpoint |
| 7 | Ashby (M-KOPA) | `https://api.ashbyhq.com/posting-api/job-board/m-kopa` | 200, 47 jobs, 15 location-Kenya (12 Nairobi + 3 Kenya) | No auth; public board API | JSON; filter location for Kenya |
| 8 | ingojobs.com | https://ingojobs.com/country/kenya?job_page=N | 200, 152,477 B, 20 `.ijw-job`; `job_page=2` works (first = Finance Officer); RSS 10 items | WP robots; open | RSS or BS4 |
| 9 | SmartRecruiters (Amref / PSI) | `/v1/companies/{token}/postings?limit=100` | 200 JSON; `AmrefHealthAfrica4`: 7 total, 5 Kenya; `HealthXPartners` (PSI): 45 total, 4 Kenya | Keyless API; public board | JSON; filter `location.country == "ke"` |
| 10 | One Acre Fund | https://oneacrefund.org/careers/job-openings | 200, 124,212 B, 48 `.c-card`, 15 with Kenya country tag | Robots allows content (disallows `/core/`, `/profiles/`); open | BS4 cards; job path `/vacancies/{slug}` |
| 11 | Workday CXS (WFP, World Vision, FHI 360) | `POST https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs` | WFP 200: 5 results for "Kenya" (3 Kenya); WVI 200: 5 (2 Kenya); later calls **429** | No auth; aggressive rate limiting observed | JSON; throttle (≥1–2 s), retry on 429 |
| 12 | UNAtlas | https://unatlas.org/un-jobs-in-kenya?page=N | 200, 59,111 B, 20 `.compactJobRow`; `?page=2` 200 (20 rows); detail has `JobPosting` LD + `careers.un.org` apply link | `Allow /`; Next.js but SSR HTML | BS4 rows; detail LD optional |
| 13 | Joballer | https://joballer.com/jobs · `/it-technology-jobs` | 200, 279,283 B; 20 `.jb-row` per page; 191 jobs total, 20 IT open roles; sitemap 372 URLs (191 detail, 140 employer) | `Allow /`; disallows `/api/`, `/*.json$` | BS4 via sitemap; pagination not query-based |
| 14 | PSC Kenya | https://psckjobs.go.ke/ActiveJobsAdverts.aspx | 200, 71,495 B; 60 advertised posts (61 table rows incl. header) | No robots; no login; ASP.NET postbacks for detail | BS4 table rows (listing only) |
| 15 | Jiji Kenya | https://jiji.co.ke/jobs?page=N | 200, 254,834 B, 24 ads/page; 174 ads; page 2 has 24 cards; detail SSR but no JSON-LD | `Allow /` mostly; classifieds, mixed quality (agents, commissions) | BS4 listing cards; low tech specificity |
| 16 | WhatJobs Kenya | https://en-ke.whatjobs.com/jobs/technology-in-kenya | 200, 327,396 B, 10 `.jobCard` (title/company/location/snippet/date); `?page=2` returned 2 cards | `Allow /`; disallows `*.ajax`, `/pub_api*`; no login | BS4; pagination inconsistent |
| 17 | UNICEF careers | https://jobs.unicef.org/jobs/search?location=Kenya | First fetch 200, 219,253 B (12 Kenya links); subsequent fetches **202 AWS WAF challenge**, 0 B | Bot challenge; needs real browser/stealth | Playwright/real Chrome, or skip |
| 18 | The Tech Hut | https://thetechhut.co/jobs/ · `/remote/` | 200, 80,406 B; curated external links (dozens, not paginated) | `Allow /`; blocks named AI crawlers only; page includes recommended/sponsored links | Low-volume curated link list |
| 19 | WorkAfro | https://workafro.com/remote-jobs-in-kenya/ | 200, 119,148 B; 13 job links; same tile/URL style as work.ke | `Allow /` | Redundant with work.ke (same operator/network) |
| 20 | CampusBiz | https://campusbiz.co.ke/careers/ | 200, 717,587 B; 10 `li.job_listing` in HTML; RSS 200 (10 items, latest 2026-12-09) | `robots.txt` disallows `/*?`, login/register/admin/search; `/careers/` allowed; no AI-bot block | WP Job Manager; entry-level/internships; mixed with grants |

Conditional, not in vetted count: **ReliefWeb** — API v1 returns `410` (decommissioned); API v2 returns `403
{"message":"You are not using an approved appname..."}` until an appname is approved; `reliefweb.int/jobs/rss.xml`
returns `202` with 0 bytes (bot challenge). Valuable only if an appname is registered and browser access works.

---

## Top 10 — implementation details

### 1) work.ke — best overall
- Seed: `https://work.ke/jobs/tech`; pages `https://work.ke/jobs/tech/page/2` … `/4` (30/page; 114 tech roles).
  All jobs: `https://work.ke/jobs/page/N` (N=1..64; 1,907 roles).
- Card: `a.job-tile` → `href`; `h3` title; `.job-tile-meta` = `"Company · Location"`; `.job-tile-deadline`;
  `.job-tile-tags` (e.g. remote/visa tags).
- Detail page: JSON-LD `JobPosting` with `datePosted`, `hiringOrganization`, `jobLocation`, `jobLocationType`,
  `description`; apply URL to the employer (verified example: Canonical → `https://job-boards.greenhouse.io/canonical/jobs/8456286`).
- Enumerate all: `https://work.ke/sitemap.xml` (≈1,050 `/jobs/...` URLs) + `sitemap-archive.xml` (595) +
  `sitemap-employers.xml`. Good fallback for full crawl.
- Robots: `User-agent: * / Allow: /`. Server-rendered RSC HTML; plain `requests` works. Site states it checks
  many sources and "Never pay to apply".

### 2) KenyaMoja Jobs
- Seed: `https://www.kenyamoja.com/jobs?page=N` (20 rows/page; 90 pages observed).
- Card selector: `li.JRTGda_row` → `h3.JRTGda_title a.JRTGda_link`; `.JRTGda_employer`;
  `.JRTGda_facts` (e.g. `"Nairobi, Full time"`). Card text also has salary (`"KES 30,000 to 45,000 a month"`)
  and `"Posted yesterday"`.
- Detail page has rich `JobPosting` JSON-LD: `datePosted`, `employmentType`, `hiringOrganization`,
  `jobLocation.address`, `baseSalary` (`minValue`/`maxValue`/`unitText`), `description`, `url`.
- Robots: `Allow /`; blocks `/api`, `/me`, `/auth`, `/sign-in`. No login/anti-bot seen.

### 3) ngos.ke
- **RSS**: `https://ngos.ke/jobs/country/kenya/feed/` (10 latest; country-specific feed). Also
  `https://ngos.ke/sitemap.rss` (50 URLs) and `https://ngos.ke/feed/`.
- HTML: `https://ngos.ke/jobs/country/kenya/page/N/` (20/page). Card:
  `article.ngosj-card` → `h3 a` (title+URL), `.org`, `.ngosj-meta` spans (job type, `📍 location`,
  seniority, closes date, posted age).
- Detail: `JobPosting` JSON-LD present. WordPress; robots only blocks WooCommerce/admin/upload paths.

### 4) CareerPoint Kenya
- Best route is WP REST (no auth):
  - `https://www.careerpointkenya.co.ke/wp-json/wp/v2/posts?per_page=100&page=1&_fields=id,date,link,title,excerpt,content`
  - `https://www.careerpointkenya.co.ke/wp-json/wp/v2/categories?per_page=100` (IDs verified in `categories`).
- Useful category IDs: `61` IT Jobs (1,841 posts), `97` Internships (1,084), `202` NGO (2,699),
  `147` Banking (1,129), `67` Finance (2,352), `98` Engineering (1,424), `345` Technical (354), `53` Audit (660),
  `228` University (890). Filter with `categories=61&after=2026-12-01T00:00:00`.
- Caveat: IT category tagging lags — latest IT post was 2026-10-29 while the newest overall post was
  2026-12-03. For freshness, pull all posts `after=<date>` and keyword-filter titles/excerpts instead of
  relying only on category 61. Content is HTML; sample post had no outbound apply URL (instructions in text).
- RSS: `https://www.careerpointkenya.co.ke/feed/` (200, 10 items, 43 KB). No anti-bot seen.

### 5) Humanitaires Jobs
- Seed: `https://humanitairejobs.org/en/country/kenya` — all 210 Kenya cards on one page (799 KB, no
  pagination; `?page=2` returns same page). Card: `a[href^="/en/job/"]` inside `h3`, plus `.meta`
  (org, locations, posted age `data-posted`), `.job-org`, `.tags`.
- RSS: `https://humanitairejobs.org/en/rss.xml` (60 global items; no per-country feed found — filter by
  title/description/location).
- Robots allows normal pages; disallows `/data/`, `/cv/`, `/en/profil/`. Cache the large page (ETag/If-Modified).

### 6) Oracle Recruiting Cloud public JSON API
Used by many large employers; no key/login. List endpoint pattern:

```
GET https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions
    ?onlyData=true
    &expand=requisitionList.secondaryLocations
    &finder=findReqs;siteNumber={site},limit=200,offset=0,sortBy=POSTING_DATES_DESC
```

Detail: `.../recruitingCEJobRequisitionDetails?onlyData=true&expand=all&finder=ById;Id="{id}",siteNumber={site}`
(apply URL: `https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{id}`).

Verified tenants (2026-12-25):

| Employer | host / site | Total | Kenya matches |
|---|---|---|---|
| Safaricom | `egjd.fa.us6.oraclecloud.com` / `CX` | 2 | 2 (e.g. *M-Pesa Africa: Service Operations Manager*) |
| UNDP | `estm.fa.em2.oraclecloud.com` / `CX_1` | 136 | 1 (*Investigation Specialist*, Nairobi) |
| Save the Children | `hcri.fa.em2.oraclecloud.com` / `CX_1` | 99 | 6 |
| CRS | `eipn.fa.us2.oraclecloud.com` / `CX_1` | 57 | 8 |

- Do **not** scrape `jobs.undp.org` HTML: its robots is `User-agent: * / Disallow: /`. Use the Oracle API.
- Filter client-side on `PrimaryLocation` / `secondaryLocations` containing Kenya/Nairobi; the keyword
  search is loose (UNDP keyword "Kenya" returned Rome and Home Based roles). Wrong `siteNumber` silently
  returns another site's jobs; confirm via `recruitingCESites?onlyData=true&limit=200`.

### 7) Ashby public posting API — M-KOPA
- `GET https://api.ashbyhq.com/posting-api/job-board/m-kopa` → 47 jobs; 15 with Kenya/Nairobi location
  (12 `Nairobi` + 3 `Kenya`). Tech roles seen: Senior Backend, Data Protection Officer, Workplace Engineering.
- Fields per job: `id, title, department, team, employmentType, location, secondaryLocations, publishedAt,
  isRemote, workplaceType, jobUrl, applyUrl, descriptionHtml, descriptionPlain`.
- No auth, no pagination needed. Same pattern works for any Ashby org token.

### 8) ingojobs.com
- HTML: `https://ingojobs.com/country/kenya?job_page=N` (`job_page=2` verified, 20 cards/page).
  Card: `.ijw-job`; title `.ijw-job-title a`; employer `.ijw-employer`; dates `.ijw-job-dates`.
- RSS: `https://ingojobs.com/country/kenya/feed/` (10 latest Kenya jobs). `?job_page` is the real pagination
  parameter (`/page/2/` did not advance). WP robots allow normal pages.

### 9) SmartRecruiters public API (Amref Health Africa, PSI)
- List: `https://api.smartrecruiters.com/v1/companies/{token}/postings?limit=100`.
  Detail: `https://api.smartrecruiters.com/v1/companies/{token}/postings/{id}`.
- Tokens: `AmrefHealthAfrica4` (7 total, 5 in Nairobi/KE) and `HealthXPartners` (PSI careers page;
  45 total, 4 in Nairobi/KE). Filter `location.country == "ke"` or city `Nairobi`.
- No auth/key; public careers API. Amref's own jobs page links to `careers.smartrecruiters.com/AmrefHealthAfrica4/`.

### 10) One Acre Fund
- Seed: `https://oneacrefund.org/careers/job-openings` (48 `.c-card`; 15 tagged Kenya).
- Card: `a[href^="/vacancies/"]`; `.c-card__meta-item--country` (e.g. Kenya) and seniority; description
  `.c-card__description`. Detail pages are `/vacancies/{slug}`. Optional country filter on the page's GET form.
- Robots allows job pages (disallows `/core/`, `/profiles/`). Drupal SSR; no anti-bot.

---

## Ranks 11–20 — short notes

- **11 Workday CXS** — Body: `{"appliedFacets":{},"limit":20,"offset":0,"searchText":"Kenya"}`.
  WFP: `POST https://wd3.myworkdaysite.com/wday/cxs/wfp/job_openings/jobs` → 5 results, 3 Kenya
  (e.g. *Consultant-Social and Behaviour Change*, *Monitoring Assistant Dadaab*).
  World Vision: `POST https://worldvision.wd1.myworkdayjobs.com/wday/cxs/worldvision/WorldVisionInternational/jobs`
  → 5 results, 2 Kenya. After several calls both hosts returned **429**; add sleep/backoff or limit to one
  call per tenant per run. FHI 360 is also Workday (`fhi.wd1.myworkdayjobs.com/FHI_360_External_Career_Portal`)
  but was already rate-limited at test time.
- **12 UNAtlas** — `https://unatlas.org/un-jobs-in-kenya?page=N` (20/page SSR). Rows `.compactJobRow` with
  `a.compactJobTitleLink`, `.compactJobOrgCell`, `.compactJobLevel`, `.compactJobLocation`, `.compactDeadline`.
  UN-only; apply links go to `careers.un.org`; detail has `JobPosting` JSON-LD.
- **13 Joballer** — `/jobs` (191 total) and `/it-technology-jobs` (20 open roles); 20 `.jb-row` per page.
  Cards carry `data-company`, `data-created`, `data-job-id`, `data-cslug`; title `.jb-row-title`.
  `?page=2` did not change results; enumerate via `https://joballer.com/sitemap.xml` (191 job URLs) or browser.
  Robots blocks `/api/` and `*.json$`, so do not use its JSON endpoints.
- **14 PSC Kenya** — `https://psckjobs.go.ke/ActiveJobsAdverts.aspx` (60 current adverts; e.g. *Assistant
  Director, Civilian Security*, *Deputy Director, Macro and Fiscal Policy*). Table has advert no., position,
  scale, ministry, vacancies, experience, category, open/close dates. "Advert Details" is an ASP.NET postback
  (`__doPostBack`), so details need a browser or ViewState POST; listing alone is parseable. Broad public-sector
  coverage, not tech-specific. No robots file.
- **15 Jiji Kenya** — `https://jiji.co.ke/jobs?page=N` (24 ads/page; 174 ads observed). Cards
  `a.b-list-advert-base`; title `.b-list-advert-base__data__title`; salary/price `.b-list-advert-base__data__price`;
  card snippet contains location/type. Detail pages show location and age ("1 day ago") but no JSON-LD.
  Many low-quality/commission-only sales ads; some duplication. Use only if broader non-tech coverage is wanted.
- **16 WhatJobs Kenya** — `https://en-ke.whatjobs.com/jobs/technology-in-kenya` (10 `.jobCard` server-rendered;
  e.g. *Site Lead Kenya*, Bayer, Nakuru). Title `h2.jobTitle`; `.jDesc` snippet; card text has company/location/
  posted age. `?page=2` returned only 2 cards, and robots blocks `*.ajax`/`pub_api`, so pagination is brittle.
  Individual job detail paths (`/job/desc/*`) are robots-disallowed — list card only.
- **17 UNICEF** — `https://jobs.unicef.org/jobs/search?location=Kenya` first returned 200 (219 KB, 12 Kenya
  links) but then consistently `202` with `x-amzn-waf-action: challenge`. Needs a real Chrome/CDP or stealth
  browser session; do not block on it.
- **18 The Tech Hut** — `https://thetechhut.co/jobs/` and `https://thetechhut.co/remote/`. Curated links to
  employer/agency/scheme pages (PSC internships, Safaricom, KCB, NCBA, CBK, etc.), not a paginated feed.
  robots allows normal crawling but blocks named AI crawlers (GPTBot/ClaudeBot/etc.). Useful as a discovery
  list for company career pages, not as a primary feed.
- **19 WorkAfro** — `https://workafro.com/remote-jobs-in-kenya/`; 200, 13 job links, mirrors work.ke's tile
  layout/slug suffix style. Treat as the same network/duplicate of work.ke; not worth a separate scraper.
- **20 CampusBiz** — `https://campusbiz.co.ke/careers/`; WordPress + WP Job Manager; 10 `li.job_listing` in
  HTML and a 10-item RSS (latest 2026-12-09, mixed grants/scholarships/jobs). Strong for internships/entry-level,
  noisy for tech; robots blocks specific AI bots, generic crawling allowed. Use only if entry-level coverage matters.

---

## Rejected / low-value (with reasons)

| Source | Finding | Verdict |
|---|---|---|
| kenyajobsdaily.co.ke | 200, 51 Kenya NGO/UN jobs, SSR; but homepage sells Pro (KES 100/mo), Pro Max (KES 200/mo), PAYG KES 30/doc and "Pro Max apply-for-me" | **Skip** (freemium/pay-to-apply upsell) |
| Ajira Digital (`ajiradigital.go.ke`) | Angular SPA, 8.9 KB shell; `www` has TLS name mismatch; `/jobs` 404; admin API guesses 404; account/login-gated | **Skip** (no public job listing) |
| CareerJet Kenya | `robots.txt` disallows `/job/`, `/jobview*`, `/search/query.html`, `/search/rss.html` | Scrape disallowed; only official partner/affiliate API |
| Talent.com KE | JS-rendered; robots disallows `/search-jobs/*`, `/services/api-new/search`, `/api/` | Skip |
| Expertini / Kenyajob | `403` to plain requests | Skip unless stealth browser validated |
| BestJobs.co.ke / DailyJobs.co.ke | `bestjobs.co.ke` NXDOMAIN; `dailyjobs.co.ke` redirects to `rv-sports.nl/sportschool/` | Dead / domain dropped |
| Zaajira | `zaajira.com` returns 404 "Project not found" | Dead |
| ReliefWeb | API v1 `410`; v2 `403` requires approved appname; site/RSS `202` challenge | Conditional only |
| ngoanalytics.com | `robots.txt` disallows `/` | Skip |
| unjobs.org | `robots.txt` for `User-agent: *` is `Disallow: /` | Skip |
| unjobnet.org | 200, but Kenya page mixes Ethiopia/Spanish/global roles and pagination is malformed | Low confidence; skip |
| UNDP HTML (`jobs.undp.org`) | robots `Disallow: /` | Use Oracle API instead |
| UNICEF / UNHCR / IOM / AfDB / KCB / Kenya Airways / Himalayas / Jobgether | 403/202 bot challenge (Cloudflare/AWS WAF) | Stealth browser only if really needed |
| RemoteOK API / Remotive / Working Nomads / Arc.dev KE / Jobicy | Remotive `search=kenya` returned 12 unrelated global roles; RemoteOK API is global (US-only roles dominate); Working Nomads ignored `location=kenya` (0 Kenya mentions); Arc.dev Kenya page had 0 "Kenya" in HTML; Jobicy rejects `geo=kenya` or `geo=KE` | Not Kenya-specific; skip as primary sources |
| Wellfound / Turing | Already marked blocked/missing in coverage; not re-tested | Skip |

---

## Cross-cutting implementation notes

- Prefer the public JSON/XML endpoints (RSS, WordPress REST, Oracle, Ashby, SmartRecruiters, Workday) over
  HTML; they avoid selector churn and give dates/salary where available.
- **Oracle hosts** (`*.oraclecloud.com`) are keyless and stable; add new tenants by discovering
  `hcmRestApi/resources/latest/recruitingCESites` and confirming the site number. Always cache/fetch once
  per run and filter for Kenya locations after fetching.
- **Workday** rate-limits quickly (`429` after a handful of calls from this IP). Use 2–5 s delays, one page
  per tenant per run, and exponential backoff.
- Dedupe key: `(normalized title, company, canonical URL)`; cross-board duplicates are common (e.g.
  humanitairejobs/ngos.ke/ingojobs/Oracle overlap). Keep provenance/source URL and original `date_posted`.
- Oracle/Workday/Ashby detail endpoints give full descriptions only on a second call; listing-only mode is
  fine for a job finder if `url` is retained.
- User-agent/etiquette: descriptive UA with contact, 1–2 runs/day, honor `robots.txt` (notably CareerJet,
  NGO Analytics, UNjobs, UNDP HTML, Talent.com search), and never bypass logins/paywalls.
- Playwright/CDP needed only for UNICEF (WAF), possibly Jiji/Joballer detail via browser, and CareerPoint UI
  if not using the REST API. Top 10 need none.
