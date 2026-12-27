# UN / global organisation & unofficial aggregator sources (2026-12-27)

Added 20 new source scrapers and extended two existing platform scrapers:

## Direct official sources
- `UNCareers` (`scrapers/un_official.py`): public careers.un.org listings API
  (`POST /api/public/opening/jo/filteredV2/en`). Covers UN Secretariat entities
  including UNEP, OCHA, OHCHR, UN-Habitat, UNODC and UNON. 468 listings parsed
  locally; Kenya/remote + capped global title matches. ITC jobs are split into
  the dedicated `ITCJobs` source.
- `ITCJobs`: same public UN Careers API filtered to `International Trade Centre`
  (7 live roles, Geneva/Suva).
- `UNVolunteers`: app.unv.org public DOA search
  (`POST /api/doa/doa/SearchDoaAsyncByAzureCognitive`, 127 live assignments) and
  public detail `GET /api/doa/doa/{id}`. Remote National UNV assignments outside
  Kenya are not treated as local Kenya/remote jobs. Youth Volunteer age 18–29
  eligibility is annotated when mentioned in the posting.
- `ILOJobs`, `UNESCOJobs`, `ITUJobs`, `UNIDOJobs`: SuccessFactors public RSS
  `/services/rss/job/?rows=500` (32, 83, 57, 18 live items).
- `FAOJobs`, `WHOJobs`, `IAEAJobs`, `WIPOJobs`: Taleo public job-board JSON
  (`POST /careersection/rest/jobboard/searchjobs`) + job detail pages.
  WIPO merges PD/GS/NPO portals (12 total). Detail descriptions are decoded from
  the site's `initialHistory` hidden field. Taleo requires browser-like headers
  (`tz`, `tzname`, XHR headers) but no login/cookies.
- `UNOPSJobs`: public `careers.unops.org/careersmarketplace/SearchJobs`
  (105 roles, 6/page) + JSON-free detail HTML; pages/details fetched in parallel.
- `UNAIDSJobs`: public `erecruit.unaids.org/xml/xml_unaids_{ppub,gpub,iship}.asp`
  XML feeds. Feeds currently return empty `<root/>` (0 live vacancies).
- `IFADJobs`: wired for `job.ifad.org` PeopleSoft listing; currently the portal is
  in scheduled maintenance until 4 Jan 2027 and returns 403/maintenance to servers.
  Logs and skips gracefully; IFAD vacancies still appear via aggregators when present.
- `WorldBankJobs`: Cornerstone public career-site token + `POST
  /rec-job-search/external/jobs` (98 live requisitions; full descriptions in list
  response). Request requires `Referer` + `Authorization` + `CSOD-Accept-Language`.
- `OracleJobs` extended with IOM (`fa-evlj-saasfaprod1.fa.ocs.oraclecloud.com`,
  CX_1001), UN Women (CX_1001), UNFPA (CX_2003), WMO (CX_5001), ICAO (CX_3001)
  on `estm.fa.em2.oraclecloud.com`; UNDP already existed. Remote/home-based
  roles are included for these tenants; tenants fetched in parallel.
- `WorkdayJobs` extended with UNHCR (`unhcr.wd3.myworkdayjobs.com/External`, 3
  Kenya matches) and IMF (`imf.wd5.myworkdayjobs.com/IMF`, 12 global roles).

## Unofficial aggregators
- `UNjobs`: `unjobs.org/duty_stations/kenya` (254 jobs, 11 pages) + detail pages;
  title/org prefilter and capped parallel detail fetches.
- `UNJobnet`: `unjobnet.org/countries/kenya/jobs` (194 jobs, 11 pages) + JSON-LD
  detail; title/card prefilter and capped parallel detail fetches.
- `UNVacancies`: public `unvacancies.org/api/v1/jobs?...&location=Kenya` (51
  jobs) + `by-slug` detail enrichment (parallel).
- `UNTalent`: `untalent.org/jobs/in-anything/contract-all/kenya` + JSON-LD detail.
  Site has thousands of historical Kenya listings (300+ pages); scraper caps the
  first 4 listing pages per run (configurable via `max_pages`) and 15 details.
- `Impactpool`: `impactpool.org/search?wl[]=115` (Kenya work-location filter, 105
  jobs, 40/page) + detail page `#job-description`.
- `ReliefWeb` existing scraper unchanged.

## Selection policy
`scrapers/un_common.py`:
- Kenya / remote / home-based roles (location text, plus Kenya in title) are kept
  when title or description matches the run's search titles.
- A capped number of global roles are kept only when their TITLE matches the run's
  search titles (`max_global` per source; default 15–25).
- Kenya-scoped aggregators use `assume_kenya=True` because their listing pages are
  already location-filtered.
- Small global-only agencies (ITC, WIPO, UNAIDS) allow full-text keyword matches;
  WIPO/IEEE/etc title-match restrictions are avoided for these small boards.
- All sources respect `days_limit` when a date is available and dedupe by URL.

## Verification
- Local unit tests: `188 passed` (`tests/test_un_sources.py` adds 12 parser/selection/
  registration tests).
- Local live validation of all new sources: required fields present, valid URLs,
  valid YYYY-MM-DD dates; no exceptions.
- Production OCI verification (run from `/opt/wueh` against live endpoints):
  UN Careers 52, ITC 7, UN Volunteers 15, ILO 2, UNESCO 14, ITU 24, UNIDO 4,
  FAO 15, WHO 8, IAEA 2, WIPO 3, UNOPS 2 (3-page smoke), UNAIDS 0 (empty feeds),
  IFAD 0 (maintenance/403), World Bank 4, UNjobs 11, UNJobnet 13, UNVacancies 24,
  UNTalent 31, Impactpool 41, OracleJobs 16, WorkdayJobs 2 (IMF research roles,
  production CXS 200). No IP blocks hit on production except IFAD's external
  maintenance/403.
