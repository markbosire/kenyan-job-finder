# Research / policy / internship search notes (Grace profile)

Local account replication and manual keyword sweep run on 2026-12-27 against the
same DB/state as production (account id 3, email `mumbuagrace930@gmail.com`).

## Profile search setup

- Original desired titles: 127 policy/research/ESG/development roles.
- Appended 49 field-specific internship/assistant/officer variants (now 176
  titles), e.g. `Research Intern`, `Policy Intern`, `Programme Management
  Intern`, `Project Management Intern`, `Monitoring and Evaluation Officer`,
  `Programme Management Assistant`, `Communications Intern`,
  `Development Studies Intern`, `Intern Development Studies`,
  `Community Engagement and Programme Intern`, `Sustainability Intern`,
  `Data Protection Officer`, `Administration Officer`, etc.
- Job levels: Internship, Entry level, Junior, Mid level ("up to mid level").
- Cron lookups now default to 20 titles spread across the desired list
  (`--max-lookup-keywords`), and accept a manual `--keywords` override.

## Manual sweep parameters

```
python user_cron.py --user-id 3 --days 45 --max-pages 1 --max-details 80 \
  --keywords "Research,Research Assistant,Research Associate,Research Officer,
  Research Analyst,Research Intern,Policy,Policy Analyst,Policy Officer,
  Policy Intern,Programme Assistant,Programme Officer,Programme Intern,
  Programme Management,Project Assistant,Monitoring and Evaluation,M&E,
  Advocacy,Governance,Sustainability,ESG,Climate,Gender,Humanitarian,
  Refugee,International Development,NGO,Internship,Communications,
  Public Affairs,Data Protection,Knowledge Management,Monitoring,
  Evaluation and Learning"
```

- Fetched ~339 unique result URLs.
- Stored **62 new postings** (33 BrighterMonday, 29 MyJobMag) after profile
  title/level match and MyJobMag detail expiry checks.
- Link/method enrichment: 26 MyJobMag resolved + 3 direct; 33 BrighterMonday
  direct; methods 4 email, 32 form, 2 mixed, 24 unknown.
- Grace feed: **67 total** (5 prior Research Associate postings + 62 new),
  **12 internships** and roles such as 10 KIPPRA `Research Assistant` division
  roles, Research Officers (KEMRI, Afya na Haki), M&E Officers (WFP, Kenya
  Children's Homes, MashinaniWORKS), Programme Officers (UN, SFA, Oxfam,
  Paradigm Initiative), and internships (UN/UN-Habitat, One Acre Fund,
  MashinaniWORKS, Globeleq, Bata, MESPT, KenGen).

## What worked (search strategy)

- **BrighterMonday** was the highest-yield fresh source for policy/research/
  development roles and internships (33 of 62 new jobs).
- **Specific title searches** produced useful candidates on MyJobMag:
  `Research Assistant` (10 new candidates), `Project Assistant` (10),
  `Programme Officer` (6), `Research Analyst` (4), `Research Associate` (4),
  `Research Officer` (4), `Research` (2), `Communications` (2), `ESG` (2),
  `Gender` (2), `Knowledge Management` (2), `Policy` (2), `Programme Intern`
  (1), `Programme Assistant` (1), `Public Affairs` (1), `Sustainability` (1),
  `Climate` (1), `Data Protection` (1), `Monitoring and Evaluation` (1).
- **BrighterMonday relevant candidates by search term (page 1)**:
  `Programme Officer` 8, `Research Associate` 3, `Research Officer` 3,
  `Research Analyst` 2, `Monitoring and Evaluation` 2-3, `Sustainability` 2,
  `International Development` 5, `Research Assistant` 1, `Policy` 1,
  `Policy Officer` 1, `Policy Intern` 1, `Programme Assistant` 4,
  `Programme Intern` 2, `Programme Management` 1, `Project Assistant` 1,
  `Gender` 1, `Communications` 1.
- **45-day window matters**: many active roles were posted 2026-11-27 and have
  `validThrough` in Jan 2027; the default 30-day filter dropped them around
  Dec 27.
- **Field-specific search terms beat broad terms**: `Policy`, `Governance`,
  `ESG`, `Sustainability`, `Communications`, `NGO`, `Internship` bring loose
  search results (finance/HR/teaching/sales) because the boards search full
  descriptions loosely; filter against profile titles/levels and prefer terms
  like `Research Assistant`, `Programme Officer`, `Monitoring and Evaluation`,
  `Project Assistant`, `International Development`, `Learning and Development
  Intern`, `Programme Management Intern`.
- **Internships need field-specific titles**: generic `Intern`/`Internship`
  searches return sales/finance/engineering interns. Field phrases such as
  `Programme Management Intern`, `Project Management Intern`,
  `Sustainability Intern`, `Learning and Development Intern`, and exact
  variants (`Intern Development Studies`) are what surfaced relevant roles.
- **Noisy/zero-yield keywords for this profile**: `M&E`, `Policy Analyst`,
  `Policy Officer` (BrighterMonday had loose non-matching cards), `Advocacy`,
  `Governance`, `Refugee`, `Humanitarian`, `Internship` (only irrelevant
  interns), `Data Protection` (low), `Public Affairs` (low).
- **Duplicates across sources** still appear (e.g. Jhpiego Research Assistants
  on both BrighterMonday and MyJobMag; Tatu City Business Research Analyst;
  WFP M&E Officer; USP Research Analyst; Laterite Research Associate). A
  cross-source dedupe pass is recommended for feed quality.
- **Next source opportunities**: ReliefWeb/UN/ngos.ke/HumanitaireJobs and
  LinkedIn guest search for research/policy roles; organizations observed:
  KIPPRA, KEMRI, Jhpiego, CIMMYT, ILRI, Laterite, UN/UNEP/UN-Habitat/UN Women,
  WFP, Oxfam, Science for Africa Foundation, One Acre Fund, MashinaniWORKS,
  Globeleq, Bata, MESPT, KenGen, Paradigm Initiative.

## Additional titles + job types (2026-12-27)

Appended 50 more political-party/electoral/diplomatic/foreign-policy/security/
sales/marketing/customer-service titles (total **226 desired titles**; profile
limit raised to 300). Added policy job-type categories: **Politics & Elections**,
**Security & Intelligence**, **Marketing & Social Media**, **Sales & Business
Development**, **Customer Service & Success**, and expanded **International
Relations** (foreign policy, diplomacy, embassy/delegation/treaty/mediation)
and **Communications & Advocacy** (press officer/correspondent).

## Full-source search architecture + Grace run (2026-12-27)

- Replaced scheduled lightweight-only lookup with `user_search.py`: each complete
  profile gets an isolated `run.py` all-source subprocess (31 Kenya scrapers +
  JobSpy/LinkedIn) using only its own 20 spread profile keywords; users run in
  parallel (ThreadPoolExecutor + independent temp dirs/logs). Parent stores
  merged jobs, enriches new URLs and redistributes user feeds; run stats logged
  in `user_lookup_runs`. Scheduled twice daily at 05:30/17:30 UTC via
  `deploy/wueh.cron`; local crontab updated too.
- Grace full-source run: 450 Kenya + 50 LinkedIn -> 28 relevant -> 26 verified
  -> 24 new stored -> feed 88 jobs across 6 sources (BrighterMonday 42,
  MyJobMag 36, Jobiglo 5, KenyaMoja 2, Fuzu 2, LinkedIn 1; 21 new). New policy
  job types populated: Sales & Business Development 14, Operations & Admin 8.
- Browser-dependent sources failed on OCI due missing Chromium/camoufox:
  GoogleJobs, UNICEF, WhatJobs, ReliefWeb; all other sources were invoked
  (some returned 0/relevance-dropped: CorporateStaffing, CodingKenya, Ashby,
  Workday etc.). Local has Playwright browser availability depending on host.

## 2026-12-27 auto-dedupe upgrade
- Replaced the narrow dedupe matcher with general normalization/alias/qualifier/description rules (company aliases/acronyms/publisher attribution, L2/Tier 2, Title `at Company` decorations, compensation badges, grade conflicts, distinct qualifiers/divisions/cities, remote/multi-location compatibility, snippet-boilerplate guard).
- Auto-dedupe now runs after every job run: `run.py` main, `user_search.py` parent after storing the union and before enrichment/distribution, and `user_cron.py` after storing.
- Production cleanup applied: 415 stored jobs -> 58 duplicate clusters / 94 rows merged -> 321 jobs; feeds 85/88 -> 62/68; 1 valid repost pair kept; 2 production generated documents and 1 job status preserved. Second run is idempotent (0 clusters).
- Verified live: `/api/health` OK, Grace feed 68 jobs, `/api/jobs/artifacts/2/cv.docx` and `/cover_letter.docx` return editable DOCX files. Full test suite: 146 passed.
