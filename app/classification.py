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

# ---------------------------------------------------------------------------
# Lightweight application-method classifier (no network/model call)
# ---------------------------------------------------------------------------
# Most postings apply through an online form/ATS; only classify "email" when
# the description explicitly instructs sending a CV/application by email.
APPLICATION_METHOD_EMAIL = "email"
APPLICATION_METHOD_FORM = "form"
APPLICATION_METHOD_LABELS = {
    APPLICATION_METHOD_EMAIL: "Email CV",
    APPLICATION_METHOD_FORM: "Online form",
}

_EMAIL_ADDRESS_RE = re.compile(
    r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", re.I
)
_EMAIL_NEGATIVE_CONTEXT_RE = re.compile(
    r"reasonable\s+accommodation|accommodation|privacy|fraud|scam|impersonat|"
    r"support|equal\s+employment|reasonable\s+adjustment|contact\s+us|"
    r"questions|comments|data\s+protection|jobgether",
    re.I,
)
_EMAIL_CONTEXT_RE = re.compile(
    r"\b(?:apply|application|applications|send|submit|emailing|email|cv|"
    r"resume|cover\s*letter|subject\s+line|quoting|recruit(?:er|ment)?|"
    r"careers?|hiring|jobs)\b",
    re.I,
)
_EMAIL_DIRECT_ADDRESS_RE = re.compile(
    r"\b(?:send|email|mail|submit|forward)\b[^.\n]{0,100}"
    r"\b(?:application(?:\s+letter)?|cv|resume|cover\s*letter)\b"
    r"[^.\n]{0,100}\b(?:to|at)\s+[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}",
    re.I,
)
_EMAIL_STRONG_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"\b(?:email|mail)\s+(?:your\s+|ur\s+)?"
        r"(?:application(?:\s+letter)?|cv|resume|cover\s*letter)\b",
        r"\bapply\s+(?:via|by|through|using)\s+e-?mail\b",
        r"\b(?:send|submit|email|mail|forward)\s+(?:your\s+|ur\s+)?(?:updated\s+)?"
        r"(?:application(?:\s+letter)?|cv|resume|cover\s*letter)\b"
        r"[^.\n]{0,160}\b(?:subject\s+line|quoting|quote\s+the\s+job\s+title|"
        r"to\s+the\s+recruiter)\b",
        r"\b(?:send|submit|email|mail|forward)\s+(?:your\s+|ur\s+)?(?:updated\s+)?"
        r"(?:application(?:\s+letter)?|cv|resume|cover\s*letter)\b"
        r"[^.\n]{0,100}\bto\s+(?:the\s+)?(?:company|recruiter|hiring(?:\s+manager)?|employer)\b",
        r"\b(?:applications?|cvs?|resumes?)\s+(?:should\s+be\s+)?"
        r"(?:sent|emailed|submitted)\s+(?:to|at)\s+[a-z0-9._%+\-]+@",
    )
]
_FORM_STRONG_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"\b(?:contact|application|registration|online|google)\s+form\b",
        r"\b(?:using|via|through|in|below)\s+(?:the\s+)?(?:online\s+)?"
        r"(?:application\s+)?form\b",
        r"\bform\s+below\b",
        r"\b(?:fill|complete)\s+(?:in|out)?\s*(?:the\s+|an?\s+)?"
        r"(?:online\s+)?application\s+form\b",
        r"\bofficial\s+contact\b",
        r"\b(?:careers?|job|application)\s+(?:page|portal|site|website|listing)\b",
        r"\b(?:online|hiring|application)\s+portal\b",
        r"\bapply\s+(?:via|through|using|on)\b[^.\n]{0,80}\b"
        r"(?:ashby|greenhouse|lever|workday|platform|link|website|portal|"
        r"careers?\s+(?:page|site|portal|listing)|official\s+(?:site|page|route))\b",
        r"\b(?:send|submit)\s+(?:your\s+)?application\s+(?:via|through|using)\b"
        r"[^.\n]{0,60}\b(?:ashby|greenhouse|lever|workday|platform|link|portal|form)\b",
        r"\bapply\s+(?:via|through)\s+the\s+(?:platform|link|portal|website)\b",
        r"\bapply\s+online\b",
        r"\bclick\s+(?:here\s+)?to\s+apply\b",
        r"\bsubmit\s+(?:an?\s+)?application\s+(?:via|through|using)\b",
        r"\bthrough\s+our\s+system\b",
        r"\bapply\s+through\b[^.\n]{0,90}\b(?:official|careers?\s+(?:page|site|portal|listing)|website|portal)\b",
    )
]
_SUBJECT_LINE_RE = re.compile(r"\bsubject\s+line\b", re.I)
_CV_RE = re.compile(r"\b(?:cv|resume|application(?:\s+letter)?|cover\s*letter)\b", re.I)
_SEND_RE = re.compile(r"\b(?:send|email|mail|submit|forward|quoting|quote)\b", re.I)


def _description_text(description):
    text = html_lib.unescape(str(description or "")).lower()
    text = text.replace("\u2019", "'").replace("\u2013", "-").replace("\u2014", "-")
    return re.sub(r"\s+", " ", text).strip()


def application_method_for(title="", description=""):
    """Classify a posting as ``email`` (send CV by email) or ``form``.

    Lightweight, deterministic and offline: explicit email-application
    instructions win unless the posting explicitly routes applications via a
    form/portal/ATS. Everything else defaults to the standard online form.
    """
    text = _description_text(description)
    if not text:
        return APPLICATION_METHOD_FORM

    for pattern in _FORM_STRONG_PATTERNS:
        if pattern.search(text):
            return APPLICATION_METHOD_FORM

    if _EMAIL_DIRECT_ADDRESS_RE.search(text):
        return APPLICATION_METHOD_EMAIL

    for match in _EMAIL_ADDRESS_RE.finditer(text):
        start, end = match.span()
        ctx = text[max(0, start - 140):min(len(text), end + 140)]
        if _EMAIL_NEGATIVE_CONTEXT_RE.search(ctx):
            continue
        if _EMAIL_CONTEXT_RE.search(ctx):
            return APPLICATION_METHOD_EMAIL

    for pattern in _EMAIL_STRONG_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        ctx = text[max(0, match.start() - 100):min(len(text), match.end() + 160)]
        if _EMAIL_NEGATIVE_CONTEXT_RE.search(ctx):
            continue
        return APPLICATION_METHOD_EMAIL

    if (_SUBJECT_LINE_RE.search(text) and _CV_RE.search(text)
            and _SEND_RE.search(text)):
        return APPLICATION_METHOD_EMAIL

    return APPLICATION_METHOD_FORM


def application_method_label(method):
    return APPLICATION_METHOD_LABELS.get(
        method, APPLICATION_METHOD_LABELS[APPLICATION_METHOD_FORM]
    )
