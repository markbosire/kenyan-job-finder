"""Evidence-based application-method detection for job postings.

The detector collects independent evidence from the public posting page (and a
small number of application links reachable from it) plus the stored
description:

- ``mailto:`` controls and application email addresses in context
- JobPosting JSON-LD ``applicationContact`` / application email fields
- application forms (file upload, CV/resume fields, apply/application context)
- explicit apply/resume CTAs and links to online application destinations
- generic instruction language around applying / sending a CV / online forms

It never uses the job source name as a rule.  The decisive evidence is stored
in SQLite along with a fingerprint of the job inputs so cached results are
reused and invalidated when the description or direct posting URL changes.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .db import get_db, init_db_conn
from source_patterns import (
    EXTERNAL_AGGREGATOR,
    LINKEDIN,
    MIXED_AGGREGATOR,
    PLATFORM_AGGREGATOR,
    PLATFORM_OR_EXTERNAL,
    pattern_kind,
)
from .direct_links import (
    _host_matches,
    _hostname,
    _is_blocked_host,
    _is_login_url,
    clean_url,
    extract_direct_candidates,
    strip_tracking_params,
)

lgr = logging.getLogger()

APPLICATION_METHOD_EMAIL = "email"
APPLICATION_METHOD_FORM = "form"
APPLICATION_METHOD_MIXED = "mixed"
APPLICATION_METHOD_UNKNOWN = "unknown"
APPLICATION_METHOD_VALUES = (
    APPLICATION_METHOD_EMAIL,
    APPLICATION_METHOD_FORM,
    APPLICATION_METHOD_MIXED,
    APPLICATION_METHOD_UNKNOWN,
)
APPLICATION_METHOD_LABELS = {
    APPLICATION_METHOD_EMAIL: "Email CV",
    APPLICATION_METHOD_FORM: "Online form",
    APPLICATION_METHOD_MIXED: "Email or online",
    APPLICATION_METHOD_UNKNOWN: "Not specified",
}
APPLICATION_METHOD_OPTIONS = [
    (key, APPLICATION_METHOD_LABELS[key]) for key in APPLICATION_METHOD_VALUES
]

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

DETECTOR_VERSION = "2026-12-25.5"
STATUS_EXPIRED = "expired"
STATUS_REMOVED = "removed"
DEFAULT_TIMEOUT = 10
DEFAULT_WORKERS = 6
REFRESH_DAYS = 14
UNKNOWN_RETRY_DAYS = 2
MAX_PAGE_CHARS = 2_000_000
MAX_FETCHES_PER_JOB = 5
MAX_FOLLOW_CANDIDATES = 4

_EMAIL_RE = re.compile(
    r"(?<![\w.+-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
)
_MAILTO_RE = re.compile(r"mailto:([^\s\"'<>?&),;]+)", re.I)
_URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]{}]+", re.I)
_WHITESPACE_RE = re.compile(r"[ \t\f\v]+")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")

# Generic language-concept vocabularies (not per-source rules).
_APPLY_WORDS = {
    "apply", "applies", "applying", "applied", "application", "applications",
    "applicant", "applicants", "candidate", "candidates", "candidacy",
    "postuler", "postulez", "postulant", "postule", "candidater", "candidature",
}
_APPLY_CONTEXT_WORDS = {
    "apply", "applying", "application", "applications", "applicant",
    "applicants", "candidate", "candidates", "recruit", "recruitment",
    "recruiting", "recruiter", "hiring", "vacancy", "vacancies", "career",
    "careers", "job", "jobs", "role", "position", "opportunity",
}
_SEND_WORDS = {
    "send", "sends", "sent", "sending", "submit", "submits", "submitted",
    "submitting", "email", "emails", "emailed", "emailing", "mail", "mails",
    "mailed", "mailing", "forward", "forwards", "forwarded", "forwarding",
    "upload", "uploading", "attach", "attaching", "whatsapp",
}
_ACTION_WORDS = _SEND_WORDS | {
    "click", "clicking", "visit", "fill", "filling", "complete", "completing",
    "use", "using", "register", "registering", "create", "open", "follow",
    "go", "log", "login", "signin",
}
_DOC_WORDS = {
    "cv", "cvs", "resume", "resumes", "curriculum", "vitae", "cover",
    "letter", "letters", "portfolio", "application", "applications",
    "credentials", "biodata",
}
_EMAIL_WORDS = {
    "email", "emails", "e-mail", "e-mails", "mail", "mails", "inbox",
}
_FORM_WORDS = {
    "form", "forms", "portal", "platform", "link", "links", "button",
    "online", "website", "site", "page", "webpage", "click", "here",
    "below", "fill", "complete", "register", "registration", "account",
    "login", "signin", "careers", "career", "vacancy", "vacancies",
}
_FORM_STRONG_WORDS = {
    "form", "forms", "portal", "platform", "link", "links", "button",
    "online", "website", "site", "page", "webpage", "register",
    "registration", "account", "careers", "career",
}
_NEGATIVE_WORDS = {
    "privacy", "gdpr", "accommodation", "accommodations", "accessibility",
    "disability", "discrimination", "unsubscribe", "helpdesk", "fraud",
    "scam", "phishing", "impersonation", "impersonat", "webmaster", "abuse",
    "spam", "cookie", "cookies",
    "question", "questions", "inquiry", "inquiries", "enquiry", "enquiries",
}
_NEGATIVE_PAIRS = {
    ("data", "protection"), ("equal", "opportunity"), ("equal", "employment"),
    ("reasonable", "adjustment"), ("contact", "us"), ("general", "enquiries"),
    ("general", "inquiries"), ("privacy", "policy"), ("terms", "conditions"),
}
_ROLE_LOCAL_WORDS = {
    "career", "careers", "job", "jobs", "hr", "humanresources", "human",
    "resources", "recruit", "recruitment", "recruiting", "recruiter",
    "talent", "hiring", "apply", "application", "applications", "vacancy",
    "vacancies", "cv", "resume", "resumes", "people", "staffing",
    "personnel", "opportunities", "opportunity", "work", "employ",
    "employment", "ta", "peopleops",
}
_GENERIC_LOCAL_WORDS = {
    "info", "admin", "hello", "contact", "office", "support", "help",
    "enquiries", "inquiries", "sales", "billing", "media", "press", "privacy",
    "legal", "security",
}

_APPLY_FOLLOW = {
    "now", "here", "online", "today", "immediately", "for", "to", "via",
    "through", "using", "with", "at", "on", "below", "within", "directly",
    "this", "the", "a", "an", "our", "your", "job", "role", "position",
    "vacancy", "opportunity", "please", "kindly", "by", "before", "via",
}
_APPLY_PREV = {
    "to", "how", "please", "kindly", "can", "could", "should", "must", "may",
    "will", "and", "or", "then", "now",
}
_FORM_ACTION_PREV = {
    "click", "fill", "complete", "use", "submit", "send", "visit", "go",
    "follow", "apply", "open", "access", "register", "create",
}
_FORM_DEST_WORDS = {
    "form", "portal", "platform", "link", "button", "website", "site",
    "page", "webpage", "account", "profile", "careers", "career", "system",
    "tool", "app", "here", "below",
}
_NON_DEST_WORDS = {
    "email", "e-mail", "mail", "company", "employer", "recruiter", "hiring",
    "manager", "us", "team", "hr", "this", "that", "the", "our", "your",
    "their", "an", "a", "post", "posting", "advert", "advertisement",
    "whatsapp", "phone", "call", "text",
}

_APPLY_ANCHOR_RE = re.compile(
    r"\b(?:apply|apply\s+(?:now|here|online|today|for\s+(?:this|the)\s+"
    r"(?:job|role|position|vacancy|opportunity))|easy\s+apply|quick\s+apply|"
    r"start\s+(?:your\s+)?application|begin\s+(?:your\s+)?application|"
    r"submit\s+(?:your\s+)?application|send\s+(?:your\s+)?(?:cv|resume|application)|"
    r"email\s+(?:your\s+)?(?:cv|resume|application)|apply\s+via|apply\s+through|"
    r"apply\s+on|apply\s+at|i'?m\s+interested|postuler|postulez|candidater)\b",
    re.I,
)
_SUBJECT_LINE_RE = re.compile(r"\bsubject\s+line\b", re.I)
_NEGATIVE_PHRASE_RE = re.compile(
    r"\b(?:data\s+protection|equal\s+(?:employment\s+)?opportunity|"
    r"reasonable\s+adjustment|contact\s+us|general\s+enquiries|"
    r"general\s+inquiries)\b",
    re.I,
)
_HEADING_RE = re.compile(
    r"^(?:how\s+to\s+apply|to\s+apply|application\s+(?:process|procedure|"
    r"instructions?|method)|(?:mode|method)\s+of\s+application)"
    r"\s*[:.-]?\s*$",
    re.I,
)
_EXPIRED_RE = re.compile(
    r"(?:\bthis\s+(?:job|listing|vacancy|position)\b[^.]{0,80}\b"
    r"(?:has\s+expired|is\s+no\s+longer\s+available)\b|"
    r"\b(?:job|listing|vacancy)\b[^.]{0,80}\bhas\s+expired\b|"
    r"\bno\s+longer\s+accepts?\s+applications\b|"
    r"\bapplications?\s+(?:are|is)\s+closed\b|"
    r"\bposition\s+has\s+been\s+filled\b|\bvacancy\s+has\s+closed\b|"
    r"\bjob\s+is\s+closed\b|"
    r"\bapplications?\s+deadline\s+(?:has\s+)?expired\b|"
    r"\bdeadline\s+has\s+expired\b|"
    r"\bapplications?\s+(?:have|has)\s+closed\b)",
    re.I,
)
_NONAPPLICATION_NOTICE_RE = re.compile(
    r"\b(?:will\s+be\s+contacted|shall\s+be\s+contacted|contacted\s+only|"
    r"only\s+(?:through|via)\s+e-?mail|communications?\s+regarding|"
    r"email\s+alerts?|for\s+your\s+advert|advert\s*/?\s*promo|"
    r"to\s+be\s+featured|advertise\s+(?:with|your)|"
    r"email\s+you\s+(?:a\s+)?(?:link|instructions?))\b",
    re.I,
)
_SEND_DEST_WORDS = {
    "company", "employer", "recruiter", "recruitment", "hiring", "hr",
    "vacancies", "vacancy",
}
_DEICTIC_FORM_RE = re.compile(
    r"\b(?:apply|click|tap|link|button|form|details?|instructions?)\s+"
    r"(?:here|below)\b",
    re.I,
)
_SEARCH_HOST_PARTS = ("google.", "bing.com", "duckduckgo.com", "yahoo.com")


# ---------------------------------------------------------------------------
# Small text / URL helpers
# ---------------------------------------------------------------------------

def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_text(value):
    text = html_lib.unescape(str(value or ""))
    text = _ZERO_WIDTH_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u00a0", " ").replace("\u2019", "'")
    lines = []
    for line in text.split("\n"):
        line = _WHITESPACE_RE.sub(" ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _norm(value):
    return re.sub(r"\s+", " ", _clean_text(value).lower()).strip()


def _tokens(text):
    return re.findall(r"[a-z0-9]+(?:['-][a-z0-9]+)*", _norm(text))


def _html_fragment_text(value):
    text = str(value or "")
    if "<" in text and ">" in text and re.search(
            r"</?(?:a|p|div|br|li|ul|ol|span|strong|b|em|h\d|table|tr|td)\b",
            text, re.I):
        return _clean_text(BeautifulSoup(text, "lxml").get_text("\n"))
    return _clean_text(text)


def _extract_emails(text):
    seen = []
    for match in _EMAIL_RE.finditer(str(text or "")):
        address = match.group(0).lower().rstrip(".")
        if address and address not in seen:
            seen.append(address)
    for match in _MAILTO_RE.finditer(str(text or "")):
        address = unquote(match.group(1)).strip().lower().rstrip(".")
        if address and "@" in address and address not in seen:
            seen.append(address)
    return seen


def _extract_mailtos(text):
    out = []
    for match in _MAILTO_RE.finditer(str(text or "")):
        raw = html_lib.unescape(match.group(0))
        if raw not in out:
            out.append(raw)
    return out


def _trim_url(raw):
    url = html_lib.unescape(str(raw or "")).strip().strip("\"'<>")
    while url and url[-1] in ".,;:!?)]}'":
        url = url[:-1]
    return url


def _extract_urls(text):
    out = []
    for match in _URL_RE.finditer(html_lib.unescape(str(text or ""))):
        url = _trim_url(match.group(0))
        if url and url not in out:
            out.append(url)
    return out


def _safe_http_url(raw, base=None):
    if not raw:
        return ""
    raw = html_lib.unescape(str(raw)).strip()
    if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return ""
    candidate = clean_url(raw, base_url=base) if base else clean_url(raw)
    if not candidate:
        return ""
    if _is_blocked_host(candidate) or _is_login_url(candidate):
        return ""
    return strip_tracking_params(candidate)


def _is_search_results_url(url):
    try:
        parsed = urlparse(url or "")
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if any(part in host for part in _SEARCH_HOST_PARTS):
        return path.startswith("/search") or path.startswith("/jobs")
    return False


def _linkedin_guest_url(url):
    try:
        host = _hostname(url)
        path = (urlparse(url).path or "").lower()
    except ValueError:
        return None
    if not _host_matches(host, "linkedin.com") or "/jobs/view/" not in path:
        return None
    match = re.search(r"/jobs/view/(?:[^/]*-)?(\d+)", path)
    if not match:
        return None
    return (
        "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/"
        + match.group(1)
    )


def _fetch_target(url):
    return _linkedin_guest_url(url) or url


def _decode_cfemail(hex_value):
    """Decode Cloudflare's data-cfemail XOR-obfuscated address."""
    raw = str(hex_value or "").strip().split("#")[-1]
    if len(raw) < 4 or len(raw) % 2:
        return ""
    try:
        data = bytes.fromhex(raw)
    except ValueError:
        return ""
    if not data:
        return ""
    key = data[0]
    try:
        decoded = bytes(b ^ key for b in data[1:]).decode("utf-8")
    except (UnicodeDecodeError, ValueError):
        return ""
    decoded = decoded.strip().lower()
    if "@" not in decoded or not _EMAIL_RE.search(decoded):
        return ""
    return decoded


_EMAIL_PROTECTION_RE = re.compile(
    r"/cdn-cgi/l/email-protection(?:#([0-9a-fA-F]+))?", re.I
)


def _cfemail_from_element(el):
    data = el.get("data-cfemail")
    if data:
        address = _decode_cfemail(data)
        if address:
            return address
    for attr in ("href", "data-href"):
        href = el.get(attr) or ""
        match = _EMAIL_PROTECTION_RE.search(str(href))
        if match and match.group(1):
            address = _decode_cfemail(match.group(1))
            if address:
                return address
    return ""


def _extract_sentences(text):
    cleaned = _clean_text(text)
    if not cleaned:
        return []
    out = []
    for line in cleaned.split("\n"):
        line = re.sub(r"^[\s•·▪◦●○*-]+", "", line).strip()
        if not line:
            continue
        # Split prose into sentences while retaining bullets/headings.
        for part in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", line):
            part = part.strip()
            if part:
                out.append(part)
    return out


def _short_snippet(text, limit=220):
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(value) > limit:
        value = value[: limit - 1].rstrip() + "…"
    return value


def _has_token(tokens, words):
    return any(tok in words for tok in tokens)


def _has_send_doc(lower):
    """True for an ordered send/submit/email ... CV/application instruction."""
    if not lower:
        return False
    if re.search(
            r"\b(?:applications?|cvs?|resumes?|cover\s+letters?)\s+"
            r"(?:should|must|can|may|are\s+to|will)\s+be\s+"
            r"(?:sent|submitted|emailed|forwarded)\b",
            lower):
        return True
    return bool(re.search(
        r"\b(?:send|sends|sending|sent|submit|submits|submitting|submitted|"
        r"email|emails|emailing|emailed|mail|mails|mailing|mailed|"
        r"forward|forwards|forwarding|forwarded)\s+"
        r"(?:(?:your|ur|their|our|the|a|an|updated|detailed|recent|current|"
        r"short|brief|full|complete|job)\s+){0,4}"
        r"(?:cv|resume|resumes|curriculum\s+vitae|application"
        r"(?:\s+letter)?|applications|cover\s+letter|portfolio)\b",
        lower,
    ))


def _has_form_channel(tokens, lower, apply_intent=False):
    """True for an online application channel phrase (not stray words)."""
    if not lower:
        return False
    if re.search(
            r"\b(?:via|through|using|on|at|in)\s+"
            r"(?:(?:the|this|that|our|their|a|an|company'?s?|employer'?s?|"
            r"official|online|hiring|recruitment|application|job|careers?)\s+){0,4}"
            r"(?:form|forms|portal|platform|website|site|webpage|web\s+page|"
            r"careers?\s+page|career\s+site|careers?\s+site|link|page|"
            r"application\s+portal|account)\b",
            lower):
        return True
    if re.search(
            r"\b(?:apply|applying)\s+(?:online|here|now|today|below)\b|"
            r"\b(?:click|tap|clicking|tapping)\s+(?:here|below|on\s+apply|"
            r"the\s+link|to\s+apply|apply)\b|"
            r"\bclick\s+to\s+apply\b|"
            r"\b(?:fill|complete|submit)\b[^.]{0,50}\b(?:application\s+)?form\b|"
            r"\b(?:application|contact|online|registration|google)\s+form\b|"
            r"\bform\s+below\b|"
            r"\b(?:link|button|portal|form)\s+(?:below|here)\b",
            lower):
        return True
    if apply_intent and _has_token(tokens, {
        "form", "forms", "portal", "platform", "website", "site", "webpage",
        "online", "career", "careers", "account", "register", "registration",
        "login", "signin",
    }):
        return True
    return bool(_DEICTIC_FORM_RE.search(lower))


def _apply_intent(tokens, lower, context_apply=False):
    """True when the sentence is an instruction/CTA about applying."""
    if context_apply:
        return True
    for idx, tok in enumerate(tokens):
        if tok != "apply":
            continue
        nxt = tokens[idx + 1] if idx + 1 < len(tokens) else ""
        if nxt in _APPLY_FOLLOW or not nxt:
            return True
    if re.search(r"\bhow\s+to\s+apply\b", lower):
        return True
    if re.search(r"(?:^|[.;:!?]\s*|,\s*)to\s+apply\b", lower):
        return True
    if _has_send_doc(lower):
        return True
    if _has_token(tokens, {"candidate", "candidates", "applicant", "applicants"}) \
            and _has_token(tokens, {"apply", "applying", "must", "should",
                                    "may", "can", "invited", "invited"}):
        return True
    if re.search(r"\b(?:postul(?:er|ez|ant|e)|candidat(?:er|ure))\b",
                 lower):
        return True
    # "Applications close ... via the careers page or by email" style.
    if tokens and (tokens[0] in {"application", "applications"} or (
            tokens[0] == "all" and len(tokens) > 1
            and tokens[1] in {"application", "applications"})):
        if _has_token(tokens, {
            "close", "closes", "closing", "deadline", "should", "must",
            "send", "sent", "submit", "submitted", "email", "emailed",
            "make", "made", "apply", "via", "through",
        }):
            return True
    return False


def _is_negative_sentence(tokens, lower):
    if _has_token(tokens, _NEGATIVE_WORDS):
        return True
    if _NEGATIVE_PHRASE_RE.search(lower):
        return True
    for a, b in _NEGATIVE_PAIRS:
        if a in tokens and b in tokens:
            return True
    return False


def _email_address_role(address):
    """Return a recruiting-role bonus for an email address's local part."""
    key = str(address or "").lower().strip().rstrip(".")
    if "@" not in key:
        return 0
    local, _, domain = key.partition("@")
    local_tokens = set(re.split(r"[^a-z0-9]+", local))
    role = 2 if local_tokens & _ROLE_LOCAL_WORDS else 0
    if local_tokens & _GENERIC_LOCAL_WORDS:
        role -= 1
    if any(tok in local_tokens for tok in ("careers", "recruitment", "recruiting",
                                           "jobs", "talent", "hiring")):
        role = max(role, 2)
    domain_labels = set(re.split(r"[^a-z0-9]+", domain))
    if domain_labels & {"careers", "jobs", "recruiting", "recruitment"}:
        role = max(role, 1)
    return role


def _dedupe_evidence(evidence):
    best = {}
    for item in evidence or []:
        if not isinstance(item, dict):
            continue
        channel = item.get("channel")
        if channel not in (
            APPLICATION_METHOD_EMAIL, APPLICATION_METHOD_FORM,
            APPLICATION_METHOD_MIXED,
        ):
            continue
        key = (
            channel,
            str(item.get("kind") or ""),
            str(item.get("source") or ""),
            str(item.get("detail") or "")[:120],
        )
        weight = float(item.get("weight") or 0)
        if key not in best or weight > float(best[key].get("weight") or 0):
            best[key] = item
    return sorted(best.values(), key=lambda x: -float(x.get("weight") or 0))


def _dedupe_candidates(candidates):
    best = {}
    for item in candidates or []:
        url = _safe_http_url(item.get("url"))
        if not url:
            continue
        priority = int(item.get("priority") or 0)
        current = best.get(url)
        if current is None or priority > int(current.get("priority") or 0):
            best[url] = {
                "url": url,
                "priority": priority,
                "reason": item.get("reason") or "apply_link",
                "detail": item.get("detail") or "",
            }
    return sorted(best.values(), key=lambda x: -int(x.get("priority") or 0))


# ---------------------------------------------------------------------------
# Description / visible-text analysis
# ---------------------------------------------------------------------------

def _analyze_sentence(sentence, source="description", context_apply=False,
                      context_weight=1.0):
    if str(sentence or "").strip().endswith("?"):
        return [], []
    lower = _norm(sentence)
    # Mask addresses/URLs before token classification so email local parts
    # like "careers@" or URLs like "/apply" cannot trigger text-channel cues.
    masked = _EMAIL_RE.sub(" ", lower)
    masked = _MAILTO_RE.sub(" ", masked)
    masked = _URL_RE.sub(" ", masked)
    tokens = _tokens(masked)
    if not tokens:
        return [], []
    evidence = []
    candidates = []
    negative = _is_negative_sentence(tokens, lower)
    email_notice = bool(_NONAPPLICATION_NOTICE_RE.search(lower))
    emails = [] if email_notice else _extract_emails(sentence)
    mailtos = [] if email_notice else _extract_mailtos(sentence)
    urls = _extract_urls(sentence)
    has_doc = _has_token(tokens, _DOC_WORDS) or "curriculum vitae" in lower
    has_email_word = (
        (not email_notice) and (
            _has_token(tokens, _EMAIL_WORDS) or bool(mailtos)
            or "e-mail" in lower
        )
    )
    apply_intent = _apply_intent(tokens, masked, context_apply=context_apply)
    send_doc = _has_send_doc(masked)
    form_word = _has_form_channel(tokens, masked, apply_intent=apply_intent)
    subject_line = bool(_SUBJECT_LINE_RE.search(lower))
    snippet = _short_snippet(sentence)
    channel_phrase = bool(re.search(
        r"\b(?:by|via|through|using)\s+e-?mail\b|"
        r"\bemail\s+(?:your\s+|the\s+|us\b|application|cv|resume|cover)|"
        r"\bmail\s+(?:your\s+)?(?:application|cv|resume)\b",
        lower,
    ))

    if not negative:
        # ---- Email channel evidence -------------------------------------
        email_evidence_added = False
        for address in emails:
            if address not in lower:
                # mailto may be percent-encoded; still accept it.
                pass
            role = _email_address_role(address)
            score = 0
            if apply_intent:
                score += 2
            if context_apply and not apply_intent:
                score += 1
            if has_doc:
                score += 1
            if has_email_word or mailtos:
                score += 1
            if send_doc:
                score += 1
            score += role
            if subject_line:
                score += 1
            if score >= 3:
                weight = 0.42 + min(0.12, max(0, score - 3) * 0.025)
                if source == "page" or mailtos:
                    weight += 0.03
                weight = round(min(0.60, weight * context_weight), 3)
                kind = "page_email_address" if source == "page" else "description_email_address"
                if mailtos:
                    kind = "page_mailto" if source == "page" else "description_mailto"
                evidence.append({
                    "channel": APPLICATION_METHOD_EMAIL,
                    "kind": kind,
                    "source": source,
                    "weight": weight,
                    "detail": f"Email {address}: {snippet}",
                    "email": address,
                })
                email_evidence_added = True
            elif role >= 2 and has_email_word and source == "page":
                weight = round(min(0.45, 0.34 * context_weight), 3)
                evidence.append({
                    "channel": APPLICATION_METHOD_EMAIL,
                    "kind": "page_email_address",
                    "source": source,
                    "weight": weight,
                    "detail": f"Recruitment email {address}: {snippet}",
                    "email": address,
                })
                email_evidence_added = True

        if emails:
            # A direct instruction to email a CV/application to an address
            # should still work even if the explanation crossed a sentence.
            if not email_evidence_added and apply_intent and has_doc \
                    and (has_email_word or send_doc):
                address = emails[0]
                role = _email_address_role(address)
                weight = 0.40 + (0.05 if role >= 2 else 0)
                evidence.append({
                    "channel": APPLICATION_METHOD_EMAIL,
                    "kind": "page_email_address" if source == "page" else "description_email_address",
                    "source": source,
                    "weight": round(weight * context_weight, 3),
                    "detail": f"Email {address}: {snippet}",
                    "email": address,
                })
                email_evidence_added = True

        if not email_evidence_added:
            if has_email_word and apply_intent and (has_doc or send_doc):
                weight = round(0.40 * context_weight, 3)
                evidence.append({
                    "channel": APPLICATION_METHOD_EMAIL,
                    "kind": "page_email_instruction" if source == "page" else "description_email_instruction",
                    "source": source,
                    "weight": weight,
                    "detail": f"Email instruction: {snippet}",
                })
            elif has_email_word and apply_intent and context_apply:
                evidence.append({
                    "channel": APPLICATION_METHOD_EMAIL,
                    "kind": "page_email_instruction" if source == "page" else "description_email_instruction",
                    "source": source,
                    "weight": round(0.34 * context_weight, 3),
                    "detail": f"Apply by email: {snippet}",
                })
            elif channel_phrase and apply_intent and not email_notice:
                evidence.append({
                    "channel": APPLICATION_METHOD_EMAIL,
                    "kind": ("page_apply_by_email" if source == "page"
                             else "description_apply_by_email"),
                    "source": source,
                    "weight": round(0.42 * context_weight, 3),
                    "detail": f"Apply by email: {snippet}",
                })
            elif send_doc and subject_line and not email_notice:
                evidence.append({
                    "channel": APPLICATION_METHOD_EMAIL,
                    "kind": "page_subject_line" if source == "page" else "description_subject_line",
                    "source": source,
                    "weight": round(0.38 * context_weight, 3),
                    "detail": f"Subject-line application instruction: {snippet}",
                })
            elif send_doc and not form_word and not email_notice:
                masked_lower = _EMAIL_RE.sub(" ", masked)
                masked_lower = _URL_RE.sub(" ", masked_lower)
                has_destination = bool(re.search(
                    r"\b(?:to|at)\s+(?:the\s+|our\s+|their\s+)?"
                    r"(?:company|employer|recruiter|recruitment|hiring|hr|"
                    r"vacancies|vacancy)\b",
                    masked_lower,
                ))
                if has_destination:
                    evidence.append({
                        "channel": APPLICATION_METHOD_EMAIL,
                        "kind": "page_send_document" if source == "page" else "description_send_document",
                        "source": source,
                        "weight": round(0.32 * context_weight, 3),
                        "detail": f"Send document instruction: {snippet}",
                    })

        # ---- Online-form channel evidence -------------------------------
        strong_form_word = _has_token(tokens, _FORM_STRONG_WORDS)
        has_action = _has_token(tokens, _ACTION_WORDS)
        via_destination = _via_form_destination(tokens, lower)
        form_evidence = None
        if apply_intent and form_word and (has_action or strong_form_word):
            if strong_form_word or re.search(
                    r"\b(?:via|through|using|on|at|in)\s+[^.]{0,50}\b(?:form|portal|platform|website|site|link|careers?|online)\b",
                    masked):
                weight = 0.42 if not emails else 0.34
                kind = "page_form_instruction" if source == "page" else "description_form_instruction"
                form_evidence = (weight, kind, f"Online/form instruction: {snippet}")
            else:
                weight = 0.36
                kind = "page_form_instruction" if source == "page" else "description_form_instruction"
                form_evidence = (weight, kind, f"Application instruction: {snippet}")
        elif apply_intent and via_destination:
            weight = 0.38
            kind = "page_form_instruction" if source == "page" else "description_form_instruction"
            form_evidence = (weight, kind, f"Application via online destination: {snippet}")
        elif has_action and strong_form_word and has_doc and not emails and form_word:
            # e.g. "Submit your CV using the form below"
            weight = 0.40
            kind = "page_form_instruction" if source == "page" else "description_form_instruction"
            form_evidence = (weight, kind, f"Form submission instruction: {snippet}")
        elif apply_intent and not emails and re.search(
                r"\bapply\s+(?:now|here|online|today|below)\b", lower):
            weight = 0.24
            kind = "page_apply_instruction" if source == "page" else "description_apply_instruction"
            form_evidence = (weight, kind, f"Apply CTA: {snippet}")
        elif context_apply and (form_word or urls) and not emails:
            weight = 0.30
            kind = "page_form_instruction" if source == "page" else "description_form_instruction"
            form_evidence = (weight, kind, f"Form instruction: {snippet}")
        if form_evidence and not (emails and not form_word and not via_destination):
            weight, kind, detail = form_evidence
            weight = round(weight * context_weight, 3)
            evidence.append({
                "channel": APPLICATION_METHOD_FORM,
                "kind": kind,
                "source": source,
                "weight": weight,
                "detail": detail,
            })

        # Explicit mixed offer ("careers page or by email"), only on the same
        # instruction sentence with an actual channel conjunction.
        if apply_intent and (has_email_word or emails or mailtos) and (
                form_word or via_destination) and re.search(
                r"\b(?:or|and|alternatively|either)\b", lower) and (
                not negative) and not (
                emails and not form_word and not via_destination):
            evidence.append({
                "channel": APPLICATION_METHOD_MIXED,
                "kind": ("page_both_channels" if source == "page"
                         else "description_both_channels"),
                "source": source,
                "weight": round(min(0.52, 0.44 * context_weight), 3),
                "detail": f"Email and online channels both offered: {snippet}",
            })

        # ---- Apply URLs / candidate links -------------------------------
        for url in urls:
            if url.lower().startswith("mailto:"):
                continue
            apply_url = apply_intent or context_apply
            path = ""
            try:
                path = (urlparse(url).path or "").lower()
            except ValueError:
                path = ""
            path_hint = bool(re.search(
                r"/(?:apply|application|applications|careers?/?(?:apply|jobs?)|"
                r"jobs?/apply|vacanc|requisition)(?:/|$|\?|-)", path
            ))
            if not (apply_url or path_hint):
                continue
            safe = _safe_http_url(url)
            if not safe:
                continue
            candidates.append({
                "url": safe,
                "priority": 70 if apply_url else 50,
                "reason": "description_link" if source == "description" else "page_text_link",
                "detail": snippet,
            })
            # External apply links are candidates only; the target page is
            # fetched and checked for a form/email before classifying.
    return evidence, candidates


def _via_form_destination(tokens, lower):
    """Detect 'apply via/through/using <platform>' near an apply verb."""
    if not tokens:
        return None
    if not _has_token(tokens, {"apply", "applying", "application", "applications",
                               "send", "sent", "submit", "submitted", "upload"}):
        return None
    action = (
        r"(?:apply|applying|application|applications|send|sending|sent|"
        r"submit|submitting|submitted|cv|resume|cover\s+letter)"
    )
    for match in re.finditer(
            action +
            r"[^.;\n]{0,90}?\b(?:via|through|using)\s+"
            r"(?:(?:the|our|their|this|a|an|company'?s?|employer'?s?)\s+){0,2}"
            r"([a-z0-9][a-z0-9.\-]*)",
            lower):
        word = match.group(1)
        if word in _NON_DEST_WORDS or word in _EMAIL_WORDS:
            continue
        if word in _FORM_DEST_WORDS:
            return word
        # A named destination (e.g. an ATS name) after via/through/using.
        if word not in _EMAIL_WORDS:
            return word
    explicit = re.search(
        action +
        r"[^.;\n]{0,90}?\b(?:on|in|at|within|via|through|using)\s+"
        r"(?:(?:the|our|their|this|a|an)\s+){0,2}"
        r"(?:online\s+)?"
        r"(form|portal|platform|website|site|webpage|web\s+page|"
        r"careers?\s+page|career\s+site|careers?\s+site|link|page|account|"
        r"application\s+portal)\b",
        lower,
    )
    if explicit:
        return explicit.group(1)
    return None

def analyze_text(text, source="description", base_weight=1.0):
    """Extract application-method evidence and candidate links from text."""
    raw = str(text or "")
    evidence = []
    candidates = []
    emails = []

    # If the description itself contains HTML anchors, use their context.
    if "<a" in raw.lower():
        try:
            frag = BeautifulSoup(raw, "lxml")
            for a in frag.find_all("a", href=True):
                href = a.get("href") or ""
                text_context = a.get_text(" ", strip=True) or ""
                parent = a.find_parent(["p", "li", "div"])
                block = parent.get_text(" ", strip=True) if parent else text_context
                block = _short_snippet(block, 500)
                if href.lower().startswith("mailto:"):
                    for address in _extract_emails(href):
                        emails.append(address)
                    ev, _ = _analyze_sentence(
                        f"{text_context} {block} {href}",
                        source=source, context_weight=base_weight,
                    )
                    evidence.extend(ev)
                else:
                    safe = _safe_http_url(href)
                    if safe and (
                        _APPLY_ANCHOR_RE.search(text_context + " " + block)
                        or re.search(r"/(?:apply|application|vacanc|careers?)", safe, re.I)
                    ):
                        candidates.append({
                            "url": safe,
                            "priority": 65,
                            "reason": "description_anchor",
                            "detail": _short_snippet(block or text_context),
                        })
        except Exception:
            pass

    plain = _html_fragment_text(raw)
    emails = _extract_emails(plain) or emails
    sentences = _extract_sentences(plain)
    context_apply = False
    for idx, sentence in enumerate(sentences):
        lower = _norm(sentence)
        if _HEADING_RE.match(lower.strip()):
            context_apply = True
            continue
        # A heading immediately before an instruction (e.g. "How to apply")
        # provides context even when the next sentence omits "apply".
        prev_heading = False
        if idx > 0:
            prev = _norm(sentences[idx - 1]).strip()
            prev_heading = bool(_HEADING_RE.match(prev))
        sentence_context = context_apply or prev_heading
        ev, cand = _analyze_sentence(
            sentence, source=source,
            context_apply=sentence_context,
            context_weight=base_weight,
        )
        evidence.extend(ev)
        candidates.extend(cand)
        # Keep context for one following sentence after a heading, but reset
        # when a clearly unrelated section starts.
        if context_apply and idx > 0:
            context_apply = False

    # Raw mailto links outside the sentence pass.
    for match in _MAILTO_RE.finditer(raw):
        address = unquote(match.group(1)).strip().lower().rstrip(".")
        if "@" not in address:
            continue
        start = max(0, match.start() - 140)
        end = min(len(raw), match.end() + 140)
        ctx = _short_snippet(_html_fragment_text(raw[start:end]), 300)
        ev, _ = _analyze_sentence(
            f"Email {address} {ctx}", source=source, context_weight=base_weight
        )
        evidence.extend(ev)

    return {
        "evidence": _dedupe_evidence(evidence),
        "candidates": _dedupe_candidates(candidates),
        "emails": emails,
    }


# ---------------------------------------------------------------------------
# HTML analysis
# ---------------------------------------------------------------------------

def _walk_json(obj):
    yield obj
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk_json(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_json(value)


def _is_jobposting_type(value):
    if isinstance(value, str):
        return value.lower() == "jobposting"
    if isinstance(value, list):
        return any(_is_jobposting_type(v) for v in value)
    return False


def _jsonld_blocks(soup):
    import re as _re
    for script in soup.find_all(
            "script", attrs={"type": _re.compile(r"ld\+json", _re.I)}):
        raw = script.string or script.get_text() or ""
        raw = raw.strip()
        raw = re.sub(r"^\s*(?:<!--|<!\[CDATA\[)", "", raw)
        raw = re.sub(r"(?:-->|\]\]>)\s*$", "", raw)
        if not raw:
            continue
        try:
            yield json.loads(raw)
        except (ValueError, TypeError):
            continue


def _jsonld_evidence(soup, page_url):
    evidence = []
    candidates = []
    for data in _jsonld_blocks(soup):
        for obj in _walk_json(data):
            if not isinstance(obj, dict):
                continue
            if not _is_jobposting_type(obj.get("@type")):
                continue
            # applicationContact / contact points with emails or URLs.
            contact = obj.get("applicationContact")
            contacts = contact if isinstance(contact, list) else [contact]
            for item in contacts:
                if isinstance(item, str):
                    if "@" in item:
                        evidence.append({
                            "channel": APPLICATION_METHOD_EMAIL,
                            "kind": "jsonld_application_contact",
                            "source": "page",
                            "weight": 0.58,
                            "detail": f"JobPosting applicationContact email: {item}",
                            "email": item.lower().strip().rstrip("."),
                        })
                    else:
                        safe = _safe_http_url(item, base=page_url)
                        if safe:
                            candidates.append({
                                "url": safe, "priority": 90,
                                "reason": "jsonld_application_contact",
                                "detail": "JobPosting applicationContact URL",
                            })
                elif isinstance(item, dict):
                    email = item.get("email")
                    if isinstance(email, str):
                        for address in _extract_emails(email):
                            evidence.append({
                                "channel": APPLICATION_METHOD_EMAIL,
                                "kind": "jsonld_application_contact",
                                "source": "page",
                                "weight": 0.58,
                                "detail": f"JobPosting applicationContact email: {address}",
                                "email": address,
                            })
                    url_value = item.get("url")
                    if isinstance(url_value, str):
                        safe = _safe_http_url(url_value, base=page_url)
                        if safe and safe != _safe_http_url(page_url):
                            candidates.append({
                                "url": safe, "priority": 88,
                                "reason": "jsonld_application_contact",
                                "detail": f"JobPosting applicationContact URL: {_short_snippet(url_value)}",
                            })
                    for key, value in item.items():
                        if isinstance(value, str) and "apply" in str(key).lower():
                            safe = _safe_http_url(value, base=page_url)
                            if safe:
                                candidates.append({
                                    "url": safe, "priority": 85,
                                    "reason": "jsonld_application_contact",
                                    "detail": f"JobPosting {key}: {_short_snippet(value)}",
                                })
            if obj.get("directApply") is True:
                evidence.append({
                    "channel": APPLICATION_METHOD_FORM,
                    "kind": "jsonld_direct_apply",
                    "source": "page",
                    "weight": 0.25,
                    "detail": "JobPosting JSON-LD declares directApply=true",
                })
            # Generic application/email/apply fields anywhere in JobPosting.
            for sub in _walk_json(obj):
                if not isinstance(sub, dict):
                    continue
                for key, value in sub.items():
                    key_l = str(key or "").lower()
                    if not isinstance(value, str):
                        continue
                    if ("email" in key_l or "contact" in key_l) and "@" in value:
                        for address in _extract_emails(value):
                            if address in ("",):
                                continue
                            evidence.append({
                                "channel": APPLICATION_METHOD_EMAIL,
                                "kind": "jsonld_application_email",
                                "source": "page",
                                "weight": 0.55,
                                "detail": f"JobPosting {key}: {address}",
                                "email": address,
                            })
                    if ("apply" in key_l or "application" in key_l):
                        safe = _safe_http_url(value, base=page_url)
                        if safe and safe != _safe_http_url(page_url):
                            candidates.append({
                                "url": safe, "priority": 82,
                                "reason": "jsonld_apply_url",
                                "detail": f"JobPosting {key}: {_short_snippet(value)}",
                            })
            # JobPosting description often carries the full "How to apply"
            # block, links or emails (some boards embed HTML there).
            description = obj.get("description")
            if isinstance(description, str) and description.strip():
                desc_result = analyze_text(
                    description, source="page", base_weight=0.95
                )
                evidence.extend(desc_result["evidence"])
                candidates.extend(desc_result["candidates"])
            # potentialAction URL templates.
            action = obj.get("potentialAction")
            for act in _walk_json(action):
                if not isinstance(act, dict):
                    continue
                target = act.get("target") or act.get("url")
                targets = target if isinstance(target, list) else [target]
                for t in targets:
                    if isinstance(t, dict):
                        t = t.get("urlTemplate") or t.get("url")
                    if isinstance(t, str) and "{" not in t and "}" not in t:
                        safe = _safe_http_url(t, base=page_url)
                        if safe and safe != _safe_http_url(page_url):
                            candidates.append({
                                "url": safe, "priority": 84,
                                "reason": "jsonld_potential_action",
                                "detail": f"JobPosting action: {_short_snippet(t)}",
                            })
    return evidence, candidates


def _looks_like_apply_control(text):
    value = re.sub(r"[_\-]+", " ", _norm(text))
    if not value:
        return False
    if re.search(r"\b(?:filters?|filter|coupons?|discount|unsubscribe|privacy|terms)\b",
                 value):
        return False
    if _APPLY_ANCHOR_RE.search(value):
        return True
    # Buttons labelled just "Apply" / "Apply Now" / "Submit Application".
    return bool(re.match(
        r"^(?:apply(?:\s+(?:now|here|online|today))?|"
        r"easy\s+apply|quick\s+apply|submit(?:\s+application)?|"
        r"send\s+(?:cv|resume|application)|"
        r"postuler|postulez|candidater|start\s+application)$",
        value,
    ))


def _element_context(el, max_chars=400):
    parts = []
    for attr in ("aria-label", "title", "data-testid", "id"):
        value = el.get(attr)
        if value:
            parts.append(str(value))
    classes = el.get("class") or []
    if classes:
        parts.append(" ".join(str(c) for c in classes if c))
    text = el.get_text(" ", strip=True) if hasattr(el, "get_text") else ""
    if text:
        parts.append(text)
    parent = el.find_parent(["section", "article", "main", "div", "li", "p"])
    if parent is not None:
        parent_text = parent.get_text(" ", strip=True)
        if parent_text and len(parent_text) <= 600:
            parts.append(parent_text)
    return _short_snippet(" ".join(parts), max_chars)


def _own_context(el, max_chars=240):
    """Own label/attributes of a control, excluding giant parent text."""
    parts = []
    for attr in ("aria-label", "title", "data-testid", "id", "name",
                 "value", "alt", "formaction", "data-href", "data-url",
                 "data-link"):
        value = el.get(attr)
        if value:
            parts.append(str(value))
    classes = el.get("class") or []
    if classes:
        parts.append(" ".join(str(c) for c in classes if c))
    if hasattr(el, "get_text"):
        text = el.get_text(" ", strip=True)
        if text:
            parts.append(text)
    return _short_snippet(" ".join(parts), max_chars)


def _context_around_element(el, before=320, after=220):
    """Collect text immediately before/after an element (for obfuscated emails)."""
    prev = []
    for node in el.find_all_previous(string=True, limit=80):
        val = _clean_text(node)
        if not val:
            continue
        prev.insert(0, val)
        if len(" ".join(prev)) >= before:
            break
    nxt = []
    for node in el.find_all_next(string=True, limit=50):
        val = _clean_text(node)
        if not val:
            continue
        nxt.append(val)
        if len(" ".join(nxt)) >= after:
            break
    return _short_snippet(
        " ".join(prev)[-before:] + " " + " ".join(nxt)[:after], before + after + 20
    )


def _cfemail_windows(el, address, before=230, after=190):
    """Return context windows around an element's placeholder in its block."""
    block = el.find_parent(["p", "li", "td", "div", "section", "article"])
    if block is None:
        return [_own_context(el, 300)]
    block_text = re.sub(r"\s+", " ", _clean_text(block.get_text(" ", strip=True)))
    if not block_text:
        return [_own_context(el, 300)]
    placeholder = el.get_text(" ", strip=True) or "[email protected]"
    positions = []
    start = 0
    while True:
        pos = block_text.find(placeholder, start)
        if pos < 0:
            break
        positions.append(pos)
        start = pos + max(1, len(placeholder))
        if len(positions) >= 4:
            break
    if not positions:
        return [block_text[: before + after + 60]]
    windows = []
    for pos in positions:
        lo = max(0, pos - before)
        hi = min(len(block_text), pos + len(placeholder) + after)
        window = block_text[lo:hi]
        if window and window not in windows:
            windows.append(window)
    return windows[:4]


_BOILERPLATE_ATTR_RE = re.compile(
    r"(?:^|[\s_-])(?:related|similar|recommended|sidebar|widget|footer|"
    r"site-footer|header|site-header|navbar|nav|menu|breadcrumb|share|"
    r"social|cookie|consent|newsletter|subscribe|advert|advertisement|ads?|"
    r"banner|promo|popular|trending|more-jobs|other-jobs|latest-jobs|"
    r"job-alerts?|categories|tags|pagination|comments?|search|login|signin|"
    r"register|modal|popup|masthead|topbar|related-jobs|similar-jobs|"
    r"catalog|salaries|salary|guides?|career-guide|career-guides|faq|"
    r"accordion|post-grid|cookie-banner|gdpr)(?:$|[\s_-])",
    re.I,
)


def _analyze_mailto_anchor(address, context_text):
    address = str(address or "").strip().lower().rstrip(".")
    if "@" not in address:
        return []
    ctx_clean = _html_fragment_text(context_text)
    sentences = _extract_sentences(ctx_clean) or [ctx_clean]
    relevant = [
        s for s in sentences
        if re.search(r"\b(?:apply|application|send|submit|email|e-?mail|mail|"
                     r"cv|resume|cover|subject|careers?|jobs?|recruit|hiring)\b",
                     s, re.I)
    ]
    if not relevant:
        relevant = [ctx_clean[:400]] if ctx_clean else [""]
    evidence = []
    for sentence in relevant[:4]:
        evs, _ = _analyze_sentence(
            f"{sentence} {address}", source="page", context_weight=1.0
        )
        for ev in evs:
            if ev.get("channel") == APPLICATION_METHOD_EMAIL:
                ev["kind"] = "page_mailto"
                ev["email"] = address
                ev["detail"] = (f"Mailto link {address}: "
                                f"{_short_snippet(sentence, 180)}")
                evidence.append(ev)
    if evidence:
        return evidence
    ctx_lower = _norm(ctx_clean)
    ctx_tokens = _tokens(ctx_lower)
    if _is_negative_sentence(ctx_tokens, ctx_lower):
        return []
    if _NONAPPLICATION_NOTICE_RE.search(ctx_lower):
        return []
    role = _email_address_role(address)
    if role >= 2 and re.search(
            r"\b(?:apply|send|submit|email|e-?mail|mail|cv|resume|application|"
            r"cover|careers?|jobs?|recruit|hiring|subject)\b",
            ctx_lower):
        return [{
            "channel": APPLICATION_METHOD_EMAIL,
            "kind": "page_mailto",
            "source": "page",
            "weight": 0.48,
            "detail": f"Mailto link to recruiting address {address}: {_short_snippet(ctx_clean)}",
            "email": address,
        }]
    return []

def _analyze_form(form, page_url):
    evidence = []
    candidates = []
    action = (form.get("action") or "").strip()
    action_lower = action.lower()
    if action_lower.startswith("mailto:"):
        for address in _extract_emails(action):
            evidence.append({
                "channel": APPLICATION_METHOD_EMAIL,
                "kind": "form_action_mailto",
                "source": "page",
                "weight": 0.60,
                "detail": f"Application form action submits to email {address}",
                "email": address,
            })
        return evidence, candidates

    field_parts = []
    field_types = []
    file_upload = False
    password = False
    search = False
    email_field = False
    name_fields = False
    phone_field = False
    doc_fields = False
    profile_fields = False
    message_field = False
    hidden_context = []
    labels_by_for = {}
    for label in form.find_all("label"):
        target = label.get("for")
        if target:
            labels_by_for[target] = label.get_text(" ", strip=True)

    for el in form.find_all(["input", "textarea", "select"]):
        el_type = (el.get("type") or "").strip().lower()
        if el.name == "textarea":
            el_type = "textarea"
        if el.name == "select":
            el_type = "select"
        field_types.append(el_type)
        if el_type == "file":
            file_upload = True
        if el_type == "password":
            password = True
        if el_type == "search":
            search = True
        if el_type == "email":
            email_field = True
        if el_type in ("submit", "button", "image") or el.get("disabled") is not None:
            continue
        attrs = []
        for attr in ("name", "id", "placeholder", "aria-label", "autocomplete",
                     "data-testid", "title"):
            value = el.get(attr)
            if value:
                attrs.append(str(value))
        label_text = labels_by_for.get(el.get("id") or "")
        if label_text:
            attrs.append(label_text)
        parent_label = el.find_parent("label")
        if parent_label is not None:
            attrs.append(parent_label.get_text(" ", strip=True))
        blob = " ".join(attrs).strip()
        blob_l = blob.lower()
        tokens = _tokens(blob)
        name = (el.get("name") or "").lower()
        ident = (el.get("id") or "").lower()
        if el_type == "hidden":
            if any(tok in (name + " " + ident + " " + blob_l)
                   for tok in ("job", "requisition", "posting", "position")):
                hidden_context.append(blob)
            continue
        field_parts.append(blob)
        if _has_token(tokens, {"cv", "resume", "resumes", "curriculum", "vitae",
                               "cover", "portfolio", "attachment", "upload"}) \
                or re.search(r"\bcover\s+letter\b", blob_l):
            doc_fields = True
        if _has_token(tokens, {"email", "e-mail"}) or el_type == "email":
            email_field = True
        if _has_token(tokens, {"first", "last", "fullname", "name", "surname",
                               "fname", "lname", "firstname", "lastname"}):
            name_fields = True
        if _has_token(tokens, {"phone", "mobile", "telephone", "tel"}) or el_type == "tel":
            phone_field = True
        if _has_token(tokens, {"linkedin", "website", "portfolio", "github"}):
            profile_fields = True
        if el_type == "textarea" or _has_token(tokens, {"message", "motivation",
                                                       "summary", "notes", "why"}):
            message_field = True
        if el_type == "search" or (_has_token(tokens, {"search", "query", "keyword",
                                                       "keywords", "filter"})
                                   and not doc_fields):
            search = True

    form_text_parts = [
        form.get("id") or "", form.get("name") or "",
        " ".join(form.get("class") or []),
        form.get("role") or "", action,
        form.get_text(" ", strip=True),
    ]
    for btn in form.find_all(["button", "input"]):
        btype = (btn.get("type") or "").lower()
        if btn.name == "button" or btype in ("submit", "button", "image"):
            form_text_parts.extend([
                btn.get_text(" ", strip=True) or "",
                btn.get("value") or "",
                btn.get("aria-label") or "",
            ])
    form_blob = " ".join(part for part in form_text_parts if part)
    form_lower = _norm(form_blob)
    form_tokens = _tokens(form_blob)
    submit_text = " ".join(
        (btn.get_text(" ", strip=True) or btn.get("value") or
         btn.get("aria-label") or "")
        for btn in form.find_all(["button", "input"])
        if (btn.get("type") or "").lower() in ("submit", "button", "image")
        or btn.name == "button"
    ).strip()
    submit_apply = bool(_APPLY_ANCHOR_RE.search(submit_text)) or bool(re.search(
        r"\b(?:submit|send)\s+(?:your\s+)?application\b", submit_text, re.I))

    newsletter = bool(re.search(
        r"\b(?:newsletter|subscribe|unsubscribe|mailing\s+list|updates?)\b",
        form_lower,
    ))
    login = bool(re.search(
        r"\b(?:log\s*in|sign\s*in|login|signin|password|create\s+(?:an?\s+)?account)\b",
        form_lower,
    ))
    job_context = bool(_has_token(
        form_tokens,
        {"apply", "applying", "application", "applications", "job", "jobs",
         "role", "position", "vacancy", "career", "careers", "candidate",
         "recruiting", "recruitment", "hiring", "requisition"},
    )) or bool(re.search(
        r"\b(?:apply\s+(?:now|for|online|here)|application\s+form|"
        r"submit\s+(?:your\s+)?application|apply\s+for\s+this)\b",
        form_lower,
    ))
    if action:
        try:
            path = (urlparse(urljoin(page_url, action)).path or "").lower()
        except ValueError:
            path = action_lower
        if re.search(r"/(?:apply|application|vacanc|career|job)", path):
            job_context = True
    if password and not (file_upload or doc_fields):
        return [], []
    if (newsletter or search) and not (file_upload or doc_fields):
        return [], []
    if login and not (file_upload or doc_fields or submit_apply or job_context):
        return [], []

    score = 0.0
    if file_upload:
        score += 4.0
    if doc_fields:
        score += 3.0
    if job_context:
        score += 2.0
    if hidden_context:
        score += 1.5
    if submit_apply:
        score += 2.0
    if name_fields and email_field:
        score += 1.0
    if phone_field:
        score += 0.5
    if message_field and job_context:
        score += 0.5
    if profile_fields:
        score += 0.5

    # Require meaningful application-form structure: a file upload or CV field
    # must coexist with identity fields, apply semantics or explicit context.
    # Bare CV-upload / newsletter / question widgets must not match.
    identity_fields = name_fields or email_field or phone_field
    application_shape = bool(
        (file_upload or doc_fields)
        and (identity_fields or job_context or submit_apply)
    ) or bool(
        identity_fields and (job_context or submit_apply)
        and (name_fields or phone_field or submit_apply)
    )
    if score >= 3.0 and application_shape:
        weight = 0.64 if (file_upload or doc_fields or submit_apply) else 0.54
        features = []
        if file_upload:
            features.append("file upload")
        if doc_fields:
            features.append("CV/resume field")
        if email_field:
            features.append("email field")
        if name_fields:
            features.append("name field")
        if phone_field:
            features.append("phone field")
        if submit_apply:
            features.append(f"submit button: {_short_snippet(submit_text, 60)}")
        if job_context:
            features.append("job/application context")
        evidence.append({
            "channel": APPLICATION_METHOD_FORM,
            "kind": "page_application_form",
            "source": "page",
            "weight": weight,
            "detail": "Application form (" + ", ".join(features) + ")",
        })
        if action and action_lower.startswith(("http://", "https://", "/")):
            safe = _safe_http_url(action, base=page_url)
            if safe and safe != _safe_http_url(page_url):
                candidates.append({
                    "url": safe, "priority": 40,
                    "reason": "form_action",
                    "detail": "Form action target",
                })
    return evidence, candidates


_DESCRIPTION_ATTR_RE = re.compile(
    r"(?:(?:job|role|vacanc|position|posting)[\s_-]*"
    r"(?:description|desc|details?|content|body|overview|summary))"
    r"|(?:entry-content|single-content|section_content|job__details|"
    r"job-details|job_detail|job_content|description__text|job-description)",
    re.I,
)
_TOPIC_BLOCK_RE = re.compile(
    r"^(?:explore further|salaries by job title|similar (?:jobs|opportunities)|"
    r"related (?:jobs|open jobs|posts)|more jobs|recommended(?: for you| jobs)?|"
    r"latest jobs|jobs you may|career guides?|application tips|"
    r"people also viewed|trending|popular jobs|you may also like|"
    r"related searches|search similar jobs)\b",
    re.I,
)
_APPLY_PATH_RE = re.compile(
    r"/(?:apply|application|application-form|application-form|"
    r"applications(?:/new)?|jobs?/(?:apply|[^/]+/apply)|"
    r"careers?/(?:apply|[^/]+/apply)|vacanc\w*|positions?|"
    r"requisitions?|postings?(?:/[^/]+)?/applications?(?:/new)?)"
    r"(?:/|$|\?|-|_)",
    re.I,
)


def _clean_dom(html):
    """Parse HTML and strip site chrome / boilerplate / related content."""
    dom = BeautifulSoup(html, "lxml")
    for tag in dom.find_all(
            ["script", "style", "noscript", "template", "svg", "nav",
             "header", "footer", "aside"]):
        tag.decompose()
    for tag in list(dom.find_all(True)):
        if tag.name in ("html", "body", "[document]"):
            continue
        if getattr(tag, "attrs", None) is None or tag.parent is None:
            continue
        attr_blob = " ".join(
            [str(tag.get("id") or "")]
            + [str(c) for c in (tag.get("class") or [])]
        )
        role = str(tag.get("role") or "").lower()
        if role in ("navigation", "banner", "contentinfo", "complementary",
                    "search", "dialog", "menu"):
            tag.decompose()
            continue
        if attr_blob.strip() and _BOILERPLATE_ATTR_RE.search(attr_blob):
            tag.decompose()
    return dom


def _prune_topic_blocks(dom):
    for heading in list(dom.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])):
        if getattr(heading, "attrs", None) is None or heading.parent is None:
            continue
        htext = _short_snippet(_clean_text(heading.get_text(" ", strip=True)), 120)
        if not _TOPIC_BLOCK_RE.match(htext):
            continue
        # Remove the nearest compact section/block around these site widgets.
        block = heading.parent
        chosen = None
        for _ in range(4):
            if block is None or block.name in ("body", "html", "[document]"):
                break
            if len(block.get_text(" ", strip=True)) <= 2600:
                chosen = block
                break
            block = block.parent
        if chosen is not None and chosen.name not in ("main", "article"):
            chosen.decompose()
        else:
            heading.decompose()


def _looks_like_apply_path(url):
    try:
        path = (urlparse(url).path or "").lower().rstrip("/")
    except ValueError:
        return False
    if not path:
        return False
    if re.search(r"/(?:tools?|guides?|blogs?|news|agencies|companies|"
                 r"employers|about|privacy|terms|login|signin|signup|register|"
                 r"account|search|help|faq|contact|share)(?:/|$)", path):
        return False
    return bool(_APPLY_PATH_RE.search(path + "/"))


def _is_likely_apply_target(url, base_page):
    if not url:
        return False
    try:
        host = _hostname(url)
        base_host = _hostname(base_page)
        path = (urlparse(url).path or "").lower()
    except ValueError:
        return False
    if host != base_host:
        return True
    if _looks_like_apply_path(url):
        return True
    if re.search(r"/(?:tools?|guides?|blogs?|news|agencies|companies|"
                 r"employers|about|privacy|terms|login|signin|signup|register|"
                 r"account|search|help|faq|contact|share)(?:/|$)", path):
        return False
    return bool(re.search(
        r"/(?:jobs?|careers?|vacanc|positions?|postings?|requisitions?)"
        r"(?:/|$|\?|-|_)", path
    ))


_PLATFORM_APPLY_MARKER_RE = re.compile(
    r"(?:data-tracking-control-name|data-impression-id|data-modal|class)"
    r"\s*=\s*[\"']([^\"']+)[\"']",
    re.I,
)


def _platform_apply_control_signals(raw_html, page_url):
    """Detect platform-native apply controls from original DOM markers.

    Onsite Easy Apply/onsite controls are in-site application evidence.
    Offsite controls mean the application goes to an external destination;
    that external link still has to be discovered and checked (not assumed an
    online form). Returns (evidence, meta).
    """
    markers = []
    for match in _PLATFORM_APPLY_MARKER_RE.finditer(raw_html or ""):
        value = html_lib.unescape(match.group(1) or "").strip()
        if value:
            markers.append(value)
    onsite_control = ""
    offsite_control = ""
    for value in markers:
        lower = value.lower()
        if "apply-link-onsite" in lower and not onsite_control:
            onsite_control = value
        elif ("apply-link-offsite" in lower
              and "modal_dismiss" not in lower
              and "join_link" not in lower
              and not offsite_control):
            offsite_control = value
    host = _hostname(page_url)
    platform = "linkedin" if _host_matches(host, "linkedin.com") else "platform"
    label = "LinkedIn" if platform == "linkedin" else "Platform"
    meta = {
        "platform": platform,
        "onsite": bool(onsite_control),
        "offsite": bool(offsite_control and not onsite_control),
        "offsite_control": offsite_control,
    }
    if onsite_control:
        return [{
            "channel": APPLICATION_METHOD_FORM,
            "kind": "page_platform_onsite_apply",
            "source": "page",
            "weight": 0.58,
            "detail": (f"{label} onsite apply control ({onsite_control}); "
                       f"application happens through the {label} form"),
            "platform": platform,
            "onsite": True,
        }], meta
    return [], meta


_REDIRECT_LINK_PATH_RE = re.compile(
    r"/(?:redirect|redir|out|go|click|external|apply-now|away|url)(?:/|$)",
    re.I,
)


def _is_external_link(url, page_url):
    if not url:
        return False
    try:
        url_host = _hostname(url)
        page_host = _hostname(page_url)
        path = (urlparse(url).path or "").lower()
    except ValueError:
        return False
    if url_host and page_host and url_host != page_host:
        return True
    return bool(_REDIRECT_LINK_PATH_RE.search(path))


def analyze_html(html, page_url):
    """Analyze a public posting/application page for method evidence."""
    if not html or not str(html).strip():
        return {
            "evidence": [], "candidates": [], "main_text": "",
            "page_title": "", "blocked": False, "expired": False,
            "js_only": False, "offsite_apply": False,
        }
    raw = str(html)
    soup = BeautifulSoup(raw, "lxml")
    page_title = ""
    if soup.title and soup.title.get_text(strip=True):
        page_title = soup.title.get_text(" ", strip=True)
    raw_lower = raw[:20000].lower()
    page_text_all = _clean_text(soup.get_text(" ", strip=True))
    blocked = bool(re.search(
        r"(?:just a moment|attention required|verify you are human|"
        r"verify that you(?:'|’)?re not a robot|not a robot|"
        r"unusual traffic|access denied|captcha|cf-chl|cloudflare|"
        r"checking your browser|security check|javascript is disabled|"
        r"enable javascript)",
        (page_title + " " + raw_lower)[:6000],
    )) and len(page_text_all) < 700
    expired = bool(_EXPIRED_RE.search(page_text_all.lower()))
    if blocked or expired:
        return {
            "evidence": [], "candidates": [],
            "main_text": page_text_all[:1000],
            "page_title": page_title,
            "blocked": blocked, "expired": expired,
            "js_only": False, "offsite_apply": False,
        }

    # JS-only / empty app shells: detect from server-rendered visible text.
    visible_soup = BeautifulSoup(raw, "lxml")
    for tag in visible_soup(
            ["script", "style", "noscript", "template", "svg"]):
        tag.decompose()
    visible_text = _clean_text(visible_soup.get_text(" ", strip=True))
    executable_scripts = 0
    for tag in soup.find_all("script"):
        stype = (tag.get("type") or "").strip().lower()
        if "ld+json" in stype or "application/json" in stype:
            continue
        executable_scripts += 1
    shell_signal = bool(re.search(
        r"(?:__next_data__|__nuxt__|window\.__|id=[\"'](?:root|app|__next)[\"']|"
        r"<app-root|<div[^>]+id=[\"']app[\"']|enable\s+javascript|"
        r"loading\.\.\.)",
        raw[:50000], re.I,
    ))
    js_only = bool(
        len(visible_text) < 150
        and (shell_signal or (executable_scripts >= 1 and len(visible_text) < 60))
    )

    # 0. Platform-native apply markers (before modal wrappers are pruned).
    marker_evidence, marker_meta = _platform_apply_control_signals(
        raw, page_url
    )
    offsite_apply = bool(marker_meta.get("offsite"))

    # 1. JSON-LD JobPosting structured data (original HTML/scripts).
    ld_ev, ld_cand = _jsonld_evidence(soup, page_url)
    if js_only:
        # JS shell with no readable server HTML: do not infer a method from
        # shell/JSON-LD hints alone. Keep discovered URLs as candidates to
        # follow and judge on a readable target page instead.
        return {
            "evidence": [],
            "candidates": _dedupe_candidates(ld_cand),
            "main_text": "",
            "page_title": page_title,
            "blocked": False,
            "expired": False,
            "js_only": True,
            "offsite_apply": offsite_apply,
        }
    evidence = list(marker_evidence) + list(ld_ev)
    candidates = list(ld_cand)

    # Cleaned DOM for controls, forms, CF emails and visible text.
    page_soup = _clean_dom(raw)
    _prune_topic_blocks(page_soup)

    # 2. Mailto links and apply anchors/buttons.
    for a in page_soup.find_all("a", href=True):
        href = html_lib.unescape(str(a.get("href") or "")).strip()
        if not href:
            continue
        if href.lower().startswith("mailto:"):
            context = _element_context(a)
            for address in _extract_emails(href):
                evidence.extend(_analyze_mailto_anchor(address, context))
            continue
        cf_addr = _cfemail_from_element(a)
        if cf_addr:
            ctx = _element_context(a)
            evs, _ = _analyze_sentence(f"{ctx} {cf_addr}", source="page")
            for ev in evs:
                if ev.get("channel") == APPLICATION_METHOD_EMAIL:
                    ev.update({
                        "kind": "page_cfemail",
                        "detail": f"Cloudflare-protected email {cf_addr}: {_short_snippet(ctx)}",
                        "email": cf_addr,
                    })
                    evidence.append(ev)
            if not any(ev.get("channel") == APPLICATION_METHOD_EMAIL
                       for ev in evs):
                for ev in _analyze_mailto_anchor(cf_addr, ctx):
                    ev.update({
                        "kind": "page_cfemail",
                        "detail": f"Cloudflare-protected email {cf_addr}: {_short_snippet(ctx)}",
                    })
                    evidence.append(ev)
            continue
        own = _own_context(a)
        is_apply_control = _looks_like_apply_control(
            own + " " + (a.get("download") or "")
        )
        safe = _safe_http_url(href, base=page_url)
        if is_apply_control:
            if safe and _is_external_link(safe, page_url):
                # External apply destination: follow/check the target page
                # instead of assuming it is an online form.
                candidates.append({
                    "url": safe, "priority": 95,
                    "reason": "apply_control_external",
                    "detail": _short_snippet(own),
                })
            else:
                # Same-host apply route or login/signup-gated platform apply.
                evidence.append({
                    "channel": APPLICATION_METHOD_FORM,
                    "kind": "page_apply_link",
                    "source": "page",
                    "weight": 0.28,
                    "detail": f"Apply link: {_short_snippet(own)}",
                })
                if safe and not _looks_like_apply_path(safe):
                    candidates.append({
                        "url": safe, "priority": 90,
                        "reason": "apply_control_platform",
                        "detail": _short_snippet(own),
                    })
            continue
        if not safe:
            continue
        if _looks_like_apply_path(safe):
            candidates.append({
                "url": safe, "priority": 75,
                "reason": "apply_url_path",
                "detail": _short_snippet(own),
            })

    # 2b. Cloudflare Email Protection spans/other elements.
    cf_seen = set()
    for el in page_soup.find_all(True):
        if len(cf_seen) > 30:
            break
        if getattr(el, "attrs", None) is None or el.parent is None:
            continue
        address = _cfemail_from_element(el)
        if not address or address in cf_seen:
            continue
        cf_seen.add(address)
        got_any = False
        for ctx in _cfemail_windows(el, address):
            evs, _ = _analyze_sentence(
                f"{ctx} {address}", source="page", context_weight=1.0
            )
            evs = [ev for ev in evs
                   if ev.get("channel") == APPLICATION_METHOD_EMAIL]
            if evs:
                for ev in evs:
                    ev.update({
                        "kind": "page_cfemail",
                        "detail": f"Cloudflare-protected email {address}: {_short_snippet(ctx)}",
                        "email": address,
                    })
                    evidence.append(ev)
                got_any = True
        if not got_any:
            ctx = _cfemail_windows(el, address)[0]
            for ev in _analyze_mailto_anchor(address, ctx):
                ev.update({
                    "kind": "page_cfemail",
                    "detail": f"Cloudflare-protected email {address}: {_short_snippet(ctx)}",
                })
                evidence.append(ev)

    # 3. Buttons and apply controls.
    for btn in page_soup.find_all(["button", "input"]):
        if btn.name == "input":
            btype = (btn.get("type") or "").lower()
            if btype not in ("submit", "button", "image"):
                continue
        label = _own_context(btn, 240)
        if btn.name == "button" and not btn.get_text(strip=True):
            label = _short_snippet(label + " " + _own_context(btn, 240), 240)
        if not _looks_like_apply_control(label):
            continue
        inline_url = ""
        for attr in ("data-href", "data-url", "data-link", "formaction"):
            raw_attr = btn.get(attr)
            if raw_attr and str(raw_attr).strip().startswith(("http://", "https://", "/")):
                safe = _safe_http_url(raw_attr, base=page_url)
                if safe:
                    inline_url = safe
                break
        external_button = bool(
            inline_url and _is_external_link(inline_url, page_url)
        )
        if inline_url:
            candidates.append({
                "url": inline_url, "priority": 92,
                "reason": ("apply_button_external" if external_button
                           else "apply_button_url"),
                "detail": _short_snippet(label),
            })
        onclick = btn.get("onclick") or ""
        for raw_url in _URL_RE.findall(onclick):
            safe = _safe_http_url(raw_url, base=page_url)
            if safe:
                if _is_external_link(safe, page_url):
                    external_button = True
                candidates.append({
                    "url": safe, "priority": 88,
                    "reason": "apply_button_onclick",
                    "detail": _short_snippet(label),
                })
        for mailto in _MAILTO_RE.findall(onclick):
            address = unquote(mailto).strip().lower().rstrip(".")
            if "@" in address:
                evidence.extend(_analyze_mailto_anchor(address, label))
        if not external_button:
            # Button triggers an in-site action (modal/JS form/platform apply).
            evidence.append({
                "channel": APPLICATION_METHOD_FORM,
                "kind": "page_apply_control",
                "source": "page",
                "weight": 0.26,
                "detail": f"Apply control: {_short_snippet(label, 100)}",
            })

    # 4. Application forms.
    for form in page_soup.find_all("form"):
        form_ev, form_cand = _analyze_form(form, page_url)
        evidence.extend(form_ev)
        candidates.extend(form_cand)

    # 5. Embedded application iframes (e.g. ATS form embeds).
    for iframe in page_soup.find_all("iframe"):
        src = html_lib.unescape(str(iframe.get("src") or "")).strip()
        if not src:
            continue
        safe = _safe_http_url(src, base=page_url)
        if not safe or safe == _safe_http_url(page_url):
            continue
        ctx = _element_context(iframe, 300) + " " + safe
        if re.search(r"\b(?:apply|application|form|career|recruit|job)\b",
                     ctx, re.I) or _looks_like_apply_path(safe):
            candidates.append({
                "url": safe, "priority": 86,
                "reason": "embedded_application",
                "detail": f"Embedded application frame: {_short_snippet(ctx)}",
            })

    # 6. Embedded state/JSON apply URLs (raw HTML scripts, filtered reasons).
    for item in extract_direct_candidates(raw, page_url)[:6]:
        reason_raw = str(item.get("reason") or "")
        if not (reason_raw.startswith("embedded:") or reason_raw == "jsonld"):
            continue
        url = _safe_http_url(item.get("url"))
        if not url:
            continue
        candidates.append({
            "url": url,
            "priority": 80 if int(item.get("score") or 0) >= 80 else 60,
            "reason": f"embedded:{reason_raw}",
            "detail": "Embedded application link",
        })

    # 7. Main job content text (strip forms, buttons and boilerplate widgets).
    for tag in page_soup.find_all(
            ["form", "iframe", "button", "input", "select", "textarea"]):
        tag.decompose()
    body = page_soup.find("body") or page_soup
    body_text_len = len(body.get_text(" ", strip=True))

    def _largest(elements):
        if not elements:
            return None, 0
        best = max(elements, key=lambda el: len(el.get_text(" ", strip=True)))
        return best, len(best.get_text(" ", strip=True))

    desc_candidates = []
    for el in page_soup.find_all(["article", "section", "div", "main"]):
        if getattr(el, "attrs", None) is None or el.parent is None:
            continue
        attr_blob = " ".join(
            [str(el.get("id") or "")]
            + [str(c) for c in (el.get("class") or [])]
        )
        if not attr_blob.strip() or not _DESCRIPTION_ATTR_RE.search(attr_blob):
            continue
        length = len(el.get_text(" ", strip=True))
        if 150 <= length <= 30000:
            desc_candidates.append(el)
    desc_el = None
    desc_len = 0
    if desc_candidates:
        # Prefer the richest matching description container, but don't take an
        # outer wrapper that contains essentially the whole page.
        ranked = sorted(
            desc_candidates,
            key=lambda el: len(el.get_text(" ", strip=True)),
            reverse=True,
        )
        for el in ranked:
            length = len(el.get_text(" ", strip=True))
            if body_text_len and length > body_text_len * 0.95 and length > 5000:
                continue
            desc_el, desc_len = el, length
            break
    article, article_len = _largest(page_soup.find_all("article"))
    main_el, main_len = _largest(
        page_soup.select("main, [role=main]") if hasattr(page_soup, "select") else []
    )
    if desc_el is not None and desc_len >= max(180, body_text_len * 0.12):
        root = desc_el
    elif article is not None and article_len >= 500 and (
            body_text_len == 0 or article_len >= body_text_len * 0.20):
        root = article
    elif main_el is not None and main_len >= 400 and (
            body_text_len == 0 or main_len >= body_text_len * 0.20):
        root = main_el
    else:
        root = body
    main_text = re.sub(r"\s+", " ", _clean_text(root.get_text(" ", strip=True)))
    if main_text:
        txt = analyze_text(main_text[:30000], source="page", base_weight=1.0)
        evidence.extend(txt["evidence"])
        candidates.extend(txt["candidates"])

    # Fallback for mailto targets embedded in attributes (not JS bundles).
    if not any(ev.get("kind") == "page_mailto" for ev in evidence):
        no_scripts = re.sub(
            r"<(script|style|noscript|template)\b[^>]*>.*?</\1>", " ",
            raw, flags=re.S | re.I,
        )
        for match in _MAILTO_RE.finditer(no_scripts):
            start = max(0, match.start() - 160)
            end = min(len(no_scripts), match.end() + 160)
            raw_ctx = re.sub(r"<[^>]+>", " ", no_scripts[start:end])
            ctx = _short_snippet(_clean_text(raw_ctx), 320)
            if not re.search(r"\b(?:apply|send|submit|email|mail|cv|resume|"
                             r"careers?|jobs?|recruit|hiring)\b", ctx, re.I):
                continue
            if re.search(r"\b(?:share|contact\s+us|follow\s+us|never\s+pay|"
                         r"privacy|unsubscribe)\b", ctx, re.I):
                continue
            address = unquote(match.group(1)).strip().lower().rstrip(".")
            if "@" in address:
                ev, _ = _analyze_sentence(f"{ctx} {address}", source="page")
                evidence.extend(ev)

    return {
        "evidence": _dedupe_evidence(evidence),
        "candidates": _dedupe_candidates(candidates),
        "main_text": main_text,
        "page_title": page_title,
        "blocked": blocked,
        "expired": expired,
        "js_only": False,
        "offsite_apply": offsite_apply,
    }


# ---------------------------------------------------------------------------
# Fetching + per-job decision
# ---------------------------------------------------------------------------

def _new_session():
    session = requests.Session()
    session.headers.update(REQUEST_HEADERS)
    try:
        session.max_redirects = 5
    except Exception:
        pass
    return session


_HOST_THROTTLE_LOCK = threading.Lock()
_HOST_LAST_FETCH = {}


def _throttle_linkedin(url, min_interval=0.8):
    host = _hostname(url)
    if not _host_matches(host, "linkedin.com"):
        return
    with _HOST_THROTTLE_LOCK:
        now = time.monotonic()
        wait = _HOST_LAST_FETCH.get(host, 0.0) + min_interval - now
        if wait > 0:
            time.sleep(wait)
        _HOST_LAST_FETCH[host] = time.monotonic()


def fetch_page(url, timeout=DEFAULT_TIMEOUT, session=None):
    """Fetch one public HTML page, returning a dict (never raises)."""
    safe = _safe_http_url(url)
    if not safe:
        return {"error": "invalid_or_blocked_url", "url": url, "html": "",
                "status": 0, "final_url": ""}
    if _is_search_results_url(safe):
        return {"error": "search_results_page", "url": safe, "html": "",
                "status": 0, "final_url": safe}
    own = session is None
    if own:
        session = _new_session()
    fetch_url = _fetch_target(safe)
    is_linkedin = _host_matches(_hostname(safe), "linkedin.com")
    try:
        _throttle_linkedin(fetch_url)
        resp = session.get(
            fetch_url, timeout=(4.5, float(timeout)),
            allow_redirects=True, headers=REQUEST_HEADERS,
        )
        status = int(resp.status_code)
        if is_linkedin and status == 429:
            time.sleep(1.5)
            _throttle_linkedin(fetch_url)
            resp = session.get(
                fetch_url, timeout=(4.5, float(timeout)),
                allow_redirects=True, headers=REQUEST_HEADERS,
            )
            status = int(resp.status_code)
            if status == 429 and fetch_url != safe:
                # Guest API throttled — try the public job page once.
                _throttle_linkedin(safe)
                fallback_resp = session.get(
                    safe, timeout=(4.5, float(timeout)),
                    allow_redirects=True, headers=REQUEST_HEADERS,
                )
                if int(fallback_resp.status_code) == 200:
                    resp = fallback_resp
                    status = 200
        final_url = resp.url or fetch_url
        if status in (401, 403, 407, 429, 451, 999):
            return {"error": f"http_{status}", "url": safe, "html": "",
                    "status": status, "final_url": final_url}
        if status >= 400:
            return {"error": f"http_{status}", "url": safe, "html": "",
                    "status": status, "final_url": final_url}
        html = resp.text or ""
        if len(html) > MAX_PAGE_CHARS:
            html = html[:MAX_PAGE_CHARS]
        if not html.strip():
            return {"error": "empty_response", "url": safe, "html": "",
                    "status": status, "final_url": final_url}
        return {"error": "", "url": safe, "html": html,
                "status": status, "final_url": final_url}
    except requests.Timeout:
        return {"error": "timeout", "url": safe, "html": "", "status": 0,
                "final_url": ""}
    except requests.RequestException as exc:
        return {"error": f"request_error:{exc.__class__.__name__}", "url": safe,
                "html": "", "status": 0, "final_url": ""}
    finally:
        if own:
            session.close()


def job_fingerprint(job):
    """Stable fingerprint of the inputs that affect method detection."""
    parts = [
        DETECTOR_VERSION,
        str(job.get("title") or ""),
        str(job.get("description") or ""),
        str(job.get("url") or ""),
        str(job.get("direct_url") or ""),
        str(job.get("direct_url_status") or ""),
    ]
    blob = "\x1f".join(parts).encode("utf-8", "replace")
    return hashlib.sha256(blob).hexdigest()


_STRONG_EMAIL_KINDS = {
    "page_email_address", "description_email_address",
    "page_mailto", "description_mailto",
    "page_cfemail", "description_cfemail",
    "jsonld_application_contact", "jsonld_application_email",
    "page_apply_by_email", "description_apply_by_email",
    "page_subject_line", "description_subject_line",
    "page_email_instruction", "description_email_instruction",
}


def _decide_method(evidence):
    evidence = _dedupe_evidence(evidence)
    scores = {"email": 0.0, "form": 0.0, "mixed": 0.0}
    counts = {"email": 0, "form": 0, "mixed": 0}
    for item in evidence:
        channel = item["channel"]
        scores[channel] = max(scores[channel], float(item.get("weight") or 0))
        counts[channel] += 1
    for channel in ("email", "form", "mixed"):
        if counts[channel] > 1:
            scores[channel] = min(
                0.95, scores[channel] + 0.05 * min(2, counts[channel] - 1)
            )
    email_score = scores["email"]
    form_score = scores["form"]
    mixed_score = scores["mixed"]
    threshold = 0.20
    strong_email = max(
        (float(ev.get("weight") or 0) for ev in evidence
         if ev.get("channel") == APPLICATION_METHOD_EMAIL
         and ev.get("kind") in _STRONG_EMAIL_KINDS),
        default=0.0,
    )
    if mixed_score >= 0.30:
        method = APPLICATION_METHOD_MIXED
        confidence = mixed_score
    elif strong_email >= 0.40 and email_score >= 0.40:
        # Explicit employer email instructions (address, mailto, subject-line
        # or "by email") describe a usable channel even when the board also
        # renders its own generic login/upload widget.
        method = APPLICATION_METHOD_EMAIL
        confidence = max(email_score, strong_email)
    elif form_score >= 0.40 and strong_email < 0.40:
        method = APPLICATION_METHOD_FORM
        confidence = form_score
    elif email_score >= threshold and email_score >= form_score:
        method = APPLICATION_METHOD_EMAIL
        confidence = email_score
    elif form_score >= threshold:
        method = APPLICATION_METHOD_FORM
        confidence = form_score
    else:
        method = APPLICATION_METHOD_UNKNOWN
        confidence = 0.0
    return method, round(min(0.99, max(0.0, confidence)), 3), {
        "email": round(email_score, 3),
        "form": round(form_score, 3),
        "mixed": round(mixed_score, 3),
    }


def detect_application_method(job, fetch=True, timeout=DEFAULT_TIMEOUT,
                              session=None, max_fetches=MAX_FETCHES_PER_JOB):
    """Return a full method analysis for one job dict/row.

    ``fetch=False`` performs description-only analysis (no network).
    """
    if job is None:
        job = {}
    source_url = str(job.get("url") or "").strip()
    direct_url = str(job.get("direct_url") or "").strip()
    description = str(job.get("description") or "")
    title = str(job.get("title") or "")
    source_name = str(job.get("source") or "")

    desc_analysis = analyze_text(description, source="description")
    evidence = list(desc_analysis["evidence"])
    candidates = list(desc_analysis["candidates"])
    inspected_urls = []
    fetch_errors = []
    notes = []
    visited = set()
    fetched_count = 0
    wrapper_urls = set()
    wrapper_external_target = False

    roots = []
    effective = _safe_http_url(direct_url) if direct_url else ""
    safe_source = _safe_http_url(source_url)
    has_external_target = bool(
        effective and safe_source and effective != safe_source
    ) or bool(effective and not safe_source)
    pattern = pattern_kind(
        source_name, source_url, effective if has_external_target else ""
    )
    direct_status = str(job.get("direct_url_status") or "").strip().lower()
    if direct_status in (STATUS_EXPIRED, STATUS_REMOVED):
        note = (
            "Posting expired; application method not classified"
            if direct_status == STATUS_EXPIRED
            else "Posting removed; application method not classified"
        )
        return {
            "method": APPLICATION_METHOD_UNKNOWN,
            "confidence": 0.0,
            "scores": {"email": 0.0, "form": 0.0, "mixed": 0.0},
            "evidence": [],
            "inspected_urls": [],
            "fetch_errors": [],
            "notes": [note],
            "fingerprint": job_fingerprint(job),
            "title": title,
            "source_pattern": pattern,
        }
    if effective and effective != safe_source:
        roots.append(effective)
    if safe_source and safe_source not in roots:
        roots.append(safe_source)
    # Deduplicate unfetchable roots but still record why.
    queue = []
    for url in roots:
        queue.append({"url": url, "depth": 0, "priority": 100,
                      "reason": "posting_url"})
    for item in candidates:
        queue.append({
            "url": item["url"], "depth": 1,
            "priority": int(item.get("priority") or 0),
            "reason": item.get("reason") or "description_link",
        })

    own_session = None
    close_session = False
    if fetch:
        own_session = session
        if own_session is None:
            own_session = _new_session()
            close_session = True
    try:
        while queue:
            # Pick highest-priority unvisited candidate.
            queue.sort(key=lambda x: (-int(x.get("priority") or 0),
                                      int(x.get("depth") or 0)))
            item = queue.pop(0)
            url = item.get("url") or ""
            if not url or url in visited:
                continue
            visited.add(url)
            if url.lower().startswith("mailto:"):
                for address in _extract_emails(url):
                    evidence.extend(_analyze_mailto_anchor(address, url))
                continue
            safe = _safe_http_url(url)
            if not safe:
                continue
            if not fetch:
                continue
            if _is_search_results_url(safe):
                fetch_errors.append(f"{safe}:search_results_page")
                notes.append("Skipped search-results URL; analyzed description instead")
                continue
            if fetched_count >= int(max_fetches or MAX_FETCHES_PER_JOB):
                break
            if item.get("depth", 0) > 0 and not _is_likely_apply_target(
                    safe, safe_source or effective or safe):
                continue
            # Once we have decisive page-level evidence from the target
            # chain, stop following secondary links. Evidence from an
            # upstream wrapper page (e.g. its decoy on-site form) must not
            # prevent checking an exposed external apply destination.
            has_strong = any(
                float(ev.get("weight") or 0) >= 0.52
                and ev.get("source") == "page"
                and (not ev.get("page_url")
                     or ev.get("page_url") not in wrapper_urls)
                for ev in evidence
            )
            if item.get("depth", 0) > 0 and has_strong:
                continue
            if item.get("depth", 0) > 2:
                continue
            result = fetch_page(safe, timeout=timeout, session=own_session)
            fetched_count += 1
            if result.get("error"):
                fetch_errors.append(f"{safe}:{result['error']}")
                continue
            final_url = result.get("final_url") or safe
            if item.get("depth", 0) == 0 and safe == safe_source:
                wrapper_urls.add(safe)
                if final_url == safe or _hostname(final_url) == _hostname(safe):
                    wrapper_urls.add(final_url)
            if final_url not in inspected_urls:
                inspected_urls.append(final_url)
            page_analysis = analyze_html(result.get("html") or "", final_url)
            if page_analysis.get("blocked"):
                fetch_errors.append(f"{final_url}:challenge_page")
                continue
            if page_analysis.get("expired"):
                notes.append(f"Expired/unavailable page: {final_url}")
                continue
            if page_analysis.get("js_only"):
                notes.append(f"JS-only page (no readable HTML): {final_url}")
            if page_analysis.get("offsite_apply"):
                notes.append(
                    "Offsite/platform apply control; external destination "
                    "not exposed in page HTML"
                )
            for ev in page_analysis["evidence"]:
                tagged = dict(ev)
                tagged["page_url"] = final_url
                evidence.append(tagged)
            # Add newly discovered apply candidates at next depth. Only follow
            # links with meaningful apply context; cap queue growth.
            if item.get("depth", 0) < 2:
                new_candidates = page_analysis.get("candidates") or []
                if (item.get("depth", 0) == 0
                        and safe == safe_source):
                    for cand in new_candidates:
                        cand_url = cand.get("url") or ""
                        if cand_url and _is_external_link(cand_url, final_url):
                            wrapper_external_target = True
                for cand in new_candidates[:6]:
                    cand_url = cand.get("url")
                    if not cand_url or cand_url in visited:
                        continue
                    if int(cand.get("priority") or 0) < 55:
                        continue
                    queue.append({
                        "url": cand_url,
                        "depth": int(item.get("depth", 0)) + 1,
                        "priority": int(cand.get("priority") or 0) - 5,
                        "reason": cand.get("reason") or "page_link",
                    })
                # If page has no apply links/forms/emails, its visible text
                # may still have supplied generic apply instructions.
            if len(inspected_urls) >= max_fetches:
                break
    finally:
        if close_session and own_session is not None:
            own_session.close()

    # Source-pattern filtering:
    # - When a real external posting target was resolved from an aggregator
    #   wrapper, classify from the target chain only (plus explicit email/mixed
    #   instructions in the stored description). Wrapper widgets/links do not
    #   prove the target method; a JS-only/blocked/expired target stays Unknown.
    # - Without an external target, the source listing page itself is the
    #   posting (platform apply, email instructions, or direct ATS page).
    if has_external_target or wrapper_external_target:
        target_evidence = [
            ev for ev in evidence
            if ev.get("page_url") and ev["page_url"] not in wrapper_urls
        ]
        desc_email_mixed = [
            ev for ev in evidence
            if not ev.get("page_url")
            and ev.get("channel") in (APPLICATION_METHOD_EMAIL,
                                      APPLICATION_METHOD_MIXED)
        ]
        # An aggregator listing may itself explicitly instruct applicants to
        # send their CV/application by email even when an external link/widget
        # also exists. Keep explicit email/mixed evidence from the wrapper page
        # while discarding wrapper platform/decoy form evidence.
        wrapper_email_mixed = [
            ev for ev in evidence
            if ev.get("page_url") in wrapper_urls
            and ev.get("channel") in (APPLICATION_METHOD_EMAIL,
                                      APPLICATION_METHOD_MIXED)
        ]
        evidence = target_evidence + desc_email_mixed + wrapper_email_mixed

    evidence = _dedupe_evidence(evidence)
    method, confidence, scores = _decide_method(evidence)
    return {
        "method": method,
        "confidence": confidence,
        "scores": scores,
        "evidence": evidence[:16],
        "inspected_urls": inspected_urls[:8],
        "fetch_errors": fetch_errors[:10],
        "notes": list(dict.fromkeys(notes))[:5],
        "fingerprint": job_fingerprint(job),
        "title": title,
        "source_pattern": pattern,
    }


# ---------------------------------------------------------------------------
# Database enrichment / cached reads
# ---------------------------------------------------------------------------

def _parse_analysis_json(raw):
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(str(raw))
        return value if isinstance(value, dict) else None
    except (ValueError, TypeError):
        return None


def _serialize_analysis(result):
    return json.dumps({
        "method": result.get("method"),
        "confidence": result.get("confidence"),
        "scores": result.get("scores") or {},
        "evidence": result.get("evidence") or [],
        "inspected_urls": result.get("inspected_urls") or [],
        "fetch_errors": result.get("fetch_errors") or [],
        "notes": result.get("notes") or [],
    }, ensure_ascii=False)


def application_method_label(method):
    return APPLICATION_METHOD_LABELS.get(
        method, APPLICATION_METHOD_LABELS[APPLICATION_METHOD_UNKNOWN]
    )


def application_method_tooltip(evidence, method=None, notes=None,
                               fetch_errors=None):
    """One-line human-readable reason shown as a hover/help note."""
    items = [ev for ev in (evidence or []) if isinstance(ev, dict)]
    if method in (APPLICATION_METHOD_EMAIL, APPLICATION_METHOD_FORM,
                  APPLICATION_METHOD_MIXED):
        preferred = [ev for ev in items if ev.get("channel") == method]
        if preferred:
            items = preferred
    if not items:
        if method == APPLICATION_METHOD_UNKNOWN:
            trouble = " ".join(
                [str(x) for x in (fetch_errors or [])]
                + [str(x) for x in (notes or [])]
            ).lower()
            if re.search(r"\bremoved\b", trouble):
                return "Posting removed; method not determined"
            if re.search(r"expired|no longer available", trouble):
                return "Posting appears expired or unavailable"
            if re.search(r"offsite|destination not exposed", trouble):
                return ("Offsite apply controlled by the platform; external "
                        "link not exposed in public HTML")
            if re.search(r"js[- ]only|no readable html", trouble):
                return "Posting page is JS-only/unreadable; method not determined"
            if re.search(r"http_(?:401|403|429|451|999)|challenge|blocked|"
                         r"rate.?limit|timeout|request_error", trouble):
                return ("Posting page unavailable (blocked/rate-limited); "
                        "method not determined")
            return "No application method found in posting or links"
        return ""
    items = sorted(items, key=lambda ev: -float(ev.get("weight") or 0))
    parts = []

    def _label(ev):
        kind = str(ev.get("kind") or "")
        detail = re.sub(r"\s+", " ", str(ev.get("detail") or "")).strip()
        emails = []
        if ev.get("email"):
            emails = _extract_emails(str(ev.get("email")))
        if not emails:
            emails = _extract_emails(detail)
        email = emails[0] if emails else ""
        channel = ev.get("channel")
        if channel == APPLICATION_METHOD_MIXED:
            return "Posting offers both email and online application"
        if kind in ("page_mailto", "description_mailto"):
            return f"Mailto link {email}" if email else "Mailto link in posting"
        if kind in ("page_cfemail", "description_cfemail"):
            return f"Protected application email {email}" if email else "Protected application email"
        if kind in ("page_email_address", "description_email_address"):
            return f"Application email {email}" if email else "Application email in posting"
        if kind in ("jsonld_application_contact", "jsonld_application_email"):
            return f"JobPosting contact email {email}" if email else "JobPosting contact email"
        if kind in ("page_email_instruction", "description_email_instruction",
                    "page_apply_by_email", "description_apply_by_email"):
            return "Email application instructions"
        if kind in ("page_subject_line", "description_subject_line"):
            return "Email subject-line instructions"
        if kind in ("page_send_document", "description_send_document"):
            return "Send-CV instruction in the description"
        if kind == "page_application_form":
            return "Application form on the posting"
        if kind == "page_platform_onsite_apply":
            label = "LinkedIn" if ev.get("platform") == "linkedin" else "Platform"
            return f"{label} onsite apply (online form)"
        if kind == "page_platform_offsite_apply":
            label = "LinkedIn" if ev.get("platform") == "linkedin" else "Platform"
            return f"{label} apply (online form; destination behind sign-in)"
        if kind in ("page_apply_link", "page_apply_control"):
            return "Apply button/link on the posting"
        if kind in ("page_form_instruction", "description_form_instruction",
                    "page_apply_instruction", "description_apply_instruction"):
            return "Online application instructions"
        if kind in ("page_apply_url", "description_apply_url",
                    "page_embedded_form", "page_embedded_apply_destination",
                    "jsonld_direct_apply", "jsonld_apply_url"):
            return "Online application link"
        if detail:
            return detail[:110].rstrip() + ("…" if len(detail) > 110 else "")
        return ""

    for ev in items:
        label = _label(ev)
        if label and label not in parts:
            parts.append(label)
        if len(parts) >= 2:
            break
    return " · ".join(parts)

def description_method_result(job):
    """Fast description-only analysis (used for reads before backfill)."""
    result = analyze_text(
        str((job or {}).get("description") or ""), source="description"
    )
    method, confidence, scores = _decide_method(result["evidence"])
    analysis = {
        "method": method,
        "confidence": confidence,
        "scores": scores,
        "evidence": result["evidence"][:16],
        "inspected_urls": [],
        "fetch_errors": [],
        "notes": ["page not fetched; description-only fallback"],
    }
    # When there is no evidence, avoid fabricating an online-form label.
    return analysis


def resolve_application_method(job, row=None):
    """Return stored analysis when fresh, else description-only fallback.

    ``row`` may be a sqlite Row/dict carrying ``application_method*`` columns.
    The returned dict always has ``method``, ``label``, ``confidence``,
    ``evidence`` and ``fresh`` fields.
    """
    job = job or {}
    fp = job_fingerprint(job)
    stored = None
    stored_method = None
    stored_confidence = None
    stored_fp = None
    stored_checked = None
    if row is not None:
        try:
            keys = row.keys()
        except AttributeError:
            keys = row if isinstance(row, dict) else []
        def _get(name):
            try:
                return row[name]
            except (KeyError, IndexError, TypeError):
                return None
        stored_method = _get("application_method")
        stored_confidence = _get("application_method_confidence")
        stored_fp = _get("application_method_fingerprint")
        stored_checked = _get("application_method_checked_at")
        stored = _parse_analysis_json(_get("application_method_evidence"))
    if stored_method in APPLICATION_METHOD_VALUES and stored_fp == fp:
        analysis = stored or {}
        evidence = analysis.get("evidence") if isinstance(analysis, dict) else []
        analysis = dict(analysis or {})
        analysis.update({
            "method": stored_method,
            "confidence": float(stored_confidence or 0.0),
            "evidence": evidence if isinstance(evidence, list) else [],
            "inspected_urls": analysis.get("inspected_urls") or [],
            "fetch_errors": analysis.get("fetch_errors") or [],
            "notes": analysis.get("notes") or [],
            "checked_at": stored_checked,
            "fresh": True,
        })
        analysis["label"] = application_method_label(stored_method)
        return analysis
    analysis = description_method_result(job)
    analysis["checked_at"] = None
    analysis["fresh"] = False
    analysis["label"] = application_method_label(analysis["method"])
    return analysis


def enrich_database_methods(db_path, force=False, dry_run=False,
                            max_workers=DEFAULT_WORKERS,
                            timeout=DEFAULT_TIMEOUT, refresh_days=REFRESH_DAYS,
                            source=None, limit=None, urls=None, log=None):
    """Detect and cache application methods for jobs in ``db_path``.

    Returns aggregate stats. Rows are skipped when a fresh fingerprint-matching
    result is already stored (unless ``force``).
    """
    log = log or lgr
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        rows = conn.execute(
            """SELECT url, title, description, source, direct_url,
                      direct_url_status, application_method,
                      application_method_confidence,
                      application_method_evidence,
                      application_method_checked_at,
                      application_method_fingerprint
               FROM jobs"""
        ).fetchall()
        if source:
            wanted = str(source).strip().lower()
            rows = [r for r in rows if (r["source"] or "").strip().lower() == wanted]
        if urls is not None:
            wanted_urls = {str(u) for u in urls}
            rows = [r for r in rows if r["url"] in wanted_urls]
        now = datetime.now(timezone.utc)
        now_str = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        cutoff_normal = (now - timedelta(days=max(0, int(refresh_days)))).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        cutoff_unknown = (now - timedelta(days=UNKNOWN_RETRY_DAYS)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        todo = []
        skipped = 0
        for row in rows:
            job = dict(row)
            fp = job_fingerprint(job)
            if not force and job.get("application_method") in APPLICATION_METHOD_VALUES:
                checked = str(job.get("application_method_checked_at") or "")
                cutoff = (cutoff_unknown
                          if job.get("application_method") == APPLICATION_METHOD_UNKNOWN
                          else cutoff_normal)
                if job.get("application_method_fingerprint") == fp and checked >= cutoff:
                    skipped += 1
                    continue
            todo.append(job)
            if limit and len(todo) >= int(limit):
                break

        stats = {
            "checked": 0,
            "skipped_cached": skipped,
            "by_method": {"email": 0, "form": 0, "mixed": 0, "unknown": 0},
            "by_source": {},
            "updated": 0,
            "fetch_failures": 0,
            "page_inspected": 0,
            "dry_run": bool(dry_run),
        }
        if not todo:
            log.info("Application methods: nothing to check (%d cached skipped)", skipped)
            return stats

        log.info("Application methods: checking %d jobs (%d cached skipped)...",
                 len(todo), skipped)

        def _work(job):
            session = _new_session()
            try:
                result = detect_application_method(
                    job, fetch=True, timeout=timeout, session=session
                )
                return job["url"], result
            finally:
                session.close()

        results = {}
        workers = max(1, min(int(max_workers or DEFAULT_WORKERS), 12, len(todo)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_work, job) for job in todo]
            for fut in as_completed(futures):
                try:
                    url, result = fut.result()
                except Exception as exc:  # defensive
                    log.warning("Application method check failed: %s", exc)
                    continue
                results[url] = result

        for job in todo:
            url = job["url"]
            result = results.get(url)
            if not result:
                continue
            stats["checked"] += 1
            method = result.get("method") or APPLICATION_METHOD_UNKNOWN
            stats["by_method"][method] = stats["by_method"].get(method, 0) + 1
            src = (job.get("source") or "Unknown").strip() or "Unknown"
            bucket = stats["by_source"].setdefault(src, {
                "checked": 0, "email": 0, "form": 0,
                "mixed": 0, "unknown": 0
            })
            bucket["checked"] += 1
            bucket[method] = bucket.get(method, 0) + 1
            if result.get("inspected_urls"):
                stats["page_inspected"] += 1
            if result.get("fetch_errors") and not result.get("inspected_urls"):
                stats["fetch_failures"] += 1
            if dry_run:
                continue
            conn.execute(
                """UPDATE jobs SET application_method=?,
                       application_method_confidence=?,
                       application_method_evidence=?,
                       application_method_checked_at=?,
                       application_method_fingerprint=?
                   WHERE url=?""",
                (
                    method,
                    float(result.get("confidence") or 0.0),
                    _serialize_analysis(result),
                    now_str,
                    result.get("fingerprint") or job_fingerprint(job),
                    url,
                ),
            )
            stats["updated"] += 1
        if not dry_run:
            conn.commit()
        log.info(
            "Application methods done: checked=%d email=%d form=%d mixed=%d "
            "unknown=%d updated=%d fetch_failures=%d%s",
            stats["checked"], stats["by_method"].get("email", 0),
            stats["by_method"].get("form", 0),
            stats["by_method"].get("mixed", 0),
            stats["by_method"].get("unknown", 0),
            stats["updated"], stats["fetch_failures"],
            " (dry-run)" if dry_run else "",
        )
        return stats
    finally:
        conn.close()
