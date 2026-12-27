"""ATS-friendly PDF rendering for generated CVs and cover letters.

Uses fpdf2 with the built-in Helvetica core font (single column, no tables,
no images, no multi-column layout, selectable text). All text is sanitized
to Latin-1 so arbitrary LLM output cannot crash the PDF writer.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
from datetime import datetime, timezone

from fpdf import FPDF

from .candidate_profile import looks_like_volunteer_role_title

EM_DASH = "\u2014"

# Typographic characters mapped to safe ASCII/Latin-1 equivalents before the
# final Latin-1 encode. Anything still unsupported becomes "?".
_CHAR_MAP = {
    "\u2018": "'",
    "\u2019": "'",
    "\u201a": "'",
    "\u201b": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u201e": '"',
    "\u201f": '"',
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u2212": "-",
    "\u2022": "-",
    "\u2023": "-",
    "\u25cf": "-",
    "\u25aa": "-",
    "\u25e6": "-",
    "\u00b7": "-",
    "\u2026": "...",
    "\u00a0": " ",
    "\u2007": " ",
    "\u202f": " ",
    "\u2009": " ",
    "\u200b": "",
    "\ufeff": "",
    "\u00ad": "-",
}

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_text(value):
    """Coerce ``value`` to a PDF-safe single-font Latin-1 string.

    Newlines are preserved. Non-Latin-1 characters are safely replaced rather
    than raising a UnicodeEncodeError inside fpdf2.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    for src, dst in _CHAR_MAP.items():
        value = value.replace(src, dst)
    value = _CONTROL_RE.sub("", value)
    return value.encode("latin-1", "replace").decode("latin-1")


def _text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _clean_lines(value):
    if value is None:
        return []
    if isinstance(value, str):
        raw_lines = value.splitlines()
    elif isinstance(value, (list, tuple)):
        raw_lines = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, dict):
                # Flatten dict bullet-ish items into "key: value" strings.
                raw_lines.extend(
                    f"{k}: {v}" for k, v in item.items() if _text(v)
                )
            else:
                raw_lines.append(str(item))
    else:
        raw_lines = [str(value)]
    lines = []
    for line in raw_lines:
        line = re.sub(r"^\s*(?:[-*\u2022\u2023\u25cf\u25aa]+)\s*", "", str(line))
        line = line.strip()
        if line:
            lines.append(line)
    return lines


def _first(mapping, keys, default=""):
    for key in keys:
        if key in mapping and mapping[key] not in (None, ""):
            return mapping[key]
    return default


def _normalize_skills(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        lines = _clean_lines(raw)
        if len(lines) == 1 and "," in lines[0] and ":" not in lines[0]:
            return [s.strip() for s in lines[0].split(",") if s.strip()]
        return lines
    if isinstance(raw, dict):
        result = []
        for key, value in raw.items():
            if isinstance(value, (list, tuple)):
                value_text = ", ".join(_text(v) for v in value if _text(v))
            elif isinstance(value, dict):
                value_text = ", ".join(
                    _text(v) for v in value.values() if _text(v)
                )
            else:
                value_text = _text(value)
            label = _text(key)
            if label and value_text:
                result.append(f"{label}: {value_text}")
            elif value_text:
                result.append(value_text)
            elif label:
                result.append(label)
        return result
    if isinstance(raw, (list, tuple)):
        result = []
        for item in raw:
            if isinstance(item, dict):
                label = _text(_first(item, ("category", "name", "title", "label")))
                values = _first(item, ("skills", "items", "values", "list"), "")
                if isinstance(values, (list, tuple)):
                    value_text = ", ".join(_text(v) for v in values if _text(v))
                else:
                    value_text = _text(values)
                if label and value_text:
                    result.append(f"{label}: {value_text}")
                elif value_text:
                    result.append(value_text)
                elif label:
                    result.append(label)
            else:
                item_text = _text(item)
                if item_text:
                    result.extend(_clean_lines(item_text))
        return result
    return _clean_lines(raw)


def _split_skill_items(text):
    items, buf, depth = [], [], 0
    for ch in str(text or ""):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        if ch in (",", ";") and depth == 0:
            item = "".join(buf).strip()
            if item:
                items.append(item)
            buf = []
        else:
            buf.append(ch)
    item = "".join(buf).strip()
    if item:
        items.append(item)
    return items


def _split_skill_line(line):
    text = str(line or "").strip()
    if ":" in text:
        prefix, body = text.split(":", 1)
        prefix = prefix.strip()
        if 0 < len(prefix) <= 60 and body.strip():
            return prefix, _split_skill_items(body)
    return "", _split_skill_items(text)


def _format_skill_line(prefix, items):
    body = ", ".join(item for item in items if item)
    if not body:
        return ""
    return f"{prefix}: {body}" if prefix else body


def _ensure_min_skill_lines(skills, min_lines=6):
    """Keep grouped skill lines, splitting long groups to at least min_lines."""
    lines = [str(skill).strip() for skill in (skills or []) if str(skill).strip()]
    if len(lines) >= min_lines:
        return lines
    parsed = [_split_skill_line(line) for line in lines]
    while len(parsed) < min_lines:
        best = -1
        best_count = 1
        for idx, (_prefix, items) in enumerate(parsed):
            if len(items) > best_count:
                best, best_count = idx, len(items)
        if best < 0:
            break
        prefix, items = parsed[best]
        mid = (len(items) + 1) // 2
        left, right = items[:mid], items[mid:]
        parsed[best:best + 1] = [(prefix, left), (prefix, right)]
    result = []
    for prefix, items in parsed:
        line = _format_skill_line(prefix, items)
        if line:
            result.append(line)
    return result


def _normalize_experience(raw):
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    result = []
    for item in raw:
        if isinstance(item, str):
            title = item.strip()
            if not title:
                continue
            result.append(
                {
                    "title": title,
                    "company": "",
                    "location": "",
                    "dates": "",
                    "bullets": [],
                }
            )
            continue
        if not isinstance(item, dict):
            continue
        title = _text(_first(item, ("title", "role", "position", "job_title", "name")))
        company = _text(
            _first(item, ("company", "employer", "organization", "organisation", "company_name"))
        )
        location = _text(_first(item, ("location", "city", "place")))
        dates = _text(
            _first(item, ("dates", "duration", "period", "date_range", "date", "dates_employed"))
        )
        bullet_source = _first(
            item,
            ("bullets", "highlights", "achievements", "responsibilities", "description", "details"),
            [],
        )
        bullets = _clean_lines(bullet_source)
        if not any([title, company, location, dates, bullets]):
            continue
        result.append(
            {
                "title": title,
                "company": company,
                "location": location,
                "dates": dates,
                "bullets": bullets,
            }
        )
    return result


def _normalize_education(raw):
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    result = []
    for item in raw:
        if isinstance(item, str):
            degree = item.strip()
            if not degree:
                continue
            result.append(
                {
                    "degree": degree,
                    "institution": "",
                    "location": "",
                    "dates": "",
                    "details": "",
                }
            )
            continue
        if not isinstance(item, dict):
            continue
        degree = _text(
            _first(item, ("degree", "qualification", "program", "programme", "field", "degree_name"))
        )
        institution = _text(
            _first(item, ("institution", "school", "university", "college", "institution_name"))
        )
        location = _text(_first(item, ("location", "city", "place")))
        dates = _text(_first(item, ("dates", "duration", "period", "date_range", "date", "year")))
        details_raw = _first(item, ("details", "description", "notes", "grade", "classification", "honours", "honors"), "")
        if isinstance(details_raw, (list, tuple)):
            details = "; ".join(_text(v) for v in details_raw if _text(v))
        else:
            details = _text(details_raw)
        if not any([degree, institution, location, dates, details]):
            continue
        result.append(
            {
                "degree": degree,
                "institution": institution,
                "location": location,
                "dates": dates,
                "details": details,
            }
        )
    return result


def _normalize_certifications(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        return _clean_lines(raw)
    if isinstance(raw, dict):
        name = _text(_first(raw, ("name", "title", "certification", "certificate")))
        issuer = _text(_first(raw, ("issuer", "organization", "organisation", "provider", "authority")))
        year = _text(_first(raw, ("year", "date", "issued", "obtained")))
        extras = ", ".join(p for p in [issuer, year] if p)
        if name and extras:
            return [f"{name} ({extras})"]
        if name:
            return [name]
        # Fall back to treating a mapping as name -> year/issuer pairs.
        result = []
        for key, value in raw.items():
            key_text = _text(key)
            value_text = _text(value)
            if key_text and value_text:
                result.append(f"{key_text} ({value_text})")
            elif key_text:
                result.append(key_text)
        return result
    if isinstance(raw, (list, tuple)):
        result = []
        for item in raw:
            if isinstance(item, dict):
                result.extend(_normalize_certifications(item))
            else:
                text = _text(item)
                if text:
                    result.append(text)
        return result
    return _clean_lines(raw)


def _looks_like_volunteer_role(item):
    """Catch generic volunteer entries the model misplaced under experience.

    Deliberately does not match paid roles such as "Volunteer Coordinator" or
    "Volunteer Manager".
    """
    return looks_like_volunteer_role_title(_text(item.get("title")))


def normalize_cv_data(raw):
    """Normalize LLM-produced CV JSON into the renderer's canonical shape."""
    if not isinstance(raw, dict):
        raise ValueError("CV data must be an object")
    summary = _text(_first(raw, ("summary", "professional_summary", "profile")))
    skills = _ensure_min_skill_lines(
        _normalize_skills(_first(raw, ("skills", "core_skills", "technical_skills"), []))
    )
    experience = _normalize_experience(_first(raw, ("experience", "work_experience", "employment"), []))
    volunteer = _normalize_experience(
        _first(raw, ("volunteer", "volunteer_experience", "volunteering", "community_service"), [])
    )
    # Safety net: never let a generic volunteer role appear under paid Work
    # Experience even if the model ignored the prompt/schema separation.
    kept_experience = []
    for item in experience:
        if _looks_like_volunteer_role(item):
            duplicate = any(
                v["title"].lower() == item["title"].lower()
                and v["company"].lower() == item["company"].lower()
                and v["dates"].lower() == item["dates"].lower()
                for v in volunteer
            )
            if not duplicate:
                volunteer.append(item)
        else:
            kept_experience.append(item)
    experience = kept_experience
    education = _normalize_education(_first(raw, ("education", "academic_background"), []))
    certifications = _normalize_certifications(
        _first(raw, ("certifications", "certificates", "credentials"), [])
    )
    headline = _text(_first(raw, ("headline", "professional_headline", "target_headline")))
    return {
        "headline": headline,
        "summary": summary,
        "skills": skills,
        "experience": experience,
        "volunteer": volunteer,
        "education": education,
        "certifications": certifications,
    }


def _profile_contact(profile):
    profile = profile or {}
    parts = [
        profile.get("location"),
        profile.get("email"),
        profile.get("phone"),
        profile.get("linkedin"),
        profile.get("github"),
    ]
    return " | ".join(_text(p) for p in parts if _text(p))


def _today_text():
    return datetime.now(timezone.utc).strftime("%d %B %Y")


def build_cv_text(cv_data, profile=None):
    """Return the full ATS-friendly plain-text CV (also used as preview text)."""
    profile = profile or {}
    data = normalize_cv_data(cv_data)
    lines = []
    lines.append(_text(profile.get("full_name")).upper())
    headline = _text(data.get("headline")) or _text(profile.get("headline"))
    if headline:
        lines.append(headline)
    contact = _profile_contact(profile)
    if contact:
        lines.append(contact)

    lines.extend(["", "SUMMARY", data["summary"]])
    lines.extend(["", "SKILLS"])
    lines.extend(f"- {skill}" for skill in data["skills"])

    lines.extend(["", "EXPERIENCE"])
    for exp in data["experience"]:
        if exp["title"]:
            lines.append(exp["title"])
        meta = []
        company_loc = ", ".join(p for p in [exp["company"], exp["location"]] if p)
        if company_loc:
            meta.append(company_loc)
        if exp["dates"]:
            meta.append(exp["dates"])
        if meta:
            lines.append(" | ".join(meta))
        lines.extend(f"- {bullet}" for bullet in exp["bullets"])
        lines.append("")

    if lines[-1] == "":
        lines.pop()
    if data["volunteer"]:
        lines.extend(["", "VOLUNTEER EXPERIENCE"])
        for vol in data["volunteer"]:
            if vol["title"]:
                lines.append(vol["title"])
            meta = []
            org_loc = ", ".join(p for p in [vol["company"], vol["location"]] if p)
            if org_loc:
                meta.append(org_loc)
            if vol["dates"]:
                meta.append(vol["dates"])
            if meta:
                lines.append(" | ".join(meta))
            lines.extend(f"- {bullet}" for bullet in vol["bullets"])
            lines.append("")
        if lines[-1] == "":
            lines.pop()
    if data["education"]:
        lines.extend(["", "EDUCATION"])
        for edu in data["education"]:
            if edu["degree"]:
                lines.append(edu["degree"])
            meta = []
            inst_loc = ", ".join(p for p in [edu["institution"], edu["location"]] if p)
            if inst_loc:
                meta.append(inst_loc)
            if edu["dates"]:
                meta.append(edu["dates"])
            if meta:
                lines.append(" | ".join(meta))
            if edu["details"]:
                lines.append(edu["details"])
            lines.append("")
        if lines[-1] == "":
            lines.pop()

    if data["certifications"]:
        lines.extend(["", "CERTIFICATIONS"])
        lines.extend(f"- {cert}" for cert in data["certifications"])

    return sanitize_text("\n".join(lines).strip() + "\n")


def build_cover_letter_text(cover_letter, job=None, profile=None, date_text=None,
                            headline=""):
    """Return the plain-text cover letter as rendered in the PDF."""
    job = job or {}
    profile = profile or {}
    letter = sanitize_text(_text(cover_letter))
    letter = re.sub(r"\n{3,}", "\n\n", letter)
    date_text = date_text or _today_text()

    lines = [
        _text(profile.get("full_name")),
        _text(headline) or _text(profile.get("headline")),
        _profile_contact(profile),
        "",
        date_text,
        "",
        "Hiring Manager",
    ]
    company = _text(job.get("company"))
    location = _text(job.get("location"))
    title = _text(job.get("title"))
    if company:
        lines.append(company)
    if location:
        lines.append(location)
    lines.append("")
    if title:
        lines.extend([f"Re: Application for {title}", ""])
    lines.append(letter)
    return sanitize_text("\n".join(lines).strip() + "\n")


def _new_pdf(title, author):
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=16)
    pdf.set_margins(18, 16, 18)
    pdf.set_title(sanitize_text(title))
    pdf.set_author(sanitize_text(author))
    pdf.set_creator("Wueh!")
    pdf.set_text_color(0, 0, 0)
    return pdf


def _paragraph(pdf, text, size=10.0, style="", line_height=4.9, align="L"):
    text = sanitize_text(text).strip()
    if not text:
        return
    pdf.set_font("Helvetica", style, size)
    pdf.multi_cell(0, line_height, text, align=align, new_x="LMARGIN", new_y="NEXT")


def _bullet(pdf, text, size=10.0, line_height=4.9):
    text = sanitize_text(text).strip()
    if not text:
        return
    pdf.set_font("Helvetica", "", size)
    x = pdf.l_margin + 4
    pdf.set_x(x)
    pdf.multi_cell(
        pdf.w - pdf.r_margin - x,
        line_height,
        "- " + text,
        new_x="LMARGIN",
        new_y="NEXT",
    )


def _section_heading(pdf, title):
    pdf.ln(2.5)
    pdf.set_font("Helvetica", "B", 11)
    pdf.multi_cell(0, 6, sanitize_text(title.upper()), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(0.5)


def _render_cv_header(pdf, profile, headline=""):
    pdf.set_font("Helvetica", "B", 20)
    pdf.multi_cell(
        0, 9, sanitize_text(_text(profile.get("full_name"))), new_x="LMARGIN", new_y="NEXT"
    )
    headline = _text(headline) or _text(profile.get("headline"))
    if headline:
        pdf.set_font("Helvetica", "", 11.5)
        pdf.multi_cell(0, 5.5, sanitize_text(headline), new_x="LMARGIN", new_y="NEXT")
    contact = _profile_contact(profile)
    if contact:
        pdf.set_font("Helvetica", "", 9.5)
        pdf.multi_cell(0, 5.0, sanitize_text(contact), new_x="LMARGIN", new_y="NEXT")


def render_cv_pdf(cv_data, output_path, profile=None):
    """Render the structured CV data to a single-column ATS-friendly PDF."""
    profile = profile or {}
    data = normalize_cv_data(cv_data)
    pdf = _new_pdf(
        f"{_text(profile.get('full_name'))} - Curriculum Vitae",
        _text(profile.get("full_name")),
    )
    pdf.add_page()
    _render_cv_header(pdf, profile, headline=_text(data.get("headline")))

    _section_heading(pdf, "Summary")
    _paragraph(pdf, data["summary"], size=10.0)

    _section_heading(pdf, "Skills")
    for skill in data["skills"]:
        _bullet(pdf, skill, size=10.0)

    _section_heading(pdf, "Experience")
    for exp in data["experience"]:
        if exp["title"]:
            _paragraph(pdf, exp["title"], size=10.5, style="B", line_height=5.1)
        meta = []
        company_loc = ", ".join(p for p in [exp["company"], exp["location"]] if p)
        if company_loc:
            meta.append(company_loc)
        if exp["dates"]:
            meta.append(exp["dates"])
        if meta:
            _paragraph(pdf, " | ".join(meta), size=9.8, style="I", line_height=4.8)
        for bullet in exp["bullets"]:
            _bullet(pdf, bullet, size=10.0)
        pdf.ln(1.8)

    if data["volunteer"]:
        _section_heading(pdf, "Volunteer Experience")
        for vol in data["volunteer"]:
            if vol["title"]:
                _paragraph(pdf, vol["title"], size=10.5, style="B", line_height=5.1)
            meta = []
            org_loc = ", ".join(p for p in [vol["company"], vol["location"]] if p)
            if org_loc:
                meta.append(org_loc)
            if vol["dates"]:
                meta.append(vol["dates"])
            if meta:
                _paragraph(pdf, " | ".join(meta), size=9.8, style="I", line_height=4.8)
            for bullet in vol["bullets"]:
                _bullet(pdf, bullet, size=10.0)
            pdf.ln(1.8)

    if data["education"]:
        _section_heading(pdf, "Education")
        for edu in data["education"]:
            if edu["degree"]:
                _paragraph(pdf, edu["degree"], size=10.5, style="B", line_height=5.1)
            meta = []
            inst_loc = ", ".join(p for p in [edu["institution"], edu["location"]] if p)
            if inst_loc:
                meta.append(inst_loc)
            if edu["dates"]:
                meta.append(edu["dates"])
            if meta:
                _paragraph(pdf, " | ".join(meta), size=9.8, line_height=4.8)
            if edu["details"]:
                _paragraph(pdf, edu["details"], size=10.0)
            pdf.ln(1.8)

    if data["certifications"]:
        _section_heading(pdf, "Certifications")
        for cert in data["certifications"]:
            _bullet(pdf, cert, size=10.0)

    output_path = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    pdf.output(output_path)
    return output_path


def render_cover_letter_pdf(
    cover_letter, output_path, job=None, profile=None, date_text=None,
    headline=""
):
    """Render the cover letter body to an ATS-friendly PDF."""
    job = job or {}
    profile = profile or {}
    letter = sanitize_text(_text(cover_letter))
    letter = re.sub(r"\n{3,}", "\n\n", letter)
    date_text = date_text or _today_text()

    pdf = _new_pdf(
        f"{_text(profile.get('full_name'))} - Cover Letter",
        _text(profile.get("full_name")),
    )
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 16)
    pdf.multi_cell(
        0, 7.5, sanitize_text(_text(profile.get("full_name"))), new_x="LMARGIN", new_y="NEXT"
    )
    header_headline = _text(headline) or _text(profile.get("headline"))
    if header_headline:
        pdf.set_font("Helvetica", "", 10.5)
        pdf.multi_cell(0, 5.2, sanitize_text(header_headline), new_x="LMARGIN", new_y="NEXT")
    contact = _profile_contact(profile)
    if contact:
        pdf.set_font("Helvetica", "", 9.5)
        pdf.multi_cell(0, 4.8, sanitize_text(contact), new_x="LMARGIN", new_y="NEXT")

    pdf.ln(4)
    _paragraph(pdf, date_text, size=10.0, line_height=5.0)
    pdf.ln(2)
    _paragraph(pdf, "Hiring Manager", size=10.0, line_height=5.0)
    company = _text(job.get("company"))
    if company:
        _paragraph(pdf, company, size=10.0, line_height=5.0)
    location = _text(job.get("location"))
    if location:
        _paragraph(pdf, location, size=10.0, line_height=5.0)
    pdf.ln(2)
    title = _text(job.get("title"))
    if title:
        _paragraph(pdf, f"Re: Application for {title}", size=10.0, style="B", line_height=5.0)
        pdf.ln(2)
    _paragraph(pdf, letter, size=10.5, line_height=5.3)

    output_path = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    pdf.output(output_path)
    return output_path


def job_artifact_dir(base_dir, user_id, job_url):
    """Return ``<base_dir>/user_<uid>/<sha256(job_url)[:16]>`` (absolute)."""
    digest = hashlib.sha256(str(job_url).encode("utf-8")).hexdigest()[:16]
    return os.path.join(os.path.abspath(base_dir), f"user_{int(user_id)}", digest)

# ---------------------------------------------------------------------------
# Editable DOCX downloads (CV + cover letter)
# ---------------------------------------------------------------------------

_CV_HEADINGS = {
    "SUMMARY", "SKILLS", "EXPERIENCE", "VOLUNTEER EXPERIENCE",
    "EDUCATION", "CERTIFICATIONS",
}


def _docx_new_document():
    from docx import Document
    from docx.shared import Inches, Pt

    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.65)
        section.bottom_margin = Inches(0.65)
        section.left_margin = Inches(0.75)
        section.right_margin = Inches(0.75)
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)
    return doc


def _docx_add_paragraph(doc, text="", *, bold=False, italic=False, size=10.5,
                        before=0, after=2, style=None):
    from docx.shared import Pt

    paragraph = doc.add_paragraph(style=style) if style else doc.add_paragraph()
    paragraph.paragraph_format.space_before = Pt(before)
    paragraph.paragraph_format.space_after = Pt(after)
    run = paragraph.add_run(str(text or ""))
    run.bold = bool(bold)
    run.italic = bool(italic)
    run.font.size = Pt(size)
    return paragraph


def build_cv_docx_bytes(cv_text):
    """Build an editable DOCX CV from the rendered plain-text CV."""
    doc = _docx_new_document()
    lines = str(cv_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    index = 0
    # Header block: name, optional headline, contact line(s) until blank line.
    header = []
    while index < len(lines) and lines[index].strip():
        header.append(lines[index].strip())
        index += 1
    for pos, line in enumerate(header):
        if pos == 0:
            _docx_add_paragraph(doc, line, bold=True, size=18, after=2)
        elif " | " in line or "@" in line or "+" in line:
            _docx_add_paragraph(doc, line, size=9.5, after=2)
        else:
            _docx_add_paragraph(doc, line, size=11, after=2)
    if header:
        _docx_add_paragraph(doc, "", size=6, after=4)

    in_section = ""
    last_was_heading = False
    for raw in lines[index:]:
        line = raw.strip()
        if not line:
            last_was_heading = False
            continue
        upper = line.upper()
        if upper in _CV_HEADINGS:
            in_section = upper
            _docx_add_paragraph(doc, upper, bold=True, size=11, before=9, after=3)
            last_was_heading = True
            continue
        if line.startswith(("- ", "• ", "* ")):
            _docx_add_paragraph(
                doc, line[2:].strip(), size=10.5, after=1, style="List Bullet"
            )
            last_was_heading = False
            continue
        if " | " in line:
            _docx_add_paragraph(doc, line, italic=True, size=9.8, after=1)
        elif (last_was_heading and in_section in (
                "EXPERIENCE", "VOLUNTEER EXPERIENCE", "EDUCATION")):
            _docx_add_paragraph(doc, line, bold=True, size=10.8, after=1)
        else:
            _docx_add_paragraph(doc, line, size=10.5, after=2)
        last_was_heading = False

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf


def build_cover_letter_docx_bytes(cover_text):
    """Build an editable DOCX cover letter from the rendered plain text."""
    doc = _docx_new_document()
    lines = str(cover_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    first_nonempty = True
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            _docx_add_paragraph(doc, "", size=6, after=0)
            continue
        stripped = line.strip()
        if first_nonempty:
            _docx_add_paragraph(doc, stripped, bold=True, size=16, after=2)
            first_nonempty = False
        elif stripped.lower().startswith("re:"):
            _docx_add_paragraph(doc, stripped, bold=True, size=10.5, before=4, after=4)
        elif "@" in stripped or re.match(r"^\+?[\d\s().-]{7,}$", stripped):
            _docx_add_paragraph(doc, stripped, size=9.5, after=2)
        else:
            _docx_add_paragraph(doc, stripped, size=10.5, after=3)
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf
