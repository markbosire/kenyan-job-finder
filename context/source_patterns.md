# Source nature patterns & application-method flowchart

Source registry: `source_patterns.py`; classifier: `app/application_method.py`;
resolver: `app/direct_links.py`; validation: `posting_validation.py`;
provider lookups: `provider_lookups.py`, `myjobmag_client.py`.

## Flowchart

1. **Platform aggregator apply** (e.g. BrighterMonday login/apply on the board,
   MyJobMag direct apply, Fuzu onboarding, LinkedIn Easy Apply/onsite control,
   ATS direct readable form) -> **Online form**, and the posting link is that
   real listing/apply page.
2. **Aggregator external link** (CorporateStaffing, Jobwebkenya, Work.ke,
   WorkAfro, HumanitaireJobs, KenyaMoja, ngos.ke, Jobiglo/MyJobMag outbound,
   LinkedIn offsite) -> follow the resolved external target and inspect its
   readable HTML:
   - readable form -> **Online form**
   - explicit employer email instruction / mailto -> **Email CV**
   - JS-only shell, blocked, hidden destination, unreachable -> **Not specified**
3. **Aggregator listing instructing email application** -> explicit email/mixed
   instructions on the wrapper page or description are preserved even when an
   external widget/link exists; wrapper decoy forms are discarded.
4. **Provider/GoogleJobs index** -> resolve a real posting URL via
   cross-source match, handled provider lookup, description apply URL or fuzzy
   match before classifying. Never show a synthesized Google search URL as
   **Go to posting**. Unresolved rows show **Posting link unavailable**.

## Source matrix

| Source | Pattern | Nature / handling |
|---|---|---|
| BrighterMonday | platform_aggregator | In-site login/apply is Online form; email instructions override |
| MyJobMag | mixed_aggregator | Direct pages + external `/apply-now/<id>` hops |
| Jobiglo | mixed_aggregator | In-site quick-apply + external `Apply now` links |
| Jobwebkenya | external_aggregator | Wrapper with decoy forms; classify resolved target |
| CorporateStaffing | external_aggregator | Wrapper points to employer/ATS (e.g. CSOD) |
| Work.ke | external_aggregator | Wrapper to careers-page/Greenhouse etc. |
| WorkAfro | external_aggregator | Wrapper to Greenhouse/Ashby |
| HumanitaireJobs / KenyaMoja / ngos.ke | external_aggregator | Wrapper to ReliefWeb/ATS targets |
| Fuzu | platform_or_external | In-site apply or external_typeform/ADP target |
| LinkedIn (`JobSpy/Linkedin`) | linkedin | Onsite marker -> Online form; offsite -> check exposed target else Unknown |
| Ashby, Greenhouse, Taleo, CSOD, Workday, Zoho, BambooHR, ADP, ApplicantPro, ... | ats_platform | Readable page only; JS-only shell -> Unknown |
| GoogleJobs | google_index | Synthesized search URL; resolve real posting first |
| Direct employer pages (e.g. The Tech Hut) | direct_posting | Readable page evidence only |

## JS-only / unreadable rule

A page with `<150` chars of visible server HTML and only an executable script
shell (`#app`, `#root`, `#__next`, Next/Nuxt state, `Loading...`, script-only
body) is JS-only. Its DOM/shell evidence is ignored; JSON-LD apply URLs remain
candidates to follow to a readable target, but no method is inferred from the
shell itself. If the final target remains JS-only/blocked/unreadable ->
**Not specified**. Empty/blocked/expired pages contribute no form evidence.

## Posting validation & statuses

`posting_validation.py` checks fetched candidate pages for HTTP status,
challenge shells, `Job not found`/removed text, expired text and JSON-LD
`validThrough` in the past, plus title/company match with alias/containment
tolerance. Resolver statuses:

- `resolved` — real direct posting URL cached and verified active
- `direct` — stored URL is already a non-search posting/source URL
- `login_required`, `blocked`, `unresolved`, `error`
- `expired` — real posting found but expired/unavailable; UI shows **Posting expired**
- `removed` — 404/410/missing/mismatched posting; UI shows **Posting removed**

Expired/removed rows hide **Go to posting**, clear `direct_url`, show a card
tag, and method detection leaves them **Not specified** (expiry/removal note)
instead of labelling dead postings. Followed external targets and cross-host
redirects are validated too (e.g. Taleo `unavailablerequisition.ftl` pages,
404/410 targets), so broken aggregator hops do not stay `resolved`.

## GoogleJobs provider resolution

Handled lookups (throttled, with a 7-day cooldown tracked in
`jobs.direct_url_search_checked_at`; `--force-links` resets):

- `via MyJobMag` -> `myjobmag_client.find_myjobmag_job`, then follow
  `/apply-now/<id>` redirect to employer/ATS.
- `via LinkedIn` -> public guest jobs search + page validation.
- `via Jobgether` -> `https://jobgether.com/astroapi/ai/jobs.json` live API
  (offer pages are Cloudflare-403 to bots, so live API record verifies).
- Cross-source exact/fuzzy validation and description apply URLs always run
  when the cooldown is due.

Unhandled/blocked providers (BeBee, Expertini, Great Kenya Jobs, Jobfern,
WhatJobs, Opportunihub, KaziPilot, Cazini, Scrums, etc.) stay unresolved (or
expired/removed when verified); we do not write bespoke crawlers for every
Google provider.
