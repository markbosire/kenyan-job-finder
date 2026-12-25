"""Lightweight posting-page metadata, matching and expiry validation.

Used by GoogleJobs link resolution and other aggregator resolvers to verify
that a discovered URL is a real posting for the expected title/company and is
not expired, removed or a search/challenge page. Requests/BeautifulSoup only.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import unicodedata
from datetime import datetime, timezone
from difflib import SequenceMatcher

from bs4 import BeautifulSoup

_WS_RE = re.compile(r"\s+")

_EXPIRED_TEXT_RE = re.compile(
    r"(?:oops!?\s+it\s+seems\s+this\s+job\b[^.]{0,90}\bhas\s+expired\b|"
    r"\bthis\s+(?:job|listing|vacancy|position)\b[^.]{0,90}\b"
    r"(?:has\s+expired|is\s+no\s+longer\s+available)\b|"
    r"\b(?:job|listing|vacancy|position)\b[^.]{0,90}\bhas\s+expired\b|"
    r"\bno\s+longer\s+accepts?\s+applications\b|"
    r"\bapplications?\s+(?:are|is|have|has)\s+closed\b|"
    r"\bposition\s+has\s+been\s+filled\b|\bvacancy\s+has\s+closed\b|"
    r"\bjob\s+is\s+closed\b|"
    r"\bapplications?\s+deadline\s+(?:has\s+)?expired\b|"
    r"\bdeadline\s+has\s+expired\b|"
    r"\bthe\s+job\s+is\s+no\s+longer\s+available\b|"
    r"\bjob\s+description\b[^.]{0,80}\bno\s+longer\s+available\b)",
    re.I,
)
_NOT_FOUND_RE = re.compile(
    r"(?:\bjob\s+not\s+found\b|\bpage\s+not\s+found\b|\b404\s+not\s+found\b|"
    r"\bthis\s+(?:job|listing)\s+(?:does\s+not\s+exist|was\s+not\s+found)\b|"
    r"\bno\s+longer\s+exists\b)",
    re.I,
)
# Taleo/SaaS ATS "requisition unavailable" pages render a hidden navigation
# form whose action/page id marks the requisition as gone.
_UNAVAILABLE_MARKER_RE = re.compile(
    r"(?:action\s*=\s*[\"'][^\"']*unavailablerequisition\.ftl|"
    r"value\s*=\s*[\"']unavaibleRequisitionPage[\"'])",
    re.I,
)
_BLOCKED_RE = re.compile(
    r"(?:just\s+a\s+moment|attention\s+required|verify\s+you\s+are\s+human|"
    r"verify\s+that\s+you(?:'|’)?re\s+not\s+a\s+robot|not\s+a\s+robot|"
    r"unusual\s+traffic|access\s+denied|captcha|cf-chl|checking\s+your\s+browser|"
    r"security\s+check|enable\s+javascript)",
    re.I,
)

_COMPANY_STOP_TOKENS = {
    "ltd", "limited", "llc", "inc", "incorporated", "plc", "group",
    "holdings", "company", "co", "corp", "corporation", "international",
    "global", "africa", "kenya", "nairobi", "services", "solutions",
    "technologies", "technology", "tech", "systems", "software", "consulting",
    "consultants", "recruitment", "agency", "staffing", "management",
    "capital", "finance", "financial", "bank", "insurance", "microfinance",
    "foundation", "trust", "initiative", "programme", "program", "project",
    "partners", "associates", "make", "it", "possible", "the", "and", "of",
    "for", "on", "in", "at", "to",
}


def clean_text(value):
    return _WS_RE.sub(" ", str(value or "")).strip()


def norm_loose(value):
    text = html_lib.unescape(str(value or "")).lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def company_core_tokens(value):
    tokens = [t for t in norm_loose(value).split()
              if len(t) > 1 and t not in _COMPANY_STOP_TOKENS]
    if not tokens:
        tokens = [t for t in norm_loose(value).split() if len(t) > 1]
    return set(tokens)


def companies_compatible(left, right):
    if not left or not right:
        return False
    if norm_loose(left) == norm_loose(right):
        return True
    l_tokens = company_core_tokens(left)
    r_tokens = company_core_tokens(right)
    if not l_tokens or not r_tokens:
        return False
    shared = l_tokens & r_tokens
    if not shared:
        return False
    if l_tokens <= r_tokens or r_tokens <= l_tokens:
        return True
    return any(len(token) >= 4 for token in shared)


def title_similarity(left, right):
    l_norm, r_norm = norm_loose(left), norm_loose(right)
    if not l_norm or not r_norm:
        return 0.0
    if l_norm == r_norm:
        return 1.0
    ratio = SequenceMatcher(None, l_norm, r_norm).ratio()
    l_tokens, r_tokens = set(l_norm.split()), set(r_norm.split())
    shorter = l_tokens if len(l_tokens) <= len(r_tokens) else r_tokens
    if len(shorter) >= 2 and (l_tokens <= r_tokens or r_tokens <= l_tokens):
        ratio = max(ratio, 0.93)
    return ratio


def _parse_datetime(value):
    if not value:
        return None
    raw = str(value).strip()
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y"):
        try:
            target = raw[:10] if fmt == "%Y-%m-%d" else raw
            return datetime.strptime(target, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _walk_json(obj):
    yield obj
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk_json(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_json(value)


def _extract_jobposting(soup):
    for script in soup.find_all(
            "script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for obj in _walk_json(data):
            if not isinstance(obj, dict):
                continue
            typ = obj.get("@type")
            types = typ if isinstance(typ, list) else [typ]
            if any(str(x).lower() == "jobposting" for x in types if x):
                return obj
    return None


def _jsonld_location(obj):
    loc = obj.get("jobLocation")
    if isinstance(loc, list):
        loc = loc[0] if loc else None
    if not isinstance(loc, dict):
        return ""
    addr = loc.get("address")
    if isinstance(addr, dict):
        parts = [
            addr.get("addressLocality"),
            addr.get("addressRegion"),
            addr.get("addressCountry"),
        ]
        if isinstance(parts[2], dict):
            parts[2] = parts[2].get("name")
        return ", ".join(str(p).strip() for p in parts if p)
    if isinstance(addr, str):
        return addr.strip()
    return clean_text(loc.get("name"))


def _jsonld_company(obj):
    org = obj.get("hiringOrganization")
    if isinstance(org, dict):
        return clean_text(org.get("name"))
    if isinstance(org, str):
        return clean_text(org)
    return ""


def _description_text(value):
    raw = str(value or "")
    if not raw.strip():
        return ""
    soup = BeautifulSoup(raw, "lxml")
    return "\n".join(
        line for line in (clean_text(x) for x in soup.get_text("\n").splitlines())
        if line
    )


def parse_posting_html(html, url="", now=None):
    """Extract identity/status fields from a posting page."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    soup = BeautifulSoup(html or "", "lxml")
    page_title = ""
    if soup.title and soup.title.get_text(strip=True):
        page_title = clean_text(soup.title.get_text(" ", strip=True))
    h1 = ""
    h1_el = soup.find("h1")
    if h1_el:
        h1 = clean_text(h1_el.get_text(" ", strip=True))
    og_title = ""
    for meta in soup.find_all("meta"):
        key = (meta.get("property") or meta.get("name") or "").lower()
        if key in ("og:title", "twitter:title"):
            og_title = clean_text(meta.get("content"))
            if og_title:
                break
    text = clean_text(soup.get_text(" ", strip=True))
    info = {
        "url": url,
        "page_title": page_title,
        "h1": h1,
        "og_title": og_title,
        "title": "",
        "company": "",
        "location": "",
        "description": "",
        "date_posted": "",
        "valid_through": "",
        "expired": False,
        "missing": False,
        "blocked": False,
        "text_excerpt": text[:4000],
    }
    short_text = f"{page_title} {text[:2500]}"
    if _BLOCKED_RE.search(short_text) and len(text) < 700:
        info["blocked"] = True
        return info
    if _NOT_FOUND_RE.search(page_title) or _NOT_FOUND_RE.search(text[:500]):
        info["missing"] = True
        info["expired"] = True
        return info
    if _EXPIRED_TEXT_RE.search(short_text) or _UNAVAILABLE_MARKER_RE.search(
            html or ""):
        info["expired"] = True

    obj = _extract_jobposting(soup)
    if obj:
        info["title"] = clean_text(obj.get("title"))
        info["company"] = _jsonld_company(obj)
        info["location"] = _jsonld_location(obj)
        info["description"] = _description_text(obj.get("description"))
        posted = _parse_datetime(obj.get("datePosted"))
        if posted:
            info["date_posted"] = posted.date().isoformat()
        valid = _parse_datetime(obj.get("validThrough"))
        if valid:
            info["valid_through"] = valid.date().isoformat()
            if valid < now:
                info["expired"] = True

    # Page-text expires/deadline hints (e.g. MyJobMag "Expires: 31 Dec 2026").
    if not info["expired"]:
        m = re.search(
            r"\bExpires?\s*:\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})",
            text, re.I,
        )
        if m:
            parsed = _parse_datetime(clean_text(m.group(1)))
            if parsed:
                info["valid_through"] = parsed.date().isoformat()
                if parsed < now:
                    info["expired"] = True
    return info


def _candidate_titles(info):
    out = []
    for value in (info.get("title"), info.get("h1"), info.get("og_title"),
                  info.get("page_title")):
        value = clean_text(value)
        if value and value not in out:
            out.append(value)
    return out


def _company_candidates(info):
    out = []
    if info.get("company"):
        out.append(info["company"])
    for value in (info.get("page_title"), info.get("h1"),
                  info.get("og_title")):
        text = clean_text(value)
        if not text:
            continue
        # "Role at Company | Site" / "Role - Company"
        m = re.search(r"\bat\s+([^|–—\-]{2,80})", text, re.I)
        if m:
            out.append(clean_text(m.group(1)))
        for sep in ("|", "–", "—"):
            if sep in text:
                tail = clean_text(text.split(sep)[-1])
                if tail:
                    out.append(tail)
    return out


def match_posting(info, expected_title, expected_company=""):
    """Return (verified, title_score, company_ok) for parsed page metadata."""
    titles = _candidate_titles(info)
    title_score = max(
        (title_similarity(expected_title, cand) for cand in titles),
        default=0.0,
    )
    companies = _company_candidates(info)
    if expected_company:
        company_ok = any(
            companies_compatible(expected_company, cand)
            for cand in companies if cand
        )
        if not company_ok:
            # Fall back to company tokens appearing in the page title/h1.
            page_blob = " ".join(titles)
            expected_tokens = company_core_tokens(expected_company)
            company_ok = bool(expected_tokens) and all(
                tok in norm_loose(page_blob) for tok in expected_tokens
            )
    else:
        company_ok = True
    verified = bool(title_score >= 0.72 and company_ok)
    return verified, round(title_score, 3), bool(company_ok)


def classify_posting(info, status_code=200, expected_title="",
                     expected_company=""):
    """Classify a fetched candidate page as active/expired/removed/blocked."""
    result = {
        "exists": False,
        "expired": False,
        "removed": False,
        "blocked": False,
        "verified": False,
        "title_score": 0.0,
        "company_ok": False,
        "reason": "",
    }
    if status_code in (404, 410):
        result.update(removed=True, reason=f"http_{status_code}")
        return result
    if status_code >= 400:
        result["reason"] = f"http_{status_code}"
        return result
    if info.get("blocked"):
        result.update(blocked=True, reason="challenge_page")
        return result
    if info.get("missing"):
        result.update(removed=True, reason="posting_not_found")
        return result
    verified, title_score, company_ok = match_posting(
        info, expected_title, expected_company
    )
    result.update(
        verified=verified,
        title_score=title_score,
        company_ok=company_ok,
    )
    if info.get("expired"):
        result.update(expired=True, reason="posting_expired")
        return result
    if not verified:
        result.update(removed=True, reason="title_company_mismatch")
        return result
    result.update(exists=True, reason="active_posting")
    return result
