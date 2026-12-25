"""Resolve a job's stored URL to the most direct public posting link.

Some sources are aggregators that wrap original postings behind their own job
page.  This module fetches the *public* page (no user cookies, no login, no
paywall/CAPTCHA bypass) and looks for a direct employer/ATS/original-board link
via JobPosting JSON-LD, embedded apply URLs, redirects, and apply anchors.
Results are cached in SQLite so the UI can open the direct link without a
per-request fetch.

Safety boundaries:
- Only http(s) URLs are considered.
- Private/localhost hosts are rejected.
- Social/share/login/registration links are ignored.
- No credentials or authenticated sessions are stored or replayed.
"""
from __future__ import annotations

import html as html_lib
import ipaddress
import json
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from posting_validation import classify_posting, match_posting, parse_posting_html
from provider_lookups import lookup_jobgether_job
from .db import get_db, init_db_conn

lgr = logging.getLogger()

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
}

DEFAULT_TIMEOUT = 10
DEFAULT_WORKERS = 6
REFRESH_DAYS = 14
BLOCKED_RETRY_DAYS = 1
SEARCH_REFRESH_DAYS = 7

STATUS_RESOLVED = "resolved"
STATUS_DIRECT = "direct"
STATUS_LOGIN_REQUIRED = "login_required"
STATUS_BLOCKED = "blocked"
STATUS_UNRESOLVED = "unresolved"
STATUS_ERROR = "error"
STATUS_EXPIRED = "expired"
STATUS_REMOVED = "removed"

# Social, sharing, auth, tracking and app-store hosts never count as a direct
# job posting target.
_BLOCKED_HOST_SUFFIXES = (
    "facebook.com", "fb.com", "fb.watch",
    "twitter.com", "x.com", "instagram.com", "threads.net",
    "youtube.com", "youtu.be", "tiktok.com", "pinterest.com",
    "wa.me", "whatsapp.com", "whatsapp.net", "t.me", "telegram.me",
    "telegram.org", "discord.gg", "discord.com",
    "play.google.com", "apps.apple.com", "itunes.apple.com",
    "doubleclick.net", "googletagmanager.com", "google-analytics.com",
    "gstatic.com", "fonts.googleapis.com", "fonts.gstatic.com",
    "accounts.google.com", "appleid.apple.com",
    "maps.google.com", "maps.app.goo.gl", "goo.gl", "maps.gstatic.com",
)
_BLOCKED_HOST_PREFIXES = ("login.", "auth.", "accounts.", "signin.")

_ATS_HOST_HINTS = (
    "greenhouse.io", "lever.co", "ashbyhq.com", "workday.com",
    "myworkdayjobs.com", "smartrecruiters.com", "applicantpro.com",
    "bamboohr.com", "recruitee.com", "jobvite.com", "icims.com",
    "successfactors.com", "oraclecloud.com", "taleo.net", "breezy.hr",
    "teamtailor.com", "personio.de", "personio.com", "workable.com",
    "careers-page.com", "applytojob.com", "csod.com", "typeform.com",
)

_LOGIN_PATH_RE = re.compile(
    r"/(?:login|signin|sign-in|sign_in|signup|sign-up|register|auth|"
    r"account|session/new|join|submit-resume)(?:/|$|\?)",
    re.I,
)
_NON_DIRECT_PATH_RE = re.compile(
    r"/(?:privacy|terms|legal|cookie|cookies|contact|contact-us|about|"
    r"about-us|faq|help|support|share|intent|employers?|candidates?|"
    r"blog|news|press|account|cv-services|guides?|job-tag|job-category|"
    r"remote-jobs|submit-resume|careers/join)(?:/|$|\?)",
    re.I,
)
_APPLY_TEXT_RE = re.compile(
    r"\b(?:apply(?:\s+(?:now|here|today|online|for|on|via|through))?|"
    r"postuler(?:\s+maintenant)?|postulez|candidater|"
    r"view\s+original(?:\s+job)?|original\s+(?:job|posting|listing)|"
    r"job\s+posting|view\s+job|go\s+to\s+(?:job|posting)|"
    r"continue\s+to\s+(?:job|application)|proceed\s+to\s+(?:job|application)|"
    r"start\s+application|apply\s+on\s+(?:the\s+)?(?:company|employer)'?s?\s+site|"
    r"apply\s+on\s+official\s+site|view\s+(?:the\s+)?official\s+(?:vacancy|posting|site)|"
    r"official\s+(?:vacancy|posting|site)|view\s+advert\s*(?:&|and)?\s*apply|"
    r"company\s+(?:site|website)|employer'?s?\s+(?:site|website)|"
    r"external\s+(?:link|posting)|direct\s+posting|see\s+(?:the\s+)?original)\b",
    re.I,
)
_NON_DIRECT_TEXT_RE = re.compile(
    r"\b(?:register|registration|sign\s*up|signup|sign\s*in|signin|"
    r"log\s*in|login|create\s+(?:an?\s+)?account|subscribe|newsletter|"
    r"share|tweet|whatsapp|telegram|join\s+(?:our\s+)?(?:channel|group)|"
    r"privacy|terms|cookie|contact\s+us|about\s+us|advertise|post\s+a\s+job)\b",
    re.I,
)
_APPLY_ATTR_RE = re.compile(r"(?:apply|postul|candidat|external|original|direct)", re.I)
_REDIRECT_PATH_RE = re.compile(
    r"/(?:redirect|redir|out|go|click|external|link|url|apply|apply-now|"
    r"visitor|job/redirect|jobs/redirect|away)(?:/|$)",
    re.I,
)
_EMBEDDED_URL_KEYS = (
    "applyUrl", "apply_url", "job_url_direct", "directUrl", "direct_url",
    "externalUrl", "external_url", "originalUrl", "original_url",
    "redirectUrl", "redirect_url", "applyLink", "apply_link",
)
_REDIRECT_QUERY_PARAMS = (
    "url", "u", "target", "redirect", "redirect_url", "redirect_uri",
    "dest", "destination", "to", "link", "out", "apply_url", "job_url",
    "external_url", "original_url", "return", "next",
)


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hostname(url):
    try:
        return (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _host_matches(host, suffix):
    return host == suffix or host.endswith("." + suffix)


def _is_safe_host(host):
    if not host:
        return False
    lower = host.lower().rstrip(".")
    if lower in ("localhost",) or lower.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(lower.strip("[]"))
        return not (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_multicast or ip.is_reserved or ip.is_unspecified)
    except ValueError:
        pass
    return True


def clean_url(raw, base_url=None):
    """Normalize a candidate URL, rejecting non-http/private/unsafe ones."""
    if raw is None:
        return None
    text = html_lib.unescape(str(raw)).strip().strip("\"'<> ")
    if not text or text.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    if text.startswith("//"):
        text = "https:" + text
    if base_url:
        try:
            text = urljoin(base_url, text)
        except ValueError:
            return None
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if not _is_safe_host(parsed.hostname):
        return None
    # Keep URL intact but drop fragments.
    fragmentless = parsed._replace(fragment="")
    return fragmentless.geturl()


_SEARCH_ENGINE_HOSTS = ("google.com", "bing.com", "duckduckgo.com",
                         "search.yahoo.com")


def is_search_results_url(url):
    """True for search-engine result/interstitial URLs (not posting pages)."""
    if not url:
        return False
    try:
        parsed = urlparse(str(url))
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        query = (parsed.query or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if any(_host_matches(host, suffix) for suffix in _SEARCH_ENGINE_HOSTS):
        return (path.startswith("/search") or path.startswith("/url")
                or "ibp=htl" in query or "ibp=htl" in str(url).lower())
    if host.startswith("google."):
        return path.startswith("/search") or "ibp=htl" in query
    return False


def _is_blocked_host(url):
    host = _hostname(url)
    if not host:
        return True
    if host.startswith(_BLOCKED_HOST_PREFIXES):
        return True
    for suffix in _BLOCKED_HOST_SUFFIXES:
        if _host_matches(host, suffix):
            return True
    # LinkedIn company/profile/share pages are not job targets (LinkedIn job
    # pages themselves are handled by the LinkedIn resolver).
    if _host_matches(host, "linkedin.com"):
        path = (urlparse(url).path or "").lower()
        if not (path.startswith("/jobs/view/") or path.startswith("/jobs/collections/")):
            return True
    # Google search/url pages are not direct employer links.
    if _host_matches(host, "google.com") or host.startswith("google."):
        path = (urlparse(url).path or "").lower()
        if path.startswith(("/search", "/url", "/maps")):
            return True
    return False


def _is_login_url(url):
    if not url:
        return False
    host = _hostname(url)
    if host.startswith(_BLOCKED_HOST_PREFIXES):
        return True
    path = (urlparse(url).path or "").lower()
    return bool(_LOGIN_PATH_RE.search(path))


def _is_ats_host(url):
    host = _hostname(url)
    return any(_host_matches(host, suffix) for suffix in _ATS_HOST_HINTS)


def unwrap_redirect_url(url):
    """Peel off common public redirect wrappers (e.g. google.com/url?q=...)."""
    current = clean_url(url)
    for _ in range(3):
        if not current:
            return None
        parsed = urlparse(current)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        params = parse_qs(parsed.query, keep_blank_values=False)

        keys = []
        is_google_redirect = (_host_matches(host, "google.com") or host.startswith("google.")) and path == "/url"
        if is_google_redirect:
            keys = ["q", "url"]
        elif _REDIRECT_PATH_RE.search(path):
            keys = list(_REDIRECT_QUERY_PARAMS)
        else:
            keys = ["url", "u", "target", "redirect", "redirect_url",
                    "destination", "dest", "out", "external_url"]
        pick = None
        for key in keys:
            for actual_key, values in params.items():
                if actual_key.lower() != key:
                    continue
                for value in values:
                    decoded = unquote(value).strip()
                    if decoded.lower().startswith(("http://", "https://")):
                        pick = clean_url(decoded)
                        break
                if pick:
                    break
            if pick:
                break
        if not pick or pick == current:
            return current
        current = pick
    return current


# ---------------------------------------------------------------------------
# Public page extraction
# ---------------------------------------------------------------------------

def strip_tracking_params(url):
    """Remove marketing/tracking params while preserving functional query args."""
    if not url:
        return url
    from urllib.parse import urlencode, urlunparse
    parsed = urlparse(url)
    if not parsed.query:
        return url
    pairs = parse_qs(parsed.query, keep_blank_values=True)
    drop = {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "utm_id", "gclid", "fbclid", "mc_cid", "mc_eid", "trk",
        "trackingid", "ref", "referrer", "igshid", "mkt_tok",
    }
    kept = [(k, v) for k, v in pairs.items() if k.lower() not in drop]
    if len(kept) == len(pairs):
        return url
    query = urlencode(kept, doseq=True)
    return urlunparse(parsed._replace(query=query))


def _walk_json(obj):
    yield obj
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk_json(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_json(value)


def _type_has_jobposting(value):
    if isinstance(value, str):
        return value.lower() == "jobposting"
    if isinstance(value, list):
        return any(_type_has_jobposting(v) for v in value)
    return False


def _collect_jsonld_candidates(html, base_url, out):
    soup = BeautifulSoup(html, "lxml")
    for script in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for obj in _walk_json(data):
            if not isinstance(obj, dict) or not _type_has_jobposting(obj.get("@type")):
                continue
            values = []
            for key in ("url", "sameAs", "applyUrl", "applicationUrl"):
                value = obj.get(key)
                if isinstance(value, str):
                    values.append(value)
                elif isinstance(value, list):
                    values.extend(v for v in value if isinstance(v, str))
            action = obj.get("potentialAction")
            for act in _walk_json(action):
                if isinstance(act, dict):
                    target = act.get("target") or act.get("url")
                    if isinstance(target, str):
                        values.append(target)
                    elif isinstance(target, dict):
                        url_template = target.get("urlTemplate") or target.get("url")
                        if isinstance(url_template, str):
                            values.append(url_template)
            for value in values:
                if "{" in value or "}" in value:
                    continue
                candidate = clean_url(value, base_url=base_url)
                if candidate:
                    out.append((95, candidate, "jsonld"))
    # Embedded JSON/script keys such as applyUrl, job_url_direct, redirectUrl.
    for key in _EMBEDDED_URL_KEYS:
        pattern = re.compile(r'["\']' + re.escape(key) + r'["\']\s*:\s*["\']([^"\']{8,2000})["\']', re.I)
        for match in pattern.finditer(html):
            raw = match.group(1)
            try:
                raw = json.loads('"' + raw.replace('"', '\\"') + '"')
            except (ValueError, TypeError):
                raw = raw.replace("\\/", "/")
            candidate = clean_url(raw, base_url=base_url)
            if candidate:
                out.append((85, candidate, f"embedded:{key}"))


def _meta_refresh_target(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    for meta in soup.find_all("meta"):
        equiv = (meta.get("http-equiv") or "").lower()
        if equiv != "refresh":
            continue
        content = meta.get("content") or ""
        m = re.search(r"url\s*=\s*['\"]?([^'\"\s>]+)", content, re.I)
        if m:
            candidate = clean_url(m.group(1), base_url=base_url)
            if candidate:
                return candidate
    return None


def _collect_anchor_candidates(html, base_url, out):
    soup = BeautifulSoup(html, "lxml")
    base_host = _hostname(base_url)
    for a in soup.find_all("a"):
        href = (a.get("href") or a.get("data-href") or a.get("data-url")
                or a.get("data-link") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        candidate = clean_url(href, base_url=base_url)
        if not candidate:
            continue
        candidate = unwrap_redirect_url(candidate)
        if not candidate:
            continue
        if _is_blocked_host(candidate) or _is_login_url(candidate):
            continue
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if _NON_DIRECT_PATH_RE.search(path):
            continue
        text_parts = [
            a.get_text(" ", strip=True) or "",
            a.get("aria-label") or "",
            a.get("title") or "",
            a.get("id") or "",
            " ".join(a.get("class") or []),
        ]
        text = " ".join(p for p in text_parts if p).strip().lower()
        if not text or _NON_DIRECT_TEXT_RE.search(text):
            continue
        apply_text = _APPLY_TEXT_RE.search(text) is not None
        apply_attr = _APPLY_ATTR_RE.search(text) is not None
        redirect_route = _REDIRECT_PATH_RE.search(path) is not None
        # Never treat an arbitrary outbound link (maps, social, etc.) as an
        # apply link just because it leaves the current host.
        if not (apply_text or (apply_attr and host != base_host and path not in ("", "/"))
                or redirect_route):
            continue
        if host == base_host and not redirect_route:
            continue
        if path in ("", "/") and not apply_text:
            continue
        score = 0
        if apply_text:
            score += 55
            if re.search(r"\bapply\b|\bpostuler\b|\bcandidater\b|apply\s*now|apply\s+for", text):
                score += 20
        if apply_attr:
            score += 8
        if host != base_host:
            score += 28
        else:
            score += 4
        if score > 0:
            out.append((score, candidate, "anchor"))


def extract_direct_candidates(html, base_url):
    """Return ranked candidate direct URLs extracted from a public page."""
    if not html or not base_url:
        return []
    base = clean_url(base_url)
    if not base:
        return []
    base_no_fragment = base.split("#", 1)[0]
    out = []
    _collect_jsonld_candidates(html, base, out)
    meta_target = _meta_refresh_target(html, base)
    if meta_target:
        out.append((80, meta_target, "meta_refresh"))
    # Canonical/og:url only count when they point to a different (external) host.
    soup = BeautifulSoup(html, "lxml")
    base_host = _hostname(base)
    for link in soup.find_all("link", rel=lambda v: v and "canonical" in
                              ([x.lower() for x in v] if isinstance(v, list) else str(v).lower())):
        href = link.get("href") or ""
        candidate = unwrap_redirect_url(clean_url(href, base_url=base) or "")
        if candidate and _hostname(candidate) != base_host and not _is_blocked_host(candidate):
            out.append((60, candidate, "canonical"))
    for meta in soup.find_all("meta"):
        prop = (meta.get("property") or meta.get("name") or "").lower()
        if prop in ("og:url", "twitter:url"):
            candidate = unwrap_redirect_url(clean_url(meta.get("content"), base_url=base) or "")
            if candidate and _hostname(candidate) != base_host and not _is_blocked_host(candidate):
                out.append((55, candidate, "og:url"))
    _collect_anchor_candidates(html, base, out)

    # Deduplicate, preserving the highest-scoring occurrence.
    best = {}
    order = []
    for score, url, reason in out:
        if not url:
            continue
        norm = strip_tracking_params(url.split("#", 1)[0])
        if norm == base_no_fragment:
            continue
        if _is_blocked_host(norm) or _is_login_url(norm):
            continue
        if norm not in best:
            order.append(norm)
            best[norm] = (score, reason)
        elif score > best[norm][0]:
            best[norm] = (score, reason)
    ranked = sorted(
        ((best[u][0], u, best[u][1], i) for i, u in enumerate(order)),
        key=lambda item: (-item[0], item[3]),
    )
    return [{"url": u, "score": score, "reason": reason}
            for score, u, reason, _ in ranked]


def extract_direct_link(html, base_url):
    candidates = extract_direct_candidates(html, base_url)
    return candidates[0]["url"] if candidates else None


def _extract_linkedin_apply_url(html):
    if not html:
        return None
    m = re.search(
        r'<code[^>]*id=["\']applyUrl["\'][^>]*>(.*?)</code>',
        html, re.S | re.I,
    )
    if m:
        blob = html_lib.unescape(m.group(1))
        m2 = re.search(r"(?<=\?url=)[^\"'<\s&]+", blob)
        if m2:
            candidate = clean_url(unquote(m2.group(0)))
            if candidate:
                return unwrap_redirect_url(candidate)
        for raw in re.findall(r"https?://[^\"'<\s]+", blob):
            candidate = clean_url(unquote(raw))
            if candidate and not _is_blocked_host(candidate):
                return unwrap_redirect_url(candidate)
    # Embedded JSON applyUrl value on LinkedIn guest/local pages.
    for key in ("applyUrl", "apply_url"):
        pattern = re.compile(r'["\']' + key + r'["\']\s*:\s*["\']([^"\']{8,2000})["\']', re.I)
        for match in pattern.finditer(html):
            raw = match.group(1).replace("\\/", "/").replace("\\u0026", "&")
            candidate = clean_url(unquote(raw))
            if candidate:
                return unwrap_redirect_url(candidate)
    return None


# ---------------------------------------------------------------------------
# Public fetch + resolution
# ---------------------------------------------------------------------------

def _new_session():
    session = requests.Session()
    session.headers.update(REQUEST_HEADERS)
    return session


def _fetch(session, url, timeout):
    try:
        return session.get(url, timeout=timeout, allow_redirects=True,
                           headers=REQUEST_HEADERS)
    except requests.RequestException:
        return None


def _candidate_hosts(candidates):
    return {_hostname(c["url"]) for c in candidates}


def _cross_host_candidate(candidates, excluded_hosts):
    for item in candidates:
        url = item["url"]
        host = _hostname(url)
        if not host or host in excluded_hosts:
            continue
        if _is_blocked_host(url) or _is_login_url(url):
            continue
        return url
    return None


def _follow_candidate(session, candidate_url, original_host, timeout, max_hops=2):
    """Follow public aggregator hops toward the final external posting.

    Stops immediately at known ATS hosts, login/registration walls, blocked
    pages, 404s, or after ``max_hops`` public requests.  Always falls back to
    the best public candidate found so far.
    """
    current = clean_url(candidate_url)
    if not current:
        return candidate_url
    best = current
    visited = {current}
    for _ in range(max(1, int(max_hops))):
        if _is_ats_host(current):
            return strip_tracking_params(current)
        if _is_login_url(current) or _is_blocked_host(current):
            return best
        resp = _fetch(session, current, timeout)
        if resp is None:
            return best
        if resp.status_code in (401, 403, 429, 999) or resp.status_code >= 400:
            return best
        final_url = clean_url(resp.url or current) or current
        final_url = strip_tracking_params(final_url)
        if _is_login_url(final_url) or _is_blocked_host(final_url):
            return best
        final_host = _hostname(final_url)
        current_host = _hostname(current)
        if final_host and final_host != current_host and final_host != original_host:
            # Don't replace a deep posting link with a generic employer home
            # page (often what an expired ATS link redirects to).
            final_path = (urlparse(final_url).path or "").strip("/")
            current_path = (urlparse(current).path or "").strip("/")
            if not final_path and current_path:
                return strip_tracking_params(best)
            best = final_url
            current = final_url
            if current in visited:
                return best
            visited.add(current)
            continue
        best = final_url
        candidates = extract_direct_candidates(resp.text or "", final_url)
        next_url = _cross_host_candidate(candidates, {final_host, original_host})
        if not next_url or next_url in visited:
            return best
        current = next_url
        best = next_url
        visited.add(current)
    return strip_tracking_params(best)


def resolve_job_link(job_url, source="", timeout=DEFAULT_TIMEOUT, session=None,
                     follow_candidate=True, max_hops=2):
    """Resolve one stored job URL to a direct public posting URL.

    Returns ``{"direct_url", "status", "final_url", "reason"}``.
    ``direct_url`` is only set when we found a different, external direct link;
    callers fall back to the original job URL otherwise.
    """
    url = clean_url(job_url)
    if not url:
        return {"direct_url": "", "status": STATUS_ERROR, "final_url": "",
                "reason": "invalid_url"}
    own_session = session is None
    if own_session:
        session = _new_session()
    try:
        host = _hostname(url)
        parsed_url = urlparse(url)
        path = (parsed_url.path or "").lower()

        # Google Jobs result URLs are JS/interstitial search pages; static
        # HTTP cannot reveal the apply link. Batch resolution cross-matches
        # them against other sources; otherwise keep the stored URL.
        if (_host_matches(host, "google.com") or host.startswith("google.")) \
                and (path.startswith("/search") or "ibp=htl" in (parsed_url.query or "")):
            return {"direct_url": "", "status": STATUS_UNRESOLVED,
                    "final_url": url, "reason": "google_search_page"}

        # LinkedIn public job pages: try the guest jobPosting fragment first.
        if _host_matches(host, "linkedin.com") and "/jobs/view/" in path:
            m = re.search(r"/jobs/view/(?:[^/]*-)?(\d+)", path)
            if m:
                job_id = m.group(1)
                guest_url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
                resp = _fetch(session, guest_url, timeout)
                if resp is not None and resp.status_code == 200:
                    html = resp.text or ""
                    direct = _extract_linkedin_apply_url(html)
                    if direct and _hostname(direct) != "www.linkedin.com" \
                            and not _is_blocked_host(direct) and not _is_login_url(direct):
                        direct = strip_tracking_params(direct)
                        return {"direct_url": direct, "status": STATUS_RESOLVED,
                                "final_url": url, "reason": "linkedin_apply_url"}
                    if follow_candidate:
                        cands = extract_direct_candidates(html, url)
                        ext = _cross_host_candidate(cands, {"linkedin.com", "www.linkedin.com"})
                        if ext:
                            return {"direct_url": ext, "status": STATUS_RESOLVED,
                                    "final_url": url, "reason": "linkedin_guest_link"}
                    return {"direct_url": "", "status": STATUS_DIRECT,
                            "final_url": url, "reason": "linkedin_job_page"}
                if resp is not None and resp.status_code in (401, 403, 429, 999):
                    return {"direct_url": "", "status": STATUS_BLOCKED,
                            "final_url": url, "reason": f"linkedin_http_{resp.status_code}"}

        resp = _fetch(session, url, timeout)
        if resp is None:
            return {"direct_url": "", "status": STATUS_ERROR, "final_url": url,
                    "reason": "request_failed"}
        status = resp.status_code
        if status in (401,):
            return {"direct_url": "", "status": STATUS_LOGIN_REQUIRED,
                    "final_url": resp.url or url, "reason": "http_401"}
        if status in (403, 429, 999):
            return {"direct_url": "", "status": STATUS_BLOCKED,
                    "final_url": resp.url or url, "reason": f"http_{status}"}
        if status >= 400:
            if status in (404, 410):
                return {"direct_url": "", "status": STATUS_REMOVED,
                        "final_url": resp.url or url, "reason": f"http_{status}"}
            return {"direct_url": "", "status": STATUS_ERROR,
                    "final_url": resp.url or url, "reason": f"http_{status}"}

        final_url = clean_url(resp.url or url) or url
        final_host = _hostname(final_url)
        if _is_login_url(final_url):
            return {"direct_url": "", "status": STATUS_LOGIN_REQUIRED,
                    "final_url": final_url, "reason": "redirected_to_login"}

        html = resp.text or ""
        page_info = parse_posting_html(html, final_url)
        if page_info.get("blocked"):
            return {"direct_url": "", "status": STATUS_BLOCKED,
                    "final_url": final_url, "reason": "challenge_page"}
        if page_info.get("missing"):
            return {"direct_url": "", "status": STATUS_REMOVED,
                    "final_url": final_url, "reason": "posting_not_found"}
        if page_info.get("expired"):
            return {"direct_url": "", "status": STATUS_EXPIRED,
                    "final_url": final_url, "reason": "posting_expired"}
        if final_host and final_host != host and not _is_blocked_host(final_url):
            return {"direct_url": strip_tracking_params(final_url), "status": STATUS_RESOLVED,
                    "final_url": final_url, "reason": "http_redirect"}
        candidates = extract_direct_candidates(html, final_url)
        direct = _cross_host_candidate(candidates, {final_host})
        reason = "page_link"
        same_host_redirect = None
        if not direct:
            # Same-host redirect/apply-now links (e.g. MyJobMag /apply-now/<id>)
            # are followed only to discover their external redirect target.
            for cand in candidates:
                cand_url = cand.get("url") or ""
                if cand_url == final_url:
                    continue
                if _hostname(cand_url) != final_host:
                    continue
                path = (urlparse(cand_url).path or "").lower()
                if _REDIRECT_PATH_RE.search(path) or re.search(
                        r"/(?:apply-now)(?:/|$)", path):
                    same_host_redirect = cand_url
                    reason = cand.get("reason") or "redirect_route"
                    break
        if direct or same_host_redirect:
            chosen = direct or same_host_redirect
            if direct:
                reason = next((c["reason"] for c in candidates if c["url"] == direct), "page_link")
            chosen = strip_tracking_params(chosen)
            if follow_candidate:
                followed = _follow_candidate(session, chosen, final_host, timeout,
                                             max_hops=max_hops)
                if followed and (_hostname(followed) != final_host
                                 or not same_host_redirect):
                    chosen = followed
            if _hostname(chosen) != final_host or not same_host_redirect:
                # The followed target may itself be an expired/removed ATS
                # page (e.g. Taleo "unavailable requisition"). Check it
                # before caching a Go-to-posting link.
                if chosen != final_url and _hostname(chosen) != final_host:
                    target_check = _validate_posting_page(
                        chosen, "", "", session=session, timeout=timeout,
                        require_match=False,
                    )
                    if target_check["status"] in (STATUS_EXPIRED,
                                                  STATUS_REMOVED):
                        return {"direct_url": "",
                                "status": target_check["status"],
                                "final_url": chosen,
                                "reason": (target_check.get("reason")
                                           or target_check["status"])}
                return {"direct_url": chosen, "status": STATUS_RESOLVED,
                        "final_url": final_url, "reason": reason}

        return {"direct_url": "", "status": STATUS_DIRECT,
                "final_url": final_url, "reason": "no_external_apply_link"}
    finally:
        if own_session:
            session.close()


# ---------------------------------------------------------------------------
# SQLite cache / batch resolution
# ---------------------------------------------------------------------------

def _match_key(title, company):
    def norm(value):
        return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()
    t, c = norm(title), norm(company)
    return (t, c) if t and c else None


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


def _norm_loose(value):
    text = html_lib.unescape(str(value or "")).lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _company_core_tokens(value):
    tokens = [t for t in _norm_loose(value).split()
              if len(t) > 1 and t not in _COMPANY_STOP_TOKENS]
    if not tokens:
        tokens = [t for t in _norm_loose(value).split() if len(t) > 1]
    return set(tokens)


def _companies_compatible(left, right):
    if not left or not right:
        return False
    if _norm_loose(left) == _norm_loose(right):
        return True
    l_tokens = _company_core_tokens(left)
    r_tokens = _company_core_tokens(right)
    if not l_tokens or not r_tokens:
        return False
    shared = l_tokens & r_tokens
    if not shared:
        return False
    if l_tokens <= r_tokens or r_tokens <= l_tokens:
        return True
    # Distinctive shared brand token (e.g. Palladium International vs
    # Palladium: Make It Possible).
    return any(len(token) >= 4 for token in shared)


def _title_similarity(left, right):
    l_norm, r_norm = _norm_loose(left), _norm_loose(right)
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


def _via_source(location):
    match = re.search(r"(?:•|\b)\s*via\s+([^•]+?)\s*$",
                      str(location or ""), re.I)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def _description_apply_urls(description):
    text = html_lib.unescape(str(description or ""))
    if not text:
        return []
    out = []
    for match in re.finditer(r"https?://[^\s<>\"')]+", text, re.I):
        raw = re.sub(r"[.,;:!?)\]]+$", "", match.group(0))
        safe = clean_url(raw)
        if not safe or _is_blocked_host(safe) or _is_login_url(safe):
            continue
        if is_search_results_url(safe):
            continue
        ctx = text[max(0, match.start() - 140):min(len(text), match.end() + 140)]
        if re.search(r"\b(?:privacy|policy|terms|unsubscribe|fraud|"
                     r"accommodation|equal\s+opportunity|cookie)\b",
                     ctx, re.I):
            continue
        path = (urlparse(safe).path or "").lower()
        apply_path = bool(re.search(
            r"/(?:apply|application|careers?|jobs?|vacanc|positions?|"
            r"requisitions?)", path
        ))
        apply_context = bool(re.search(
            r"\b(?:apply|application|submit|send|careers?|vacanc|job)\b",
            ctx, re.I
        ))
        direct_cta = bool(re.search(
            r"\b(?:apply\s+(?:here|now|via|at|on|online)|"
            r"application\s+link|apply\s+link)\b", ctx, re.I
        ))
        if apply_context and (apply_path or direct_cta) and safe not in out:
            out.append(safe)
    return out


def _best_fuzzy_cross_row(item, cross_rows):
    best_row = None
    best_score = 0.0
    for row in cross_rows:
        candidate_url = row.get("target") or ""
        if not candidate_url or candidate_url == item.get("url"):
            continue
        if not _companies_compatible(item.get("company"), row.get("company")):
            continue
        score = _title_similarity(item.get("title"), row.get("title"))
        if score < 0.80:
            continue
        if row.get("is_direct"):
            score += 0.02
        if score > best_score:
            best_score = score
            best_row = row
            if best_score >= 1.02:
                break
    return best_row if best_score >= 0.80 else None


def _best_fuzzy_cross_match(item, cross_rows):
    row = _best_fuzzy_cross_row(item, cross_rows)
    return row.get("target") if row else ""


def _validate_posting_page(url, title="", company="", session=None,
                           timeout=DEFAULT_TIMEOUT, require_match=True, now=None):
    """Fetch a candidate URL and verify it is an active, matching posting."""
    safe = clean_url(url)
    if not safe or _is_blocked_host(safe) or _is_login_url(safe):
        return {"status": "invalid", "reason": "invalid_url"}
    if is_search_results_url(safe):
        return {"status": "invalid", "reason": "search_results_url"}
    own_session = session is None
    if own_session:
        session = _new_session()
    try:
        resp = _fetch(session, safe, timeout)
        if resp is None:
            return {"status": "unreachable", "reason": "request_failed",
                    "final_url": safe}
        http_status = int(resp.status_code)
        final_url = clean_url(resp.url or safe) or safe
        if http_status in (404, 410):
            return {"status": STATUS_REMOVED, "reason": f"http_{http_status}",
                    "final_url": final_url}
        if http_status in (401, 403, 407, 429, 451, 999):
            return {"status": STATUS_BLOCKED, "reason": f"http_{http_status}",
                    "final_url": final_url}
        if http_status >= 400:
            return {"status": "error", "reason": f"http_{http_status}",
                    "final_url": final_url}
        html = resp.text or ""
        info = parse_posting_html(html, final_url, now=now)
        if info.get("blocked"):
            return {"status": STATUS_BLOCKED, "reason": "challenge_page",
                    "final_url": final_url, "info": info}
        if info.get("missing"):
            return {"status": STATUS_REMOVED, "reason": "posting_not_found",
                    "final_url": final_url, "info": info}
        if info.get("expired"):
            return {"status": STATUS_EXPIRED, "reason": "posting_expired",
                    "final_url": final_url, "info": info}
        if require_match:
            verified, title_score, company_ok = match_posting(
                info, title, company
            )
            if not verified:
                return {
                    "status": "invalid",
                    "reason": "title_company_mismatch",
                    "final_url": final_url,
                    "match_score": title_score,
                    "company_ok": company_ok,
                    "info": info,
                }
        return {
            "status": "active",
            "reason": "verified_posting",
            "final_url": final_url,
            "info": info,
        }
    finally:
        if own_session:
            session.close()


def _resolve_verified_candidate(candidate_url, title, company, session,
                                timeout, source_url="", trust_source=True,
                                now=None):
    """Validate a resolved candidate and return a resolver result dict.

    When the candidate is carried over from another scraped source row, the
    row's own source URL is validated too. A blocked/unreachable source page
    with a known non-search target is kept only for those trusted cross-source
    transfers; newly discovered candidates must verify as active.
    """
    candidate = clean_url(candidate_url)
    if not candidate or _is_blocked_host(candidate) or _is_login_url(candidate) \
            or is_search_results_url(candidate):
        return {"direct_url": "", "status": STATUS_UNRESOLVED,
                "reason": "invalid_candidate"}
    source = clean_url(source_url) if source_url else ""
    if source and source != candidate:
        source_check = _validate_posting_page(
            source, title, company, session=session, timeout=timeout,
            require_match=True, now=now,
        )
        if source_check["status"] in (STATUS_EXPIRED, STATUS_REMOVED):
            return {"direct_url": "", "status": source_check["status"],
                    "reason": source_check.get("reason") or source_check["status"]}
        if source_check["status"] == "active":
            # Source row is active; still catch a dead/expired external
            # target that was cached before this validation existed.
            target_check = _validate_posting_page(
                candidate, "", "", session=session, timeout=timeout,
                require_match=False, now=now,
            )
            if target_check["status"] in (STATUS_EXPIRED, STATUS_REMOVED):
                return {"direct_url": "",
                        "status": target_check["status"],
                        "reason": (target_check.get("reason")
                                   or target_check["status"])}
            return {"direct_url": candidate, "status": STATUS_RESOLVED,
                    "reason": "verified_source_match"}
        # Source page could not be checked (rate limit/challenge) or did not
        # parse; validate the target directly for expiry/removal.
        target_check = _validate_posting_page(
            candidate, "", "", session=session, timeout=timeout,
            require_match=False, now=now,
        )
        if target_check["status"] in (STATUS_EXPIRED, STATUS_REMOVED):
            return {"direct_url": "", "status": target_check["status"],
                    "reason": target_check.get("reason") or target_check["status"]}
        if target_check["status"] == "active":
            return {"direct_url": candidate, "status": STATUS_RESOLVED,
                    "reason": "verified_target"}
        if trust_source and source_check["status"] in (
                STATUS_BLOCKED, "unreachable"):
            return {"direct_url": candidate, "status": STATUS_RESOLVED,
                    "reason": "trusted_source_transfer"}
        return {"direct_url": "", "status": (STATUS_BLOCKED
                                             if source_check["status"] == STATUS_BLOCKED
                                             else STATUS_UNRESOLVED),
                "reason": source_check.get("reason") or "candidate_unverified"}

    check = _validate_posting_page(
        candidate, title, company, session=session, timeout=timeout,
        require_match=True, now=now,
    )
    if check["status"] == "active":
        return {"direct_url": candidate, "status": STATUS_RESOLVED,
                "reason": "verified_posting"}
    if check["status"] in (STATUS_EXPIRED, STATUS_REMOVED, STATUS_BLOCKED):
        return {"direct_url": "", "status": check["status"],
                "reason": check.get("reason") or check["status"]}
    return {"direct_url": "", "status": STATUS_UNRESOLVED,
            "reason": check.get("reason") or "candidate_unverified"}


def lookup_myjobmag_job(title, company=""):
    """Live lightweight MyJobMag search used for GoogleJobs via-MyJobMag rows."""
    try:
        from myjobmag_client import find_myjobmag_job
        return find_myjobmag_job(title, company=company)
    except Exception:
        return None


_LINKEDIN_LOOKUP_LOCK = threading.Lock()
_LINKEDIN_LOOKUP_LAST = {}


def _throttle_linkedin_lookup(min_interval=2.8):
    with _LINKEDIN_LOOKUP_LOCK:
        now = time.monotonic()
        wait = _LINKEDIN_LOOKUP_LAST.get("search", 0.0) + min_interval - now
        if wait > 0:
            time.sleep(wait)
        _LINKEDIN_LOOKUP_LAST["search"] = time.monotonic()


def lookup_linkedin_job(title, company="", timeout=DEFAULT_TIMEOUT):
    """Lightweight LinkedIn guest jobs search for GoogleJobs via-LinkedIn rows."""
    title = str(title or "").strip()
    company = str(company or "").strip()
    if not title:
        return None
    queries = [f"{title} {company}".strip(), title]
    session = _new_session()
    try:
        for query in queries:
            url = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
            params = {"keywords": query, "location": "Kenya", "start": 0}
            resp = None
            for attempt in range(2):
                _throttle_linkedin_lookup()
                try:
                    resp = session.get(
                        url, params=params, timeout=timeout,
                        allow_redirects=True,
                    )
                except requests.RequestException:
                    resp = None
                if resp is not None and resp.status_code == 200:
                    break
                if resp is not None and resp.status_code == 429 and attempt == 0:
                    time.sleep(1.5)
                    continue
                break
            if resp is None or resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text or "", "lxml")
            candidates = []
            for card in soup.select("li"):
                link = card.select_one('a[href*="/jobs/view/"]')
                if not link:
                    continue
                href = link.get("href") or ""
                m = re.search(r"/jobs/view/(?:[^/?#]*-)?(\d+)", href)
                if not m:
                    continue
                card_title_el = card.select_one(
                    ".base-search-card__title, h3"
                )
                card_company_el = card.select_one(
                    ".base-search-card__subtitle, h4"
                )
                card_title = (
                    card_title_el.get_text(" ", strip=True)
                    if card_title_el else link.get_text(" ", strip=True)
                )
                card_company = (
                    card_company_el.get_text(" ", strip=True)
                    if card_company_el else ""
                )
                if not card_title:
                    continue
                if company and card_company and not _companies_compatible(
                        company, card_company):
                    continue
                score = _title_similarity(title, card_title)
                if score < 0.80:
                    continue
                candidates.append((score, m.group(1), card_title,
                                   card_company))
            if candidates:
                candidates.sort(key=lambda row: -row[0])
                score, job_id, card_title, card_company = candidates[0]
                return {
                    "url": f"https://www.linkedin.com/jobs/view/{job_id}",
                    "title": card_title,
                    "company": card_company,
                    "job_id": job_id,
                }
    finally:
        session.close()
    return None


def _empty_source_bucket():
    return {
        "checked": 0, "resolved": 0, "direct": 0, "login_required": 0,
        "blocked": 0, "unresolved": 0, "error": 0, "expired": 0,
        "removed": 0,
    }


def resolve_database_links(db_path, force=False, dry_run=False,
                           max_workers=DEFAULT_WORKERS,
                           timeout=DEFAULT_TIMEOUT, refresh_days=REFRESH_DAYS,
                           source=None, limit=None, urls=None, log=None):
    """Resolve and cache direct links for jobs in ``db_path``.

    Public pages are fetched with no user credentials; results are cached in
    ``jobs.direct_url*`` columns. Fresh cached rows are skipped unless
    ``force`` is set. Google Jobs search URLs (which need JS/unblocked egress)
    are matched against other sources by exact or fuzzy normalized
    title/company, live MyJobMag lookup for ``via MyJobMag`` rows, and
    contextual apply URLs from the description. Unresolved Google search rows
    are retried until a match is found. Returns stats including a per-source
    breakdown.
    """
    log = log or lgr
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        all_rows = conn.execute(
            "SELECT url, title, company, location, description, source, "
            "direct_url, direct_url_status, direct_url_resolved_at, "
            "direct_url_search_checked_at FROM jobs"
        ).fetchall()
        if source:
            wanted = source.strip().lower()
            rows = [r for r in all_rows
                    if (r["source"] or "").strip().lower() == wanted]
        else:
            rows = all_rows
        if urls is not None:
            wanted_urls = {str(u) for u in urls}
            rows = [r for r in rows if r["url"] in wanted_urls]

        now = datetime.now(timezone.utc)
        now_str = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        cutoff_normal = (now - timedelta(days=max(0, int(refresh_days)))).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        cutoff_short = (now - timedelta(days=BLOCKED_RETRY_DAYS)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        search_cutoff = (now - timedelta(days=SEARCH_REFRESH_DAYS)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        todo = []
        skipped = 0
        for row in rows:
            url = row["url"] or ""
            if not url.startswith(("http://", "https://")):
                continue
            src = row["source"] or ""
            host = _hostname(url)
            is_search = (src.strip().lower() == "googlejobs"
                         or _host_matches(host, "google.com")
                         or host.startswith("google."))
            search_checked = str(row["direct_url_search_checked_at"] or "")
            search_due = bool(
                force or not search_checked or search_checked < search_cutoff
            )
            if not force and row["direct_url_resolved_at"]:
                resolved_at = str(row["direct_url_resolved_at"])
                status = row["direct_url_status"] or ""
                # Unresolved Google search rows are retried when the provider
                # search cooldown expires (or with --force), so one batch of
                # dead provider rows does not burn requests every cron run.
                if is_search and status == STATUS_UNRESOLVED:
                    if not search_due:
                        skipped += 1
                        continue
                else:
                    cutoff = (cutoff_short
                              if status in (STATUS_ERROR, STATUS_BLOCKED)
                              else cutoff_normal)
                    if resolved_at >= cutoff:
                        skipped += 1
                        continue
            todo.append({
                "url": url,
                "source": src,
                "title": row["title"] or "",
                "company": row["company"] or "",
                "location": row["location"] or "",
                "description": row["description"] or "",
                "is_search": is_search,
                "search_due": search_due,
            })
            if limit and len(todo) >= int(limit):
                break

        stats = {
            "checked": 0,
            "skipped_cached": skipped,
            "resolved": 0,
            "direct": 0,
            "login_required": 0,
            "blocked": 0,
            "unresolved": 0,
            "error": 0,
            "expired": 0,
            "removed": 0,
            "cross_source_matches": 0,
            "fuzzy_matches": 0,
            "myjobmag_matches": 0,
            "linkedin_matches": 0,
            "jobgether_matches": 0,
            "description_url_matches": 0,
            "dry_run": bool(dry_run),
            "by_source": {},
        }
        if not todo:
            log.info("Direct links: nothing to resolve (%d cached skipped)", skipped)
            return stats

        # Cross-source index (normalized title + company) + structured rows
        # for fuzzy matching, built from non-Google postings.
        cross_index = {}
        cross_rows_by_url = {}

        def add_to_cross_index(url, title, company, direct_url,
                               location="", description="", source=""):
            if not url:
                return
            direct = (direct_url or "").strip()
            candidate = direct if direct.startswith(("http://", "https://")) else url
            if not candidate.startswith(("http://", "https://")):
                return
            row_obj = {
                "url": url,
                "title": title or "",
                "company": company or "",
                "location": location or "",
                "description": description or "",
                "target": candidate,
                "is_direct": bool(direct),
                "source": source or "",
            }
            key = _match_key(title, company)
            if key:
                existing = cross_index.get(key)
                if existing is None:
                    cross_index[key] = (candidate, bool(direct), row_obj)
                elif direct and not existing[1]:
                    cross_index[key] = (candidate, True, row_obj)
            cross_rows_by_url[url] = row_obj

        for r in all_rows:
            r_url = r["url"] or ""
            src_lower = (r["source"] or "").strip().lower()
            if not r_url.startswith(("http://", "https://")):
                continue
            if src_lower == "googlejobs" or _host_matches(_hostname(r_url), "google.com"):
                continue
            add_to_cross_index(
                r_url, r["title"], r["company"], r["direct_url"],
                location=r["location"], description=r["description"],
                source=r["source"],
            )

        http_todo = [item for item in todo if not item["is_search"]]
        search_todo = [item for item in todo if item["is_search"]]
        results = {}

        def work(item):
            url, src = item["url"], item["source"]
            with _new_session() as session:
                return url, src, resolve_job_link(
                    url, source=src, timeout=timeout, session=session
                )

        if http_todo:
            log.info("Direct links: resolving %d public job pages (%d cached, %d search URLs)...",
                     len(http_todo), skipped, len(search_todo))
            with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
                futures = [pool.submit(work, item) for item in http_todo]
                for fut in as_completed(futures):
                    try:
                        url, src, result = fut.result()
                    except Exception as exc:  # defensive
                        log.debug("Direct link resolution error: %s", exc)
                        continue
                    results[url] = (src, result)

        by_url = {item["url"]: item for item in todo}
        # Make freshly resolved links available to search-URL matches.
        for url, (_src, result) in results.items():
            item = by_url.get(url)
            if not item:
                continue
            direct = (result.get("direct_url") or "").strip() \
                if result.get("status") == STATUS_RESOLVED else ""
            add_to_cross_index(
                url, item["title"], item["company"], direct,
                location=item["location"], description=item["description"],
                source=item["source"],
            )

        if search_todo:
            search_session = _new_session()
            try:
                for item in search_todo:
                    url, src = item["url"], item["source"]
                    title = item["title"]
                    company = item["company"]
                    key = _match_key(title, company)
                    hit = cross_index.get(key) if key else None
                    if hit and hit[0] != url:
                        row = hit[2]
                        verified = _resolve_verified_candidate(
                            hit[0], title, company, search_session, timeout,
                            source_url=row.get("url") or "",
                            trust_source=True,
                        )
                        results[url] = (src, {
                            "direct_url": verified.get("direct_url", ""),
                            "status": verified["status"],
                            "final_url": url,
                            "reason": ("cross_source_match"
                                       if verified["status"] == STATUS_RESOLVED
                                       else verified.get("reason") or verified["status"]),
                            "match": "cross_source_match",
                        })
                        continue
                    resolved = None
                    failed_status = None
                    failed_reason = ""
                    search_checked_row = bool(item.get("is_search"))
                    via = _via_source(item["location"])
                    if via.lower() == "myjobmag" and item.get("search_due"):
                        match = lookup_myjobmag_job(title, company)
                        if match and match.get("url") and match["url"] != url:
                            mj_url = match["url"]
                            mj_check = _resolve_verified_candidate(
                                mj_url, title, company, search_session, timeout,
                                source_url="", trust_source=False,
                            )
                            if mj_check["status"] == STATUS_RESOLVED:
                                target = mj_url
                                # MyJobMag detail pages link to the employer
                                # ATS through /apply-now/<id>; follow it.
                                try:
                                    sub = resolve_job_link(
                                        target, source="MyJobMag",
                                        timeout=timeout, session=search_session,
                                    )
                                except Exception:
                                    sub = {}
                                if sub.get("status") in (STATUS_EXPIRED,
                                                         STATUS_REMOVED):
                                    failed_status = sub["status"]
                                    failed_reason = sub.get("reason") or sub["status"]
                                else:
                                    if (sub.get("status") == STATUS_RESOLVED
                                            and sub.get("direct_url")):
                                        target = sub["direct_url"]
                                        target_check = _validate_posting_page(
                                            target, title, company,
                                            session=search_session,
                                            timeout=timeout,
                                            require_match=False,
                                        )
                                        if target_check["status"] in (
                                                STATUS_EXPIRED, STATUS_REMOVED):
                                            failed_status = target_check["status"]
                                            failed_reason = (target_check.get("reason")
                                                             or target_check["status"])
                                            target = ""
                                    if target and failed_status is None:
                                        resolved = {
                                            "direct_url": target,
                                            "status": STATUS_RESOLVED,
                                            "final_url": url,
                                            "reason": "myjobmag_lookup",
                                            "match": "myjobmag_lookup",
                                        }
                            elif mj_check["status"] in (STATUS_EXPIRED,
                                                        STATUS_REMOVED,
                                                        STATUS_BLOCKED):
                                failed_status = mj_check["status"]
                                failed_reason = (mj_check.get("reason")
                                                 or mj_check["status"])
                    elif via.lower() == "linkedin" and item.get("search_due"):
                        match = lookup_linkedin_job(title, company,
                                                    timeout=timeout)
                        if match and match.get("url") and match["url"] != url:
                            li_url = match["url"]
                            li_check = _resolve_verified_candidate(
                                li_url, title, company, search_session, timeout,
                                source_url="", trust_source=False,
                            )
                            if li_check["status"] == STATUS_RESOLVED:
                                resolved = {
                                    "direct_url": li_url,
                                    "status": STATUS_RESOLVED,
                                    "final_url": url,
                                    "reason": "linkedin_lookup",
                                    "match": "linkedin_lookup",
                                }
                            elif li_check["status"] in (STATUS_EXPIRED,
                                                        STATUS_REMOVED,
                                                        STATUS_BLOCKED):
                                failed_status = li_check["status"]
                                failed_reason = (li_check.get("reason")
                                                 or li_check["status"])
                    elif via.lower() == "jobgether" and item.get("search_due"):
                        match = lookup_jobgether_job(title, company,
                                                     timeout=timeout)
                        if match and match.get("url") and match["url"] != url:
                            jg_url = clean_url(match["url"])
                            if (jg_url
                                    and not _is_blocked_host(jg_url)
                                    and not _is_login_url(jg_url)
                                    and not is_search_results_url(jg_url)):
                                resolved = {
                                    "direct_url": jg_url,
                                    "status": STATUS_RESOLVED,
                                    "final_url": url,
                                    "reason": "jobgether_lookup",
                                    "match": "jobgether_lookup",
                                }
                    if resolved is None:
                        for cand in _description_apply_urls(item["description"]):
                            if cand == url:
                                continue
                            cand_check = _resolve_verified_candidate(
                                cand, title, company, search_session, timeout,
                                source_url="", trust_source=False,
                            )
                            if cand_check["status"] == STATUS_RESOLVED:
                                resolved = {
                                    "direct_url": cand_check["direct_url"],
                                    "status": STATUS_RESOLVED,
                                    "final_url": url,
                                    "reason": "description_apply_url",
                                    "match": "description_apply_url",
                                }
                                break
                            if cand_check["status"] in (STATUS_EXPIRED,
                                                        STATUS_REMOVED):
                                failed_status = cand_check["status"]
                                failed_reason = (cand_check.get("reason")
                                                 or cand_check["status"])
                    if resolved is None:
                        fuzzy_row = _best_fuzzy_cross_row(
                            item, list(cross_rows_by_url.values())
                        )
                        if fuzzy_row and fuzzy_row.get("target") != url:
                            fuzzy_check = _resolve_verified_candidate(
                                fuzzy_row["target"], title, company,
                                search_session, timeout,
                                source_url=fuzzy_row.get("url") or "",
                                trust_source=True,
                            )
                            if fuzzy_check["status"] == STATUS_RESOLVED:
                                resolved = {
                                    "direct_url": fuzzy_check["direct_url"],
                                    "status": STATUS_RESOLVED,
                                    "final_url": url,
                                    "reason": "fuzzy_cross_source_match",
                                    "match": "fuzzy_cross_source_match",
                                }
                            elif fuzzy_check["status"] in (STATUS_EXPIRED,
                                                           STATUS_REMOVED):
                                failed_status = fuzzy_check["status"]
                                failed_reason = (fuzzy_check.get("reason")
                                                 or fuzzy_check["status"])
                    if resolved is not None:
                        resolved["search_checked"] = search_checked_row
                        results[url] = (src, resolved)
                    elif failed_status in (STATUS_EXPIRED, STATUS_REMOVED,
                                           STATUS_BLOCKED):
                        results[url] = (src, {
                            "direct_url": "", "status": failed_status,
                            "final_url": url,
                            "reason": failed_reason or failed_status,
                            "search_checked": search_checked_row,
                        })
                    else:
                        results[url] = (src, {
                            "direct_url": "", "status": STATUS_UNRESOLVED,
                            "final_url": url, "reason": "google_search_page",
                            "search_checked": search_checked_row,
                        })
            finally:
                try:
                    search_session.close()
                except Exception:
                    pass

        for url, (src, result) in results.items():
            stats["checked"] += 1
            status = result.get("status") or STATUS_ERROR
            if status not in ("resolved", "direct", "login_required", "blocked",
                              "unresolved", "error", "expired", "removed"):
                status = "error"
            stats[status] = stats.get(status, 0) + 1
            match_type = result.get("match") or result.get("reason") or ""
            if match_type in ("cross_source_match", "fuzzy_cross_source_match"):
                stats["cross_source_matches"] += 1
            if match_type == "fuzzy_cross_source_match":
                stats["fuzzy_matches"] += 1
            elif match_type == "myjobmag_lookup":
                stats["myjobmag_matches"] += 1
            elif match_type == "linkedin_lookup":
                stats["linkedin_matches"] += 1
            elif match_type == "jobgether_lookup":
                stats["jobgether_matches"] += 1
            elif match_type == "description_apply_url":
                stats["description_url_matches"] += 1
            src_key = src or "Unknown"
            bucket = stats["by_source"].setdefault(src_key, _empty_source_bucket())
            bucket["checked"] += 1
            bucket[status] += 1

            direct_url = result.get("direct_url") or ""
            if status != STATUS_RESOLVED:
                direct_url = ""
            if not dry_run:
                if result.get("search_checked"):
                    conn.execute(
                        """UPDATE jobs SET direct_url=?, direct_url_status=?,
                           direct_url_resolved_at=?,
                           direct_url_search_checked_at=? WHERE url=?""",
                        (direct_url, status, now_str, now_str, url),
                    )
                else:
                    conn.execute(
                        """UPDATE jobs SET direct_url=?, direct_url_status=?,
                           direct_url_resolved_at=? WHERE url=?""",
                        (direct_url, status, now_str, url),
                    )
        if not dry_run:
            conn.commit()

        for src_name, bucket in sorted(stats["by_source"].items(),
                                       key=lambda kv: -kv[1]["checked"]):
            log.info(
                "Direct links %-22s checked=%d resolved=%d direct=%d "
                "login=%d blocked=%d unresolved=%d expired=%d removed=%d error=%d",
                src_name, bucket["checked"], bucket["resolved"], bucket["direct"],
                bucket["login_required"], bucket["blocked"], bucket["unresolved"],
                bucket.get("expired", 0), bucket.get("removed", 0),
                bucket["error"],
            )
        log.info(
            "Direct links done: checked=%d resolved=%d direct=%d login=%d "
            "blocked=%d unresolved=%d expired=%d removed=%d error=%d "
            "cross_source=%d fuzzy=%d myjobmag=%d linkedin=%d "
            "jobgether=%d description_url=%d%s",
            stats["checked"], stats["resolved"], stats["direct"],
            stats["login_required"], stats["blocked"], stats["unresolved"],
            stats.get("expired", 0), stats.get("removed", 0), stats["error"],
            stats["cross_source_matches"], stats["fuzzy_matches"],
            stats["myjobmag_matches"], stats.get("linkedin_matches", 0),
            stats.get("jobgether_matches", 0),
            stats["description_url_matches"],
            " (dry-run)" if dry_run else "",
        )
        return stats
    finally:
        conn.close()
