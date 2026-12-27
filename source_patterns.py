"""Source/aggregator nature patterns used by link resolution + classification.

Study of the sources in this project:

- platform_aggregator: the listing page itself hosts the in-site application
  flow (e.g. BrighterMonday's Log In and Apply). If readable HTML shows that
  platform apply control/form, method is Online form and the listing link is
  the usable posting link. Employer email instructions in the description take
  precedence when explicit.
- external_aggregator: the wrapper only points out to an employer/ATS page
  (CorporateStaffing, Jobwebkenya, Work.ke, ...); classify from the resolved
  external target page, not from the wrapper's widget/button text. If the
  external target is JS-only/blocked/unavailable -> Unknown.
- mixed_aggregator: board can host quick-apply and/or external links (Jobiglo,
  MyJobMag); external resolved target drives classification, otherwise the
  readable page's platform apply/email instructions are used.
- platform_or_external: Fuzu-style boards with external_url for some listings
  and in-site onboarding for others.
- ats_platform: direct applicant-tracking/application hosts (Ashby, Greenhouse,
  Taleo, CSOD, Workday, Zoho, BambooHR, ApplicantPro, ...). Classify from
  readable HTML only; JS-only shells -> Unknown.
- direct_posting: an employer/company or direct job page; readable HTML check
  for email/form, JS-only -> Unknown.
- linkedin: Easy Apply/onsite marker -> Online form (link is the LinkedIn job
  page); offsite marker -> check any exposed external link; if the destination
  is hidden/JS-only/unreachable -> Unknown.
- google_index: GoogleJobs stores search URLs/hints; resolve to a real posting
  on a handled aggregator or direct/ATS page first, then apply that pattern.
  If no real link is resolved, classify from explicit description instructions
  only (otherwise Unknown).
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

PLATFORM_AGGREGATOR = "platform_aggregator"
EXTERNAL_AGGREGATOR = "external_aggregator"
MIXED_AGGREGATOR = "mixed_aggregator"
PLATFORM_OR_EXTERNAL = "platform_or_external"
ATS_PLATFORM = "ats_platform"
DIRECT_POSTING = "direct_posting"
LINKEDIN = "linkedin"
GOOGLE_INDEX = "google_index"

SOURCE_PATTERNS = {
    "BrighterMonday": PLATFORM_AGGREGATOR,
    "Jobwebkenya": EXTERNAL_AGGREGATOR,
    "JobWebKenya": EXTERNAL_AGGREGATOR,
    "CorporateStaffing": EXTERNAL_AGGREGATOR,
    "Work.ke": EXTERNAL_AGGREGATOR,
    "Workke": EXTERNAL_AGGREGATOR,
    "WorkAfro": EXTERNAL_AGGREGATOR,
    "Fuzu": PLATFORM_OR_EXTERNAL,
    "Jobiglo": MIXED_AGGREGATOR,
    "MyJobMag": MIXED_AGGREGATOR,
    "HumanitaireJobs": EXTERNAL_AGGREGATOR,
    "KenyaMoja": EXTERNAL_AGGREGATOR,
    "ngos.ke": EXTERNAL_AGGREGATOR,
    "JobSpy/Linkedin": LINKEDIN,
    "LinkedIn": LINKEDIN,
    "Ashby/M-KOPA": ATS_PLATFORM,
    "Ashby": ATS_PLATFORM,
    "Greenhouse": ATS_PLATFORM,
    "GoogleJobs": GOOGLE_INDEX,
    "The Tech Hut": DIRECT_POSTING,
    # Unofficial UN / global aggregators (wrapper pages link out to official postings)
    "UNjobs": EXTERNAL_AGGREGATOR,
    "UNJobnet": EXTERNAL_AGGREGATOR,
    "UNVacancies": EXTERNAL_AGGREGATOR,
    "UNTalent": EXTERNAL_AGGREGATOR,
    "Impactpool": EXTERNAL_AGGREGATOR,
}

HOST_PATTERNS = [
    (("brightermonday.co.ke",), PLATFORM_AGGREGATOR),
    (("jobwebkenya.com",), EXTERNAL_AGGREGATOR),
    (("corporatestaffing.co.ke",), EXTERNAL_AGGREGATOR),
    (("work.ke",), EXTERNAL_AGGREGATOR),
    (("workafro.com",), EXTERNAL_AGGREGATOR),
    (("fuzu.com",), PLATFORM_OR_EXTERNAL),
    (("jobiglo.com",), MIXED_AGGREGATOR),
    (("myjobmag.co.ke",), MIXED_AGGREGATOR),
    (("humanitairejobs.org",), EXTERNAL_AGGREGATOR),
    (("kenyamoja.com",), EXTERNAL_AGGREGATOR),
    (("ngos.ke",), EXTERNAL_AGGREGATOR),
    (("linkedin.com",), LINKEDIN),
    ((
        "ashbyhq.com", "greenhouse.io", "lever.co", "workable.com",
        "myworkdayjobs.com", "workday.com", "taleo.net", "csod.com",
        "zohorecruit.com", "zohorecruit.in", "zohorecruit.eu",
        "bamboohr.com", "applicantpro.com", "adp.com", "oraclecloud.com",
        "pinpointhq.com", "typeform.com", "applytojob.com",
        "careers-page.com", "jobvite.com", "recruitee.com",
        "smartrecruiters.com", "breezy.hr", "teamtailor.com",
    ), ATS_PLATFORM),
    (("google.com",), GOOGLE_INDEX),
    (("unjobs.org", "unjobnet.org", "unvacancies.org", "untalent.org",
      "impactpool.org"), EXTERNAL_AGGREGATOR),
]

# Provider names shown in GoogleJobs location hints that correspond to sources
# this app already handles. Other providers are intentionally left unresolved
# rather than writing a bespoke crawler for every web site.
PROVIDER_SOURCE_MAP = {
    "myjobmag": "MyJobMag",
    "linkedin": "JobSpy/Linkedin",
    "brightermonday": "BrighterMonday",
    "jobwebkenya": "Jobwebkenya",
    "corporatestaffing": "CorporateStaffing",
    "work.ke": "Work.ke",
    "workke": "Work.ke",
    "workafro": "WorkAfro",
    "fuzu": "Fuzu",
    "jobiglo": "Jobiglo",
    "kenyamoja": "KenyaMoja",
    "ngos.ke": "NgosKe",
    "ashby": "Ashby/M-KOPA",
    "jobgether": "Jobgether",
}


def _host_from(value):
    if not value:
        return ""
    raw = str(value).strip()
    if "://" not in raw:
        raw = "https://" + raw
    try:
        return (urlparse(raw).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _host_matches(host, suffix):
    return host == suffix or host.endswith("." + suffix)


def host_kind(url_or_host):
    host = _host_from(url_or_host)
    if not host:
        return ""
    for suffixes, kind in HOST_PATTERNS:
        if any(_host_matches(host, suffix) for suffix in suffixes):
            return kind
    return ""


def source_kind(source):
    return SOURCE_PATTERNS.get(str(source or "").strip(), DIRECT_POSTING)


def pattern_kind(source, source_url="", target_url=""):
    """Resolve the effective source kind, preferring an external target host."""
    if target_url:
        target_host = _host_from(target_url)
        source_host = _host_from(source_url)
        if target_host and target_host != source_host:
            target_kind = host_kind(target_url)
            if target_kind:
                return target_kind
    if source_url:
        src_host_kind = host_kind(source_url)
        if src_host_kind:
            return src_host_kind
    return source_kind(source)


def handled_provider_source(provider):
    key = re.sub(r"[^a-z0-9.]+", " ", str(provider or "").lower()).strip()
    key = key.replace(" ", "")
    if not key:
        return ""
    return PROVIDER_SOURCE_MAP.get(key, "")
