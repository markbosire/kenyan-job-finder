"""Reusable stealth browser layer for bot-challenged job sites.

Two optional engines are supported, and both are imported lazily so the rest
of the project keeps working when neither is installed:

* ``nodriver``  - drives a real system Chrome/Chromium over CDP with a
  realistic, automation-free profile (default engine).
* ``camoufox``  - Firefox-based anti-fingerprinting browser (installed via
  ``pip install camoufox`` + ``camoufox fetch``).  Note that recent releases
  emit a ``FutureWarning`` and internally call the package ``camoucat``.

Every launch uses an isolated, temporary ``user-data-dir``/profile.  Existing
Chrome processes and the user's real profile are never touched.

When a headed browser is requested on Linux, the helper starts its own
private ``Xvfb`` virtual display.  The user's real ``$DISPLAY``/Wayland session
is never used; if no private Xvfb is available it falls back to headless, so
no windows ever pop up on the user's desktop.

This module performs *normal* browser stealth only.  It never solves or
bypasses CAPTCHAs/logins: when a challenge page is detected it reports it via
``FetchResult.blocked`` / ``block_reason`` and returns the HTML unchanged.

Example
-------
>>> from scrapers.stealth_base import fetch_html
>>> res = fetch_html("https://jobs.unicef.org/jobs/search?location=Kenya",
...                  wait_selector="a[href*='/job/']", engine="auto",
...                  headless=False, use_xvfb=True)
>>> res.blocked, res.status, len(res.html)
(False, 200, 219253)

The CLI is handy for manual experiments::

    .venv/bin/python -m scrapers.stealth_base URL \
        --engine auto --headless --wait-selector "div.job"
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

lgr = logging.getLogger(__name__)

# Serialises the temporary DISPLAY environment override across threads.
_ENV_LOCK = threading.RLock()

# Candidate Chrome/Chromium executables, in order of preference.  ``/opt``
# entries are the real binaries behind the Debian ``google-chrome`` wrapper.
CHROME_CANDIDATES = (
    "/opt/google/chrome/chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
)

ENGINES = ("nodriver", "camoufox")


class EngineUnavailable(RuntimeError):
    """Raised when a requested browser engine cannot be launched."""


class FetchError(RuntimeError):
    """Raised when all attempted engines failed to produce a page."""


@dataclass
class FetchResult:
    """Result of a single page fetch."""

    url: str = ""
    html: str = ""
    status: Optional[int] = None
    title: str = ""
    engine: str = ""
    mode: str = ""              # "headless" | "xvfb" | "display"
    elapsed: float = 0.0
    blocked: bool = False
    block_reason: str = ""
    wait_selector: Optional[str] = None
    selector_found: bool = False
    user_data_dir: str = ""
    final_url: str = ""
    error: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    # Dict-style access keeps callers that expect a mapping happy.
    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Environment discovery helpers
# ---------------------------------------------------------------------------

def find_chrome_executable() -> Optional[str]:
    """Return the first usable Chrome/Chromium binary path, or ``None``."""
    env = (
        os.environ.get("STEALTH_CHROME_PATH")
        or os.environ.get("CHROME_PATH")
    )
    candidates: List[str] = []
    if env:
        candidates.append(env)
    candidates.extend(CHROME_CANDIDATES)
    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    seen = set()
    for path in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def find_xvfb() -> Optional[str]:
    """Return path to an Xvfb binary, or ``None``."""
    found = shutil.which("Xvfb")
    if found:
        return found
    for path in ("/usr/bin/Xvfb", "/usr/local/bin/Xvfb"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def find_camoufox_executable() -> Optional[str]:
    """Locate a downloaded camoufox/camoucat browser binary without network I/O.

    We deliberately avoid ``camoufox.pkgman.camoufox_path()`` here: if the
    installed Python package considers the cached build outdated it silently
    starts a ~1.3 GB download (and can block for minutes).
    """
    env = (
        os.environ.get("STEALTH_CAMOUFOX_PATH")
        or os.environ.get("CAMOUCAT_EXECUTABLE_PATH")
        or os.environ.get("CAMOUFOX_EXECUTABLE_PATH")
    )
    if env and os.path.isfile(env) and os.access(env, os.X_OK):
        return env
    candidates: List[Path] = []
    for root in (
        Path(os.environ.get("CAMOUFOX_CACHE_DIR", "")) if os.environ.get("CAMOUFOX_CACHE_DIR") else None,
        Path.home() / ".cache" / "camoufox",
        Path.home() / ".cache" / "camoucat",
    ):
        if root is None or not root.exists():
            continue
        # Prefer the active version recorded by the CLI, if present.
        try:
            import json
            cfg = json.loads((root / "config.json").read_text())
            active = cfg.get("active_version")
            if active:
                for name in ("camoufox-bin", "camoufox"):
                    p = root / active / name
                    if p.is_file() and os.access(p, os.X_OK):
                        candidates.append(p)
        except Exception:
            pass
        for pattern in ("browsers/*/*/camoufox-bin", "browsers/*/*/camoufox"):
            try:
                candidates.extend(sorted(root.glob(pattern), reverse=True))
            except Exception:
                pass
    seen = set()
    for p in candidates:
        s = str(p)
        if s in seen:
            continue
        seen.add(s)
        if p.is_file() and os.access(p, os.X_OK):
            return s
    return None


def engine_available(engine: str) -> bool:
    """Cheap availability check (import + browser binary present)."""
    if engine == "nodriver":
        try:
            import nodriver  # noqa: F401
        except Exception:
            return False
        return find_chrome_executable() is not None
    if engine == "camoufox":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                import camoufox  # noqa: F401
        except Exception:
            return False
        return find_camoufox_executable() is not None
    return False


def _pick_free_display(start: int = 90, end: int = 250) -> Optional[int]:
    for n in range(start, end):
        if os.path.exists(f"/tmp/.X{n}-lock") or os.path.exists(f"/tmp/.X11-unix/X{n}"):
            continue
        return n
    return None


class _XvfbDisplay:
    """Private Xvfb instance with an isolated display number."""

    def __init__(self, width: int = 1440, height: int = 900, depth: int = 24):
        self.width = width
        self.height = height
        self.depth = depth
        self.display: Optional[str] = None
        self.proc: Optional[subprocess.Popen] = None
        self._log = None

    def start(self) -> str:
        xvfb = find_xvfb()
        if not xvfb:
            raise EngineUnavailable("Xvfb binary not found")
        num = _pick_free_display()
        if num is None:
            raise EngineUnavailable("No free X display number for Xvfb")
        display = f":{num}"
        self._log = tempfile.NamedTemporaryFile(
            prefix="stealth_xvfb_", suffix=".log", delete=False
        )
        proc = subprocess.Popen(
            [xvfb, display, "-screen", "0", f"{self.width}x{self.height}x{self.depth}",
             "-nolisten", "tcp", "-ac"],
            stdout=self._log, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.proc = proc
        self.display = display
        # Wait for the X socket to appear (normally < 0.5 s).
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise EngineUnavailable(
                    f"Xvfb {display} exited early (rc={proc.returncode}); "
                    f"see {self._log.name if self._log else 'log'}"
                )
            if os.path.exists(f"/tmp/.X11-unix/X{num}"):
                return display
            time.sleep(0.05)
        self.stop()
        raise EngineUnavailable(f"Xvfb {display} did not become ready in time")

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
        log, self._log = self._log, None
        if log is not None:
            try:
                log.close()
            except Exception:
                pass
            try:
                os.unlink(log.name)
            except Exception:
                pass


@contextmanager
def virtual_display(width: int = 1440, height: int = 900):
    """Start a private Xvfb and temporarily export ``DISPLAY``.

    Yields the display string (e.g. ``":93"``).  The environment is restored
    and the Xvfb process is terminated on exit.
    """
    xvfb = _XvfbDisplay(width=width, height=height)
    with _ENV_LOCK:
        old_display = os.environ.get("DISPLAY")
        display = xvfb.start()
        os.environ["DISPLAY"] = display
        try:
            yield display
        finally:
            if old_display is None:
                os.environ.pop("DISPLAY", None)
            else:
                os.environ["DISPLAY"] = old_display
            xvfb.stop()


def _rmtree_retry(path: str, attempts: int = 5) -> bool:
    for i in range(attempts):
        if not path or not os.path.exists(path):
            return True
        try:
            shutil.rmtree(path, ignore_errors=False)
            return True
        except Exception:
            time.sleep(0.2 * (i + 1))
    shutil.rmtree(path, ignore_errors=True)
    return not os.path.exists(path)


# ---------------------------------------------------------------------------
# Blocker detection (report only, never bypass)
# ---------------------------------------------------------------------------

_BLOCK_URL_PATTERNS = (
    (re.compile(r"/sorry/", re.I), "google_sorry_captcha"),
    (re.compile(r"google\.[a-z.]+/sorry", re.I), "google_sorry_captcha"),
)

_BLOCK_TITLE_PATTERNS = (
    (re.compile(r"just a moment", re.I), "cloudflare_challenge"),
    (re.compile(r"attention required", re.I), "cloudflare_challenge"),
    (re.compile(r"access denied", re.I), "access_denied"),
    (re.compile(r"verify you are human", re.I), "bot_challenge"),
    (re.compile(r"security check", re.I), "bot_challenge"),
    (re.compile(r"are you a robot", re.I), "bot_challenge"),
    (re.compile(r"^\s*error\s*$", re.I), "error_page"),
)

_BLOCK_BODY_PATTERNS = (
    (r"our systems have detected unusual traffic", "google_sorry_captcha"),
    (r"unusual traffic from your computer network", "google_sorry_captcha"),
    (r"verify you are human|confirm you are human", "bot_challenge"),
    (r"checking your browser before accessing", "cloudflare_challenge"),
    (r"incapsula incident|request unsuccessful\. incapsula", "imperva_incapsula"),
    (r"enable javascript and cookies to continue", "js_challenge"),
    (r"access to this page has been denied", "bot_challenge"),
    (r"you have been blocked|request blocked", "bot_challenge"),
)
_BLOCK_BODY_RE = [(re.compile(p, re.I), name) for p, name in _BLOCK_BODY_PATTERNS]

# Script/widget markers.  These often remain on *legitimate* pages after a
# WAF challenge has been passed (e.g. UNICEF keeps challenge.js in the final
# HTML), so they only count when the page has little visible content.
_WAF_SCRIPT_RE = re.compile(
    r"aws-waf-token|awswaf|challenge\.js|awsWafCookieDomainList|captcha-integration",
    re.I,
)
_CF_SCRIPT_RE = re.compile(r"cf-chl-|challenge-platform|__cf_chl", re.I)
_CAPTCHA_WIDGET_RE = re.compile(r"g-recaptcha|h-captcha|cf-turnstile", re.I)
_TAG_RE = re.compile(r"<(script|style|noscript)\b[^>]*>.*?</\1>", re.I | re.S)
_ANY_TAG_RE = re.compile(r"<[^>]+>")


def _visible_text_len(html: str) -> int:
    text = _TAG_RE.sub(" ", html or "")
    text = _ANY_TAG_RE.sub(" ", text)
    return len(" ".join(text.split()))


def detect_blocker(html: str, url: str = "", title: str = "",
                   status: Optional[int] = None) -> str:
    """Return a short blocker reason, or ``""`` when the page looks normal."""
    html = html or ""
    for pattern, name in _BLOCK_URL_PATTERNS:
        if url and pattern.search(url):
            return name
    for pattern, name in _BLOCK_TITLE_PATTERNS:
        if title and pattern.search(title):
            # A bare "Error" title is only meaningful when the body is tiny.
            if name == "error_page" and len(html) > 5000:
                continue
            return name
    sample = html[:400_000]
    visible_len = _visible_text_len(sample)
    for pattern, name in _BLOCK_BODY_RE:
        if pattern.search(sample):
            return name
    if visible_len < 1500:
        if _WAF_SCRIPT_RE.search(sample):
            return "aws_waf_challenge"
        if _CF_SCRIPT_RE.search(sample):
            return "cloudflare_challenge"
        if _CAPTCHA_WIDGET_RE.search(sample):
            return "captcha_widget"
    if status == 202 and visible_len < 500:
        return "http_202_challenge"
    return ""


# ---------------------------------------------------------------------------
# Engine: nodriver (real Chrome/Chromium over CDP)
# ---------------------------------------------------------------------------

def _nodriver_extra_args() -> List[str]:
    return [
        "--window-size=1440,900",
        "--lang=en-US,en",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-dev-shm-usage",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
    ]


def _js_unwrap(val: Any) -> Any:
    """Unwrap nodriver's RemoteObject fallback (returned for falsy values)."""
    if val is None:
        return None
    if hasattr(val, "value") and hasattr(val, "type_"):
        return val.value
    if isinstance(val, (tuple, list)) and val and hasattr(val[0], "value"):
        return val[0].value
    return val


async def _nodriver_run(url: str, wait_selector: Optional[str], timeout: float,
                        headless: bool, user_data_dir: str,
                        executable: Optional[str], status_timeout: float = 5.0,
                        scroll: bool = False) -> Dict[str, Any]:
    import nodriver
    from nodriver.core.config import Config

    cfg = Config(
        user_data_dir=user_data_dir,
        headless=headless,
        browser_executable_path=executable,
        sandbox=False,
        lang="en-US",
        browser_args=_nodriver_extra_args(),
    )
    browser = None
    pid = None
    result: Dict[str, Any] = {}
    try:
        browser = await nodriver.start(cfg)
        try:
            pid = browser._process.pid if browser._process is not None else None
        except Exception:
            pid = None
        deadline = time.monotonic() + timeout
        tab = await asyncio.wait_for(browser.get(url), timeout=timeout)
        result["tab"] = tab

        # Best-effort status code from the Navigation Timing entry.
        try:
            status = await asyncio.wait_for(
                tab.evaluate(
                    "(() => { const n = performance.getEntriesByType('navigation')[0];"
                    " return n && typeof n.responseStatus === 'number' ? n.responseStatus : 0; })()",
                    return_by_value=True,
                ),
                timeout=status_timeout,
            )
            status = _js_unwrap(status)
            result["status"] = int(status) if isinstance(status, (int, float)) and status else None
        except Exception:
            result["status"] = None

        found = False
        if wait_selector:
            remaining = max(0.5, deadline - time.monotonic())
            is_xpath = wait_selector.lstrip().startswith(("/", "(", "./"))
            if is_xpath:
                js = ("(() => { const r = document.evaluate(%r, document, null,"
                      " XPathResult.FIRST_ORDERED_NODE_TYPE, null);"
                      " return !!(r && r.singleNodeValue); })()" % wait_selector)
            else:
                js = ("(() => { try { return !!document.querySelector(%r); }"
                      " catch (e) { return false; } })()" % wait_selector)
            while time.monotonic() < deadline:
                try:
                    val = await asyncio.wait_for(
                        tab.evaluate(js, return_by_value=True), timeout=3
                    )
                    if _js_unwrap(val) is True:
                        found = True
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.4)
        result["selector_found"] = found

        if scroll:
            # Scroll to the bottom in steps so lazy-loaded lists render.
            try:
                for _ in range(8):
                    await asyncio.wait_for(
                        tab.evaluate(
                            "window.scrollBy(0, Math.max(600, window.innerHeight * 0.9));"
                            " return document.body ? document.body.scrollHeight : 0;",
                            return_by_value=True,
                        ),
                        timeout=4,
                    )
                    await asyncio.sleep(0.35)
                await asyncio.wait_for(
                    tab.evaluate("window.scrollTo(0, 0);"), timeout=3
                )
            except Exception:
                pass

        try:
            html = await asyncio.wait_for(tab.get_content(), timeout=10)
        except Exception:
            html = ""
        # get_content() may serialise to a JSON string; evaluate fallback.
        if not html or "<html" not in html[:1000].lower():
            try:
                alt = await asyncio.wait_for(
                    tab.evaluate("document.documentElement ? document.documentElement.outerHTML : ''",
                                 return_by_value=True),
                    timeout=10,
                )
                alt = _js_unwrap(alt)
                if isinstance(alt, str) and len(alt) > len(html or ""):
                    html = alt
            except Exception:
                pass
        try:
            title = await asyncio.wait_for(
                tab.evaluate("document.title", return_by_value=True), timeout=5
            )
            title = _js_unwrap(title)
        except Exception:
            title = ""
        try:
            final_url = await asyncio.wait_for(
                tab.evaluate("location.href", return_by_value=True), timeout=5
            )
            final_url = _js_unwrap(final_url)
        except Exception:
            final_url = url
        result.update(html=html or "", title=str(title or ""),
                      final_url=str(final_url or url))
        return result
    finally:
        if browser is not None:
            try:
                browser.stop()
            except Exception:
                pass
            # Give nodriver's scheduled aclose() a moment, then make sure our
            # own spawned process is really gone.
            for _ in range(20):
                if pid is None:
                    break
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                except PermissionError:
                    break
                await asyncio.sleep(0.1)
            if pid is not None:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            try:
                await asyncio.sleep(0.1)
            except Exception:
                pass


def _nodriver_fetch(url: str, wait_selector: Optional[str], timeout: float,
                    headless: bool, executable: Optional[str],
                    scroll: bool = False) -> Dict[str, Any]:
    if not executable:
        raise EngineUnavailable(
            "nodriver: no Chrome/Chromium executable found "
            "(install google-chrome/chromium or set STEALTH_CHROME_PATH)"
        )
    try:
        import nodriver  # noqa: F401
        from nodriver.core.config import Config  # noqa: F401
    except Exception as exc:
        raise EngineUnavailable(
            f"nodriver is not installed ({exc}); run `.venv/bin/pip install nodriver`"
        ) from exc

    profile_dir = tempfile.mkdtemp(prefix="stealth_nodriver_")
    try:
        return asyncio.run(
            _nodriver_run(
                url, wait_selector, timeout, headless, profile_dir,
                executable, scroll=scroll,
            )
        )
    except EngineUnavailable:
        raise
    except Exception as exc:
        raise FetchError(f"nodriver failed: {type(exc).__name__}: {exc}") from exc
    finally:
        _rmtree_retry(profile_dir)


# ---------------------------------------------------------------------------
# Engine: camoufox (Firefox based)
# ---------------------------------------------------------------------------

def _camoufox_fetch(url: str, wait_selector: Optional[str], timeout: float,
                    headless: bool, scroll: bool = False) -> Dict[str, Any]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            from camoufox.sync_api import Camoufox
        except Exception as exc:
            raise EngineUnavailable(
                f"camoufox is not installed ({exc}); run `.venv/bin/pip install camoufox`"
            ) from exc
        exe = find_camoufox_executable()
        if not exe:
            raise EngineUnavailable(
                "camoufox browser binary not found in ~/.cache/camoufox; run "
                "`.venv/bin/camoufox fetch` or set STEALTH_CAMOUFOX_PATH"
            )

        deadline = time.monotonic() + timeout
        try:
            launch_kwargs: Dict[str, Any] = {"headless": headless, "executable_path": exe}
            with Camoufox(**launch_kwargs) as browser:
                page = browser.new_page()
                resp = page.goto(url, wait_until="domcontentloaded",
                                 timeout=max(1.0, timeout) * 1000)
                status = resp.status if resp is not None else None
                found = False
                if wait_selector:
                    remaining_ms = max(500, int((deadline - time.monotonic()) * 1000))
                    try:
                        page.wait_for_selector(wait_selector, state="attached",
                                               timeout=remaining_ms)
                        found = True
                    except Exception:
                        found = False
                if scroll:
                    try:
                        for _ in range(8):
                            page.evaluate(
                                "window.scrollBy(0, Math.max(600, window.innerHeight * 0.9))"
                            )
                            page.wait_for_timeout(350)
                        page.evaluate("window.scrollTo(0, 0)")
                    except Exception:
                        pass
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                try:
                    page.wait_for_timeout(1500)
                except Exception:
                    pass
                html = page.content()
                title = page.title()
                final_url = page.url
                try:
                    page.close()
                except Exception:
                    pass
                return {
                    "html": html or "",
                    "title": title or "",
                    "status": status,
                    "final_url": final_url or url,
                    "selector_found": found,
                }
        except EngineUnavailable:
            raise
        except Exception as exc:
            raise FetchError(f"camoufox failed: {type(exc).__name__}: {exc}") from exc


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _resolve_engines(engine: str) -> List[str]:
    engine = (engine or "auto").lower()
    if engine == "auto":
        return ["nodriver", "camoufox"]
    if engine not in ENGINES:
        raise ValueError(f"Unknown engine {engine!r}; expected one of 'auto', {ENGINES}")
    return [engine]


def fetch_html(
    url: str,
    wait_selector: Optional[str] = None,
    timeout: float = 45,
    use_xvfb: bool = True,
    engine: str = "auto",
    headless: bool = True,
    scroll: bool = False,
    engines: Optional[List[str]] = None,
) -> FetchResult:
    """Fetch *url* with a stealth browser and return a :class:`FetchResult`.

    Parameters
    ----------
    url : page to open.
    wait_selector : optional CSS (or XPath) selector to wait for, best effort.
    timeout : seconds for navigation (+ selector wait).
    use_xvfb : when headed on Linux, run under a private Xvfb display.  The
        user's real ``$DISPLAY``/Wayland session is never used; if no private
        Xvfb is available the launch falls back to headless.
    engine : ``'nodriver'`` (Chrome), ``'camoufox'`` (Firefox) or ``'auto'``
        (try nodriver first, then camoufox).
    headless : run the browser headless (no Xvfb).
    scroll : scroll the page to trigger lazy-loaded lists before reading HTML.

    Raises
    ------
    FetchError : every attempted engine failed (message contains each cause).
    """
    order = [e.lower() for e in engines] if engines else _resolve_engines(engine)
    started = time.monotonic()

    # Decide display mode.
    mode = "headless"
    xvfb_ctx = None
    display_note = ""
    if not headless:
        if sys.platform.startswith("linux") and use_xvfb and find_xvfb():
            mode = "xvfb"
        else:
            # Never attach to the user's real display; use private Xvfb or headless.
            mode = "headless"
            display_note = "no private Xvfb available; fell back to headless"
    run_headless = mode == "headless"

    errors: List[str] = []

    def _run(eng: str) -> Dict[str, Any]:
        if eng == "nodriver":
            exe = find_chrome_executable()
            return _nodriver_fetch(url, wait_selector, timeout, run_headless,
                                   exe, scroll=scroll)
        if eng == "camoufox":
            return _camoufox_fetch(url, wait_selector, timeout, run_headless,
                                   scroll=scroll)
        raise ValueError(eng)

    def _attempt_all() -> Optional[FetchResult]:
        for idx, eng in enumerate(order):
            try:
                data = _run(eng)
            except Exception as exc:
                errors.append(f"{eng}: {exc}")
                lgr.warning("stealth engine %s failed for %s: %s", eng, url, exc)
                # Try the alternative engine too: it may succeed where the
                # other fails (or simply be the only one installed).
                if idx + 1 < len(order):
                    continue
                break
            html = data.get("html", "") or ""
            title = data.get("title", "") or ""
            final_url = data.get("final_url", "") or url
            status = data.get("status")
            reason = detect_blocker(html, final_url, title, status)
            return FetchResult(
                url=url,
                html=html,
                status=status,
                title=title,
                engine=eng,
                mode=mode,
                elapsed=time.monotonic() - started,
                blocked=bool(reason),
                block_reason=reason,
                wait_selector=wait_selector,
                selector_found=bool(data.get("selector_found")),
                final_url=final_url,
                error=display_note,
            )
        return None

    result: Optional[FetchResult] = None
    if mode == "xvfb":
        try:
            with virtual_display():
                result = _attempt_all()
        except EngineUnavailable as exc:
            # Xvfb could not start: fall back to headless rather than fail.
            errors.append(f"xvfb: {exc}")
            lgr.warning("Xvfb unavailable (%s); falling back to headless", exc)
            mode = "headless"
            run_headless = True
            display_note = f"Xvfb failed ({exc}); fell back to headless"
            result = None
    else:
        result = _attempt_all()
    if result is not None:
        return result

    raise FetchError(
        f"All stealth engines failed for {url} (mode={mode}): " + " | ".join(errors)
    )


class _nullcontext:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


# ---------------------------------------------------------------------------
# Convenience helpers
# ---------------------------------------------------------------------------

def build_google_jobs_url(query: str, hl: str = "en", gl: str = "ke") -> str:
    """Build a Google Jobs search URL for *query* (e.g. ``software developer in the last week``)."""
    from urllib.parse import quote_plus

    return (
        f"https://www.google.com/search?q={quote_plus(query)}"
        f"&ibp=htl;jobs&hl={hl}&gl={gl}"
    )


def fetch_google_jobs(query: str, wait_selector: str = "div[jscontroller='b11o3b'], div.job_seen_beacon, li.iFjolb",
                      timeout: float = 45, use_xvfb: bool = True,
                      engine: str = "auto", headless: bool = True) -> FetchResult:
    """Convenience wrapper GoogleJobs (or a caller) can use for one query.

    Does not attempt to solve CAPTCHAs; inspect ``result.blocked`` /
    ``result.block_reason`` (``google_sorry_captcha`` for /sorry/).
    """
    url = build_google_jobs_url(query)
    return fetch_html(url, wait_selector=wait_selector, timeout=timeout,
                      use_xvfb=use_xvfb, engine=engine, headless=headless,
                      scroll=True)


class StealthSession:
    """Reuse a single stealth browser/profile for several page fetches.

    Reusing one profile means a site's WAF challenge is solved (by the site's
    own JavaScript) only once, and the clearance cookie is kept for later
    pages.  Use as a context manager::

        with StealthSession(engine="auto", headless=False, use_xvfb=True) as s:
            r1 = s.fetch(listing_url, wait_selector="a[id^='link_job_title_']")
            r2 = s.fetch(job_url, wait_selector='script[type="application/ld+json"]')

    The browser, its temporary profile and any private Xvfb are always cleaned
    up on exit.  ``fetch`` returns the same :class:`FetchResult` as
    :func:`fetch_html`; navigation errors raise :class:`FetchError`.
    """

    def __init__(self, engine: str = "auto", headless: bool = True,
                 use_xvfb: bool = True, timeout: float = 45):
        self.requested_engine = engine
        self.headless = headless
        self.use_xvfb = use_xvfb
        self.timeout = timeout
        self.mode = "headless"
        self.engine = ""
        self._errors: List[str] = []
        self._display_cm = None
        self._profile_dir: Optional[str] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._browser = None
        self._browser_pid: Optional[int] = None
        self._cf_cm = None
        self._cf_browser = None

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self) -> "StealthSession":
        order = _resolve_engines(self.requested_engine)
        if self.headless:
            self.mode = "headless"
        elif sys.platform.startswith("linux") and self.use_xvfb and find_xvfb():
            self.mode = "xvfb"
        else:
            # Never attach to the user's real display; private Xvfb or headless only.
            self.mode = "headless"
        if self.mode == "xvfb":
            cm = virtual_display()
            try:
                cm.__enter__()
                self._display_cm = cm
            except EngineUnavailable as exc:
                self._errors.append(f"xvfb: {exc}")
                lgr.warning("Xvfb unavailable (%s); falling back to headless", exc)
                self.mode = "headless"
        run_headless = self.mode == "headless"
        for eng in order:
            try:
                if eng == "nodriver":
                    self._start_nodriver(run_headless)
                elif eng == "camoufox":
                    self._start_camoufox(run_headless)
                else:
                    raise ValueError(eng)
                self.engine = eng
                return self
            except Exception as exc:
                self._errors.append(f"{eng}: {exc}")
                lgr.warning("stealth session engine %s failed: %s", eng, exc)
                self._teardown_engine()
        self._close_display()
        raise FetchError("Could not start stealth session: " + " | ".join(self._errors))

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def close(self) -> None:
        try:
            self._teardown_engine()
        finally:
            self._close_display()

    def _close_display(self) -> None:
        cm, self._display_cm = self._display_cm, None
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                pass

    def _teardown_engine(self) -> None:
        if self._browser is not None or self._loop is not None or self._thread is not None:
            browser, self._browser = self._browser, None
            pid, self._browser_pid = self._browser_pid, None
            loop, self._loop = self._loop, None
            thread, self._thread = self._thread, None
            if browser is not None and loop is not None and loop.is_running():
                async def _stop():
                    try:
                        browser.stop()
                    except Exception:
                        pass
                    await asyncio.sleep(0.2)
                try:
                    asyncio.run_coroutine_threadsafe(_stop(), loop).result(timeout=5)
                except Exception:
                    pass
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except Exception:
                    pass
            if thread is not None and thread.is_alive():
                thread.join(timeout=3)
            if loop is not None and not loop.is_running():
                try:
                    loop.close()
                except Exception:
                    pass
            if pid:
                for _ in range(15):
                    try:
                        os.kill(pid, 0)
                    except (ProcessLookupError, PermissionError):
                        break
                    time.sleep(0.1)
                else:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except Exception:
                        pass
        if self._cf_cm is not None or self._cf_browser is not None:
            cm, self._cf_cm = self._cf_cm, None
            self._cf_browser = None
            if cm is not None:
                try:
                    cm.__exit__(None, None, None)
                except Exception:
                    pass
        if self._profile_dir:
            _rmtree_retry(self._profile_dir)
            self._profile_dir = None

    # -- nodriver backend (browser lives on a private asyncio loop thread) --
    def _start_nodriver(self, headless: bool) -> None:
        exe = find_chrome_executable()
        if not exe:
            raise EngineUnavailable(
                "nodriver: no Chrome/Chromium executable found "
                "(install google-chrome/chromium or set STEALTH_CHROME_PATH)"
            )
        try:
            import nodriver
            from nodriver.core.config import Config
        except Exception as exc:
            raise EngineUnavailable(
                f"nodriver is not installed ({exc}); run `.venv/bin/pip install nodriver`"
            ) from exc
        profile_dir = tempfile.mkdtemp(prefix="stealth_session_")
        cfg = Config(
            user_data_dir=profile_dir,
            headless=headless,
            browser_executable_path=exe,
            sandbox=False,
            lang="en-US",
            browser_args=_nodriver_extra_args(),
        )
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _runner():
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=_runner, name="stealth-nodriver", daemon=True)
        thread.start()
        ready.wait(5)
        self._loop = loop
        self._thread = thread
        self._profile_dir = profile_dir
        try:
            browser = self._submit(nodriver.start(cfg), timeout=45)
        except Exception as exc:
            self._teardown_engine()
            raise FetchError(f"nodriver failed: {type(exc).__name__}: {exc}") from exc
        self._browser = browser
        try:
            self._browser_pid = browser._process.pid if browser._process is not None else None
        except Exception:
            self._browser_pid = None

    def _submit(self, coro, timeout: Optional[float] = None):
        if self._loop is None:
            coro.close()
            raise FetchError("stealth session is not running")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout if timeout is not None else self.timeout * 2 + 30)

    async def _nd_session_page(self, url: str, wait_selector: Optional[str],
                              timeout: float, scroll: bool) -> Dict[str, Any]:
        tab = await asyncio.wait_for(self._browser.get(url), timeout=timeout + 5)
        try:
            raw = await asyncio.wait_for(
                tab.evaluate(
                    "(() => { const n = performance.getEntriesByType('navigation')[0];"
                    " return n && typeof n.responseStatus === 'number' ? n.responseStatus : 0; })()",
                    return_by_value=True,
                ),
                timeout=5,
            )
            status = _js_unwrap(raw)
        except Exception:
            status = None
        found = False
        if wait_selector:
            is_xpath = wait_selector.lstrip().startswith(("/", "(", "./"))
            if is_xpath:
                js = ("(() => { const r = document.evaluate(%r, document, null,"
                      " XPathResult.FIRST_ORDERED_NODE_TYPE, null);"
                      " return !!(r && r.singleNodeValue); })()" % wait_selector)
            else:
                js = ("(() => { try { return !!document.querySelector(%r); }"
                      " catch (e) { return false; } })()" % wait_selector)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    val = await asyncio.wait_for(
                        tab.evaluate(js, return_by_value=True), timeout=3
                    )
                    if _js_unwrap(val) is True:
                        found = True
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.4)
        if scroll:
            try:
                for _ in range(8):
                    await asyncio.wait_for(
                        tab.evaluate(
                            "window.scrollBy(0, Math.max(600, window.innerHeight * 0.9));",
                        ),
                        timeout=4,
                    )
                    await asyncio.sleep(0.35)
                await asyncio.wait_for(tab.evaluate("window.scrollTo(0, 0);"), timeout=3)
            except Exception:
                pass
        try:
            html = await asyncio.wait_for(tab.get_content(), timeout=15)
        except Exception:
            html = ""
        if not html or "<html" not in html[:1000].lower():
            try:
                alt = _js_unwrap(await asyncio.wait_for(
                    tab.evaluate("document.documentElement ? document.documentElement.outerHTML : ''",
                                 return_by_value=True),
                    timeout=10,
                ))
                if isinstance(alt, str) and len(alt) > len(html or ""):
                    html = alt
            except Exception:
                pass
        try:
            title = _js_unwrap(await asyncio.wait_for(
                tab.evaluate("document.title", return_by_value=True), timeout=5
            ))
        except Exception:
            title = ""
        try:
            final_url = _js_unwrap(await asyncio.wait_for(
                tab.evaluate("location.href", return_by_value=True), timeout=5
            ))
        except Exception:
            final_url = url
        return {
            "html": html or "",
            "title": str(title or ""),
            "status": int(status) if isinstance(status, (int, float)) and status else None,
            "final_url": str(final_url or url),
            "selector_found": found,
        }

    # -- camoufox backend --------------------------------------------------
    def _start_camoufox(self, headless: bool) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                from camoufox.sync_api import Camoufox
            except Exception as exc:
                raise EngineUnavailable(
                    f"camoufox is not installed ({exc}); run `.venv/bin/pip install camoufox`"
                ) from exc
        exe = find_camoufox_executable()
        if not exe:
            raise EngineUnavailable(
                "camoufox browser binary not found in ~/.cache/camoufox; run "
                "`.venv/bin/camoufox fetch` or set STEALTH_CAMOUFOX_PATH"
            )
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                cm = Camoufox(headless=headless, executable_path=exe)
                browser = cm.__enter__()
        except Exception as exc:
            raise FetchError(f"camoufox failed: {type(exc).__name__}: {exc}") from exc
        self._cf_cm = cm
        self._cf_browser = browser

    def _cf_session_page(self, url: str, wait_selector: Optional[str],
                         timeout: float, scroll: bool) -> Dict[str, Any]:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            deadline = time.monotonic() + timeout
            page = self._cf_browser.new_page()
            try:
                try:
                    resp = page.goto(url, wait_until="domcontentloaded",
                                     timeout=max(1.0, timeout) * 1000)
                    status = resp.status if resp is not None else None
                except Exception as exc:
                    raise FetchError(f"camoufox navigation failed: {exc}") from exc
                found = False
                if wait_selector:
                    remaining_ms = max(400, int((deadline - time.monotonic()) * 1000))
                    try:
                        page.wait_for_selector(wait_selector, state="attached",
                                               timeout=remaining_ms)
                        found = True
                    except Exception:
                        found = False
                if scroll:
                    try:
                        for _ in range(8):
                            page.evaluate(
                                "window.scrollBy(0, Math.max(600, window.innerHeight * 0.9))"
                            )
                            page.wait_for_timeout(350)
                        page.evaluate("window.scrollTo(0, 0)")
                    except Exception:
                        pass
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                html = page.content()
                title = page.title()
                final_url = page.url
                return {
                    "html": html or "",
                    "title": title or "",
                    "status": status,
                    "final_url": final_url or url,
                    "selector_found": found,
                }
            finally:
                try:
                    page.close()
                except Exception:
                    pass

    # -- public fetch ------------------------------------------------------
    def fetch(self, url: str, wait_selector: Optional[str] = None,
              timeout: Optional[float] = None, scroll: bool = False) -> FetchResult:
        if not self.engine:
            raise FetchError("stealth session is not started")
        timeout = self.timeout if timeout is None else timeout
        started = time.monotonic()
        if self.engine == "nodriver":
            try:
                data = self._submit(
                    self._nd_session_page(url, wait_selector, timeout, scroll),
                    timeout=timeout * 2 + 25,
                )
            except FetchError:
                raise
            except Exception as exc:
                raise FetchError(f"nodriver failed: {type(exc).__name__}: {exc}") from exc
        else:
            data = self._cf_session_page(url, wait_selector, timeout, scroll)
        html = data.get("html", "") or ""
        title = data.get("title", "") or ""
        final_url = data.get("final_url", "") or url
        status = data.get("status")
        reason = detect_blocker(html, final_url, title, status)
        return FetchResult(
            url=url,
            html=html,
            status=status,
            title=title,
            engine=self.engine,
            mode=self.mode,
            elapsed=time.monotonic() - started,
            blocked=bool(reason),
            block_reason=reason,
            wait_selector=wait_selector,
            selector_found=bool(data.get("selector_found")),
            final_url=final_url,
        )


def _cli(argv: Optional[List[str]] = None) -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Stealth browser fetch lab helper")
    ap.add_argument("url")
    ap.add_argument("--engine", default="auto", choices=["auto", *ENGINES])
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--no-xvfb", action="store_true")
    ap.add_argument("--wait-selector", default=None)
    ap.add_argument("--timeout", type=float, default=45)
    ap.add_argument("--scroll", action="store_true")
    ap.add_argument("--save-html", default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    res = fetch_html(args.url, wait_selector=args.wait_selector,
                     timeout=args.timeout, use_xvfb=not args.no_xvfb,
                     engine=args.engine, headless=args.headless, scroll=args.scroll)
    if args.save_html:
        Path(args.save_html).write_text(res.html, encoding="utf-8")
    summary = res.to_dict()
    summary["html_length"] = len(summary.pop("html"))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
