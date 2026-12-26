"""Build the AI/CV candidate profile from the logged-in user's profile.

The database profile (``user_profiles`` + experiences + skills + account email)
is the single source of truth for generated CVs, cover letters and emails.
Nothing here is hardcoded to a demo candidate.
"""

from __future__ import annotations

import hashlib
import json
import re

_VOLUNTEER_TITLE_RE = re.compile(
    r"^(?:volunteer(?:ing)?(?:\s+(?:work|experience|role))?"
    r"|volunteer\s*[-\u2013\u2014:,].*)$",
    re.I,
)


def looks_like_volunteer_role_title(title):
    """True for generic volunteer role titles, not paid roles like Coordinator."""
    return bool(_VOLUNTEER_TITLE_RE.match(str(title or "").strip()))


def _format_dates(start_date, end_date, is_current):
    start = str(start_date or "").strip()
    end = str(end_date or "").strip()
    if is_current:
        return f"{start} - Present" if start else "Present"
    if start and end:
        return f"{start} - {end}"
    return start or end


def build_candidate_profile(user_profile, email="", fallback_name=""):
    """Convert stored profile fields into the prompt/CV candidate shape."""
    profile = user_profile or {}
    full_name = (
        str(profile.get("full_name") or "").strip()
        or str(fallback_name or "").strip()
    )
    experience = []
    volunteer = []
    for item in profile.get("experiences") or []:
        if not isinstance(item, dict):
            continue
        entry = {
            "title": str(item.get("job_title") or "").strip(),
            "company": str(item.get("company") or "").strip(),
            "location": str(item.get("location") or "").strip(),
            "dates": _format_dates(
                item.get("start_date"), item.get("end_date"),
                bool(item.get("is_current")),
            ),
            "is_current": bool(item.get("is_current")),
            "description": str(item.get("description") or "").strip(),
        }
        if not any(entry.get(k) for k in ("title", "company", "location", "dates", "description")):
            continue
        if looks_like_volunteer_role_title(entry["title"]):
            volunteer.append(entry)
        else:
            experience.append(entry)
    return {
        "full_name": full_name,
        "headline": str(profile.get("headline") or "").strip(),
        "location": str(profile.get("location") or "").strip(),
        "email": str(email or "").strip(),
        "phone": str(profile.get("phone") or "").strip(),
        "summary": str(profile.get("summary") or "").strip(),
        "desired_jobs": [
            str(x).strip() for x in (profile.get("desired_jobs") or []) if str(x).strip()
        ],
        "job_levels": [
            str(x).strip() for x in (profile.get("job_levels") or []) if str(x).strip()
        ],
        "skills": [
            str(x).strip() for x in (profile.get("skills") or []) if str(x).strip()
        ],
        "experience": experience,
        "volunteer": volunteer,
        # Education/certifications are not separate profile fields today; the
        # model may use details present in the profile summary, never invent.
        "education": [],
        "certifications": [],
    }


def candidate_profile_fingerprint(profile):
    """Stable hash of the prompt/CV candidate profile for cache invalidation."""
    canonical = json.dumps(
        profile or {}, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_candidate_profile(db_path, user_id):
    """Load the logged-in user's profile + account email from SQLite."""
    from .db import get_db
    from .profile import get_profile

    conn = get_db(db_path)
    try:
        user_row = conn.execute(
            "SELECT email, name FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    finally:
        conn.close()
    email = user_row["email"] if user_row is not None else ""
    fallback_name = user_row["name"] if user_row is not None else ""
    stored = get_profile(db_path, user_id)
    return build_candidate_profile(stored, email=email, fallback_name=fallback_name)
