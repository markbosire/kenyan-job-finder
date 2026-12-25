"""Shared configuration and utilities for Playwright browser management.

Used by both ``playwright_base.py`` (sync API) and ``async_playwright.py``
(async API).

CDP connection
--------------
Chrome is launched via ``start_cdp.sh`` (or manually) on port 9222.
Scrapers connect to ``CDP_URL`` via ``connect_over_cdp``.
"""

import logging
import os
import subprocess
import time
import urllib.request
import urllib.error
from urllib.parse import urlparse

lgr = logging.getLogger()

CDP_PORT = int(os.environ.get('CDP_PORT', '9222'))
CDP_URL = os.environ.get('CDP_URL', f"http://localhost:{CDP_PORT}")

_LAUNCH_ARGS = [
    '--disable-blink-features=AutomationControlled',
    '--no-sandbox',
    '--disable-dev-shm-usage',
    '--disable-setuid-sandbox',
    '--disable-accelerated-2d-canvas',
]

CAPTCHA_SITES = {"myjobmag.co.ke"}


def is_captcha_site(url):
    domain = urlparse(url).hostname or ''
    return any(site in domain for site in CAPTCHA_SITES)


# Specific CAPTCHA/challenge markers. Avoid generic words like "challenge"
# that false-positive on ordinary page copy/JavaScript.
_CAPTCHA_PATTERNS = [
    b'recaptcha',
    b'hcaptcha',
    b'cf-browser-verify',
    b'cf-challenge',
    b'challenge-platform',
    b'captcha-form',
    b'/sorry/index',
    b'our systems have detected unusual traffic',
    b'unusual traffic from your computer',
]

def check_captcha(html, url=None):
    if not html:
        return False
    raw = html if isinstance(html, bytes) else html.encode('utf-8', errors='replace')
    lowered = raw.lower()
    for pattern in _CAPTCHA_PATTERNS:
        if pattern in lowered:
            loc = f" for {url}" if url else ""
            lgr.warning("CAPTCHA/challenge pattern '%s' detected in response%s", pattern.decode(), loc)
            return True
    return False


def _find_chrome():
    import platform
    import shutil
    system = platform.system()
    paths = [
        'google-chrome', 'google-chrome-stable',
        'chromium', 'chromium-browser',
        '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable',
        '/usr/bin/chromium', '/snap/bin/chromium',
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    ]
    if system == 'Windows':
        paths = [
            r'C:\Program Files\Google\Chrome\Application\chrome.exe',
            r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
        ]
    seen = set()
    for path in paths:
        resolved = path if os.path.isabs(path) else shutil.which(path)
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        try:
            subprocess.run([resolved, '--version'], capture_output=True, timeout=5)
            return resolved
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
    return None


def _kill_port(port):
    """Kill any process listening on *port* (cross-platform)."""
    import platform, signal
    system = platform.system()
    if system == 'Windows':
        try:
            result = subprocess.run(
                ['netstat', '-ano'], capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.splitlines():
                if f':{port}' in line and 'LISTENING' in line:
                    parts = line.strip().split()
                    if parts:
                        pid = parts[-1]
                        subprocess.run(['taskkill', '/F', '/PID', pid],
                                       capture_output=True, timeout=5)
                        lgr.info("Killed process %s on port %s", pid, port)
                        time.sleep(1)
                        return
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
    else:
        for cmd in (
            ['fuser', '-k', f'{port}/tcp'],
            ['lsof', '-ti', f'tcp:{port}'],
        ):
            try:
                result = subprocess.run(cmd, capture_output=True, timeout=5, text=True)
                if result.returncode == 0 and result.stdout.strip():
                    pids = result.stdout.strip().split()
                    for pid in pids:
                        try:
                            os.kill(int(pid), signal.SIGKILL)
                            lgr.info("Killed process %s on port %s", pid, port)
                        except (OSError, ValueError):
                            pass
                    time.sleep(1)
                    return
            except (FileNotFoundError, subprocess.TimeoutExpired):
                continue


def cdp_available(port=None):
    if port is None:
        parsed = urlparse(CDP_URL)
        port = parsed.port or CDP_PORT
    url = f"http://localhost:{port}/json/version"
    try:
        resp = urllib.request.urlopen(url, timeout=3)
        resp.read()
        return True
    except Exception:
        return False


def ensure_cdp(profile_dir=None, user_data_dir=None, port=None, headless=None,
               force_restart=False):
    """Ensure a Chrome instance with CDP is running on *port*.

    Args:
        profile_dir: Profile name (e.g. ``'Profile 6'``). Requires ``user_data_dir`` to be the parent.
        user_data_dir: Path to Chrome's User Data parent directory (default ``/tmp/chrome_cdp_bot``).
                     Use ``~/.config/google-chrome`` for real profiles.
        port: CDP port; defaults to ``CDP_PORT`` (env ``CDP_PORT``, else 9222).
        headless: True to add ``--headless=new``; default is headless regardless
                  of DISPLAY so it never opens a window on the user's desktop.
                  Set ``headless=False`` or env ``CDP_HEADLESS=0`` only to opt in.
        force_restart: Kill anything on *port* and relaunch even if CDP responds.
    """
    if port is None:
        port = CDP_PORT
    if cdp_available(port) and not force_restart:
        lgr.info("CDP already available on port %s — reusing existing browser", port)
        return True

    if force_restart:
        _kill_port(port)
    chrome = _find_chrome()
    if not chrome:
        lgr.warning("Chrome not found — cannot launch CDP")
        return False
    import platform
    system = platform.system()
    udd = user_data_dir or (os.path.join(os.environ.get('TEMP', '/tmp'), 'chrome_cdp_bot') if system == 'Windows' else '/tmp/chrome_cdp_bot')
    if headless is None:
        env_headless = os.environ.get('CDP_HEADLESS')
        if env_headless is not None:
            headless = env_headless.strip().lower() not in ('0', 'false', 'no', 'off')
        else:
            # Always headless by default; never pop a window on a real display.
            headless = True
    lgr.info("Launching Chrome with CDP on port %s (user-data-dir: %s%s, headless=%s)",
             port, udd, f", profile: {profile_dir}" if profile_dir else "", bool(headless))
    cmd = [chrome, f'--remote-debugging-port={port}',
           f'--user-data-dir={udd}',
           '--no-first-run', '--no-default-browser-check',
           '--no-sandbox', '--disable-dev-shm-usage',
           '--disable-blink-features=AutomationControlled',
           '--window-size=1366,900',
           '--disable-gpu', '--disable-software-rasterizer']
    if headless:
        cmd.append('--headless=new')
    if profile_dir:
        cmd.append(f'--profile-directory={profile_dir}')
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        time.sleep(1)
        if cdp_available(port):
            lgr.info("CDP ready on port %s", port)
            return True
    lgr.warning("CDP not ready on port %s after 20s", port)
    return False
