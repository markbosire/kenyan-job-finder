"""Page routes and per-user jobs/status JSON API."""

import base64
import json
import math
import os
from datetime import datetime, timedelta, timezone

from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import current_user, login_required

from . import ai, cv
from .candidate_profile import load_candidate_profile
from .classification import (
    JOB_TYPE_OPTIONS,
    classify_job_for_profile,
    job_level_for,
    job_type_for,
    job_type_for_policy,
    profile_job_type_taxonomy,
)
from .application_method import (
    application_method_label,
    application_method_tooltip,
    resolve_application_method,
)
from .db import get_db, get_generated_document
from .direct_links import is_search_results_url
from .job_visibility import has_user_feed, visible_jobs_sql
from .profile import get_profile, profile_complete_required, profile_is_complete
from .saved_searches import (
    SavedSearchValidationError,
    delete_saved_search,
    list_saved_searches,
    remember_search,
)

bp = Blueprint("main", __name__)

EAT = timezone(timedelta(hours=3), "EAT")


def _format_eat_timestamp(value):
    """Render a stored UTC timestamp in Nairobi/EAT (UTC+3)."""
    text = str(value or "").strip()
    if not text:
        return ""
    raw = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        try:
            dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(EAT).strftime("%Y-%m-%d %H:%M:%S EAT")


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_GENERATED_DIR = os.path.join(REPO_ROOT, "data", "generated")
# Dead postings and unlinked GoogleJobs rows are filtered by
# app.job_visibility.visible_jobs_sql; users with a completed feed are scoped
# to their distributed jobs (plus explicitly tracked ones).


def _generated_dir():
    return current_app.config.get("GENERATED_DIR") or DEFAULT_GENERATED_DIR


def _existing_payload(doc):
    if doc is None:
        return None
    return {
        "cv_text": doc["cv_text"],
        "cover_letter_text": doc["cover_letter_text"],
        "email_subject": doc["email_subject"],
        "email_body": doc["email_body"],
        "cv_pdf_url": f"/api/jobs/artifacts/{doc['id']}/cv.pdf",
        "cv_docx_url": f"/api/jobs/artifacts/{doc['id']}/cv.docx",
        "cover_pdf_url": f"/api/jobs/artifacts/{doc['id']}/cover_letter.pdf",
        "cover_docx_url": f"/api/jobs/artifacts/{doc['id']}/cover_letter.docx",
        "provider": doc["provider"],
        "model": doc["model"],
        "created_at": doc["created_at"],
    }


def _json_body():
    """Parse a JSON object body; None means missing/malformed body."""
    data = request.get_json(silent=True)
    if data is None:
        raw = request.get_data(as_text=True)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return None
    return data if isinstance(data, dict) else None


def _current_user_payload():
    return {
        "id": current_user.id,
        "email": getattr(current_user, "email", "") or "",
        "name": getattr(current_user, "name", "") or "",
    }


def _sources_payload(db_path, user_id):
    """Summarise the user's visible job feed/sources (feed-scoped after cron)."""
    conn = get_db(db_path)
    latest_run_at = ""
    try:
        # The Sources "Latest run" time should reflect the last per-user cron
        # check, even when it found no new jobs (job last_seen only moves when
        # postings are added/updated).
        try:
            last_run = conn.execute(
                """
                SELECT COALESCE(finished_at, started_at) AS run_at
                FROM user_lookup_runs
                WHERE user_id = ?
                  AND COALESCE(finished_at, started_at) IS NOT NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
            latest_run_at = (last_run["run_at"] or "") if last_run else ""
        except Exception:
            latest_run_at = ""
        feed_ready = has_user_feed(conn, user_id)
        if feed_ready:
            totals = conn.execute(
                f"""
                SELECT COUNT(*) AS total_jobs,
                       COUNT(DISTINCT COALESCE(NULLIF(j.source, ''), 'Unknown')) AS source_count,
                       MIN(NULLIF(j.date_posted, '')) AS earliest,
                       MAX(NULLIF(j.date_posted, '')) AS latest,
                       MAX(j.last_seen) AS run_at
                FROM jobs j
                LEFT JOIN job_status s
                       ON s.url = j.url AND s.user_id = ?
                LEFT JOIN user_jobs uj
                       ON uj.user_id = ? AND uj.url = j.url
                WHERE {visible_jobs_sql('j')}
                  AND (uj.url IS NOT NULL OR s.status IS NOT NULL)
                """,
                (user_id, user_id),
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT COALESCE(NULLIF(j.source, ''), 'Unknown') AS source,
                       COUNT(*) AS jobs,
                       SUM(CASE WHEN s.status = 'applied' THEN 1 ELSE 0 END) AS applied,
                       SUM(CASE WHEN s.status = 'ignored' THEN 1 ELSE 0 END) AS ignored,
                       MIN(NULLIF(j.date_posted, '')) AS earliest,
                       MAX(NULLIF(j.date_posted, '')) AS latest,
                       MAX(j.last_seen) AS last_seen
                FROM jobs j
                LEFT JOIN job_status s
                       ON s.url = j.url AND s.user_id = ?
                LEFT JOIN user_jobs uj
                       ON uj.user_id = ? AND uj.url = j.url
                WHERE {visible_jobs_sql('j')}
                  AND (uj.url IS NOT NULL OR s.status IS NOT NULL)
                GROUP BY COALESCE(NULLIF(j.source, ''), 'Unknown')
                ORDER BY jobs DESC, source COLLATE NOCASE ASC
                """,
                (user_id, user_id),
            ).fetchall()
        else:
            totals = conn.execute(
                f"""
                SELECT COUNT(*) AS total_jobs,
                       COUNT(DISTINCT COALESCE(NULLIF(source, ''), 'Unknown')) AS source_count,
                       MIN(NULLIF(date_posted, '')) AS earliest,
                       MAX(NULLIF(date_posted, '')) AS latest,
                       MAX(last_seen) AS run_at
                FROM jobs
                WHERE {visible_jobs_sql()}
                """
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT COALESCE(NULLIF(j.source, ''), 'Unknown') AS source,
                       COUNT(*) AS jobs,
                       SUM(CASE WHEN s.status = 'applied' THEN 1 ELSE 0 END) AS applied,
                       SUM(CASE WHEN s.status = 'ignored' THEN 1 ELSE 0 END) AS ignored,
                       MIN(NULLIF(j.date_posted, '')) AS earliest,
                       MAX(NULLIF(j.date_posted, '')) AS latest,
                       MAX(j.last_seen) AS last_seen
                FROM jobs j
                LEFT JOIN job_status s
                       ON s.url = j.url AND s.user_id = ?
                WHERE {visible_jobs_sql('j')}
                GROUP BY COALESCE(NULLIF(j.source, ''), 'Unknown')
                ORDER BY jobs DESC, source COLLATE NOCASE ASC
                """,
                (user_id,),
            ).fetchall()
    finally:
        conn.close()

    total = int(totals["total_jobs"] or 0)
    sources = []
    for row in rows:
        count = int(row["jobs"] or 0)
        sources.append({
            "name": row["source"],
            "count": count,
            "applied": int(row["applied"] or 0),
            "ignored": int(row["ignored"] or 0),
            "share": round((count / total * 100), 1) if total else 0.0,
            "earliest": row["earliest"] or "",
            "latest": row["latest"] or "",
            "last_seen": row["last_seen"] or "",
        })
    return {
        "summary": {
            "total_jobs": total,
            "source_count": int(totals["source_count"] or 0),
            "earliest": totals["earliest"] or "",
            "latest": totals["latest"] or "",
            "run_at": latest_run_at or totals["run_at"] or "",
            "run_at_eat": _format_eat_timestamp(latest_run_at or totals["run_at"]),
        },
        "sources": sources,
    }


@bp.route("/")
def index():
    if not current_user.is_authenticated:
        return redirect(url_for("main.login"))
    if not profile_is_complete(current_app.config["DATABASE"], current_user.id):
        return redirect(url_for("profile.profile_page"))
    index_path = current_app.config["INDEX_HTML"]
    if not os.path.isfile(index_path):
        return jsonify({"error": "Dashboard not found"}), 404
    response = send_file(index_path, max_age=0)
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@bp.route("/sources")
@login_required
@profile_complete_required
def sources_page():
    payload = _sources_payload(current_app.config["DATABASE"], current_user.id)
    return render_template(
        "sources.html",
        summary=payload["summary"],
        sources=payload["sources"],
        user=_current_user_payload(),
    )


@bp.route("/api/sources")
@login_required
@profile_complete_required
def sources_api():
    return jsonify(_sources_payload(current_app.config["DATABASE"], current_user.id))


@bp.route("/login")
def login():
    if current_user.is_authenticated:
        return redirect("/")
    return render_template("login.html")


@bp.route("/register")
def register():
    if current_user.is_authenticated:
        return redirect("/")
    return render_template("register.html")


@bp.route("/api/health")
def health():
    return jsonify({"ok": True})


PAGE_SIZE_DEFAULT = 20
PAGE_SIZE_MAX = 100
PAGE_DATE_CUTOFFS = {"1d": 1, "3d": 3, "7d": 7, "14d": 14, "30d": 30}


def _escape_like(value):
    """Escape a user search term for SQLite LIKE ... ESCAPE '\'."""
    return (
        str(value or "")
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def _row_get(row, name, default=None):
    try:
        value = row[name]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _serialize_job_row(r, profile, feed_ready):
    """Build the public job payload for one DB row."""
    raw_job = {
        "url": r["url"],
        "title": r["title"],
        "company": r["company"],
        "location": r["location"],
        "date_posted": r["date_posted"],
        "source": r["source"],
        "description": r["description"],
        "status": r["status"],
        "direct_url": r["direct_url"] or "",
        "direct_url_status": r["direct_url_status"] or "",
    }
    analysis = resolve_application_method(raw_job, r)
    evidence = analysis.get("evidence") or []
    method = analysis.get("method") or "unknown"
    job = dict(raw_job)
    api_status = raw_job.get("direct_url_status") or ""
    api_posting_url = raw_job["direct_url"] or raw_job["url"]
    api_can_open = bool(
        api_posting_url.startswith(("http://", "https://"))
        and not is_search_results_url(api_posting_url)
        and api_status not in ("expired", "removed")
    )
    job.update({
        "direct_url": api_posting_url,
        "direct_url_resolved": bool(
            raw_job["direct_url"]
            and raw_job["direct_url"] != raw_job["url"]
        ),
        "direct_url_usable": api_can_open,
        "job_level": "",
        "job_type": "",
        "application_method": method,
        "application_method_label": application_method_label(method),
        "application_method_confidence": float(
            analysis.get("confidence") or 0.0
        ),
        "application_method_evidence": evidence,
        "application_method_tooltip": application_method_tooltip(
            evidence, method, notes=analysis.get("notes"),
            fetch_errors=analysis.get("fetch_errors"),
        ),
        "application_method_checked_at": analysis.get("checked_at"),
        "application_method_fresh": bool(analysis.get("fresh")),
        "feed_ready": feed_ready,
        "matched_keyword": (_row_get(r, "matched_keyword", "") or "") if feed_ready else "",
        "delivered_at": (_row_get(r, "delivered_at", "") or "") if feed_ready else "",
        "first_delivered_at": (_row_get(r, "first_delivered_at", "") or "") if feed_ready else "",
        "is_new": bool(_row_get(r, "is_new", 0)) if feed_ready else False,
    })
    job["job_level"], job["job_type"] = classify_job_for_profile(job, profile)
    return job


def _jobs_scope_sql(feed_ready):
    """SQL join/where fragment and bound params for the visible user scope."""
    join = (
        "FROM jobs j "
        "LEFT JOIN job_status s ON s.url = j.url AND s.user_id = ? "
        "LEFT JOIN user_jobs uj ON uj.url = j.url AND uj.user_id = ? "
        f"WHERE {visible_jobs_sql('j')}"
    )
    if feed_ready:
        join += " AND (uj.url IS NOT NULL OR s.status IS NOT NULL)"
    return join


def _paginated_job_select_sql_for(feed_ready):
    return f"""
        SELECT j.url, j.title, j.company, j.location, j.date_posted,
               j.source, j.description, j.direct_url,
               j.direct_url_status, j.application_method,
               j.application_method_confidence,
               j.application_method_evidence,
               j.application_method_checked_at,
               j.application_method_fingerprint, s.status,
               uj.matched_keyword, uj.delivered_at,
               uj.first_delivered_at, uj.is_new
        {_jobs_scope_sql(feed_ready)}
    """


def _job_counts(conn, user_id, feed_ready):
    scope = _jobs_scope_sql(feed_ready)
    rows = conn.execute(
        f"""
        SELECT COALESCE(s.status, '') AS status, COUNT(*) AS n
        {scope}
        GROUP BY COALESCE(s.status, '')
        """,
        (user_id, user_id),
    ).fetchall()
    counts = {"all": 0, "bookmarked": 0, "applied": 0, "ignored": 0}
    for row in rows:
        status = str(row["status"] or "")
        key = status or "all"
        if key in counts:
            counts[key] = int(row["n"] or 0)
    return counts


def _job_facets(conn, user_id, profile, feed_ready):
    scope = _jobs_scope_sql(feed_ready)
    sources = [
        str(r["source"] or "Unknown")
        for r in conn.execute(
            f"""
            SELECT DISTINCT COALESCE(NULLIF(j.source, ''), 'Unknown') AS source
            {scope}
            ORDER BY source COLLATE NOCASE ASC
            """,
            (user_id, user_id),
        ).fetchall()
    ]
    taxonomy = profile_job_type_taxonomy(profile)
    levels = set()
    types = set()
    for row in conn.execute(
        f"""
        SELECT j.title, SUBSTR(COALESCE(j.description, ''), 1, 900) AS description
        {scope}
        """,
        (user_id, user_id),
    ):
        title = row["title"] or ""
        description = row["description"] or ""
        levels.add(job_level_for(title, description))
        if taxonomy == "policy":
            types.add(job_type_for_policy(title, description))
        else:
            types.add(job_type_for(title, description))
    return {
        "sources": sources,
        "levels": sorted(levels),
        "types": sorted(types),
    }


def _parse_pagination_args(args):
    try:
        page = max(1, int(args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = int(args.get("per_page", PAGE_SIZE_DEFAULT))
    except (TypeError, ValueError):
        per_page = PAGE_SIZE_DEFAULT
    per_page = max(1, min(PAGE_SIZE_MAX, per_page))
    return page, per_page


def _paginated_jobs_payload(conn, profile, user_id, feed_ready, args):
    page, per_page = _parse_pagination_args(args)
    tab = str(args.get("tab") or "all").strip().lower()
    if tab not in ("all", "bookmarked", "applied", "ignored"):
        tab = "all"
    q = str(args.get("q") or "").strip()
    source = str(args.get("source") or "").strip()
    location = str(args.get("location") or "").strip()
    date = str(args.get("date") or "").strip()
    level = str(args.get("level") or "").strip()
    type_filter = str(args.get("type") or "").strip()
    method_filter = str(args.get("method") or "").strip()
    include_facets = str(args.get("include_facets") or "").strip().lower() in (
        "1", "true", "yes", "on"
    )

    scope = _jobs_scope_sql(feed_ready)
    conditions = []
    params = [user_id, user_id]
    if tab == "all":
        conditions.append("COALESCE(s.status, '') = ''")
    else:
        conditions.append("s.status = ?")
        params.append(tab)
    if source and source.lower() != "all":
        conditions.append("COALESCE(NULLIF(j.source, ''), 'Unknown') = ?")
        params.append(source)
    if location:
        conditions.append("LOWER(COALESCE(j.location, '')) LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(location.lower())}%")
    if q:
        like = f"%{_escape_like(q.lower())}%"
        conditions.append(
            "(LOWER(COALESCE(j.title, '')) LIKE ? ESCAPE '\\' OR "
            "LOWER(COALESCE(j.company, '')) LIKE ? ESCAPE '\\' OR "
            "LOWER(COALESCE(j.location, '')) LIKE ? ESCAPE '\\' OR "
            "LOWER(COALESCE(j.source, '')) LIKE ? ESCAPE '\\' OR "
            "LOWER(COALESCE(j.description, '')) LIKE ? ESCAPE '\\')"
        )
        params.extend([like] * 5)
    if date:
        today = datetime.now(timezone.utc).date()
        date_glob = "j.date_posted GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'"
        if date == "older":
            cutoff = (today - timedelta(days=30)).isoformat()
            conditions.append(f"j.date_posted != '' AND {date_glob} AND j.date_posted < ?")
            params.append(cutoff)
        elif date in PAGE_DATE_CUTOFFS:
            cutoff = (today - timedelta(days=PAGE_DATE_CUTOFFS[date])).isoformat()
            conditions.append(f"j.date_posted != '' AND {date_glob} AND j.date_posted >= ?")
            params.append(cutoff)

    where_extra = (" AND " + " AND ".join(conditions)) if conditions else ""
    order_by = " ORDER BY j.last_seen DESC, j.date_posted DESC, j.url ASC"
    base_where = scope + where_extra
    python_filter = bool(level or type_filter or method_filter)

    select_cols = """
        j.url, j.title, j.company, j.location, j.date_posted,
        j.source, j.description, j.direct_url,
        j.direct_url_status, j.application_method,
        j.application_method_confidence,
        j.application_method_evidence,
        j.application_method_checked_at,
        j.application_method_fingerprint, s.status,
        uj.matched_keyword, uj.delivered_at,
        uj.first_delivered_at, uj.is_new
    """

    if python_filter:
        rows = conn.execute(
            f"SELECT {select_cols} {base_where}{order_by}",
            tuple(params),
        ).fetchall()
        matches = []
        taxonomy = profile_job_type_taxonomy(profile)
        for row in rows:
            title = row["title"] or ""
            description = row["description"] or ""
            if level and job_level_for(title, description) != level:
                continue
            if type_filter:
                job_type = (
                    job_type_for_policy(title, description)
                    if taxonomy == "policy"
                    else job_type_for(title, description)
                )
                if job_type != type_filter:
                    continue
            if method_filter:
                raw_job = {
                    "url": row["url"], "title": row["title"],
                    "company": row["company"], "location": row["location"],
                    "date_posted": row["date_posted"], "source": row["source"],
                    "description": row["description"], "status": row["status"],
                    "direct_url": row["direct_url"] or "",
                    "direct_url_status": row["direct_url_status"] or "",
                }
                analysis = resolve_application_method(raw_job, row)
                method = analysis.get("method") or "unknown"
                if method_filter == "email":
                    if method not in ("email", "mixed"):
                        continue
                elif method_filter == "form":
                    if method not in ("form", "mixed"):
                        continue
                elif method != method_filter:
                    continue
            matches.append(row)
        total = len(matches)
        total_pages = max(1, math.ceil(total / per_page)) if total else 0
        if total_pages and page > total_pages:
            page = total_pages
        if not total:
            page = 1
        start_idx = (page - 1) * per_page
        page_rows = matches[start_idx:start_idx + per_page]
    else:
        total = int(conn.execute(
            f"SELECT COUNT(*) {base_where}", tuple(params)
        ).fetchone()[0] or 0)
        total_pages = max(1, math.ceil(total / per_page)) if total else 0
        if total_pages and page > total_pages:
            page = total_pages
        if not total:
            page = 1
        offset = (page - 1) * per_page
        page_rows = conn.execute(
            f"SELECT {select_cols} {base_where}{order_by} LIMIT ? OFFSET ?",
            tuple(params) + (per_page, offset),
        ).fetchall()

    jobs = [_serialize_job_row(row, profile, feed_ready) for row in page_rows]
    counts = _job_counts(conn, user_id, feed_ready)
    payload = {
        "jobs": jobs,
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages,
            "start": ((page - 1) * per_page + 1) if total else 0,
            "end": min(total, page * per_page) if total else 0,
            "has_prev": page > 1,
            "has_next": page < total_pages,
        },
        "counts": counts,
        "feed_ready": feed_ready,
    }
    if include_facets:
        payload["facets"] = _job_facets(conn, user_id, profile, feed_ready)
    return payload


@bp.route("/api/jobs")
@login_required
@profile_complete_required
def jobs():
    profile = get_profile(current_app.config["DATABASE"], current_user.id)
    paginated = (
        "page" in request.args
        or "per_page" in request.args
        or request.args.get("paginated") in ("1", "true", "yes")
    )
    conn = get_db(current_app.config["DATABASE"])
    try:
        feed_ready = has_user_feed(conn, current_user.id)
        if paginated:
            payload = _paginated_jobs_payload(
                conn, profile, current_user.id, feed_ready, request.args
            )
            response = jsonify(payload)
            response.headers["Cache-Control"] = "no-store"
            return response
        rows = conn.execute(
            _paginated_job_select_sql_for(feed_ready) + """
            ORDER BY j.last_seen DESC, j.date_posted DESC
            """,
            (current_user.id, current_user.id),
        ).fetchall()
        result = [_serialize_job_row(r, profile, feed_ready) for r in rows]
    finally:
        conn.close()

    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store"
    return response

@bp.route("/api/feed/runs")
@login_required
@profile_complete_required
def feed_runs():
    """Recent per-user cron lookup/distribution runs for the current user."""
    conn = get_db(current_app.config["DATABASE"])
    try:
        feed_ready = has_user_feed(conn, current_user.id)
        feed_count = conn.execute(
            "SELECT COUNT(*) FROM user_jobs WHERE user_id = ?",
            (current_user.id,),
        ).fetchone()[0]
        rows = conn.execute(
            """
            SELECT id, started_at, finished_at, status, keywords_json,
                   levels_json, lookups_json, fetched, new_jobs, matched,
                   delivered, new_delivered, removed, error
            FROM user_lookup_runs
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT 20
            """,
            (current_user.id,),
        ).fetchall()
    finally:
        conn.close()

    def _load(raw, fallback):
        try:
            value = json.loads(raw or "")
        except (TypeError, ValueError):
            return fallback
        return value if isinstance(value, type(fallback)) else fallback

    runs = []
    for r in rows:
        runs.append({
            "id": r["id"],
            "started_at": r["started_at"],
            "finished_at": r["finished_at"] or "",
            "status": r["status"],
            "keywords": _load(r["keywords_json"], []),
            "levels": _load(r["levels_json"], []),
            "lookups": _load(r["lookups_json"], {}),
            "fetched": int(r["fetched"] or 0),
            "new_jobs": int(r["new_jobs"] or 0),
            "matched": int(r["matched"] or 0),
            "delivered": int(r["delivered"] or 0),
            "new_delivered": int(r["new_delivered"] or 0),
            "removed": int(r["removed"] or 0),
            "error": r["error"] or "",
        })
    response = jsonify({
        "ok": True,
        "feed_ready": feed_ready,
        "feed_count": int(feed_count or 0),
        "runs": runs,
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/api/saved-searches", methods=["GET", "POST"])
@login_required
@profile_complete_required
def saved_searches_api():
    db_path = current_app.config["DATABASE"]
    if request.method == "GET":
        return jsonify({"searches": list_saved_searches(db_path, current_user.id)})
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400
    try:
        search = remember_search(db_path, current_user.id, data)
    except SavedSearchValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "search": search})


@bp.route("/api/saved-searches/<int:search_id>", methods=["DELETE"])
@login_required
@profile_complete_required
def saved_search_delete(search_id):
    deleted = delete_saved_search(
        current_app.config["DATABASE"], current_user.id, search_id
    )
    if not deleted:
        return jsonify({"error": "Saved search not found"}), 404
    return jsonify({"ok": True, "id": search_id})


@bp.route("/api/status", methods=["GET"])
@login_required
@profile_complete_required
def get_status():
    conn = get_db(current_app.config["DATABASE"])
    try:
        rows = conn.execute(
            "SELECT url, status FROM job_status WHERE user_id = ?",
            (current_user.id,),
        ).fetchall()
    finally:
        conn.close()

    result = {}
    for row in rows:
        key = base64.b64encode(f"{row['url']}|".encode("utf-8")).decode("ascii")
        result[key] = row["status"]
    return jsonify(result)


@bp.route("/api/status", methods=["POST", "PUT"])
@login_required
@profile_complete_required
def set_status():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400

    raw_url = data.get("url") or ""
    if not isinstance(raw_url, str):
        raw_url = ""
    key = data.get("key") or ""
    status = data.get("status")

    # Backward compatibility: derive url from the base64 "url|" key.
    if not raw_url and isinstance(key, str) and key:
        try:
            decoded = base64.b64decode(key).decode("utf-8", errors="replace")
            raw_url = decoded.split("|")[0]
        except Exception:
            pass

    if not raw_url:
        return jsonify({"error": "Missing url"}), 400

    if status is not None and status not in ("applied", "bookmarked", "ignored"):
        return jsonify({"error": f"Invalid status: {status}"}), 400

    conn = get_db(current_app.config["DATABASE"])
    try:
        if status is None:
            conn.execute(
                "DELETE FROM job_status WHERE user_id = ? AND url = ?",
                (current_user.id, raw_url),
            )
            action = "cleared"
        else:
            conn.execute(
                """
                INSERT INTO job_status (user_id, url, status, updated_at)
                VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT(user_id, url) DO UPDATE SET
                    status = excluded.status,
                    updated_at = datetime('now')
                """,
                (current_user.id, raw_url, status),
            )
            action = "saved"
        conn.commit()
    finally:
        conn.close()

    return jsonify(
        {"ok": True, "url": raw_url, "status": status, "action": action}
    )


@bp.route("/api/status/<path:raw_url>", methods=["DELETE"])
@login_required
@profile_complete_required
def delete_status(raw_url):
    conn = get_db(current_app.config["DATABASE"])
    try:
        conn.execute(
            "DELETE FROM job_status WHERE user_id = ? AND url = ?",
            (current_user.id, raw_url),
        )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "url": raw_url, "action": "deleted"})


# ---------------------------------------------------------------------------
# Per-job detail page + AI document generation
# ---------------------------------------------------------------------------

@bp.route("/job")
@login_required
@profile_complete_required
def job_detail():
    url = (request.args.get("url") or "").strip()
    conn = get_db(current_app.config["DATABASE"])
    try:
        row = None
        doc = None
        if url:
            row = conn.execute(
                """
                SELECT j.url, j.title, j.company, j.location, j.date_posted,
                       j.source, j.description, j.direct_url,
                       j.direct_url_status, j.application_method,
                       j.application_method_confidence,
                       j.application_method_evidence,
                       j.application_method_checked_at,
                       j.application_method_fingerprint, s.status
                FROM jobs j
                LEFT JOIN job_status s
                       ON j.url = s.url AND s.user_id = ?
                WHERE j.url = ?
                """,
                (current_user.id, url),
            ).fetchone()
            if row is not None:
                doc = get_generated_document(conn, current_user.id, url)
    finally:
        conn.close()

    if row is None:
        return (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            "<title>Job not found - Wueh!</title></head><body>"
            "<main><h1>Job not found</h1>"
            '<p>This job is no longer available. <a href="/">Back to jobs</a></p>'
            "</main></body></html>",
            404,
        )

    candidate_profile = load_candidate_profile(
        current_app.config["DATABASE"], current_user.id
    )
    if doc is not None and doc["profile_fingerprint"] != ai.generation_fingerprint(
            candidate_profile):
        doc = None

    raw_job = {
        "url": row["url"],
        "title": row["title"],
        "company": row["company"],
        "location": row["location"],
        "date_posted": row["date_posted"],
        "source": row["source"],
        "description": row["description"],
        "status": row["status"],
        "direct_url": row["direct_url"] or "",
        "direct_url_status": row["direct_url_status"] or "",
    }
    analysis = resolve_application_method(raw_job, row)
    evidence = analysis.get("evidence") or []
    method = analysis.get("method") or "unknown"
    posting_url = raw_job["direct_url"] or raw_job["url"]
    direct_status = raw_job.get("direct_url_status") or ""
    can_open_posting = bool(
        posting_url.startswith(("http://", "https://"))
        and not is_search_results_url(posting_url)
        and direct_status not in ("expired", "removed")
    )
    if direct_status == "expired":
        posting_unavailable_label = "Posting expired"
    elif direct_status == "removed":
        posting_unavailable_label = "Posting removed"
    else:
        posting_unavailable_label = "Posting link unavailable"
    job = dict(raw_job)
    job.update({
        "direct_url": posting_url,
        "can_open_posting": can_open_posting,
        "posting_unavailable_label": posting_unavailable_label,
        "job_level": "",
        "job_type": "",
        "application_method": method,
        "application_method_label": application_method_label(method),
        "application_method_confidence": float(
            analysis.get("confidence") or 0.0
        ),
        "application_method_evidence": evidence,
        "application_method_tooltip": application_method_tooltip(
            evidence, method, notes=analysis.get("notes"),
            fetch_errors=analysis.get("fetch_errors"),
        ),
        "application_method_checked_at": analysis.get("checked_at"),
        "application_method_fresh": bool(analysis.get("fresh")),
    })
    profile = get_profile(current_app.config["DATABASE"], current_user.id)
    job["job_level"], job["job_type"] = classify_job_for_profile(job, profile)
    user = _current_user_payload()
    return render_template(
        "job.html",
        job=job,
        user=user,
        existing=_existing_payload(doc),
        can_open_posting=can_open_posting,
        posting_unavailable_label=posting_unavailable_label,
    )


@bp.route("/api/jobs/generate", methods=["POST"])
@login_required
@profile_complete_required
def generate_job_application():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400
    raw_url = data.get("url")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    if not url:
        return jsonify({"error": "Missing url"}), 400
    force = bool(data.get("force"))

    conn = get_db(current_app.config["DATABASE"])
    try:
        job_row = conn.execute(
            """
            SELECT url, title, company, location, date_posted, source, description
            FROM jobs WHERE url = ?
            """,
            (url,),
        ).fetchone()
    finally:
        conn.close()
    if job_row is None:
        return jsonify({"error": "Job not found"}), 404
    job = {key: job_row[key] for key in job_row.keys()}

    try:
        result = ai.generate_application(
            current_app.config["DATABASE"],
            current_user.id,
            job,
            _generated_dir(),
            force=force,
        )
    except ai.AIError as exc:
        return jsonify({"error": str(exc)}), exc.status_code
    except Exception:
        current_app.logger.exception("Unexpected error while generating application")
        return jsonify({"error": "AI generation failed unexpectedly"}), 502

    doc_id = result["id"]
    return jsonify(
        {
            "ok": True,
            "cached": result["cached"],
            "cv": {
                "text": result["cv_text"],
                "pdf_url": f"/api/jobs/artifacts/{doc_id}/cv.pdf",
                "docx_url": f"/api/jobs/artifacts/{doc_id}/cv.docx",
            },
            "cover_letter": {
                "text": result["cover_letter_text"],
                "pdf_url": f"/api/jobs/artifacts/{doc_id}/cover_letter.pdf",
                "docx_url": f"/api/jobs/artifacts/{doc_id}/cover_letter.docx",
            },
            "email": {
                "subject": result["email_subject"],
                "body": result["email_body"],
            },
            "provider": result["provider"],
            "model": result["model"],
            "generated_at": result["created_at"],
            "limits": {"user_remaining_today": result["user_remaining_today"]},
        }
    )


@bp.route("/api/jobs/artifacts/<int:doc_id>/<kind>", methods=["GET"])
@login_required
@profile_complete_required
def job_artifact(doc_id, kind):
    if kind not in ("cv.pdf", "cover_letter.pdf", "cv.docx", "cover_letter.docx"):
        abort(404)
    conn = get_db(current_app.config["DATABASE"])
    try:
        doc = conn.execute(
            "SELECT * FROM generated_documents WHERE id = ?", (doc_id,)
        ).fetchone()
    finally:
        conn.close()
    # Do not reveal whether another user's document exists.
    if doc is None or doc["user_id"] != current_user.id:
        abort(404)
    profile_name = load_candidate_profile(
        current_app.config["DATABASE"], current_user.id
    ).get("full_name") or "Candidate"
    name = profile_name.replace(" ", "_")
    if kind.endswith(".docx"):
        is_cv = kind == "cv.docx"
        buf = (
            cv.build_cv_docx_bytes(doc["cv_text"])
            if is_cv else cv.build_cover_letter_docx_bytes(doc["cover_letter_text"])
        )
        label = "CV" if is_cv else "Cover_Letter"
        response = send_file(
            buf,
            mimetype=(
                "application/vnd.openxmlformats-officedocument"
                ".wordprocessingml.document"
            ),
            as_attachment=True,
            download_name=f"{name}_{label}.docx",
            max_age=0,
        )
        response.headers["Cache-Control"] = "no-store"
        return response
    path = doc["cv_pdf_path"] if kind == "cv.pdf" else doc["cover_pdf_path"]
    if not path or not os.path.isfile(path):
        abort(404)
    label = "CV" if kind == "cv.pdf" else "Cover_Letter"
    response = send_file(
        path,
        mimetype="application/pdf",
        as_attachment=False,
        download_name=f"{name}_{label}.pdf",
        max_age=0,
    )
    response.headers["Cache-Control"] = "no-store"
    return response
