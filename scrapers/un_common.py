"""Shared helpers for UN / global organisation and aggregator scrapers.

The existing Kenyan boards are Kenya-first.  These global sources can return
hundreds of openings worldwide, so every new scraper uses the same conservative
selection policy before the pipeline's semantic relevance stage:

* Kenya / remote / home-based jobs (plus roles explicitly mentioning Kenya)
  are kept when their title or description matches the run's search titles.
* A small, capped number of global roles whose TITLE matches a search title
  are also kept so international-relations / policy searches still surface
  relevant HQ roles without flooding the feed.
* Aggregator pages that are already scoped to Kenya (UNjobs Kenya, UNjobnet
  Kenya, unvacancies location=Kenya, UNTalent Kenya, Impactpool Kenya) set
  ``assume_kenya=True`` and only apply keyword/date filters.
"""
from __future__ import annotations

import logging
import re

from relevance import matches_keywords
from .workke import within_days

lgr = logging.getLogger()

KENYA_RE = re.compile(
    r"\b(?:kenya|kenyan|nairobi|mombasa|kisumu|nakuru|eldoret|kakamega|"
    r"kisii|nyeri|meru|dadaab|kakuma|lodwar|garissa|isiolo|marsabit|"
    r"turkana|west[\s-]+pokot|baringo|mandera|wajir|thika|malindi|"
    r"kitale|naivasha|machakos|kiambu|embu|kericho)\b",
    re.I,
)

REMOTE_RE = re.compile(
    r"\b(?:remote|home[\s_-]*based|homebased|telecommut\w*|telework\w*|"
    r"work[\s_-]+from[\s_-]+home|worldwide|anywhere)\b",
    re.I,
)


def is_kenya_location(text):
    return bool(KENYA_RE.search(str(text or "")))


def is_remote_location(text):
    return bool(REMOTE_RE.search(str(text or "")))


def is_kenya_or_remote(text):
    return is_kenya_location(text) or is_remote_location(text)


def mentions_kenya(text):
    return is_kenya_location(text)


def clean_keywords(keywords):
    if keywords is None:
        return []
    if isinstance(keywords, str):
        return [k.strip() for k in keywords.split(",") if k.strip()]
    out = []
    seen = set()
    for item in keywords:
        value = str(item or "").strip()
        if value and value.lower() not in seen:
            seen.add(value.lower())
            out.append(value)
    return out


def select_jobs(jobs, keywords, days_limit=0, *, assume_kenya=False,
                include_global_title_matches=True, max_global=25,
                source_name="", logger=None):
    """Date + keyword + location filter shared by the new global scrapers."""
    log = logger or lgr
    kws = clean_keywords(keywords)
    local_jobs = []
    global_jobs = []
    skipped_old = skipped_kw = skipped_loc = 0

    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        title = str(job.get("title") or "").strip()
        description = str(job.get("description") or "")
        if not title and not description:
            continue
        date_posted = str(job.get("date_posted") or "").strip()
        if days_limit and date_posted and not within_days(date_posted, days_limit):
            skipped_old += 1
            continue

        text = f"{title} {description}"
        if kws and not matches_keywords(text, kws):
            skipped_kw += 1
            continue

        location_text = " ".join([
            str(job.get("location") or ""),
            str(job.get("location_hint") or ""),
        ])
        local = (
            assume_kenya
            or is_kenya_or_remote(location_text)
            or mentions_kenya(title)
        )

        if not kws:
            if local:
                local_jobs.append(job)
            else:
                skipped_loc += 1
            continue

        if local:
            local_jobs.append(job)
        elif include_global_title_matches and matches_keywords(title, kws):
            global_jobs.append(job)
        else:
            skipped_loc += 1

    if len(global_jobs) > max_global:
        log.info("%s: capping global title-matched jobs %d -> %d",
                 source_name or "source", len(global_jobs), max_global)
        global_jobs = global_jobs[:max_global]

    selected = local_jobs + global_jobs
    log.info(
        "%s: selected %d job(s) (local=%d global-title=%d; skipped old=%d kw=%d loc=%d)",
        source_name or "source", len(selected), len(local_jobs), len(global_jobs),
        skipped_old, skipped_kw, skipped_loc,
    )
    return selected
