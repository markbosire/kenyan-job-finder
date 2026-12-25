"""Google Jobs scraper using Playwright.

Primary mode connects to an existing Chrome CDP session (launched by
``start_cdp.sh`` or ``scrapers._playwright_common.ensure_cdp``) so that the
user's cookies/login are reused. If CDP is unavailable, it launches a local
headless Chromium/Chrome directly via Playwright (no persistent CDP needed).

Scrapes ``google.com/search?ibp=htl;jobs`` using stable CSS selectors with
fallbacks that do not rely on jsdata/jsaction or hashed IDs.
"""

import logging
import os
import re
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, quote, quote_plus, urlparse

from ._playwright_common import (
    CDP_URL,
    _find_chrome,
    cdp_available,
)
from .base import ScraperBase
from .scanned_pages import compute_url_hash, is_page_unchanged, mark_page_scanned

lgr = logging.getLogger()

INSTRUCTIONS = """
====================================================================
  Google Jobs works best with a real Chrome profile with CDP enabled.
  If auto-launch fails, start Chrome manually:
    google-chrome --remote-debugging-port=9222 --user-data-dir=/tmp/chrome_cdp_bot
  Then log into your Google account.
  If CDP is unavailable, GoogleJobs launches headless Chromium directly.
====================================================================
"""

# Primary selector from the current Google Jobs DOM, plus fallbacks in case
# Google renames/changes the controller attribute again.
CARD_SELECTORS = (
    'div[jscontroller="b11o3b"]',
    'div.job_seen_beacon',
    'li.iFjolb',
)

TITLE_SELECTORS = (
    '.tNxQIb.PUpOsf',
    '.tNxQIb',
    '.PUpOsf',
    '.BjJfJf',
    'h3',
    '[role="heading"]',
)

COMPANY_SELECTORS = (
    '.wHYlTd.MKCbgd.a3jPc',
    '.a3jPc',
    '.MKCbgd',
    '.vNEEBe',
)

LOCATION_SELECTORS = (
    '.wHYlTd.FqK3wc.MKCbgd',
    '.FqK3wc',
    '.sMzDkb',
)

DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)


class GoogleJobs(ScraperBase):
    def __init__(self, config=None):
        if config is None:
            config = {}
        super().__init__(config)
        self.name = "GoogleJobs"
        self.scrape_data = []
        try:
            self.days_limit = int(self.config.get('days_limit', 7))
        except (TypeError, ValueError):
            self.days_limit = 7

    def scrape(self):
        lgr.info(f"Scraping {self.name}")
        jobs = []
        try:
            jobs = self._scrape_with_playwright()
        except Exception as e:
            lgr.error(f"{self.name} failed: {e}", exc_info=True)
            jobs = []

        # Dedupe across keyword queries (same docid/url can appear in several
        # Google Jobs searches).
        deduped = []
        seen_ids = set()
        seen_urls = set()
        for job in jobs:
            jid = job.get('job_id', '') or ''
            url = job.get('url', '') or ''
            if jid and jid in seen_ids:
                continue
            if url and url in seen_urls:
                continue
            if jid:
                seen_ids.add(jid)
            if url:
                seen_urls.add(url)
            deduped.append(job)
        self.scrape_data = deduped
        lgr.info(f"{self.name}: {len(deduped)} unique jobs")
        return deduped

    # ------------------------------------------------------------------
    # Browser/session management
    # ------------------------------------------------------------------
    def _scrape_with_playwright(self):
        from playwright.sync_api import sync_playwright

        urls = self._build_search_urls()
        pw = sync_playwright().start()
        browser = None
        owns_browser = False
        page = None
        owns_page = False
        jobs_found = []
        try:
            # Self-contained headless Playwright by default; CDP reuse is opt-in
            # only (config use_cdp=True or GOOGLE_JOBS_USE_CDP=1). The server
            # pipeline never relies on a persistent Chrome debug port.
            use_cdp = self.config.get('use_cdp')
            if use_cdp is None:
                env_cdp = (os.environ.get('GOOGLE_JOBS_USE_CDP') or '').strip().lower()
                use_cdp = env_cdp in ('1', 'true', 'yes', 'on') and cdp_available()
            if use_cdp:
                try:
                    lgr.info("Connecting to Chrome via CDP at %s", CDP_URL)
                    browser = pw.chromium.connect_over_cdp(CDP_URL)
                    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                    # Open our own tab in the existing context so we reuse the
                    # user's cookies/login without navigating their active tab.
                    page = ctx.new_page()
                    owns_page = True
                except Exception as e:
                    lgr.warning("CDP connection failed (%s); launching local headless browser", e)
                    browser = None
                    page = None

            if page is None:
                browser = self._launch_browser(pw)
                owns_browser = True
                ctx = self._new_context(browser)
                self._add_consent_cookies(ctx)
                page = ctx.new_page()
                owns_page = True
                lgr.info("Launched local Playwright browser for Google Jobs (headless=%s)",
                         getattr(browser, '_google_headless', 'unknown'))

            max_queries = to_int(self.config.get('max_keywords'), default=15)
            urls = urls[:max_queries]
            blocked = False
            for url in urls:
                if blocked:
                    break
                lgr.info(f"  Loading: {url}")
                if not self._load_search_page(page, url):
                    # A block/consent wall is usually IP-wide; stop instead of
                    # hammering Google with the remaining keyword queries.
                    blocked = True
                    break

                scroll_hash = self._scroll_all_jobs(page)
                if scroll_hash == compute_url_hash([]):
                    lgr.warning("  No job cards found for %s", url)
                    continue

                use_cache = self.config.get('use_cache', True)
                if use_cache and is_page_unchanged(self.name, url, scroll_hash):
                    lgr.info("  Cache hit — skipping (same docids as last run)")
                    continue
                if use_cache:
                    mark_page_scanned(self.name, url, scroll_hash)

                jobs = self._extract_jobs(page)
                before = len(jobs)
                jobs = self._filter_recent(jobs, days=self.days_limit)
                if before != len(jobs):
                    lgr.info(f"  Date filter: {before} -> {len(jobs)} "
                             f"(removed {before - len(jobs)} older than {self.days_limit} days)")
                before = len(jobs)
                jobs = [j for j in jobs if 'codingkenya.com' not in j.get('url', '')]
                if before != len(jobs):
                    lgr.info(f"  Domain filter: {before} -> {len(jobs)} "
                             f"(removed {before - len(jobs)} codingkenya.com)")
                jobs_found.extend(jobs)
                lgr.info(f"  -> {len(jobs)} jobs from {url}")
        finally:
            try:
                if owns_page and page is not None:
                    page.close()
            except Exception:
                pass
            try:
                if owns_browser and browser is not None:
                    browser.close()
            except Exception:
                pass
            try:
                pw.stop()
            except Exception:
                pass
        return jobs_found

    def _launch_browser(self, pw):
        import shutil
        executable = (
            self.config.get('executable_path')
            or os.environ.get('CHROME_PATH')
            or _find_chrome()
        )
        if executable and not os.path.isabs(executable):
            executable = shutil.which(executable) or executable
        if executable and not os.path.exists(executable):
            lgr.warning("Configured browser executable does not exist: %s", executable)
            executable = None
        headless = self.config.get('headless')
        if headless is None:
            env_val = os.environ.get('GOOGLE_JOBS_HEADLESS', '1').strip().lower()
            headless = env_val not in ('0', 'false', 'no', 'off')
        args = [
            '--disable-blink-features=AutomationControlled',
            '--no-sandbox',
            '--disable-dev-shm-usage',
            '--disable-setuid-sandbox',
            '--disable-gpu',
            '--disable-accelerated-2d-canvas',
            '--lang=en-KE',
        ]
        launch_kwargs = {'headless': bool(headless), 'args': args}
        proxy = (
            self.config.get('proxy')
            or os.environ.get('GOOGLE_JOBS_PROXY')
            or os.environ.get('HTTPS_PROXY')
            or os.environ.get('HTTP_PROXY')
        )
        if proxy:
            launch_kwargs['proxy'] = {'server': proxy}
        attempts = []
        if executable:
            attempts.append(dict(launch_kwargs, executable_path=executable))
        attempts.append(dict(launch_kwargs))
        # Never fall back to a headed window on the user's real DISPLAY.
        # For a headed fallback use a private Xvfb (stealth_base) explicitly.

        last_err = None
        for attempt_kwargs in attempts:
            try:
                browser = pw.chromium.launch(**attempt_kwargs)
                browser._google_headless = bool(attempt_kwargs['headless'])
                return browser
            except Exception as e:
                last_err = e
                exe = attempt_kwargs.get('executable_path', 'bundled Chromium')
                lgr.warning("Browser launch failed (%s, headless=%s): %s",
                            exe, attempt_kwargs['headless'], e)
        raise last_err

    def _new_context(self, browser):
        locale = self.config.get('locale', 'en-KE')
        ua = (
            self.config.get('user_agent')
            or os.environ.get('GOOGLE_JOBS_USER_AGENT')
            or DEFAULT_USER_AGENT
        )
        kwargs = dict(
            locale=locale,
            timezone_id=self.config.get('timezone_id', 'Africa/Nairobi'),
            viewport={'width': 1366, 'height': 900},
            user_agent=ua,
            geolocation={'latitude': -1.286389, 'longitude': 36.817223},
            permissions=['geolocation'],
        )
        try:
            return browser.new_context(**kwargs)
        except Exception:
            # Older browsers may reject geolocation permissions.
            kwargs.pop('geolocation', None)
            kwargs.pop('permissions', None)
            return browser.new_context(**kwargs)

    @staticmethod
    def _add_consent_cookies(ctx):
        """Pre-set Google consent cookies (region consent, not CAPTCHA bypass)."""
        cookies = []
        for domain in ('.google.com', '.google.co.ke'):
            cookies.extend([
                {
                    'name': 'CONSENT',
                    'value': 'YES+cb.20210328-17-p0.en+FX+000',
                    'domain': domain,
                    'path': '/',
                },
                {
                    'name': 'SOCS',
                    'value': 'CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg',
                    'domain': domain,
                    'path': '/',
                },
            ])
        try:
            ctx.add_cookies(cookies)
        except Exception as e:
            lgr.debug("Could not set Google consent cookies: %s", e)

    # ------------------------------------------------------------------
    # Navigation / blocker detection
    # ------------------------------------------------------------------
    def _load_search_page(self, page, url):
        timeout_ms = to_int(self.config.get('page_timeout_ms'), default=30000)
        wait_ms = to_int(self.config.get('card_wait_ms'), default=6000)
        retries = max(1, to_int(self.config.get('load_retries'), default=2))

        for attempt in range(1, retries + 1):
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=timeout_ms)
            except Exception as e:
                lgr.warning("  Page load failed (%s) attempt %d/%d", e, attempt, retries)
                if attempt < retries:
                    time.sleep(1.5 * attempt)
                    continue
                return False

            # Wait until cards appear or a block/consent wall is visible instead
            # of always sleeping a fixed 3s.
            try:
                page.wait_for_function(
                    """() => {
                        const card = document.querySelector(
                            'div[jscontroller="b11o3b"], div.job_seen_beacon, li.iFjolb'
                        );
                        if (card) return true;
                        const href = location.href || '';
                        const txt = (document.body && document.body.innerText || '').toLowerCase();
                        return /\\/sorry\\//.test(href)
                            || txt.includes('unusual traffic')
                            || txt.includes('before you continue')
                            || txt.includes('enable javascript');
                    }""",
                    timeout=wait_ms,
                )
            except Exception:
                pass

            blocker = self._detect_blocker(page)
            if blocker == 'consent':
                # Clicking the consent accept/reject button is a normal consent
                # flow, not CAPTCHA bypass. Try once, then re-check.
                if self._try_accept_consent(page):
                    try:
                        page.wait_for_timeout(1500)
                    except Exception:
                        pass
                    blocker = self._detect_blocker(page)
            if blocker:
                lgr.warning(
                    "  Google blocked/unavailable (%s) for %s — skipping without "
                    "attempting CAPTCHA bypass", blocker, url,
                )
                return False

            try:
                page.wait_for_timeout(800)
            except Exception:
                pass
            return True
        return False

    @staticmethod
    def _detect_blocker(page):
        try:
            url = page.url or ''
        except Exception:
            url = ''
        if '/sorry/' in url or '/httpservice/retry/enablejs' in url:
            return 'google_sorry'
        if '/consent.' in url or 'consent.google.' in url:
            return 'consent'
        try:
            text = page.locator('body').inner_text(timeout=1500) or ''
        except Exception:
            text = ''
        low = text.lower()
        if ('unusual traffic' in low or 'not a robot' in low
                or 'systems have detected' in low):
            return 'google_sorry'
        if ('before you continue' in low
                or 'accept all' in low and 'reject all' in low):
            return 'consent'
        return None

    @staticmethod
    def _try_accept_consent(page):
        selectors = (
            'button#L2AGLb',
            'button:has-text("Accept all")',
            'button:has-text("I agree")',
            'button:has-text("Reject all")',
        )
        for sel in selectors:
            try:
                el = page.query_selector(sel)
                if el:
                    el.click(timeout=2000)
                    return True
            except Exception:
                continue
        return False

    # ------------------------------------------------------------------
    # URL building
    # ------------------------------------------------------------------
    def _build_search_urls(self):
        keywords = self.config.get('keywords', [])
        if isinstance(keywords, str):
            keywords = [kw.strip() for kw in keywords.split(',')]
        base = list(dict.fromkeys(k.strip() for k in (keywords or []) if k and k.strip()))
        if not base:
            base = ['software developer']
        max_kw = to_int(self.config.get('max_keywords'), default=15)
        base = base[:max_kw]
        domain = (
            self.config.get('domain')
            or os.environ.get('GOOGLE_DOMAIN')
            or 'www.google.com'
        )
        suffix = self._time_phrase(self.days_limit)
        query_suffix = f" {suffix}" if suffix else ''
        return [
            f'https://{domain}/search?q={quote_plus(k + query_suffix)}'
            f'&ibp=htl;jobs&hl=en&gl=ke'
            for k in base
        ]

    @staticmethod
    def _time_phrase(days):
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 7
        if days <= 0:
            return ''
        if days <= 1:
            return 'in the last 24 hours'
        if days <= 7:
            return 'in the last week'
        return 'in the last month'

    # ------------------------------------------------------------------
    # Scrolling / card discovery
    # ------------------------------------------------------------------
    def _find_job_cards(self, page):
        for sel in CARD_SELECTORS:
            try:
                cards = page.query_selector_all(sel)
            except Exception:
                cards = []
            if cards:
                return cards, sel
        # Last-resort fallback: the job docid template's parent element.
        try:
            templates = page.query_selector_all('template[id^="j"]')
        except Exception:
            templates = []
        cards = []
        for tpl in templates:
            try:
                handle = tpl.evaluate_handle('t => t.parentElement')
                el = handle.as_element()
                if el is not None:
                    cards.append(el)
            except Exception:
                continue
        return cards, 'template-parent' if cards else ''

    @staticmethod
    def _card_docids(cards):
        docids = []
        for card in cards:
            try:
                template = card.query_selector('template')
                if template:
                    tid = template.get_attribute('id') or ''
                    if tid.startswith('j'):
                        docids.append(tid[1:])
                        continue
                did = card.get_attribute('data-encoded-docid') or ''
                if did:
                    docids.append(did)
            except Exception:
                continue
        return docids

    def _scroll_all_jobs(self, page):
        max_scrolls = max(1, to_int(self.config.get('max_scrolls'), default=30))
        scroll_wait_ms = to_int(self.config.get('scroll_wait_ms'), default=2000)
        scroll_hashes = []

        for i in range(max_scrolls):
            cards, _ = self._find_job_cards(page)
            docids = self._card_docids(cards)
            h = compute_url_hash(docids)
            scroll_hashes.append(h)

            if len(scroll_hashes) >= 3:
                if len(set(scroll_hashes[-3:])) == 1:
                    lgr.info(f"  3 consecutive scrolls unchanged — stopping ({len(cards)} cards)")
                    break

            if not cards:
                # Give lazy rendering one more chance, then bail out quickly
                # instead of doing 30 empty scrolls.
                if i == 0:
                    page.wait_for_timeout(1500)
                    cards, _ = self._find_job_cards(page)
                    if not cards:
                        lgr.info("  No job cards present — skipping scroll loop")
                        break
                else:
                    break

            try:
                page.evaluate("""
                    () => {
                        const inf = document.querySelector('infinity-scrolling');
                        if (inf) inf.scrollIntoView({block: 'end'});
                        for (const sel of ['div[role="feed"]', 'c-wiz', 'div[role="main"]']) {
                            const el = document.querySelector(sel);
                            if (el && el.scrollHeight > el.clientHeight) {
                                el.scrollTop = el.scrollHeight;
                            }
                        }
                        window.scrollTo(0, document.body.scrollHeight);
                    }
                """)
            except Exception:
                pass
            page.wait_for_timeout(scroll_wait_ms)

        return scroll_hashes[-1] if scroll_hashes else ''

    # ------------------------------------------------------------------
    # Extraction / parsing
    # ------------------------------------------------------------------
    def _extract_jobs(self, page):
        jobs = []
        seen_keys = set()

        cards, selector_used = self._find_job_cards(page)
        if not cards:
            lgr.info("  No job cards found with any known selector")
            return []

        if selector_used != CARD_SELECTORS[0]:
            lgr.info(f"  Using fallback card selector: {selector_used}")
        lgr.info(f"  Found {len(cards)} job cards")

        for card in cards:
            try:
                job = self._parse_card(card)
                if not job:
                    continue
                key = (
                    job.get('job_id', '')
                    or job.get('url', '')
                    or f"{job.get('title','')}|{job.get('company','')}|{job.get('location','')}"
                )
                if key and key in seen_keys:
                    continue
                if key:
                    seen_keys.add(key)
                jobs.append(job)
            except Exception as e:
                lgr.debug("  Skipping card: %s", e)
                continue

        return jobs

    @staticmethod
    def _relative_to_iso(date_str):
        if not date_str:
            return ''
        s = str(date_str).strip()
        low = s.lower()
        now = datetime.now()
        if re.search(r'\bjust posted\b|\btoday\b', low):
            return now.strftime('%Y-%m-%d')
        if re.search(r'\byesterday\b', low):
            return (now - timedelta(days=1)).strftime('%Y-%m-%d')
        m = re.search(
            r'(\d+)\s*\+?\s*(minute|min|hour|day|week|month)s?\s+ago',
            s, re.I,
        )
        if m:
            num = int(m.group(1))
            unit = m.group(2).lower()
            if unit in ('minute', 'min'):
                d = now - timedelta(minutes=num)
            elif unit == 'hour':
                d = now - timedelta(hours=num)
            elif unit == 'day':
                d = now - timedelta(days=num)
            elif unit == 'week':
                d = now - timedelta(weeks=num)
            elif unit == 'month':
                d = now - timedelta(days=num * 30)
            else:
                return s
            return d.strftime('%Y-%m-%d')
        return s

    @staticmethod
    def _filter_recent(jobs, days=7):
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 7
        if days <= 0:
            return jobs
        cutoff = datetime.now() - timedelta(days=days)
        cutoff_str = cutoff.strftime('%Y-%m-%d')
        kept = []
        for j in jobs:
            dp = str(j.get('date_posted', '') or '')[:10]
            if not dp:
                kept.append(j)
                continue
            try:
                datetime.strptime(dp, '%Y-%m-%d')
            except ValueError:
                # Unknown date format: keep rather than silently dropping.
                kept.append(j)
                continue
            if dp >= cutoff_str:
                kept.append(j)
        return kept

    @staticmethod
    def _first_text(root, selectors):
        for sel in selectors:
            try:
                el = root.query_selector(sel)
            except Exception:
                el = None
            if el:
                try:
                    t = (el.inner_text() or '').strip()
                except Exception:
                    t = ''
                if t:
                    return t
        return ''

    def _parse_card(self, card):
        template = None
        try:
            template = card.query_selector('template')
        except Exception:
            template = None

        docid = ''
        if template:
            tid = template.get_attribute('id') or ''
            if tid.startswith('j'):
                docid = tid[1:]
        if not docid:
            try:
                docid = card.get_attribute('data-encoded-docid') or ''
            except Exception:
                docid = ''

        title = self._first_text(card, TITLE_SELECTORS)
        company = self._first_text(card, COMPANY_SELECTORS)
        location = self._first_text(card, LOCATION_SELECTORS)

        try:
            card_text = card.inner_text() or ''
        except Exception:
            card_text = ''

        # Generic line-based fallback if Google changed class names.
        if not title or not company:
            lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]
            if not title and lines:
                title = lines[0]
            if not company and len(lines) > 1:
                company = lines[1]
            if not location and len(lines) > 2 and not re.search(
                    r'(?:posted|ago|just posted|today|yesterday)', lines[2], re.I):
                location = lines[2]

        date_posted = ''
        for pat in (
            r'(?:Posted\s+)?(\d+\s*\+?\s*(?:minute|min|hour|day|week|month)s?\s+ago)',
            r'(?:Posted\s+)?(Just posted|Today|Yesterday)',
        ):
            m = re.search(pat, card_text, re.I)
            if m:
                date_posted = self._relative_to_iso(m.group(1))
                break

        apply_url = ''
        source = ''
        description_parts = []

        if template:
            try:
                content = template.inner_html()
                if not content:
                    content = template.evaluate('t => t.innerHTML') or ''
                if content:
                    from bs4 import BeautifulSoup
                    soup = BeautifulSoup(content, 'html.parser')

                    for sel in ('.OOyDTc', '.ejCXj', '.HB1F8e', '.YgLbBe'):
                        for el in soup.select(sel):
                            t = el.get_text('\n', strip=True)
                            if t and t not in description_parts:
                                description_parts.append(t)

                    links = soup.select('a.brKmxb[href]')
                    if not links:
                        links = soup.select('a[href][title^="Apply on"]')
                    if not links:
                        links = soup.select('a[href]')
                    for a in links:
                        href = (a.get('href') or '').strip()
                        if not href or href.startswith('#') or href.startswith('javascript:'):
                            continue
                        parsed = urlparse(href if not href.startswith('/') else 'https://www.google.com' + href)
                        host = (parsed.hostname or '').lower()
                        if ('google.' in host and parsed.path.startswith('/url')):
                            qs = parse_qs(parsed.query)
                            q_val = qs.get('q') or qs.get('url')
                            if q_val:
                                href = q_val[0]
                        elif 'google.' in host and parsed.path in ('/search', '/jobs'):
                            continue
                        if not href.startswith('http'):
                            continue
                        if not apply_url:
                            apply_url = href
                        title_attr = a.get('title') or ''
                        m = re.search(r'Apply on\s+(.+)', title_attr, re.I)
                        if m and not source:
                            source = m.group(1).strip()
                        if 'google.com' not in href and 'google.co.' not in href:
                            break
            except Exception as e:
                lgr.debug("Error parsing template: %s", e)

        if apply_url:
            listing_url = apply_url
        elif docid:
            query = (title or 'jobs')
            if company:
                query = f"{query} {company}"
            listing_url = (
                f'https://www.google.com/search?q={quote_plus(query)}'
                f'&ibp=htl;jobs&hl=en&gl=ke&docid={quote(docid)}'
            )
        else:
            listing_url = ''
        description = '\n'.join(description_parts).strip()

        return {
            'title': title,
            'company': company,
            'location': location,
            'url': listing_url,
            'date_posted': date_posted,
            'source': source or self.name,
            'description': description,
            'job_id': docid,
        }


def to_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
