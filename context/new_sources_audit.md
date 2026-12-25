# New Job Sources Audit (implementation + live checks)

Date: **2026-12-25** (~03:35–04:05 local/UTC, same day as `source_candidates.md`).
Environment: `.venv/bin/python`, `requests` + `bs4` + `lxml` + `dateutil` only. No new packages, no browser/CDP/Playwright dependency.

## Scope and file ownership

Created only the requested new files:

- `scrapers/workke.py` (`WorkKe`, plus shared lightweight HTTP/date/HTML/JSON-LD helpers used by the other new scrapers)
- `scrapers/kenyamoja.py` (`KenyaMoja`)
- `scrapers/ngoske.py` (`NgosKe`)
- `scrapers/careerpointkenya.py` (`CareerPointKenya`)
- `scrapers/humanitairejobs.py` (`HumanitaireJobs`)
- `scrapers/oracle_jobs.py` (`OracleJobs` — Safaricom, UNDP, Save the Children, CRS)
- `scrapers/ashby_jobs.py` (`AshbyJobs` — default M-KOPA, configurable org tokens)
- `scrapers/ingojobs.py` (`IngoJobs`)
- `scrapers/smartrecruiters.py` (`SmartRecruiters` — AmrefHealthAfrica4, HealthXPartners/PSI)
- `scrapers/oneacrefund.py` (`OneAcreFund`)
- `context/new_sources_audit.md` (this file)

No existing scrapers, `base.py`, `run.py`, `normalize.py`, `requirements.txt`, app/templates/tests were edited. Production `data/jobs.db` and `data/scanned_pages.db` were not read or written by these tests; all live tests only called `scrape()` in memory.

## Shared implementation behaviour

- Descriptive browser-style UA with crawler identifier (`KenyanJobFinder/1.0`); no random fake UA in the new modules.
- `http_get()` retries 429/5xx and network errors with exponential backoff (respects `Retry-After`), returns `None` for other 4xx. Requests are sequential with a small configurable `request_delay` (default 0.2–0.3 s).
- Local keyword filtering (`keywords`, substring, case-insensitive) and date filtering (`days_limit`, normalised `YYYY-MM-DD`, blank dates treated as unknown and kept) are applied in-scrape. Empty/blank `keywords` = no keyword filter; empty `keywords` also works around `base.py`'s `['']` split result.
- Deterministic prefixed `job_id`s; absolute URLs; all eight output keys present (`title, company, location, url, date_posted, source, description, job_id`).
- Pages and detail requests are capped (`max_pages`, `max_details`, per-source sensible defaults); all sources can be tuned via `config`.
- Only public HTML/RSS/JSON endpoints were used. No login/paywall bypass; no ReliefWeb/UNICEF/UNDP-HTML scraping.

## Live test configuration

Main test config (point-in-time counts can drift):

```python
{
  'keywords': 'software developer,python,devops,data,engineer',
  'days_limit': 14,
  'max_pages': 3,
}
```

Broader/all check: same sources with `keywords=''` and `days_limit=14` (default caps), except CareerPoint Kenya where latest content is older than 14 days (see its note).

## Results

| Source / class | Strict live count (14d, tech keywords) | Time | Broad/no-keyword check (14d unless noted) | Issues found / fixed | Sample URLs | Notes / limits |
|---|---:|---:|---|---|---|---|
| **Work.ke** / `WorkKe` | **18** | 11.3 s | **73** (14.4 s) | Excluded non-job `/post-a-job#featured` CTA tile (was polluting unfiltered results); added `.role-description` and `time[datetime]` fallback for agency pages without `JobPosting` LD | https://work.ke/jobs/graduate-software-engineer-open-source-and-linux-canonical-ubuntu-canonical-b66b73 · https://work.ke/jobs/junior-software-developer-employer-not-disclosed-by-agency-4d8f60 | Uses `/jobs/tech` pages 1–`max_pages` (default 3) with `/jobs/page/1` fallback. Detail cap default 40; cards beyond cap have card metadata only (no full desc/date). Some agency pages have no JSON-LD; description/date parsed from visible HTML/`time[datetime]`. Live tech section had 30 tiles/page. |
| **KenyaMoja** / `KenyaMoja` | **3** | 4.7 s | **59** (27.8 s) | Initial `KeyError: 'facts'` on detail-enriched jobs fixed (use listing card fields in final filter); detail JSON-LD enriches salary/date/description | https://www.kenyamoja.com/jobs/water-engineering-design-and-contract-management-specialist-united-nations-human-settlements-programme · https://www.kenyamoja.com/jobs/trainer-water-engineering-bomet-central-technical-and-vocational-college | `li.JRTGda_row` list + `JobPosting` LD; max_pages default 3, max_details default 40. Listing date filters obvious old cards before detail fetch. Locations can be a little redundant from JSON-LD (e.g. city, country, country code). |
| **ngos.ke** / `NgosKe` | **3** | 6.2 s | **59** (30.4 s) | RSS wildcard encoded-content parsing tested; initial card whitespace/mojibake stripped for locations | https://ngos.ke/job/water-engineering-design-and-contract-management-specialist/ · https://ngos.ke/job/senior-program-officer-nutrition-data/ | RSS feed first (latest 10), then HTML pages (`/jobs/country/kenya/page/N/`, default `max_pages=2`) with dedupe; details via `JobPosting` LD, cap default 30. Description falls back to tags if detail fails/cap reached. |
| **CareerPoint Kenya** / `CareerPointKenya` | **0** at 14d (latest post 2026-12-03 is 22 days old) | 1.1 s | **2** at `days_limit=30`, no keywords (1.2 s); **8** at 14d tech keywords + `days_limit=90` (1.5 s) | Fixed over-greedy company/location regexes that produced bogus values (e.g. “Chapel Hill”); empty-keyword handling fixed | https://www.careerpointkenya.co.ke/2026/12/03/bid-proposal-writer-job-ires/ · https://www.careerpointkenya.co.ke/2026/11/27/customer-service-representative-job-sportpesa-ke/ | WordPress REST `/wp-json/wp/v2/posts` with `after=` date computed from `days_limit` (plus 1-day buffer then exact filter), max_pages default 2 × 100 posts. Pulls all recent posts rather than relying on stale IT category 61 (per research). Company/location best-effort from title/body; many posts have no outbound apply URL, only instructions in body. |
| **HumanitaireJobs** / `HumanitaireJobs` | **20** | 9.6 s | **126** (17.0 s) | One-page parse confirmed 210 `article.job` cards; RW-syndicated (`rw-*`) detail pages have no on-site description, fallback to tags | https://humanitairejobs.org/en/job/pam-jr129326-management-services-associate-engineering/ · https://humanitairejobs.org/en/job/un-289643-terminal-evaluation-consultant-gef-10119-msp/ | Single 800 KB page fetched once (no pagination); tags include terms like “Monitoring, evaluation and data” so keyword filtering uses title/org/location/tags. `data-posted` date filter; detail cap default 25. ReliefWeb-syndicated details link out to reliefweb.int and are not fetched (per research API/robots constraints). |
| **Oracle/Safaricom** / `OracleJobs` | **1** | (combined 28.2 s) | combined Oracle broad: **14** (28.8 s) | None in final run; list + detail JSON shape handled (`items[0].requisitionList`, detail `items[0]`); verified 4 tenants | https://egjd.fa.us6.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/1599 | Public Oracle Recruiting Cloud REST; list limit 200; Kenya/Nairobi filter client-side (`PrimaryLocationCountry=KE`/string checks); detail cap default 20 across tenants (only Kenya+date matches fetch detail). |
| **Oracle/UNDP** / `OracleJobs` | **1** | (combined 28.2 s) | — | Same as above | https://estm.fa.em2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/38185 | Uses `CX_1`; does not touch robots-disallowed `jobs.undp.org`. |
| **Oracle/Save the Children** / `OracleJobs` | **4** | (combined 28.2 s) | — | Same as above | https://hcri.fa.em2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/18460 | Same public API. |
| **Oracle/CRS** / `OracleJobs` | **7** | (combined 28.2 s) | — | Same as above | https://eipn.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/3003198 | Same public API. |
| **Ashby/M-KOPA** / `AshbyJobs` | **8** | 0.7 s | **9** (0.6 s) | None; handles string/dict `secondaryLocations` and `address.postalAddress` | https://jobs.ashbyhq.com/M-KOPA/bd8b0cf6-d2b6-4ebe-b5bc-ea79866fd364 · https://jobs.ashbyhq.com/M-KOPA/b363ffb3-3635-461c-9bb0-e7ab663d15e2 | Single public board API call; filters location/secondary/address for Kenya/Nairobi. Configurable via `ashby_orgs`/`ashby_tokens`/`org_tokens` (strings or dicts). Source label defaults `Ashby/{label}`, default `Ashby/M-KOPA`. |
| **IngoJobs** / `IngoJobs` | **10** (11 at first run; live feed drifted) | 25.4 s | **60** (55.7 s) | None; RSS + `?job_page=N` pagination parsed; detail via `JobPosting` LD | https://ingojobs.com/job/secretariat-support-consultant/ · https://ingojobs.com/job/water-engineering-design-and-contract-management-specialist/ | RSS first (10 latest Kenya items), then HTML pages 1–`max_pages` (default 3 × 20 cards), dedupe by URL; max_details default 30. Uses first `<time datetime>` as posted date (second is closing date). Slowest source due ~1 s server responses; reduce `max_pages`/`max_details` if needed. |
| **SmartRecruiters/Amref** / `SmartRecruiters` | **0** at 14d tech keywords | (combined 6.2 s) | combined SmartRecruiters broad: **7** (6.5 s); broad per source: Amref **3**, PSI **4** | None; detail sections concatenated; list offset pagination bounded by `max_pages` default 2 | https://jobs.smartrecruiters.com/AmrefHealthAfrica4/744000168167989-associate-professor-adjunct | `location.country == 'ke'`/Kenya/Nairobi filter; only Kenya+date jobs fetch detail, bounded by `max_details` default 30. Source `SmartRecruiters/Amref`. |
| **SmartRecruiters/PSI** / `SmartRecruiters` | **3** | (combined 6.2 s) | **4** broad | None | https://jobs.smartrecruiters.com/HealthXPartners/3743990017620566-wash-project-associate-governance | `HealthXPartners` token; source `SmartRecruiters/PSI`. |
| **One Acre Fund** / `OneAcreFund` | **1** | 2.1 s | **11** (10.4 s) | None; detail container `.o-content-from-editor` parsed; no dates on careers pages so `date_posted` is blank | https://oneacrefund.org/vacancies/tupande-automation-engineering-lead-fixed-term · https://oneacrefund.org/vacancies/tupande-facility-services-management-specialist | One listing page, filters `.c-card__meta-item--country` containing Kenya (11 Kenya cards seen live; research noted 15 earlier); details fetched only for keyword-matched cards, cap default 15. No posted date found in list/detail/JSON-LD, so `days_limit` cannot exclude by age for this source (blank date kept, same convention as `run.py`); keyword filter works. |

**Strict test total across all 10 scrapers: 79 jobs** (18+3+3+0+20+13+8+10+3+1), **all 8 required keys present, 0 malformed dates, 0 exceptions** in the final run. Broad/no-keyword check total: **420 jobs** (73+59+59+2+126+14+9+60+7+11), with CareerPoint at `days_limit=30`.

## Source extraction summary

1. **Work.ke**: `a.job-tile` on `/jobs/tech/page/N`, `/jobs/page/1` fallback; `JobPosting` JSON-LD for date/company/location/description, with HTML `.role-description` + `time[datetime]` fallback. Source `Work.ke`.
2. **KenyaMoja**: `/jobs?page=N`, `li.JRTGda_row`; detail `JobPosting` JSON-LD including `baseSalary` appended to description. Source `KenyaMoja`.
3. **ngos.ke**: RSS `/jobs/country/kenya/feed/` then `/jobs/country/kenya/page/N/`, `article.ngosj-card`; detail `JobPosting` LD. Source `ngos.ke`.
4. **CareerPoint Kenya**: WP REST `/wp-json/wp/v2/posts` with `after` date and `_fields`; HTML stripped from title/excerpt/content. Source `CareerPoint Kenya`.
5. **HumanitaireJobs**: one `https://humanitairejobs.org/en/country/kenya` page; `article.job` / `h3 a[href^="/en/job/"]`, `.meta [data-posted]`, `.job-org`, `.tags .tag`; detail `section.texte-complet`/`section.of-annonce`. Source `HumanitaireJobs`.
6. **Oracle Jobs**: keyless `recruitingCEJobRequisitions` + `recruitingCEJobRequisitionDetails` for all four verified tenants; per-tenant source labels. Source labels `Oracle/Safaricom`, `Oracle/UNDP`, `Oracle/Save the Children`, `Oracle/CRS`.
7. **AshbyJobs**: `https://api.ashbyhq.com/posting-api/job-board/{token}`; default `m-kopa`, source `Ashby/M-KOPA`; supports `ashby_orgs`/`ashby_tokens`/`org_tokens`.
8. **IngoJobs**: RSS `/country/kenya/feed/` then `/country/kenya?job_page=N`, `.ijw-job`; detail `JobPosting` LD. Source `IngoJobs`.
9. **SmartRecruiters**: `/v1/companies/{token}/postings?limit=100` + detail `/postings/{id}` for both tokens; sources `SmartRecruiters/Amref`, `SmartRecruiters/PSI`.
10. **One Acre Fund**: `/careers/job-openings`, `.c-card` + `a[href^="/vacancies/"]` + country meta; detail `.o-content-from-editor` + `.c-single-header__short-description`. Source `One Acre Fund`.

## Known limitations / operational notes

- **Keyword matching is substring-based** (same convention as existing project scrapers: `matches_keywords` in `base.py`). Full descriptions make terms like `data`/`engineer` broadly match NGO/HR postings (e.g. “Monitoring, evaluation and data”); this is why HumanitaireJobs/Oracle counts are higher than title-only tech matches. Tighten keywords for precision.
- **Detail caps trade completeness for runtime.** Work.ke listing pages have no posted date in the list HTML; cards beyond `max_details` (default 40) keep blank date/metadata only, so with `keywords=''` + `days_limit` a small tail of uncapped cards may pass with unknown date. Increase `max_details` or reduce `max_pages` if this matters.
- **CareerPoint Kenya is currently stale**: latest post seen was 2026-12-03, so a 14-day filter correctly returns 0. It works with `days_limit=30` (2 posts, unfiltered) or `days_limit=90` (8 tech-keyword matches).
- **One Acre Fund has no posted dates** on listing/detail pages; days filtering cannot age-filter this source, only keywords + Kenya country.
- **HumanitaireJobs RW-syndicated entries** (`rw-*`) lack on-site descriptions; they fall back to tags and retain the HumanitaireJobs URL (no scraping of reliefweb.int due research-noted 403/challenge).
- **Time**: slowest strict sources are OracleJobs (~28 s: 4 list + 14 detail calls), IngoJobs (~25 s: RSS + 3 HTML pages + 10 detail calls), Work.ke (~11 s). All well under a minute; lower `max_pages`/`max_details` or share cached payloads if running frequently.
- **Live counts drift** as boards update; timings and counts above are from the 2026-12-25 runs only.
- `py_compile` and import checks passed for all 10 modules; live tests validated required keys/URLs/date formats with no exceptions in the final run.
