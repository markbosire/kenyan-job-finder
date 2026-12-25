"""Derive filterable job level and job type from a job title/description.

The scraper only stores the raw title/description, so the web UI derives two
extra facets at read time:

- ``job_level``: one of the canonical profile job-level options.
- ``job_type``: broad role family (Backend, Frontend, DevOps / Cloud, ...).

Rules are title-first (job boards put the role family and seniority in the
title) with a conservative description fallback for levels. The functions are
pure and deterministic so the API and tests stay in sync.
"""

from __future__ import annotations

import html as html_lib
import re
import unicodedata

from .profile import JOB_LEVEL_OPTIONS

JOB_TYPE_OPTIONS = [
    "Backend",
    "Frontend",
    "Full Stack",
    "Mobile",
    "DevOps / Cloud",
    "Data",
    "AI / ML",
    "QA / Testing",
    "Security",
    "IT Support",
    "Design / UX",
    "Product / Project",
    "Software Engineering",
    "Other",
]

# Order matters: more specific/leadership titles win over generic words.
_LEVEL_RULES = [
    ("Internship", r"\b(?:intern|interns|internship|internships|attachment)\b"),
    (
        "Director / Executive",
        r"\b(?:director|vp|svp|evp|vice president|chief|cto|ceo|coo|cio|"
        r"head of (?:engineering|technology|software|product)|executive)\b",
    ),
    (
        "Manager",
        r"\b(?:manager|engineering manager|delivery manager|people manager)\b",
    ),
    (
        "Lead / Principal",
        r"\b(?:lead|principal|staff|tech lead|technical lead|team lead|architect)\b",
    ),
    ("Senior", r"(?:\bsenior\b|\bsr\b\.?)"),
    ("Junior", r"(?:\bjunior\b|\bjr\b\.?)"),
    (
        "Entry level",
        r"\b(?:entry level|entry|graduate|trainee|traineeship|associate)\b",
    ),
    ("Mid level", r"\b(?:mid level|midlevel|mid|intermediate)\b"),
]

# Fallback level clues from description (only checked when title has no cue).
_DESCRIPTION_LEVEL_RULES = [
    ("Internship", r"\b(?:internship|intern)\b"),
    (
        "Director / Executive",
        r"\b(?:director|vice president|vp of|head of engineering)\b",
    ),
    ("Manager", r"\b(?:engineering manager|people manager)\b"),
    ("Lead / Principal", r"\b(?:principal engineer|tech lead|technical lead)\b"),
    ("Senior", r"\b(?:senior engineer|senior developer|senior software)\b"),
    ("Junior", r"\b(?:junior engineer|junior developer|junior software)\b"),
    ("Entry level", r"\b(?:entry level|graduate program|graduate role)\b"),
]

# Explicitly non-technical "developer" sales/marketing titles.
_NON_TECH_ROLE = re.compile(
    r"\b(?:trade|market|sales|business|marketing|channel|territory) developer\b"
)

# Ordered title patterns: first match wins.
_TYPE_RULES = [
    ("Full Stack", r"\bfull[\s-]*stack\b"),
    (
        "Mobile",
        r"\b(?:mobile|ios|android|flutter|react native|kotlin|swift)\b",
    ),
    (
        "AI / ML",
        r"\b(?:machine learning|ml engineer|ml developer|ml specialist|"
        r"artificial intelligence|ai engineer|ai developer|ai specialist|"
        r"ai ml|llm|genai|deep learning|nlp|computer vision)\b",
    ),
    (
        "Data",
        r"\b(?:data engineer|data scientist|data science|data analyst|"
        r"data analytics|database|business intelligence|power bi|bi developer|"
        r"data architect|data platform|analytics engineer|dbt|data engineering)\b",
    ),
    (
        "QA / Testing",
        r"\b(?:qa|quality assurance|software testing|test automation|"
        r"tester|sdet|development engineer in test|testing engineer|"
        r"automation engineer)\b",
    ),
    (
        "Security",
        r"\b(?:security|cyber|cybersecurity|penetration|infosec|soc analyst)\b",
    ),
    (
        "Design / UX",
        r"\b(?:ui ux|ui/ux|user experience|user interface|product designer|"
        r"ui designer|ux designer|graphic designer|figma)\b",
    ),
    (
        "Product / Project",
        r"\b(?:product manager|project manager|program manager|scrum|"
        r"product owner|business analyst|project coordinator)\b",
    ),
    (
        "IT Support",
        r"\b(?:it support|information technology|technical support|support agent|support engineer|"
        r"helpdesk|help desk|service desk|sysadmin|system administrator|"
        r"network administrator|ict|it officer)\b",
    ),
    (
        "DevOps / Cloud",
        r"\b(?:devops|dev ops|site reliability|sre|cloud|kubernetes|k8s|"
        r"openshift|openstack|platform engineer|platform engineering|"
        r"infrastructure|gitops|systems? engineer|system software|ubuntu|"
        r"linux|containers?|virtuali[sz]ation|observability|juju|maas)\b",
    ),
    (
        "Frontend",
        r"\b(?:frontend|front end|react|vue|angular|web developer|"
        r"web app developer|web engineer|javascript|typescript|ui developer)\b",
    ),
    (
        "Backend",
        r"\b(?:backend|back end|api developer|python developer|"
        r"python engineer|java developer|java engineer|golang|go developer|"
        r"go engineer|dotnet|net developer|node|nodejs|php|ruby|laravel|"
        r"django|flask|spring|scala|elixir|rust|graphql|c#)\b",
    ),
    (
        "Software Engineering",
        r"\b(?:software|developer|developers|programmer|architect|engineer|"
        r"engineering|technologist|abap|servicenow|d365|odoo)\b",
    ),
]

_LEVEL_PATTERNS = [(name, re.compile(pat)) for name, pat in _LEVEL_RULES]
_DESC_LEVEL_PATTERNS = [
    (name, re.compile(pat)) for name, pat in _DESCRIPTION_LEVEL_RULES
]
_TYPE_PATTERNS = [(name, re.compile(pat)) for name, pat in _TYPE_RULES]

assert {name for name, _ in _LEVEL_RULES} == set(JOB_LEVEL_OPTIONS)


def normalize_text(value):
    """Lowercase, strip accents/punctuation, collapse whitespace."""
    text = html_lib.unescape(str(value or "")).lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9+#./]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def job_level_for(title, description=""):
    """Return the canonical job level for a role."""
    title_norm = normalize_text(title)
    if title_norm:
        for name, pat in _LEVEL_PATTERNS:
            if pat.search(title_norm):
                return name
    desc_norm = normalize_text(description)[:600]
    if desc_norm:
        for name, pat in _DESC_LEVEL_PATTERNS:
            if pat.search(desc_norm):
                return name
    return "Mid level"


def job_type_for(title, description=""):
    """Return the broad job type/category for a role."""
    title_norm = normalize_text(title)
    if _NON_TECH_ROLE.search(title_norm):
        return "Other"
    if title_norm:
        for name, pat in _TYPE_PATTERNS:
            if pat.search(title_norm):
                return name
    # A very light description fallback only for non-generic titles: if the
    # title says nothing useful (e.g. "Application Developer"), look for a
    # strong stack signal in the description.
    desc_norm = normalize_text(description)[:800]
    if desc_norm:
        for name, pat in _TYPE_PATTERNS:
            if pat.search(desc_norm):
                return name
    return "Other"


def classify_job(job):
    """Return ``(job_level, job_type)`` for a job dict/row-like mapping."""
    if job is None:
        return "Mid level", "Other"
    get = job.get if hasattr(job, "get") else lambda key, default="": job[key]
    title = get("title", "")
    description = get("description", "")
    return job_level_for(title, description), job_type_for(title, description)
