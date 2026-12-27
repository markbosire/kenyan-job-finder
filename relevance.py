"""Query relevance matching shared by scrapers, pipeline, and maintenance.

The default query is a list of tech role phrases. Boards' own searches are
loose (a "Boat Engineer" or "Video Editor" can appear for a software query),
so every job must pass an explicit local relevance check.

Matching is phrase-based with safe role synonyms:
- "software developer" also matches "Software Engineer", "Software Development"
- "full stack developer" also matches "Fullstack Engineer" / "Full-stack Developer"
- "frontend developer" matches "Front-end Engineer"
- "devops engineer" matches "DevOps" / "DevOps Engineer"
- "site reliability engineer" matches "SRE" / "Site Reliability Engineering"
- "IT support" matches "Technical Support", "Helpdesk", "Service Desk"
- "data scientist" matches "Data Science", "Data Scientist"
- "machine learning engineer" matches "ML Engineer" / "Machine Learning"
- "ai engineer" matches "AI Engineer" / "AI Developer" / "AI Specialist"
- "mobile developer" matches iOS/Android/Mobile Developer or Engineer
- "python/javascript/go/api/flutter developer" match those stacks + dev role

Generic bare "engineer" is deliberately NOT matched, so "Boat Engineer" or
"Sales Engineer" cannot slip through; generic "developer" titles are allowed
when the query itself contains a developer role.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
import unicodedata
from collections import Counter

lgr = logging.getLogger()

DEFAULT_KEYWORDS = (
    "software developer,full stack developer,frontend developer,backend developer,"
    "cloud engineer,DevOps engineer,site reliability engineer,platform engineer,"
    "data engineer,data scientist,AI engineer,machine learning engineer,"
    "solutions architect,IT support,junior developer,Python developer,"
    "JavaScript developer,Go developer,API developer,ui/ux,flutter developer,"
    "mobile developer"
)

_DEV_ROLE = r"(?:developers?|development|engineers?|engineering|programmers?|architects?)"
_ENG_ROLE = r"(?:engineers?|engineering|developers?|development|architects?)"

_TOKEN_PATTERNS = {
    "developer": _DEV_ROLE,
    "engineer": _ENG_ROLE,
    "frontend": r"(?:front[\s_-]*end|frontend)",
    "backend": r"(?:back[\s_-]*end|backend)",
    "fullstack": r"(?:full[\s_-]*stack|fullstack)",
    "devops": r"(?:dev[\s_-]*ops|devops)",
    "scientist": r"(?:scientists?|science)",
    "architect": r"(?:architects?|architecture)",
    "support": r"support",
    "javascript": r"(?:javascript|js)",
    "typescript": r"(?:typescript|ts)",
    "api": r"apis?",
    "mobile": r"(?:mobile|ios|android)",
    "flutter": r"flutter",
    "python": r"python",
    "cloud": r"cloud",
    "data": r"data",
    "software": r"software",
    "platform": r"platform",
    "solutions": r"solutions?",
    "solution": r"solutions?",
    "junior": r"junior",
    "ui": r"(?:ui[\s/_-]*ux|ux[\s/_-]*ui|user[\s_-]+experience|user[\s_-]+interface|(?:ui|ux)[\s_-]*design)",
    "ux": r"(?:ui[\s/_-]*ux|ux[\s/_-]*ui|user[\s_-]+experience|user[\s_-]+interface|(?:ui|ux)[\s_-]*design)",
}

_PHRASE_PATTERNS = {
    "ui/ux": r"(?:ui[\s/_-]*ux|ux[\s/_-]*ui|user[\s_-]+experience|user[\s_-]+interface|(?:ui|ux)[\s_-]*designer?)",
    "it support": r"(?:it[\s_-]+support|information[\s_-]+technology[\s_-]+support|technical[\s_-]+support|tech[\s_-]+support|help[\s_-]*desk|service[\s_-]*desk|desktop[\s_-]+support)",
    "machine learning engineer": r"(?:machine[\s_-]*learning|ml)[\s_-]+(?:engineers?|developers?|architects?|specialists?)",
    "site reliability engineer": r"(?:site[\s_-]*reliability(?:[\s_-]+(?:engineers?|engineering))?|sre(?:[\s_-]+(?:engineers?|engineering))?)",
    "ai engineer": r"(?:ai|artificial[\s_-]+intelligence)[\s_-]+(?:engineers?|developers?|architects?|specialists?)",
    "go developer": r"(?:golang|go)[\s_-]+(?:developers?|engineers?|programmers?)",
    "full stack developer": r"full[\s_-]*stack[\s_-]+(?:developers?|engineers?|programmers?|architects?)",
    "devops engineer": r"(?:dev[\s_-]*ops|devops)(?:[\s_-]+(?:engineers?|developers?|architects?))?",
}


def split_keywords(keywords):
    """Normalize str or iterable keywords into a deduped lowercase list."""
    if keywords is None:
        return []
    if isinstance(keywords, str):
        items = [k.strip() for k in keywords.split(",")]
    else:
        items = [str(k).strip() for k in keywords]
    return list(dict.fromkeys(k for k in items if k))


def normalize_text(value):
    text = html_lib.unescape(str(value or "")).lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _keyword_pattern(kw):
    key = kw.strip().lower()
    key = re.sub(r"\s+", " ", key)
    if key in _PHRASE_PATTERNS:
        return _PHRASE_PATTERNS[key]
    # "mobile developer" etc: map token-by-token, allowing separator variants.
    words = key.replace("/", " ").split()
    parts = []
    for word in words:
        if word in _TOKEN_PATTERNS:
            parts.append(_TOKEN_PATTERNS[word])
        else:
            parts.append(re.escape(word) + r"s?")
    return r"[\s/_-]+".join(parts)


def compile_query(keywords):
    """Return compiled regex patterns for the query keywords."""
    kws = split_keywords(keywords)
    patterns = []
    seen = set()

    def add(src, pat):
        if src not in seen:
            seen.add(src)
            patterns.append((src, re.compile(r"(?<![a-z0-9])" + pat + r"(?![a-z0-9])")))

    for kw in kws:
        add(kw, _keyword_pattern(kw))
    # Generic developer titles (Java Developer, Power BI Developer, ...) are
    # relevant whenever the query itself asks for any developer role.
    if any("developer" in k.lower().split() for k in kws):
        add("developer", r"(?:software[\s_-]+)?developers?")
    # Bare devops / generic data science variants when those role queries exist.
    if any(k.lower() in ("devops engineer", "devops") for k in kws):
        add("devops", r"(?:dev[\s_-]*ops|devops)")
    return patterns


def _match_keyword(text_norm, patterns):
    for src, pat in patterns:
        if pat.search(text_norm):
            return src
    return None


def matches_keywords(text, keywords):
    """Match query keywords/synonyms in arbitrary text (case-insensitive)."""
    patterns = compile_query(keywords)
    if not patterns:
        return True
    return _match_keyword(normalize_text(text), patterns) is not None


def matched_keyword(text, keywords):
    """Return the first matching query keyword for text, else None."""
    patterns = compile_query(keywords)
    if not patterns:
        return None
    return _match_keyword(normalize_text(text), patterns)


def matched_keyword_for_job(job, keywords):
    """Title-first keyword match for a job dict (fallback description if no title)."""
    job = job if isinstance(job, dict) else {}
    title = job.get("title") or ""
    if title:
        return matched_keyword(title, keywords)
    return matched_keyword(job.get("description") or "", keywords)


def job_matches_query(job, keywords, title_only=True):
    """Return True when a job's title (or fallback description) matches query.

    Title-first prevents noisy description mentions (e.g. a Geophysicist ad
    mentioning "IT support") from polluting the pool. For jobs without a title
    we fall back to the description.
    """
    patterns = compile_query(keywords)
    if not patterns:
        return True
    title = normalize_text(job.get("title") if isinstance(job, dict) else "")
    if title and _match_keyword(title, patterns):
        return True
    if title_only:
        if title:
            return False
        # No title: use description rather than dropping blind.
        return _match_keyword(normalize_text(job.get("description")), patterns) is not None
    combined = normalize_text(
        (job.get("title") or "") + " " + (job.get("description") or "")
    )
    return _match_keyword(combined, patterns) is not None


def filter_relevant_jobs(jobs, keywords, log=None, title_only=True):
    """Filter jobs by query relevance; returns (kept, stats_by_source)."""
    log = log or lgr
    patterns = compile_query(keywords)
    jobs = list(jobs or [])
    if not patterns:
        return jobs, {}
    stats = {}
    kept = []
    for job in jobs:
        src = job.get("source", "Unknown")
        st = stats.setdefault(src, {"total": 0, "kept": 0, "dropped": 0})
        st["total"] += 1
        if job_matches_query(job, keywords, title_only=title_only):
            kept.append(job)
            st["kept"] += 1
        else:
            st["dropped"] += 1
    for src, st in sorted(stats.items(), key=lambda kv: -kv[1]["total"]):
        log.info(
            "Relevance %-22s total=%d kept=%d dropped=%d",
            src, st["total"], st["kept"], st["dropped"],
        )
    log.info(
        "Relevance filter (%s keywords): %d -> %d jobs kept",
        len(split_keywords(keywords)), len(jobs), len(kept),
    )
    return kept, stats


def filter_relevant_database(db_path, keywords, dry_run=False, log=None):
    """Prune non-matching jobs from an existing DB.

    Jobs referenced by per-user feed membership (user_jobs), job tracking
    statuses, generated documents, or matching any complete user profile are
    kept regardless so profile-specific feeds/kits are never orphaned. Returns
    stats.
    """
    from app.db import get_db, init_db_conn

    log = log or lgr
    conn = get_db(db_path)
    try:
        init_db_conn(conn)
        rows = [dict(r) for r in conn.execute(
            "SELECT url, title, company, location, date_posted, source, "
            "description FROM jobs"
        ).fetchall()]
        protected = set()
        for table, col in (
            ("job_status", "url"),
            ("generated_documents", "job_url"),
            ("user_jobs", "url"),
        ):
            try:
                for r in conn.execute(f"SELECT DISTINCT {col} FROM {table}"):
                    if r[0]:
                        protected.add(r[0])
            except Exception:
                pass
        # Semantic (LLM) relevance decisions protect jobs even when their titles
        # do not match a static keyword phrase.
        try:
            for r in conn.execute(
                "SELECT DISTINCT job_url FROM job_relevance WHERE relevant = 1"
            ):
                if r[0]:
                    protected.add(r[0])
        except Exception:
            pass
        profiles = []
        try:
            from app.user_jobs import list_complete_profiles, match_job_for_profile
            profiles = list_complete_profiles(conn)
            if profiles:
                for job in rows:
                    if job.get("url") in protected:
                        continue
                    if any(match_job_for_profile(job, profile) for profile in profiles):
                        protected.add(job["url"])
        except Exception:
            profiles = []
        stats = {}
        to_delete = []
        for job in rows:
            src = job.get("source") or "Unknown"
            st = stats.setdefault(src, {"total": 0, "kept": 0, "dropped": 0,
                                        "protected_dropped": 0})
            st["total"] += 1
            if job_matches_query(job, keywords, title_only=True):
                st["kept"] += 1
            elif job.get("url") in protected:
                st["kept"] += 1
                st["protected_dropped"] += 1
            else:
                st["dropped"] += 1
                to_delete.append(job["url"])
        if not dry_run and to_delete:
            for url in to_delete:
                conn.execute("DELETE FROM jobs WHERE url = ?", (url,))
            conn.commit()
        total = len(rows)
        kept_n = total - len(to_delete)
        for src, st in sorted(stats.items(), key=lambda kv: -kv[1]["total"]):
            log.info(
                "DB relevance %-22s total=%d kept=%d dropped=%d",
                src, st["total"], st["kept"], st["dropped"],
            )
        log.info(
            "DB relevance filter: %d -> %d kept, %d to delete%s",
            total, kept_n, len(to_delete), " (dry-run)" if dry_run else "",
        )
        return stats, len(to_delete), len(protected)
    finally:
        conn.close()
