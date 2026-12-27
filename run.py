#!/usr/bin/env python3
"""
Wueh!
Merges Kenyan job board scrapers + JobSpy into one pipeline.
Usage:
    python run.py --keywords devops,cloud,backend --days 30
    python run.py --keywords "software developer,devops" --days 14
    (default --days is 30; jobs older than the window are treated as stale)
"""
import argparse
import importlib
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone

from app.db import get_db, init_db_conn
from relevance import DEFAULT_KEYWORDS, filter_relevant_jobs


def _install_jobspy_kenya_country():
    """Teach python-jobspy about Kenya (not in its built-in Country enum)."""
    try:
        from jobspy.model import Country
    except Exception:
        return None
    if getattr(Country, '_kenya_patched', False):
        return Country
    try:
        member = Country._member_map_.get('KENYA')
        if member is None:
            member = object.__new__(Country)
            member._name_ = 'KENYA'
            member._value_ = ("kenya", "ke")
            Country._member_map_['KENYA'] = member
            Country._value2member_map_[("kenya", "ke")] = member

        @classmethod
        def _from_string_ke(cls, country_str):
            s = str(country_str).strip().lower()
            for c in cls:
                vals = c.value if isinstance(c.value, tuple) else (str(c.value),)
                for v in vals:
                    aliases = [a.strip() for a in str(v).split(',')]
                    if s in aliases:
                        return c
            if 'kenya' in s or s == 'ke':
                return cls._member_map_.get('KENYA') or member
            return cls.WORLDWIDE

        Country.from_string = _from_string_ke
        Country._kenya_patched = True
        return Country
    except Exception as e:
        logging.getLogger().warning("Could not patch JobSpy Country for Kenya: %s", e)
        return None


_install_jobspy_kenya_country()

_LINKEDIN_GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
_LINKEDIN_GUEST_JOB_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
_LINKEDIN_JOB_VIEW_URL = "https://www.linkedin.com/jobs/view/{job_id}"
_LINKEDIN_HEADERS = {
    "authority": "www.linkedin.com",
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
    "cache-control": "max-age=0",
    "upgrade-insecure-requests": "1",
    "user-agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S',
)
lgr = logging.getLogger()


def parse_args():
    parser = argparse.ArgumentParser(description='Wueh!')
    parser.add_argument('--keywords', '-kw', type=str, default=DEFAULT_KEYWORDS,
                        help='Comma-separated keywords to filter jobs')
    parser.add_argument('--keywords-file', type=str, default=None,
                        help='JSON list of keywords (avoids comma-containing titles)')
    parser.add_argument('--days', '-d', type=int, default=30,
                        help='Only keep jobs posted within this many days (default 30; 0 = no filter)')
    parser.add_argument('--output', '-o', type=str, default='./data',
                        help='Output directory for results')
    parser.add_argument('--db', type=str, default='./data/jobs.db',
                        help='SQLite DB path (normal store mode)')
    parser.add_argument('--dump-json', type=str, default=None,
                        help='Write merged jobs JSON here and exit before DB store/postprocessing (worker mode)')
    parser.add_argument('--profile-file', type=str, default=None,
                        help='Candidate profile JSON; enables LLM semantic relevance filtering')
    parser.add_argument('--profile-user-id', type=int, default=None,
                        help='User id matching --profile-file (for relevance cache)')
    parser.add_argument('--skip-jobspy', action='store_true',
                        help='Skip JobSpy scrapers (only Kenya scrapers)')
    parser.add_argument('--skip-kenya', action='store_true',
                        help='Skip Kenya scrapers (only JobSpy)')
    parser.add_argument('--nontech', action='store_true',
                        help='Skip keyword-less sources (CodingKenya, CorporateStaffing)')
    parser.add_argument('--skip-verify', action='store_true',
                        help='Skip detail-page date verification follow-through')
    return parser.parse_args()


def run_kenya_scrapers(config, nontech=False):
    scraper_paths = [
        'scrapers.google_jobs.GoogleJobs',
        'scrapers.fuzu.Fuzu',
        'scrapers.myjobmag.MyJobMag',
        'scrapers.corporatestaffing.CorporateStaffing',
        'scrapers.jobwebkenya.Jobwebkenya',
        'scrapers.codingkenya.CodingKenya',
        'scrapers.pigiame.PigiaMe',
        'scrapers.jobiglo.Jobiglo',
        'scrapers.greatkenyanjobs.GreatKenyanJobs',
        'scrapers.brightermonday.BrighterMonday',
        'scrapers.workke.WorkKe',
        'scrapers.kenyamoja.KenyaMoja',
        'scrapers.ngoske.NgosKe',
        'scrapers.careerpointkenya.CareerPointKenya',
        'scrapers.humanitairejobs.HumanitaireJobs',
        'scrapers.oracle_jobs.OracleJobs',
        'scrapers.ashby_jobs.AshbyJobs',
        'scrapers.ingojobs.IngoJobs',
        'scrapers.smartrecruiters.SmartRecruiters',
        'scrapers.oneacrefund.OneAcreFund',
        'scrapers.unicef.UNICEF',
        'scrapers.workday_jobs.WorkdayJobs',
        'scrapers.unatlas.UnAtlas',
        'scrapers.joballer.Joballer',
        'scrapers.psc_kenya.PSCKenya',
        'scrapers.jiji.JijiKenya',
        'scrapers.whatjobs.WhatJobs',
        'scrapers.thetechhut.TheTechHut',
        'scrapers.workafro.WorkAfro',
        'scrapers.campusbiz.CampusBiz',
        'scrapers.reliefweb.ReliefWeb',
        # UN / global organisation direct sources
        'scrapers.un_official.UNCareers',
        'scrapers.un_official.ITCJobs',
        'scrapers.un_official.UNVolunteers',
        'scrapers.un_official.ILOJobs',
        'scrapers.un_official.UNESCOJobs',
        'scrapers.un_official.ITUJobs',
        'scrapers.un_official.UNIDOJobs',
        'scrapers.un_official.FAOJobs',
        'scrapers.un_official.WHOJobs',
        'scrapers.un_official.IAEAJobs',
        'scrapers.un_official.WIPOJobs',
        'scrapers.un_official.UNOPSJobs',
        'scrapers.un_official.UNAIDSJobs',
        'scrapers.un_official.IFADJobs',
        'scrapers.worldbank.WorldBankJobs',
        # Unofficial UN / global aggregators
        'scrapers.un_aggregators.UNjobs',
        'scrapers.un_aggregators.UNJobnet',
        'scrapers.un_aggregators.UNVacancies',
        'scrapers.un_aggregators.UNTalent',
        'scrapers.un_aggregators.Impactpool',
    ]
    if nontech:
        skip = {'CorporateStaffing', 'CodingKenya'}
        scraper_paths = [p for p in scraper_paths if p.split('.')[-1] not in skip]
        lgr.info(f"Non-tech mode: excluding CorporateStaffing, CodingKenya ({len(scraper_paths)} scrapers)")

    all_jobs = []
    for class_path in scraper_paths:
        module_path, cls_name = class_path.rsplit('.', 1)
        module = importlib.import_module(module_path)
        cls = getattr(module, cls_name)
        name = cls.__name__
        lgr.info(f"Starting {name}")
        try:
            instance = cls(config)
            jobs = instance.scrape()
            lgr.info(f"{name}: {len(jobs)} jobs")
            all_jobs.extend(jobs)
        except Exception as e:
            lgr.error(f"{name} failed: {e}", exc_info=True)

    return all_jobs


def _linkedin_get_with_retries(session, url, params=None, timeout=15,
                               max_retries=4, label="LinkedIn"):
    """GET with exponential backoff on 429/5xx/999/network errors."""
    last_err = None
    for attempt in range(max_retries):
        try:
            resp = session.get(url, params=params, timeout=timeout)
        except Exception as e:
            last_err = e
            wait = min(30, 2 ** attempt) + random.uniform(0, 1.0)
            lgr.warning("%s request error (%s); retry %d/%d in %.1fs",
                        label, e, attempt + 1, max_retries, wait)
            if attempt < max_retries - 1:
                time.sleep(wait)
            continue
        status = resp.status_code
        if status == 200:
            return resp
        if status in (429, 403, 500, 502, 503, 504, 999):
            last_err = f"HTTP {status}"
            wait = min(30, 2 ** attempt) + random.uniform(0, 1.5)
            lgr.warning("%s HTTP %s; retry %d/%d in %.1fs",
                        label, status, attempt + 1, max_retries, wait)
            if attempt < max_retries - 1:
                time.sleep(wait)
            continue
        # Non-retryable (400/404 etc.)
        return resp
    lgr.warning("%s gave up after %d attempts (last error: %s)",
                label, max_retries, last_err)
    return None


def _linkedin_clean_description(html):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    selectors = (
        'div.show-more-less-html__markup',
        'div[class*="show-more-less-html__markup"]',
        'div.description__text',
        'section.description .description__text',
        'div.jobs-description-content__text',
    )
    node = None
    for sel in selectors:
        node = soup.select_one(sel)
        if node:
            break
    if not node:
        return ''
    for br in node.find_all('br'):
        br.replace_with('\n')
    text = node.get_text('\n', strip=True)
    lines = [ln.strip() for ln in text.splitlines()]
    cleaned = []
    for ln in lines:
        if not ln:
            if cleaned and cleaned[-1] != '':
                cleaned.append('')
            continue
        cleaned.append(ln)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(cleaned)).strip()


def _linkedin_direct_url(html):
    from urllib.parse import unquote
    m = re.search(r'<code[^>]*id="applyUrl"[^>]*>(.*?)</code>', html, re.S | re.I)
    if not m:
        return None
    m2 = re.search(r'(?<=\?url=)[^"<\s]+', m.group(1))
    if m2:
        return unquote(m2.group(0))
    m3 = re.search(r'https?://[^"<\s]+', m.group(1))
    return unquote(m3.group(0)) if m3 else None


def _fetch_linkedin_details(session, job_id, max_retries=4):
    """Fetch job detail HTML, preferring the lighter guest fragment endpoint."""
    urls = (
        _LINKEDIN_GUEST_JOB_URL.format(job_id=job_id),
        _LINKEDIN_JOB_VIEW_URL.format(job_id=job_id),
    )
    for url in urls:
        resp = _linkedin_get_with_retries(
            session, url, timeout=15, max_retries=max_retries,
            label=f"LinkedIn job {job_id}",
        )
        if resp is None or resp.status_code != 200:
            continue
        final_url = getattr(resp, 'url', '') or ''
        if 'linkedin.com/signup' in final_url or 'authwall' in final_url:
            continue
        html = resp.text or ''
        desc = _linkedin_clean_description(html)
        if desc:
            return {
                'description': desc,
                'job_url_direct': _linkedin_direct_url(html),
            }
    return {}


def _enrich_linkedin_descriptions(df, session=None, fetch_descriptions=True):
    """Fill missing LinkedIn descriptions/direct URLs with retries and pacing."""
    if df is None or df.empty or not fetch_descriptions:
        return df
    import requests
    if session is None:
        session = requests.Session()
        session.headers.update(_LINKEDIN_HEADERS)
    if 'description' not in df.columns:
        df['description'] = None
    if 'job_url_direct' not in df.columns:
        df['job_url_direct'] = None

    total = len(df)
    filled = 0
    attempted = 0
    for idx, row in df.iterrows():
        existing = row.get('description')
        if existing is not None and str(existing).strip() not in ('', 'None', 'nan'):
            filled += 1
            continue
        job_url = str(row.get('job_url') or row.get('url') or '')
        m = re.search(r'/jobs/view/(?:[^/]*-)?(\d+)', job_url)
        if m:
            job_id = m.group(1)
        else:
            m2 = re.search(r'(\d+)$', str(row.get('id') or ''))
            if not m2:
                continue
            job_id = m2.group(1)
        attempted += 1
        details = _fetch_linkedin_details(session, job_id)
        if details.get('description'):
            df.at[idx, 'description'] = details['description']
            filled += 1
        if details.get('job_url_direct') and not row.get('job_url_direct'):
            df.at[idx, 'job_url_direct'] = details['job_url_direct']
        if attempted < total:
            time.sleep(random.uniform(0.5, 1.0))
    lgr.info("LinkedIn descriptions: %d/%d available (%d attempted)", filled, total, attempted)
    return df


def _parse_linkedin_cards(html):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, 'html.parser')
    cards = soup.find_all('div', class_='base-search-card')
    rows = []
    for card in cards:
        a = card.find('a', class_='base-card__full-link')
        href = (a.get('href') if a else '') or ''
        if not href:
            continue
        href = href.split('?')[0].rstrip('/')
        m = re.search(r'(\d+)$', href)
        if not m:
            continue
        job_id = m.group(1)
        title_tag = (card.find('span', class_='sr-only')
                     or card.find(class_='base-search-card__title'))
        title = title_tag.get_text(' ', strip=True) if title_tag else ''
        company_tag = card.find('h4', class_='base-search-card__subtitle')
        company = company_tag.get_text(' ', strip=True) if company_tag else ''
        loc_tag = card.find('span', class_='job-search-card__location')
        location = loc_tag.get_text(' ', strip=True) if loc_tag else ''
        time_tag = card.find('time')
        date_posted = ''
        if time_tag:
            date_posted = (time_tag.get('datetime')
                           or time_tag.get_text(' ', strip=True))
        is_remote = bool(re.search(r'\bremote\b|\bwfh\b|\bwork from home\b',
                                   f"{title} {location}", re.I))
        rows.append({
            'id': f'li-{job_id}',
            'site': 'linkedin',
            'job_url': _LINKEDIN_JOB_VIEW_URL.format(job_id=job_id),
            'job_url_direct': None,
            'title': title,
            'company': company,
            'location': location,
            'date_posted': date_posted,
            'description': None,
            'is_remote': is_remote,
        })
    return rows


def _scrape_linkedin_guest_direct(search_term, hours_old=None, location='Kenya',
                                  max_results=300, fetch_descriptions=True):
    """Fallback LinkedIn scraper using the public guest search endpoint directly."""
    import requests
    import pandas as pd

    session = requests.Session()
    session.headers.update(_LINKEDIN_HEADERS)
    rows = []
    seen = set()
    start = 0
    page_size = 10  # guest endpoint returns 10 cards per page
    max_start = 1000

    while len(rows) < max_results and start < max_start:
        params = {
            'keywords': search_term,
            'location': location,
            'distance': 50,
            'start': start,
        }
        if hours_old:
            params['f_TPR'] = f'r{int(hours_old) * 3600}'
        resp = _linkedin_get_with_retries(
            session, _LINKEDIN_GUEST_URL, params=params, timeout=15,
            max_retries=4, label=f"LinkedIn guest search start={start}",
        )
        if resp is None:
            lgr.warning("LinkedIn direct search failed at start=%s; stopping", start)
            break
        if resp.status_code != 200:
            lgr.warning("LinkedIn direct search start=%s HTTP %s; stopping",
                        start, resp.status_code)
            break
        cards = _parse_linkedin_cards(resp.text)
        if not cards:
            break
        new_rows = 0
        for row in cards:
            if row['id'] in seen:
                continue
            seen.add(row['id'])
            rows.append(row)
            new_rows += 1
            if len(rows) >= max_results:
                break
        lgr.info("  LinkedIn guest start=%s -> %d cards (%d new, %d total)",
                 start, len(cards), new_rows, len(rows))
        if new_rows == 0:
            break
        start += page_size
        if len(rows) < max_results:
            time.sleep(random.uniform(1.0, 1.8))

    df = pd.DataFrame(rows)
    if df.empty:
        return df
    if fetch_descriptions:
        df = _enrich_linkedin_descriptions(df, session=session,
                                           fetch_descriptions=True)
    return df


def run_jobspy_scrapers(keywords, days, location='Kenya', max_results=300,
                        fetch_descriptions=True):
    """Scrape LinkedIn via JobSpy with pagination/retry/dedupe + descriptions.

    Falls back to the direct LinkedIn guest endpoint if JobSpy fails or yields
    nothing. Kenya is patched into JobSpy's Country enum at import time.
    """
    try:
        import pandas as pd
    except ImportError:
        lgr.error("pandas not installed")
        return None

    _install_jobspy_kenya_country()
    from relevance import split_keywords
    kw_list = split_keywords(keywords)
    search_term = ' OR '.join(kw_list) if kw_list else 'software developer'
    hours_old = days * 24 if days > 0 else None
    try:
        max_results = max(10, int(max_results))
    except (TypeError, ValueError):
        max_results = 300
    page_size = 10  # JobSpy LinkedIn guest pages are 10 cards; offset steps by 10

    rows = []
    seen = set()
    try:
        from jobspy import scrape_jobs
        jobspy_available = True
    except Exception as e:
        lgr.warning("JobSpy unavailable (%s); using direct LinkedIn guest scraper", e)
        jobspy_available = False

    # Single unscoped pass: LinkedIn's guest API ignores is_remote for Kenya
    # searches (remote=True returned the identical result set and only doubled
    # requests/duplicates). Remote jobs are still returned and flagged from
    # content.
    if jobspy_available:
        offset = 0
        failures = 0
        while len(rows) < max_results and offset < 1000:
            lgr.info(f"JobSpy: linkedin offset={offset}")
            df = None
            err = None
            for attempt in range(3):
                try:
                    df = scrape_jobs(
                        site_name=["linkedin"],
                        search_term=search_term,
                        location=location,
                        is_remote=False,
                        results_wanted=page_size,
                        hours_old=hours_old,
                        offset=offset,
                        linkedin_fetch_description=False,
                        verbose=0,
                    )
                    err = None
                    break
                except Exception as e:
                    err = e
                    wait = min(20, 2 * (attempt + 1)) + random.uniform(0, 1.0)
                    lgr.info(f"  -> attempt {attempt+1} failed ({e}); retrying in {wait:.1f}s")
                    time.sleep(wait)
            if err is not None:
                failures += 1
                if failures >= 2:
                    lgr.warning("JobSpy LinkedIn failed repeatedly; stopping JobSpy pass")
                    break
                offset += page_size
                continue
            if df is None or df.empty:
                # JobSpy swallows 429s into an empty/partial DataFrame. Retry
                # once after a short backoff before concluding results ended.
                time.sleep(random.uniform(1.5, 2.5))
                try:
                    df = scrape_jobs(
                        site_name=["linkedin"],
                        search_term=search_term,
                        location=location,
                        is_remote=False,
                        results_wanted=page_size,
                        hours_old=hours_old,
                        offset=offset,
                        linkedin_fetch_description=False,
                        verbose=0,
                    )
                except Exception:
                    df = None
                if df is None or df.empty:
                    break
            new = 0
            for _, row in df.iterrows():
                row_dict = row.to_dict()
                key = str(row_dict.get('job_url') or row_dict.get('id') or '')
                if not key or key in seen:
                    continue
                seen.add(key)
                rows.append(row_dict)
                new += 1
                if len(rows) >= max_results:
                    break
            lgr.info(f"  -> {len(df)} jobs ({new} new, {len(rows)} unique total)")
            failures = 0
            if new == 0:
                break
            offset += page_size
            if len(rows) < max_results:
                time.sleep(random.uniform(1.0, 1.8))

    if rows:
        df = pd.DataFrame(rows)
        if 'job_url' in df.columns:
            df = df.drop_duplicates(subset=['job_url']).reset_index(drop=True)
        else:
            df = df.reset_index(drop=True)
        if fetch_descriptions:
            df = _enrich_linkedin_descriptions(df, fetch_descriptions=True)
        lgr.info(f"LinkedIn total: {len(df)} unique jobs")
        return df

    lgr.info("JobSpy LinkedIn returned no rows; using direct LinkedIn guest endpoint")
    df = _scrape_linkedin_guest_direct(
        search_term=search_term,
        hours_old=hours_old,
        location=location,
        max_results=max_results,
        fetch_descriptions=fetch_descriptions,
    )
    if df is None:
        return pd.DataFrame()
    lgr.info(f"LinkedIn direct total: {len(df)} unique jobs")
    return df


def init_db(conn):
    """Initialize the shared schema (users, jobs, per-user job_status)."""
    init_db_conn(conn)


def upsert_job(conn, job, now):
    """Insert or update a single job record.

    Lookup order:
      1. By ``job_id`` (Google's data-encoded-docid) if present
      2. By ``url``

    Returns 'inserted' or 'updated'.
    """
    c = conn.cursor()
    url = job.get('url', '') or ''
    job_id = job.get('job_id', '') or ''

    if not url and not job_id:
        lgr.debug("  Skipping job with no url and no job_id")
        return 'skipped'

    job_source = job.get('source', '') or ''
    existing_url = None
    if job_id:
        # Scope by source so numeric/slug IDs from different boards cannot collide.
        c.execute(
            "SELECT url FROM jobs WHERE job_id = ? AND LOWER(COALESCE(source, '')) = LOWER(?)",
            (job_id, job_source),
        )
        row = c.fetchone()
        if row:
            existing_url = row[0]
    if not existing_url and url:
        c.execute('SELECT url FROM jobs WHERE url = ?', (url,))
        row = c.fetchone()
        if row:
            existing_url = row[0]

    raw_direct = str(job.get('direct_url') or '').strip()
    direct_url = ''
    if raw_direct.startswith(('http://', 'https://')) and raw_direct != url:
        direct_url = raw_direct
    direct_now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    fields = {
        'title': job.get('title', '') or '',
        'company': job.get('company', '') or '',
        'location': job.get('location', '') or '',
        'date_posted': str(job.get('date_posted', '') or ''),
        'source': job.get('source', '') or '',
        'description': job.get('description', '') or '',
        'date_verified': int(job.get('date_verified') or 0),
        'date_source': str(job.get('date_source') or ''),
        'verified_at': str(job.get('verified_at') or ''),
        'direct_url': direct_url,
    }

    if existing_url:
        c.execute('''UPDATE jobs SET
            url=?, job_id=?, title=?, company=?, location=?, date_posted=?,
            source=?, description=?, date_verified=?, date_source=?, verified_at=?,
            direct_url=CASE WHEN ?!='' THEN ? ELSE direct_url END,
            direct_url_status=CASE WHEN ?!='' THEN 'resolved' ELSE direct_url_status END,
            direct_url_resolved_at=CASE WHEN ?!='' THEN ? ELSE direct_url_resolved_at END,
            last_seen=?
            WHERE url=?''', (
            url, job_id,
            fields['title'], fields['company'], fields['location'],
            fields['date_posted'], fields['source'], fields['description'],
            fields['date_verified'], fields['date_source'], fields['verified_at'],
            fields['direct_url'], fields['direct_url'],
            fields['direct_url'], fields['direct_url'], direct_now,
            now, existing_url,
        ))
        lgr.debug("  Updated existing job %s (%s)", job_id or url, fields['source'])
        return 'updated'
    else:
        c.execute('''INSERT INTO jobs
            (url, job_id, title, company, location, date_posted, source, description,
             date_verified, date_source, verified_at, first_seen, last_seen,
             direct_url, direct_url_status, direct_url_resolved_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''', (
            url, job_id,
            fields['title'], fields['company'], fields['location'],
            fields['date_posted'], fields['source'], fields['description'],
            fields['date_verified'], fields['date_source'], fields['verified_at'],
            now, now,
            fields['direct_url'],
            'resolved' if fields['direct_url'] else None,
            direct_now if fields['direct_url'] else None,
        ))
        lgr.debug("  Inserted new job %s (%s)", job_id or url, fields['source'])
        return 'inserted'


def store_in_sqlite(jobs, db_path):
    # Shared connection helper enables WAL, busy_timeout, and foreign keys.
    conn = get_db(db_path)
    conn.execute('PRAGMA journal_mode = WAL')
    conn.execute('PRAGMA busy_timeout = 5000')
    init_db(conn)

    conn.execute("DELETE FROM jobs WHERE LOWER(source) LIKE '%bebee%'")
    conn.execute("DELETE FROM jobs WHERE LOWER(source) LIKE '%cosmoquick%'")

    now = datetime.now().isoformat(timespec='seconds')
    counts = {'inserted': 0, 'updated': 0, 'skipped': 0}

    for job in jobs:
        action = upsert_job(conn, job, now)
        counts[action] += 1

    conn.commit()
    conn.close()
    lgr.info(f"SQLite: {counts['inserted']} new, {counts['updated']} updated in {db_path}")
    return counts


def _parse_relative(dp):
    m = re.match(r'(?:Posted\s+)?(\d+)\s+(day|week|month|hour|minute)[s]?\s+ago', str(dp), re.I)
    if m:
        num = int(m.group(1))
        unit = m.group(2).lower()
        now = datetime.now()
        if unit == 'hour':   return now - timedelta(hours=num)
        if unit == 'day':    return now - timedelta(days=num)
        if unit == 'week':   return now - timedelta(weeks=num)
        if unit == 'month':  return now - timedelta(days=num * 30)
        if unit == 'minute': return now - timedelta(minutes=num)
    return None


def _parse_date_loose(dp):
    dp_str = str(dp)[:10]
    try:
        return datetime.strptime(dp_str, '%Y-%m-%d')
    except ValueError:
        pass
    d = _parse_relative(dp)
    if d is not None:
        return d
    from dateutil import parser as dateparser
    try:
        return dateparser.parse(str(dp), fuzzy=True)
    except (ValueError, TypeError):
        pass
    return None


def filter_by_days(jobs, days):
    if days <= 0:
        return jobs
    cutoff = datetime.now() - timedelta(days=days)
    filtered = []
    for job in jobs:
        dp = job.get('date_posted', '')
        if not dp:
            filtered.append(job)
            continue
        job_date = _parse_date_loose(dp)
        if job_date is None or job_date >= cutoff:
            filtered.append(job)
        else:
            continue
    return filtered


def scrape_jobs(keywords, days=30, output='./data', skip_jobspy=False,
                skip_kenya=False, nontech=False, skip_verify=False, log=None,
                profile=None, profile_user_id=None, db_path=None):
    """Run every configured source for one keyword set, returning merged jobs.

    This is the reusable per-user scrape pipeline: all Kenya scrapers plus
    JobSpy/LinkedIn, merge, relevance gate, date verification and day window.
    No DB writes happen here; the caller stores/isolates results. When
    ``profile`` is supplied the relevance gate uses semantic LLM matching
    (cached in ``db_path``) instead of title-only keyword matching.
    """
    log = log or lgr
    from relevance import split_keywords, filter_relevant_jobs
    kw_list = split_keywords(keywords)
    os.makedirs(output, exist_ok=True)
    t_start = time.perf_counter()
    log.info("=" * 50)
    log.info("Wueh! scrape start")
    log.info("Keywords (%d): %s", len(kw_list), ", ".join(kw_list))
    log.info("Days filter: %s", days)
    log.info("Output: %s", output)
    log.info("=" * 50)

    config = {
        'output_path': output,
        'keywords': kw_list,
        'days_limit': days,
        'delay': True,
        'delay_range': {'min_delay': 1, 'max_delay': 4},
        'pickle_path': os.path.join(output, 'kenya_scrape.pkl'),
        'max_pages': 10,
    }

    kenya_jobs = []
    if not skip_kenya:
        log.info("Running all Kenya scrapers (headless, no CDP Chrome required)...")
        kenya_jobs = run_kenya_scrapers(config, nontech=nontech)

    jobspy_df = None
    if not skip_jobspy:
        log.info("Running JobSpy/LinkedIn scrapers...")
        jobspy_df = run_jobspy_scrapers(kw_list, days)

    if jobspy_df is None:
        import pandas as pd
        jobspy_df = pd.DataFrame()
    log.info("Scraping done: %d Kenya jobs + %d JobSpy jobs",
             len(kenya_jobs), len(jobspy_df))

    from normalize import merge_and_dedupe
    merged = merge_and_dedupe(kenya_jobs, jobspy_df)

    if profile:
        from app.job_relevance import filter_jobs as filter_jobs_with_ai
        merged, relevance_stats = filter_jobs_with_ai(
            profile, merged, kw_list=kw_list,
            db_path=db_path, user_id=profile_user_id,
            log=log,
        )
    else:
        merged, relevance_stats = filter_relevant_jobs(merged, kw_list, log=log)
    log.info("Relevance stats: %s", relevance_stats)

    if not skip_verify and merged:
        from maintenance import verify_jobs
        log.info("Following detail links to verify actual dates for %d jobs...", len(merged))
        merged, verify_stats = verify_jobs(
            merged, days_limit=days, max_workers=6, log=log
        )
        log.info("Verified dates: %s", verify_stats)

    merged = filter_by_days(merged, days)
    log.info("Scrape finished in %.1fs: %d jobs", time.perf_counter() - t_start, len(merged))
    return merged


def main():
    args = parse_args()
    os.makedirs(args.output, exist_ok=True)

    if args.keywords_file:
        with open(args.keywords_file, "r", encoding="utf-8") as fh:
            keywords = json.load(fh)
        if not isinstance(keywords, list):
            keywords = [str(keywords)]
    else:
        keywords = args.keywords

    profile = None
    profile_file = getattr(args, "profile_file", None)
    if profile_file:
        with open(profile_file, "r", encoding="utf-8") as fh:
            profile = json.load(fh)
    merged = scrape_jobs(
        keywords,
        days=args.days,
        output=args.output,
        skip_jobspy=args.skip_jobspy,
        skip_kenya=args.skip_kenya,
        nontech=args.nontech,
        skip_verify=args.skip_verify,
        log=lgr,
        profile=profile,
        profile_user_id=getattr(args, "profile_user_id", None),
        db_path=args.db,
    )

    if args.dump_json:
        with open(args.dump_json, "w", encoding="utf-8") as fh:
            json.dump(merged, fh, ensure_ascii=False, default=str)
        lgr.info("Dumped %d merged jobs to %s", len(merged), args.dump_json)
        return

    store_in_sqlite(merged, args.db)

    # Automatically merge near-duplicate cross-board/reposted listings.
    try:
        from maintenance import dedupe_database
        dedupe_stats = dedupe_database(args.db, log=lgr)
        lgr.info("Dedupe after scrape: %s", dedupe_stats)
        print("Dedupe:", json.dumps(dedupe_stats, sort_keys=True))
    except Exception as e:
        lgr.warning("Auto-dedupe skipped: %s", e)

    # Cache public direct posting links for jobs missing them (no logins used).
    try:
        from app.direct_links import resolve_database_links
        resolve_database_links(args.db, log=lgr)
    except Exception as e:
        lgr.warning("Direct-link resolution skipped: %s", e)

    # Detect/cache application method evidence (posting pages + descriptions).
    try:
        from app.application_method import enrich_database_methods
        enrich_database_methods(args.db, log=lgr)
    except Exception as e:
        lgr.warning("Application-method detection skipped: %s", e)

    source_counts = {}
    for job in merged:
        s = job.get('source', 'Unknown')
        source_counts[s] = source_counts.get(s, 0) + 1
    print()
    print("=" * 50)
    print(f"  Total unique jobs: {len(merged)}")
    print("  Per source:")
    for src, cnt in sorted(source_counts.items(), key=lambda x: -x[1]):
        print(f"    {src}: {cnt}")
    print(f"  DB: {args.db}")
    print("=" * 50)


if __name__ == '__main__':
    main()
