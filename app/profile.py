"""User profile data layer: profile page + JSON API + onboarding gate.

Profile data is the per-user foundation for future custom job pipelines:
- basics (optional contact/summary fields)
- job experiences (repeatable)
- skills (list)
- desired jobs / search roles (list)
- job levels (fixed options used in queries)

A user must complete all four core sections (experiences, skills, desired jobs,
job levels) before the jobs home or jobs APIs unlock.
"""

import json
import re
import sqlite3
from datetime import datetime, timezone
from functools import wraps

from flask import (
    Blueprint,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required

from .db import get_db

bp = Blueprint("profile", __name__)

JOB_LEVEL_OPTIONS = [
    "Internship",
    "Entry level",
    "Junior",
    "Mid level",
    "Senior",
    "Lead / Principal",
    "Manager",
    "Director / Executive",
]
_LEVEL_BY_LOWER = {v.lower(): v for v in JOB_LEVEL_OPTIONS}

ALERT_FREQUENCY_OPTIONS = [
    ("on_post", "When a job is posted"),
    ("hourly", "Every hour"),
    ("every_2h", "Every 2 hours"),
    ("every_6h", "Every 6 hours"),
    ("twice_daily", "Twice a day"),
    ("daily", "Daily"),
]
ALERT_FREQUENCY_VALUES = {value for value, _label in ALERT_FREQUENCY_OPTIONS}
DEFAULT_ALERT_FREQUENCY = "on_post"
DEFAULT_ALERT_LEVELS = ["Entry level", "Internship"]
DEFAULT_ALERT_JOB_TYPES = [
    "International Relations",
    "Research & Policy",
    "Programme Management",
    "Monitoring & Evaluation",
    "ESG & Sustainability",
    "Climate & Environment",
    "Governance & Compliance",
    "Development & Trade",
]


def _alert_job_type_allowed():
    """All job-type values known to the classifier (policy + tech taxonomies)."""
    from .classification import JOB_TYPE_OPTIONS, POLICY_JOB_TYPE_OPTIONS
    values = list(POLICY_JOB_TYPE_OPTIONS)
    for value in JOB_TYPE_OPTIONS:
        if value not in values:
            values.append(value)
    return {value.lower(): value for value in values}


def job_type_options_for_profile(profile):
    """Job-type options matching the taxonomy used for this profile."""
    from .classification import (
        JOB_TYPE_OPTIONS,
        POLICY_JOB_TYPE_OPTIONS,
        profile_job_type_taxonomy,
    )
    taxonomy = profile_job_type_taxonomy(profile or {})
    options = list(POLICY_JOB_TYPE_OPTIONS if taxonomy == "policy" else JOB_TYPE_OPTIONS)
    # Keep saved values visible even if the profile taxonomy changed.
    for value in (profile or {}).get("alert_job_types") or []:
        if value and value not in options:
            options.append(value)
    return options


def normalize_whatsapp_phone(value):
    """Canonicalize an optional WhatsApp number to E.164-like +digits."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ProfileValidationError("whatsapp_phone must be a string")
    raw = value.strip()
    if not raw:
        return ""
    if len(raw) > 40:
        raise ProfileValidationError("whatsapp_phone must be at most 40 characters")
    compact = re.sub(r"[\s().-]+", "", raw)
    if compact.startswith("00"):
        compact = "+" + compact[2:]
    if not re.fullmatch(r"\+?\d{9,15}", compact):
        raise ProfileValidationError(
            "whatsapp_phone must be a valid phone number, e.g. +254793521690"
        )
    digits = compact.lstrip("+")
    if compact.startswith("+"):
        return "+" + digits
    if digits.startswith("0") and len(digits) >= 10:
        return "+254" + digits[1:]
    if len(digits) == 12 and digits.startswith("254"):
        return "+" + digits
    return "+" + digits

MAX_EXPERIENCES = 30
MAX_SKILLS = 60
MAX_DESIRED_JOBS = 300
MAX_EXPERIENCE_DESCRIPTION = 3000
MAX_SUMMARY = 3000


class ProfileValidationError(ValueError):
    pass


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_scalar(value, field, max_len, required=False):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ProfileValidationError(f"{field} must be a string")
    value = value.strip()
    if len(value) > max_len:
        raise ProfileValidationError(f"{field} must be at most {max_len} characters")
    if required and not value:
        raise ProfileValidationError(f"{field} is required")
    return value


def _clean_string_list(value, field, max_items, max_len, canonical=None):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ProfileValidationError(f"{field} must be a list of strings")
    out = []
    seen = set()
    for item in value:
        if not isinstance(item, str):
            raise ProfileValidationError(f"{field} items must be strings")
        text = " ".join(item.strip().split())
        if not text:
            continue
        if len(text) > max_len:
            raise ProfileValidationError(
                f"{field} items must be at most {max_len} characters"
            )
        if canonical is not None:
            text = canonical.get(text.lower(), None)
            if text is None:
                raise ProfileValidationError(
                    f"Invalid {field} value: {item}. Allowed: {', '.join(JOB_LEVEL_OPTIONS)}"
                )
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    if len(out) > max_items:
        raise ProfileValidationError(f"{field} can contain at most {max_items} items")
    return out


def _clean_experiences(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ProfileValidationError("experiences must be a list")
    out = []
    for idx, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise ProfileValidationError(f"experience #{idx} must be an object")
        title = _clean_scalar(item.get("job_title"), f"Experience #{idx} job title", 150)
        company = _clean_scalar(item.get("company"), f"Experience #{idx} company", 150)
        location = _clean_scalar(item.get("location"), f"Experience #{idx} location", 150)
        start_date = _clean_scalar(item.get("start_date"), f"Experience #{idx} start date", 40)
        end_date = _clean_scalar(item.get("end_date"), f"Experience #{idx} end date", 40)
        description = _clean_scalar(
            item.get("description"), f"Experience #{idx} description", MAX_EXPERIENCE_DESCRIPTION
        )
        raw_current = item.get("is_current", False)
        if isinstance(raw_current, str):
            is_current = raw_current.strip().lower() in ("1", "true", "yes", "on")
        else:
            is_current = bool(raw_current)
        if not any([title, company, location, start_date, end_date, description]) and not is_current:
            continue  # ignore completely blank rows
        if not title:
            raise ProfileValidationError(f"Experience #{idx}: job title is required")
        if not company:
            raise ProfileValidationError(f"Experience #{idx}: company is required")
        if is_current:
            end_date = ""
        out.append(
            {
                "job_title": title,
                "company": company,
                "location": location,
                "start_date": start_date,
                "end_date": end_date,
                "is_current": is_current,
                "description": description,
            }
        )
    if len(out) > MAX_EXPERIENCES:
        raise ProfileValidationError(
            f"At most {MAX_EXPERIENCES} job experiences can be saved"
        )
    return out


def validate_profile_payload(data):
    """Validate/replace payload; raise ProfileValidationError on bad input."""
    if not isinstance(data, dict):
        raise ProfileValidationError("Profile payload must be a JSON object")
    alert_frequency = _clean_scalar(
        data.get("alert_frequency"), "alert_frequency", 30
    ) or DEFAULT_ALERT_FREQUENCY
    alert_frequency = alert_frequency.lower()
    if alert_frequency not in ALERT_FREQUENCY_VALUES:
        raise ProfileValidationError(
            "Invalid alert_frequency. Allowed: "
            + ", ".join(v for v, _label in ALERT_FREQUENCY_OPTIONS)
        )
    alert_levels = _clean_string_list(
        data.get("alert_levels", DEFAULT_ALERT_LEVELS),
        "alert_levels",
        len(JOB_LEVEL_OPTIONS),
        60,
        canonical=_LEVEL_BY_LOWER,
    )
    allowed_job_types = _alert_job_type_allowed()
    alert_job_types = _clean_string_list(
        data.get("alert_job_types", DEFAULT_ALERT_JOB_TYPES),
        "alert_job_types",
        len(allowed_job_types),
        80,
        canonical=allowed_job_types,
    )
    clean = {
        "full_name": _clean_scalar(data.get("full_name"), "Full name", 150),
        "headline": _clean_scalar(data.get("headline"), "Headline", 200),
        "location": _clean_scalar(data.get("location"), "Location", 150),
        "phone": _clean_scalar(data.get("phone"), "Phone", 40),
        "summary": _clean_scalar(data.get("summary"), "Summary", MAX_SUMMARY),
        "desired_jobs": _clean_string_list(
            data.get("desired_jobs"), "desired_jobs", MAX_DESIRED_JOBS, 100
        ),
        "job_levels": _clean_string_list(
            data.get("job_levels"), "job_levels", len(JOB_LEVEL_OPTIONS), 60,
            canonical=_LEVEL_BY_LOWER,
        ),
        "experiences": _clean_experiences(data.get("experiences")),
        "skills": _clean_string_list(data.get("skills"), "skills", MAX_SKILLS, 60),
        "whatsapp_phone": normalize_whatsapp_phone(data.get("whatsapp_phone")),
        "alert_frequency": alert_frequency,
        "alert_levels": alert_levels,
        "alert_job_types": alert_job_types,
    }
    return clean


def _missing_fields(clean):
    missing = []
    if not clean["desired_jobs"]:
        missing.append("Add at least one job title you want searched")
    if not clean["job_levels"]:
        missing.append("Select at least one job level")
    if not clean["experiences"]:
        missing.append("Add at least one job experience")
    if not clean["skills"]:
        missing.append("Add at least one skill")
    return missing


def is_complete_profile(profile):
    return not bool(profile.get("missing"))


def _load_json_list(raw):
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return [str(x) for x in val] if isinstance(val, list) else []
    except (TypeError, ValueError):
        return []


def _profile_from_conn(conn, user_id, default_name="", default_email=""):
    row = conn.execute(
        "SELECT full_name, headline, location, phone, summary, desired_jobs, "
        "job_levels, whatsapp_phone, alert_frequency, alert_levels, "
        "alert_job_types, alerts_started_at, updated_at, created_at "
        "FROM user_profiles WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    exp_rows = conn.execute(
        "SELECT id, job_title, company, location, start_date, end_date, "
        "is_current, description FROM user_experiences WHERE user_id = ? "
        "ORDER BY sort_order ASC, id ASC",
        (user_id,),
    ).fetchall()
    skill_rows = conn.execute(
        "SELECT name FROM user_skills WHERE user_id = ? ORDER BY sort_order ASC, id ASC",
        (user_id,),
    ).fetchall()

    if row is None:
        profile = {
            "full_name": default_name or "",
            "headline": "",
            "location": "",
            "phone": "",
            "summary": "",
            "desired_jobs": [],
            "job_levels": [],
            "experiences": [],
            "skills": [],
            "whatsapp_phone": "",
            "alert_frequency": DEFAULT_ALERT_FREQUENCY,
            "alert_levels": list(DEFAULT_ALERT_LEVELS),
            "alert_job_types": list(DEFAULT_ALERT_JOB_TYPES),
            "alerts_started_at": None,
            "updated_at": None,
            "created_at": None,
        }
    else:
        profile = {
            "full_name": row["full_name"] or default_name or "",
            "headline": row["headline"] or "",
            "location": row["location"] or "",
            "phone": row["phone"] or "",
            "summary": row["summary"] or "",
            "desired_jobs": _load_json_list(row["desired_jobs"]),
            "job_levels": _load_json_list(row["job_levels"]),
            "whatsapp_phone": row["whatsapp_phone"] or "",
            "alert_frequency": row["alert_frequency"] or DEFAULT_ALERT_FREQUENCY,
            "alert_levels": (
                _load_json_list(row["alert_levels"])
                if row["alert_levels"] not in (None, "")
                else list(DEFAULT_ALERT_LEVELS)
            ),
            "alert_job_types": (
                _load_json_list(row["alert_job_types"])
                if row["alert_job_types"] not in (None, "")
                else list(DEFAULT_ALERT_JOB_TYPES)
            ),
            "alerts_started_at": row["alerts_started_at"],
            "experiences": [
                {
                    "id": r["id"],
                    "job_title": r["job_title"] or "",
                    "company": r["company"] or "",
                    "location": r["location"] or "",
                    "start_date": r["start_date"] or "",
                    "end_date": r["end_date"] or "",
                    "is_current": bool(r["is_current"]),
                    "description": r["description"] or "",
                }
                for r in exp_rows
            ],
            "skills": [r["name"] for r in skill_rows],
            "updated_at": row["updated_at"],
            "created_at": row["created_at"],
        }
    profile["missing"] = _missing_fields(profile)
    profile["completed"] = not profile["missing"]
    return profile


def get_profile(db_path, user_id, default_name="", default_email=""):
    conn = get_db(db_path)
    try:
        return _profile_from_conn(conn, user_id, default_name, default_email)
    finally:
        conn.close()


def profile_is_complete(db_path, user_id):
    conn = get_db(db_path)
    try:
        prof = _profile_from_conn(conn, user_id)
        return bool(prof["completed"])
    finally:
        conn.close()


def save_profile(db_path, user_id, payload):
    """Validate + replace profile/experience/skills atomically; returns profile."""
    if not isinstance(payload, dict):
        validate_profile_payload(payload)
    now = _now_iso()
    conn = get_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT whatsapp_phone, alert_frequency, alert_levels, "
            "alert_job_types, alerts_started_at "
            "FROM user_profiles WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        validation_payload = dict(payload)
        if existing is not None:
            for key, fallback in (
                ("whatsapp_phone", existing["whatsapp_phone"] or ""),
                ("alert_frequency", existing["alert_frequency"] or DEFAULT_ALERT_FREQUENCY),
                (
                    "alert_levels",
                    _load_json_list(existing["alert_levels"])
                    if existing["alert_levels"] not in (None, "")
                    else list(DEFAULT_ALERT_LEVELS),
                ),
                (
                    "alert_job_types",
                    _load_json_list(existing["alert_job_types"])
                    if existing["alert_job_types"] not in (None, "")
                    else list(DEFAULT_ALERT_JOB_TYPES),
                ),
            ):
                if key not in validation_payload:
                    validation_payload[key] = fallback
        clean = validate_profile_payload(validation_payload)
        old_phone = existing["whatsapp_phone"] if existing is not None else ""
        old_started = existing["alerts_started_at"] if existing is not None else None
        new_phone = clean["whatsapp_phone"]
        if not new_phone:
            started_at = None
        elif existing is not None and old_phone == new_phone and old_started:
            started_at = old_started
        else:
            started_at = now
        conn.execute(
            """
            INSERT INTO user_profiles
                (user_id, full_name, headline, location, phone, summary,
                 desired_jobs, job_levels, whatsapp_phone, alert_frequency,
                 alert_levels, alert_job_types, alerts_started_at,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                full_name = excluded.full_name,
                headline = excluded.headline,
                location = excluded.location,
                phone = excluded.phone,
                summary = excluded.summary,
                desired_jobs = excluded.desired_jobs,
                job_levels = excluded.job_levels,
                whatsapp_phone = excluded.whatsapp_phone,
                alert_frequency = excluded.alert_frequency,
                alert_levels = excluded.alert_levels,
                alert_job_types = excluded.alert_job_types,
                alerts_started_at = excluded.alerts_started_at,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                clean["full_name"] or None,
                clean["headline"] or None,
                clean["location"] or None,
                clean["phone"] or None,
                clean["summary"] or None,
                json.dumps(clean["desired_jobs"]),
                json.dumps(clean["job_levels"]),
                clean["whatsapp_phone"] or None,
                clean["alert_frequency"],
                json.dumps(clean["alert_levels"]),
                json.dumps(clean["alert_job_types"]),
                started_at,
                now,
                now,
            ),
        )
        conn.execute("DELETE FROM user_experiences WHERE user_id = ?", (user_id,))
        for order, exp in enumerate(clean["experiences"]):
            conn.execute(
                """
                INSERT INTO user_experiences
                    (user_id, job_title, company, location, start_date, end_date,
                     is_current, description, sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, exp["job_title"], exp["company"], exp["location"],
                    exp["start_date"], exp["end_date"], int(exp["is_current"]),
                    exp["description"], order,
                ),
            )
        conn.execute("DELETE FROM user_skills WHERE user_id = ?", (user_id,))
        for order, skill in enumerate(clean["skills"]):
            conn.execute(
                "INSERT INTO user_skills (user_id, name, sort_order) VALUES (?, ?, ?)",
                (user_id, skill, order),
            )
        conn.commit()
        return _profile_from_conn(conn, user_id)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def profile_complete_required(view):
    """Require a completed profile; API gets JSON 403, pages redirect /profile."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not profile_is_complete(current_app.config["DATABASE"], current_user.id):
            if request.path.startswith("/api/"):
                return jsonify({
                    "error": "Complete your profile first",
                    "needs_profile": True,
                }), 403
            return redirect(url_for("profile.profile_page"))
        return view(*args, **kwargs)
    return wrapped


def _user_payload():
    return {
        "id": current_user.id,
        "email": getattr(current_user, "email", "") or "",
        "name": getattr(current_user, "name", "") or "",
    }


def _json_body():
    data = request.get_json(silent=True)
    if data is None:
        raw = request.get_data(as_text=True)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
    return data if isinstance(data, dict) else None


@bp.route("/profile")
@login_required
def profile_page():
    profile = get_profile(
        current_app.config["DATABASE"], current_user.id,
        default_name=getattr(current_user, "name", "") or "",
        default_email=getattr(current_user, "email", "") or "",
    )
    return render_template(
        "profile.html",
        user=_user_payload(),
        profile=profile,
        levels=JOB_LEVEL_OPTIONS,
        alert_frequencies=ALERT_FREQUENCY_OPTIONS,
        job_types=job_type_options_for_profile(profile),
        default_alert_job_types=DEFAULT_ALERT_JOB_TYPES,
        missing=profile["missing"],
    )


@bp.route("/api/profile", methods=["GET", "POST", "PUT"])
@login_required
def api_profile():
    db_path = current_app.config["DATABASE"]
    if request.method == "GET":
        profile = get_profile(
            db_path, current_user.id,
            default_name=getattr(current_user, "name", "") or "",
            default_email=getattr(current_user, "email", "") or "",
        )
        return jsonify({
            "profile": profile,
            "options": {
                "job_levels": JOB_LEVEL_OPTIONS,
                "alert_frequencies": [
                    {"value": value, "label": label}
                    for value, label in ALERT_FREQUENCY_OPTIONS
                ],
                "alert_job_types": job_type_options_for_profile(profile),
                "default_alert_job_types": list(DEFAULT_ALERT_JOB_TYPES),
            },
        })

    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400
    try:
        profile = save_profile(db_path, current_user.id, data)
    except ProfileValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({
        "ok": True,
        "profile": profile,
        "completed": profile["completed"],
        "missing": profile["missing"],
        "redirect": "/" if profile["completed"] else "/profile",
    })
