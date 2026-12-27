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
        "Entry level",
        r"\b(?:trainee|traineeship|graduate)\b",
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
        r"\b(?:entry level|entry|associate)\b",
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
# Policy / research / development profile taxonomy
# ---------------------------------------------------------------------------

POLICY_JOB_TYPE_OPTIONS = [
    "Research & Policy",
    "Politics & Elections",
    "Programme Management",
    "International Relations",
    "Monitoring & Evaluation",
    "ESG & Sustainability",
    "Climate & Environment",
    "Communications & Advocacy",
    "Marketing & Social Media",
    "Governance & Compliance",
    "Security & Intelligence",
    "Humanitarian & Refugee",
    "Gender & Inclusion",
    "Development & Trade",
    "Sales & Business Development",
    "Customer Service & Success",
    "Administrative & Office Support",
    "Records & Information Management",
    "HR, Procurement & Logistics",
    "Operations & Admin",
    "Other",
]

_POLICY_TYPE_RULES = [
    (
        "Monitoring & Evaluation",
        r"(?:\bmonitoring\s+(?:and\s+)?evaluation\b|\bm\s+e\b|"
        r"\bmonitoring\s+evaluation\s+(?:and\s+)?(?:learning|accountability)\b|"
        r"\bmonitoring\s+evaluation\s+accountability\s+and\s+learning\b)",
    ),
    (
        "Politics & Elections",
        r"(?:\bpolitical\s+party\b|\bparty\s+secretariat\b|"
        r"\bcampaigns?\s+(?:assistant|strategist|manager|coordinator|organizer|director)\b|"
        r"\belectoral\b|\belection\s+(?:observer|monitor|officer|official|commission)\b|"
        r"\bvoter\s+education\b|\bcivic\s+education\b|\bconstituency\b|"
        r"\bparliamentary\s+liaison\b|\bmember\s+of\s+parliament\b|"
        r"\bhansard\b|\blobbyist\b|\blobbying\b|\bspeechwriter\b)",
    ),
    (
        "Programme Management",
        r"(?:\b(?:programmes?|programs?|projects?)\s+"
        r"(?:management|manager|officer|assistant|associate|coordinator|intern|"
        r"administrator|lead|director|policy)\b|"
        r"\bgrants?\s+(?:officer|manager|coordinator)\b|"
        r"\bproposal\s+writer\b|\bproject\s+coordinator\b)",
    ),
    (
        "International Relations",
        r"(?:\binternational\s+relations\b|\binternational\s+affairs\b|"
        r"\bforeign\s+policy\b|\bgeopolitical\b|\bglobal\s+affairs\b|"
        r"\binternational\s+cooperation\b|\bbilateral\b|\bmultilateral\b|"
        r"\bpublic\s+diplomacy\b|\bcultural\s+diplomacy\b|\bdiplomacy\b|"
        r"\bforeign\s+service\b|\bdiplomat\w*\b|\bconsular\b|\bconsul\b|"
        r"\bimmigration\b|\bvisa\b|\bprotocol\b|\bliaison\b|"
        r"\bexternal\s+relations\b|\bgovernment\s+relations\b|"
        r"\bpublic\s+participation\b|\bpolitical\s+affairs\b|"
        r"\bpolitical\s+and\s+economic\b|\bglobal\s+mobility\b|"
        r"\bembassy\b|\bdelegation\b|\btreaty\b|\bmediation\b)",
    ),
    (
        "Marketing & Social Media",
        r"(?:\bmarketing\b|\bmarket\s+research\b|\bsocial\s+media\b|"
        r"\bbrand\s+ambassador\b|\bdigital\s+marketing\b|\bpublicity\b|\bseo\b)",
    ),
    (
        "Research & Policy",
        r"(?:\bresearch\b|\bpolicy\b|\bpolicies\b|\blegislat\w*\b|"
        r"\bparliament\w*\b|\bthink\s+tank\b|\bplanning\b|"
        r"\beconomist\b|\bpolitical\s+risk\b|\bcountry\s+risk\b)",
    ),
    (
        "Gender & Inclusion",
        r"(?:\bgender\b|\byouth\b|\binclusion\b|\bgbv\b|"
        r"\bgender.?based\b|\bsafeguarding\b|\bchild\s+protection\b|"
        r"\bdisabilit\w*\b|\bwomen\b)",
    ),
    (
        "Humanitarian & Refugee",
        r"(?:\bhumanitarian\b|\brefugee\w*\b|\bresettlement\b|"
        r"\bmigration\b|\basylum\b|\bdisplace\w*\b|\bpeacebuild\w*\b|"
        r"\bconflict\b|\bearly\s+warning\b|\bhuman\s+rights\b|"
        r"\bcaseworker\b)",
    ),
    (
        "ESG & Sustainability",
        r"(?:\besg\b|\bsustainab\w*\b|\bcorporate\s+social\s+responsibility\b|"
        r"\bcsr\b|\bsdg\b|\bsdgs\b|\bsocial\s+impact\b|"
        r"\bgreen\s+finance\b|\bsafeguards?\b)",
    ),
    (
        "Climate & Environment",
        r"(?:\bclimate\b|\benvironment\w*\b|\benergy\b|"
        r"\bfood\s+security\b|\bnatural\s+resource\w*\b|"
        r"\bconservation\b|\bgreenhouse\b|\brenewable\w*\b)",
    ),
    (
        "Communications & Advocacy",
        r"(?:\bcommunicat\w*\b|\badvocacy\b|\bcampaign\w*\b|"
        r"\bcommunity\s+engagement\b|\bmedia\b|\bpublic\s+relations\b|"
        r"\bpr\b|\bcontent\s+writer\b|\breport\s+writer\b|"
        r"\bpublic\s+affairs\b|\bstakeholder\s+engagement\b|"
        r"\bsocial\s+media\b|\bpress\s+(?:officer|secretary)\b|"
        r"\bcorrespondent\b|\bjournalist\b|\breporter\b|\beditor\b)",
    ),
    (
        "Security & Intelligence",
        r"(?:\bsecurity\b|\bintelligence\b|\bthreat\b|\bespionage\b|"
        r"\bcounter.?terror\w*\b|\bcyber\s*security\b)",
    ),
    (
        "Governance & Compliance",
        r"(?:\bgovernance\b|\bcompliance\b|\bregulatory\b|"
        r"\bregulatory\s+affairs\b|\bdue\s+diligence\b|\bkyc\b|"
        r"\banti.?money\b|\bmoney\s+laundering\b|\baml\b|"
        r"\bdata\s+protection\b|\brisk\b|\baudit\w*\b|\bethics\b|"
        r"\bintegrity\b)",
    ),
    (
        "Sales & Business Development",
        r"(?:\bsales\b|\btelesales\b|\baccount\s+executive\b|"
        r"\bbusiness\s+development\b)",
    ),
    (
        "Customer Service & Success",
        r"(?:\bcustomer\s+service\b|\bcustomer\s+success\b|"
        r"\bcustomer\s+support\b|\bclient\s+service\b|"
        r"\bcustomer\s+care\b|\bcall\s+center\b|\bcontact\s+center\b)",
    ),
    (
        "Records & Information Management",
        r"(?:\brecords?\s+(?:management\s+officer|officer|assistant|clerk)\b|"
        r"\bregistry\s+(?:clerk|assistant)\b|\bfiling\s+clerk\b|"
        r"\bfile\s+management\s+assistant\b|\barchives?\s+assistant\b|"
        r"\barchivist(?:\s+trainee)?\b|\bdocument\s+controller\b|"
        r"\bdocumentation\s+(?:officer|assistant)\b|"
        r"\binformation\s+management\s+assistant\b|"
        r"\bdata\s+entry\s+clerk\b|\bdata\s+management\s+assistant\b|"
        r"\bdatabase\s+administrator\s+assistant\b|"
        r"\bpersonnel\s+records\s+clerk\b)",
    ),
    (
        "Administrative & Office Support",
        r"(?:\badministrative\s+(?:assistant|officer|support|manager|coordinator)\b|"
        r"\badministration\s+(?:assistant|officer|manager)\b|"
        r"\boffice\s+(?:administrator|assistant|manager(?:\s+trainee)?|clerk|coordinator|support)\b|"
        r"\bfront\s+office(?:\s+administrator)?\b|\breceptionist\b|"
        r"\bsecretar(?:y|ies)\b|\bminute\s+secretary\b|"
        r"\bpersonal\s+assistant\b|\bvirtual\s+assistant\b|"
        r"\bclerical\s+officer\b|\bgeneral\s+clerk\b|"
        r"\bboard\s+secretariat(?:\s+assistant)?\b|\bcommittee\s+secretary\b|"
        r"\bscheduling\s+coordinator\b|\btravel\s+coordinator\b|"
        r"\badmissions?\s+officer\b|"
        r"\b(?:correspondence|mailroom|dispatch)\s+clerk\b)",
    ),
    (
        "HR, Procurement & Logistics",
        r"(?:\bhuman\s+resources?\s+assistant\b|\bhr\s+assistant\b|"
        r"\bprocurement\s+assistant\b|\blogs?istics?\s+assistant\b)",
    ),
    (
        "Operations & Admin",
        r"(?:\badministrat\w*\b|\boffice\b|\brecords?\b|"
        r"\bdocumentation\b|\bexecutive\s+assistant\b|"
        r"\bprogramme\s+administrator\b|\bknowledge\s+management\b|"
        r"\blearning\s+and\s+development\b|\blearning\s+and\s+knowledge\b|"
        r"\bevents?\b|\bconference\b|\bmembership\b|\boperations\b)",
    ),
    (
        "Development & Trade",
        r"(?:\bdevelopment\b|\btrade\b|\beconomic\w*\b|"
        r"\binvestment\b|\bsme\b|\bprivate\s+sector\b|"
        r"\bregional\s+integration\b|\benterprise\b)",
    ),
]

_POLICY_TYPE_PATTERNS = [
    (name, re.compile(pattern)) for name, pattern in _POLICY_TYPE_RULES
]

_TECH_PROFILE_SIGNALS = re.compile(
    r"(?:software|developer|devops|cloud|full\s+stack|frontend|backend|"
    r"mobile|android|ios|data\s+(?:engineer|scientist|analyst)|"
    r"machine\s+learning|\bai\b|cyber|qa\b|testing|it\s+support|"
    r"network|database|platform\s+engineer|salesforce|odoo|sap\b|ui\s*ux|"
    r"designer|engineer)"
)
_POLICY_PROFILE_SIGNALS = re.compile(
    r"(?:research|policy|policies|programme|program|monitoring|evaluation|"
    r"esg|sustainab|advocacy|governance|compliance|regulat|gender|youth|"
    r"inclusion|humanitarian|refugee|migration|diplomat|foreign\s+service|"
    r"climate|environment|energy|development|trade|economic|community|"
    r"communications|public\s+affairs|stakeholder|records|documentation|"
    r"administrat|knowledge\s+management|safeguard|caseworker|"
    r"office|reception|secretar|clerical|registry|filing|archiv|"
    r"procurement|logistics|human\s+resources|scheduling|admissions|customer\s+care)"
)


def profile_job_type_taxonomy(profile):
    """Pick 'policy' or 'tech' role-family taxonomy for a user profile."""
    if not profile:
        return "tech"
    desired = profile.get("desired_jobs") or []
    text = normalize_text(" ".join(str(x) for x in desired))
    tech_hits = len(_TECH_PROFILE_SIGNALS.findall(text))
    policy_hits = len(_POLICY_PROFILE_SIGNALS.findall(text))
    if policy_hits > tech_hits:
        return "policy"
    return "tech"


def job_type_for_policy(title, description=""):
    """Policy/research/development role family for non-tech profiles."""
    title_norm = normalize_text(title)
    if title_norm:
        for name, pat in _POLICY_TYPE_PATTERNS:
            if pat.search(title_norm):
                return name
        return "Other"
    desc_norm = normalize_text(description)[:800]
    if desc_norm:
        for name, pat in _POLICY_TYPE_PATTERNS:
            if pat.search(desc_norm):
                return name
    return "Other"


def classify_job_for_profile(job, profile=None):
    """Return (job_level, job_type) using the profile's chosen taxonomy."""
    if job is None:
        job = {}
    get = job.get if hasattr(job, "get") else lambda key, default="": job[key]
    title = get("title", "")
    description = get("description", "")
    level = job_level_for(title, description)
    if profile_job_type_taxonomy(profile) == "policy":
        return level, job_type_for_policy(title, description)
    return level, job_type_for(title, description)
