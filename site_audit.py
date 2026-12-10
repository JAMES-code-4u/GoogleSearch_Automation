from __future__ import annotations

import csv
import json
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, urljoin, quote_plus, parse_qs, unquote

# Ensure Playwright browser path is persistent and does NOT point to temporary _MEIPASS
if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
    exe_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    for name in ("ms-playwright", "browsers"):
        cand = exe_dir / name
        if cand.exists():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cand)
            break
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = os.path.join(local_app, "ms-playwright")

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError, Error as PlaywrightError

from proxy_manager import MODE_LOCAL, build_search_url, context_geo_kwargs, search_profile

BASE_URL = "https://corporateactions.in/"
ALLOWED_HOSTS = ["corporateactions.in", "www.corporateactions.in"]
ALLOWED_HOST = "corporateactions.in"
MAX_PAGE_SECONDS = 300
MAX_PROXY_ATTEMPTS = 10
# How many times a keyword's search restarts from Google page 1 (fresh browser,
# new IP) when the target is not found. The target is never opened directly.
MAX_SEARCH_ROUNDS = 3
# A found result is clicked this many times (results re-loaded in between)
# before the scan looks past it, so one flaky click never skips the target.
CLICK_TRIES_PER_RESULT = 2


def _clean_host(host: str) -> str:
    return (host or "").strip().lower().rstrip(".")


def normalize_target(raw_url: str | None = None) -> dict:
    """
    Normalize the user-supplied target URL/domain.

    STRICT: only the exact domain the user typed is a valid target, plus its
    "www." twin (example.com <-> www.example.com). Other TLDs, look-alike
    domains and other subdomains are never treated as the target.
    """
    raw = (raw_url or "").strip()
    if not raw:
        raw = BASE_URL
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    try:
        parsed = urlparse(raw)
        host = _clean_host(parsed.hostname or "")
    except Exception:
        host = ""
    if not host or "." not in host:
        raise ValueError(f"Invalid target website URL/domain: {raw_url!r}")

    scheme = parsed.scheme if parsed.scheme in ("http", "https") else "https"
    root = host[4:] if host.startswith("www.") else host
    token = root.split(".")[0]
    allowed = [root, "www." + root]
    port = f":{parsed.port}" if parsed.port else ""
    base_url = f"{scheme}://{host}{port}/"

    return {
        "url": raw,
        "base_url": base_url,
        "host": host,
        "root": root,
        "token": token,
        "allowed_hosts": allowed,
    }


class AuditStopped(Exception):
    """Raised inside a worker when the user pressed Stop."""


class ProxyBlocked(Exception):
    """Google/proxy returned Forbidden, an error page or an insecure connection - switch proxy."""


class TargetNotFound(Exception):
    """The target was not reached through Google this round - restart the search from scratch."""


# HTTP statuses on the Google page that mean "this proxy is burned"
BLOCK_STATUSES = {403, 407, 451, 500, 502, 503, 504}
BLOCK_TEXT_MARKERS = (
    "403. that\u2019s an error", "403. that's an error", "403 forbidden", "forbidden",
    "your client does not have permission", "access denied", "request blocked",
    "the requested url was rejected", "this site can\u2019t be reached", "this site can't be reached",
    "your connection is not private", "connection is not secure", "not secure",
    "err_", "proxy error", "bad gateway", "service unavailable", "gateway timeout",
)


def detect_google_block(page, response=None) -> str | None:
    """
    Returns a reason string if the current Google page is a Forbidden / error /
    insecure-connection page served via a bad proxy, otherwise None.
    """
    url = (page.url or "").lower()
    if url.startswith("chrome-error://"):
        return "browser error page (site can't be reached)"
    if response is not None:
        try:
            status = response.status
        except Exception:
            status = None
        if status in BLOCK_STATUSES:
            return f"HTTP {status} from Google/proxy"
    parsed = urlparse(url)
    if parsed.scheme == "http":
        return f"insecure (http://, 'Not secure') connection: {page.url}"
    if parsed.hostname and not re.search(r"(^|\.)google\.[a-z]{2,3}(\.[a-z]{2})?$", parsed.hostname):
        return f"proxy redirected to non-Google host: {parsed.hostname}"

    # Only inspect page text when there is no real results container,
    # so words like "forbidden" in normal search snippets don't trigger it.
    try:
        if page.locator("#search, #rso, #center_col").count() > 0:
            return None
    except Exception:
        pass
    if "/sorry/" in url:
        return None  # CAPTCHA page - handled separately
    try:
        title = (page.title() or "").lower()
    except Exception:
        title = ""
    try:
        body = page.locator("body").inner_text(timeout=1500)[:3000].lower()
    except Exception:
        body = ""
    for marker in BLOCK_TEXT_MARKERS:
        if marker in title or marker in body:
            return f"page shows '{marker}'"
    if not body.strip() and not title.strip():
        return "empty page (proxy returned nothing)"
    return None

# Different models of Pixel devices for multi-window emulation
PIXEL_MODELS = [
    "Pixel 7",
    "Pixel 8",
    "Pixel 7 Pro",
    "Pixel 8 Pro",
    "Pixel 6",
    "Pixel 6 Pro",
    "Pixel 5",
    "Pixel 4a (5G)",
    "Pixel 9",
    "Pixel 9 Pro",
]


def get_window_layout(worker_idx: int, total_workers: int = 5) -> tuple[int, int, int, int]:
    """
    Calculates distinct screen position (x, y) and dimensions (width, height)
    for each concurrent worker so minimum 5 windows are visible side-by-side or tiled.
    """
    win_w = 370
    win_h = 720
    col = worker_idx % 5
    row = worker_idx // 5
    x = col * 375
    y = row * 380
    return x, y, win_w, win_h


def is_allowed_site(url: str, allowed_hosts: list[str] | None = None) -> bool:
    """True only when the URL's host is EXACTLY one of the target hosts (no other subdomains/domains)."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = _clean_host(parsed.hostname or "")
        targets = [_clean_host(h) for h in (allowed_hosts or ALLOWED_HOSTS)]
        return bool(host) and host in targets
    except Exception:
        return False


def handle_captcha_if_present(
    page,
    say_fn,
    max_wait: int = 120,
    stop_event: threading.Event | None = None,
    headless: bool = False,
) -> bool:
    """
    Detects if Google presents a CAPTCHA / bot challenge, alerts the user,
    and pauses for human resolution when Chromium is visible. Headless runs
    cannot accept human input, so they skip the blocked proxy.
    """
    captcha_present = False
    try:
        url_lower = (page.url or "").lower()
        if "/sorry/" in url_lower:
            captcha_present = True
        elif page.locator("form#captcha-form, iframe[src*='recaptcha'], div.g-recaptcha, #recaptcha").count() > 0:
            captcha_present = True
        else:
            body_sample = page.locator("body").inner_text(timeout=800).lower()
            if "unusual traffic" in body_sample or "not a robot" in body_sample or "recaptcha" in body_sample:
                captcha_present = True
    except Exception:
        pass

    if captcha_present:
        say_fn("⚠️ [CAPTCHA / 'NOT A ROBOT' DETECTED] Google presented a human verification challenge!")
        if headless:
            say_fn("Unattended headless run cannot complete a CAPTCHA; skipping this proxy.")
            return False
        say_fn("👉 Please solve the puzzle / checkbox in the open Chromium window.")
        say_fn(f"The system is paused and waiting up to {max_wait}s for you to complete it...")
        try:
            page.bring_to_front()
        except Exception:
            pass

        # Wait (in short slices, so Stop works) until search results are restored
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise AuditStopped()
            try:
                page.wait_for_selector("#search, div#rso, div#search", timeout=1000)
                say_fn("✅ CAPTCHA solved by user! Resuming automated search and navigation...")
                page.wait_for_timeout(2000)
                return True
            except PlaywrightTimeoutError:
                continue
            except Exception:
                break
        say_fn("Timed out waiting for CAPTCHA resolution.")
        return False

    return True


_GOOGLE_HOST_RE = re.compile(r"(^|\.)google\.[a-z]{2,3}(\.[a-z]{2})?$")


def is_google_internal_host(host: str) -> bool:
    """google.com, google.co.in, google.de, consent.google.com, ..."""
    return bool(_GOOGLE_HOST_RE.search(_clean_host(host)))


# Google endpoints that bounce the browser to another website
_GOOGLE_REDIRECT_PATHS = ("/url", "/interstitial", "/imgres", "/local_url", "/link")
# Google ad-click endpoints: never followed (an ad click is never an organic visit)
_GOOGLE_AD_PATHS = ("/aclk", "/pagead/", "/adservice", "/sorry/aclk")
MAX_REDIRECT_HOPS = 10


class SiteGuard:
    """
    Keeps a browser context on Google + the exact target website, nothing else.

    Layer 1 - every top-level navigation (same tab, new tab, popup, window.open,
              JS/meta redirect) is checked BEFORE it loads; other websites are aborted.
    Layer 2 - Google redirect links (/url?q=...) are decoded and Google ad clicks
              (/aclk, /pagead) are refused.
    Layer 3 - before any page on the target site loads, its redirect chain is
              probed (through the same proxy, redirects not followed); if any hop
              leaves the target the navigation is aborted, so a server-side
              301/302 to another website never loads.
    Layer 4 - watchdog: any tab that still ends up on another website is flagged
              (ensure_on_target() brings it back) and stray tabs are closed.
    Service workers must be blocked on the context (service_workers="block"),
    otherwise their requests would bypass these checks.
    """

    def __init__(self, context, allowed_hosts: list[str], say_fn=None):
        self.context = context
        self.allowed = [_clean_host(h) for h in allowed_hosts]
        self.say = say_fn or (lambda _m: None)
        self.blocked: list[str] = []
        self.offsite_seen: list[str] = []
        context.route("**/*", self._handle)
        context.on("page", self._watch_page)
        for existing in list(context.pages):
            self._watch_page(existing)

    # ---------------------------------------------------------------- helpers
    def url_ok(self, url: str) -> bool:
        """Allowed top-level URL: exact target host or Google. Non-web URLs (about:, data:, chrome-error:) are inert."""
        parsed = urlparse(url or "")
        if parsed.scheme not in ("http", "https"):
            return True
        host = _clean_host(parsed.hostname or "")
        return host in self.allowed or is_google_internal_host(host)

    def is_target(self, url: str) -> bool:
        return is_allowed_site(url, self.allowed)

    def _block(self, route, url: str, why: str):
        """
        Cancel the navigation. A "204 No Content" answer makes the browser stay on the
        page it is already showing (no error page, no load of the other website).
        A popup/new tab that was only opened for the blocked site is closed.
        """
        host = _clean_host(urlparse(url).hostname or "") or url[:80]
        self.blocked.append(url)
        self.say(f"    🚫 Blocked {why}: {host}")
        try:
            route.fulfill(status=204, body="")
        except Exception:
            try:
                route.abort("blockedbyclient")
            except Exception:
                pass
        self.close_blank_popups()

    def close_blank_popups(self) -> None:
        """Close popups/new tabs that never got a page (their navigation was blocked)."""
        for pg in list(self.context.pages):
            try:
                if pg.opener() is not None and (pg.url or "about:blank") in ("about:blank", ""):
                    pg.close()
            except Exception:
                pass

    # ------------------------------------------------------------ route layer
    def _handle(self, route, request):
        try:
            is_nav = request.is_navigation_request()
        except Exception:
            is_nav = False
        try:
            main_nav = is_nav and request.frame.parent_frame is None
        except Exception:
            # A popup's first navigation is issued before its frame exists, so
            # request.frame raises: treat it as a top-level navigation.
            main_nav = is_nav
        if not main_nav:
            route.fallback()
            return

        url = request.url
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            route.fallback()
            return
        host = _clean_host(parsed.hostname or "")

        if is_google_internal_host(host):
            path = parsed.path or "/"
            if path.startswith(_GOOGLE_AD_PATHS):
                self._block(route, url, "Google ad click")
                return
            if path in _GOOGLE_REDIRECT_PATHS:
                dest = resolve_click_destination(url)
                if not dest or dest == url or not self.is_target(dest):
                    self._block(route, dest or url, "Google redirect to non-target website")
                    return
            route.fallback()
            return

        if host not in self.allowed:
            self._block(route, url, "navigation to non-target website")
            return

        # Target-site navigation: probe the redirect chain first (same proxy, same
        # cookies/headers, redirects NOT followed). If any hop leaves the target the
        # navigation is aborted. The page itself is still loaded by the real browser.
        if request.method == "GET":
            off = self._redirect_leaves_target(route, url)
            if off:
                self._block(route, off, f"redirect from {host} to non-target website")
                return
        route.fallback()

    def _redirect_leaves_target(self, route, url: str) -> str | None:
        """Walk the redirect chain without following it. Returns the off-site URL, or None."""
        hop_url = url
        for hop in range(MAX_REDIRECT_HOPS):
            try:
                if hop == 0:
                    resp = route.fetch(max_redirects=0, timeout=20000)
                else:
                    resp = route.fetch(url=hop_url, max_redirects=0, timeout=20000)
            except Exception:
                return None  # probe failed (proxy hiccup): browser loads it; watchdog still applies
            loc = resp.headers.get("location")
            try:
                resp.dispose()
            except Exception:
                pass
            if not (300 <= resp.status < 400 and loc):
                return None
            hop_url = urljoin(hop_url, loc)
            if not self.is_target(hop_url):
                return hop_url
        return None

    # --------------------------------------------------------- watchdog layer
    def _watch_page(self, pg):
        def on_nav(frame):
            try:
                if frame is not pg.main_frame:
                    return
                if not self.url_ok(frame.url):
                    self.offsite_seen.append(frame.url)
                    self.say(f"    🚫 Tab reached non-target website {frame.url} — it will be closed/returned")
            except Exception:
                pass
        pg.on("framenavigated", on_nav)

    def close_offsite_tabs(self, keep=None) -> None:
        self.close_blank_popups()
        for pg in list(self.context.pages):
            if pg is keep:
                continue
            if not self.url_ok(pg.url or ""):
                try:
                    pg.close()
                except Exception:
                    pass

    def ensure_on_target(self, page, fallback_url: str) -> bool:
        """Close stray tabs; if `page` is not on the target, send it back. Returns True if it had to correct."""
        self.close_offsite_tabs(keep=page)
        if self.is_target(page.url or ""):
            return False
        self.say(f"    ↩️ Not on the target ({page.url}) — returning to {fallback_url}")
        try:
            page.goto(fallback_url, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            pass
        return True


def install_navigation_guard(context, allowed_hosts: list[str], say_fn=None) -> SiteGuard:
    """Attach a SiteGuard to a browser context (see SiteGuard)."""
    return SiteGuard(context, allowed_hosts, say_fn)


# In-memory snapshot of the WHOLE window (nothing is written to disk).
# Finds the targeted website anywhere in the results using every signal Google uses:
#   only links whose real destination (href, Google /url?q= / url= / adurl= decoded)
#   is EXACTLY the target host. Keyword / brand-name text matches are never clicked.
# The chosen element is tagged data-ca-target="1" so Playwright can scroll to and click it.
_SNAPSHOT_JS = r"""(arg) => {
    let excluded = [];
    let targets = ['corporateactions.in', 'www.corporateactions.in'];
    let targetRoot = 'corporateactions.in';
    let targetToken = 'corporateactions';
    let baseUrl = 'https://corporateactions.in/';

    if (Array.isArray(arg)) {
        excluded = arg;
    } else if (arg && typeof arg === 'object') {
        excluded = arg.excluded || [];
        if (arg.targets && arg.targets.length) targets = arg.targets;
        if (arg.targetRoot) targetRoot = arg.targetRoot;
        if (arg.targetToken) targetToken = arg.targetToken;
        if (arg.baseUrl) baseUrl = arg.baseUrl;
    }

    const TARGETS = targets.map(t => t.toLowerCase());
    const ROOT = targetRoot || TARGETS[0].replace(/^www\./, '');
    const TOKEN = targetToken || ROOT.split('.')[0];
    const ESC_ROOT = ROOT.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const ESC_TOKEN = TOKEN.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

    const vh = window.innerHeight, vw = window.innerWidth;

    const isGoogle = (h) => /(^|\.)google\.[a-z.]+$/i.test(h);
    // STRICT: exact host only (the domain typed by the user or its www. twin)
    const isTarget = (h) => !!h && TARGETS.includes(h.replace(/[.]$/, ''));
    const hostOf = (u) => { try { return new URL(u, location.href).hostname.toLowerCase(); } catch (e) { return ''; } };

    // The destination a click REALLY goes to. If the element has an href, only the
    // href counts (decoding Google's /url?q=... redirect); data-* attributes are
    // only used for elements that have no href at all.
    const resolve = (raw) => {
        let u;
        try { u = new URL(raw, location.href); } catch (e) { return ''; }
        if (!/^https?:$/.test(u.protocol)) return '';
        if (/(^|\.)(googleadservices|doubleclick|googlesyndication)\./i.test(u.hostname)) return '';
        if (isGoogle(u.hostname.toLowerCase())) {
            if (/^\/(aclk|pagead\/|adservice)/.test(u.pathname)) return '';  // ads are never clicked
            for (const k of ['url', 'q', 'u', 'target']) {
                const v = u.searchParams.get(k);
                if (v && /^https?:/i.test(v)) return v;
            }
            return u.href;  // Google-internal link (not the target)
        }
        return u.href;
    };
    const destOf = (el) => {
        const href = el.getAttribute('href');
        if (href) return resolve(href);
        for (const raw of [el.getAttribute('data-href'), el.getAttribute('data-url')]) {
            if (raw) return resolve(raw);
        }
        return '';
    };

    const rectOf = (el) => {
        let rects = Array.from(el.getClientRects()).filter(r => r.width > 1 && r.height > 1);
        if (!rects.length) {
            for (const c of el.querySelectorAll('*')) {
                rects = Array.from(c.getClientRects()).filter(r => r.width > 1 && r.height > 1);
                if (rects.length) break;
            }
        }
        return rects[0] || null;
    };
    const rendered = (el) => {
        const cs = getComputedStyle(el);
        return cs.display !== 'none' && cs.visibility !== 'hidden' && !!rectOf(el);
    };
    const inView = (el) => {
        const r = rectOf(el);
        return !!r && r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
    };

    document.querySelectorAll('[data-ca-target]').forEach(e => e.removeAttribute('data-ca-target'));
    const cands = [];
    let visibleLinks = 0;

    // Only elements whose REAL destination (href, or Google's /url?q= redirect
    // target) is the exact target host are candidates. Text/keyword/brand-name
    // matches are never clicked, so other websites cannot be opened by mistake.
    const clickables = document.querySelectorAll('a[href], [data-href], [data-url], [role="link"]');
    for (const el of clickables) {
        if (!rendered(el)) continue;
        if (el.closest('#tads, #tadsb, #bottomads, [data-text-ad], [data-ad-slot], [aria-label="Ads"], [aria-label="Sponsored"]')) continue;
        const view = inView(el);
        if (view) visibleLinks++;
        const dest = destOf(el);
        if (!dest || !isTarget(hostOf(dest)) || (excluded && excluded.includes(dest))) continue;
        cands.push({ el, dest, view, title: !!el.querySelector('h3, [role="heading"]'), method: 'link' });
    }

    cands.sort((a, b) => (b.view - a.view) || (b.title - a.title));
    const hit = cands[0] || null;
    if (hit) hit.el.setAttribute('data-ca-target', '1');

    let mentions = [];
    if (!hit) {
        const body = (document.body && document.body.innerText) || '';
        const re = new RegExp(ESC_ROOT, 'ig');
        let m;
        while ((m = re.exec(body)) && mentions.length < 3) {
            mentions.push(body.slice(Math.max(0, m.index - 40), m.index + 50).replace(/\s+/g, ' '));
        }
    }
    const se = document.scrollingElement || document.documentElement;
    return {
        found: !!hit,
        dest: hit ? hit.dest : '',
        inView: hit ? hit.view : false,
        method: hit ? hit.method : '',
        candidates: cands.length,
        visibleLinks,
        mentions,
        scrollY: Math.round(window.scrollY),
        atBottom: window.scrollY + vh >= se.scrollHeight - 4,
    };
}"""


def _dismiss_consent(page):
    try:
        btn = page.locator(
            "button#L2AGLb, button:has-text('Accept all'), button:has-text('I agree')"
        ).first
        if btn.count() > 0 and btn.is_visible():
            btn.click()
            page.wait_for_timeout(600)
    except Exception:
        pass


def wait_for_results_loaded(page, timeout_ms: int = 20000) -> bool:
    """Wait until the Google results page is fully loaded and its DOM has stopped changing."""
    try:
        page.wait_for_load_state("load", timeout=timeout_ms)
    except Exception:
        pass
    has_results = True
    try:
        page.wait_for_selector("#search, #rso, #center_col, #main", state="attached", timeout=timeout_ms)
    except Exception:
        has_results = False
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    # Settle: link count stable across two checks
    last = -1
    for _ in range(12):
        try:
            n = page.evaluate("() => document.querySelectorAll('a[href]').length")
        except Exception:
            break
        if n == last and n > 0:
            break
        last = n
        page.wait_for_timeout(400)
    return has_results


def _snapshot(page, excluded_list, target_info: dict | None = None):
    t_info = target_info or normalize_target(BASE_URL)
    payload = {
        "excluded": list(excluded_list or []),
        "targets": t_info.get("allowed_hosts", ALLOWED_HOSTS),
        "targetRoot": t_info.get("root", "corporateactions.in"),
        "targetToken": t_info.get("token", "corporateactions"),
        "baseUrl": t_info.get("base_url", BASE_URL),
    }
    for _ in range(4):
        try:
            snap = page.evaluate(_SNAPSHOT_JS, payload)
            snap["error"] = False
            return snap
        except Exception:
            page.wait_for_timeout(500)  # DOM was mid-navigation/re-render; retry
    # Could not read the page: say so, so the scan retries instead of
    # treating it as "end of results" and skipping the rest of the page.
    return {"found": False, "dest": "", "inView": False, "method": "", "candidates": 0,
            "visibleLinks": 0, "mentions": [], "scrollY": 0, "atBottom": False, "error": True}


# Scroll one step and wait until the scroll has really finished and any
# lazily-loaded results have been added, instead of a fixed sleep.
_SCROLL_AND_SETTLE_JS = r"""async (frac) => {
    const sleep = (ms) => new Promise(r => setTimeout(r, ms));
    const before = Math.round(window.scrollY);
    window.scrollBy({top: Math.round(window.innerHeight * frac), behavior: 'smooth'});
    let last = -1, same = 0;
    const t0 = performance.now();
    while (performance.now() - t0 < 1500) {          // scroll finished?
        await sleep(80);
        const y = Math.round(window.scrollY);
        if (y === last) { if (++same >= 2) break; } else { same = 0; last = y; }
    }
    let links = -1;
    for (let i = 0; i < 8; i++) {                     // DOM stopped changing?
        const n = document.querySelectorAll('a[href]').length;
        if (n === links) break;
        links = n;
        await sleep(150);
    }
    return {before, after: Math.round(window.scrollY)};
}"""

# At the bottom: wait briefly for more results to be appended (continuous scroll).
_WAIT_FOR_MORE_JS = r"""async (ms) => {
    const se = document.scrollingElement || document.documentElement;
    const h = se.scrollHeight;
    const t0 = performance.now();
    while (performance.now() - t0 < ms) {
        await new Promise(r => setTimeout(r, 250));
        if (se.scrollHeight > h + 10) return true;
    }
    return false;
}"""


def scan_results_for_target(
    page,
    say_fn,
    label: str,
    excluded: set | None = None,
    max_snapshots: int = 40,
    target_info: dict | None = None,
):
    """
    Snapshot #1 is taken as soon as the results have loaded (before any scroll);
    then one snapshot after EVERY scroll until the end of the results.

    Every snapshot scans the whole window, so if the target website appears
    anywhere in the results (on screen or not) it is returned immediately and
    the caller scrolls to it and clicks it.

    Returns (destination_url, snapshot_number) or None.
    """
    excluded_list = list(excluded or [])
    t_info = target_info or normalize_target(BASE_URL)
    t_name = t_info.get("root", "target website")
    try:
        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(300)
    except Exception:
        pass

    stalled = 0
    snap = None
    errors = 0
    for snap_no in range(1, max_snapshots + 1):
        snap = _snapshot(page, excluded_list, target_info=t_info)
        when = "after load, before scrolling" if snap_no == 1 else f"after scroll #{snap_no - 1}"
        if snap.get("error"):
            errors += 1
            say_fn(f"{label} 📸 Snapshot #{snap_no} ({when}) could not read the page — retrying")
            if errors >= 3:
                break
            page.wait_for_timeout(800)
            continue
        errors = 0
        if snap["found"]:
            where = "on screen" if snap["inView"] else "in the window (off-screen, will scroll to it)"
            say_fn(f"{label} 📸 Snapshot #{snap_no} ({when}, y={snap['scrollY']}px): "
                   f"TARGET FOUND {where} via {snap['method']} → {snap['dest']}")
            return snap["dest"], snap_no
        say_fn(f"{label} 📸 Snapshot #{snap_no} ({when}, y={snap['scrollY']}px, "
               f"{snap['visibleLinks']} links on screen): target not present")

        if snap["atBottom"]:
            # Give continuous-scroll results time to be appended, then check again
            try:
                grew = page.evaluate(_WAIT_FOR_MORE_JS, 2500)
            except Exception:
                grew = False
            snap = _snapshot(page, excluded_list, target_info=t_info)
            if snap["found"]:
                say_fn(f"{label} 📸 Snapshot #{snap_no + 1} (bottom, after lazy load): TARGET FOUND via "
                       f"{snap['method']} → {snap['dest']}")
                return snap["dest"], snap_no + 1
            if not grew and snap["atBottom"] and not snap.get("error"):
                break

        try:
            moved = page.evaluate(_SCROLL_AND_SETTLE_JS, 0.75)
            before, after = moved["before"], moved["after"]
        except Exception:
            page.wait_for_timeout(600)
            continue
        if after <= before:
            stalled += 1
            if stalled >= 2:
                break
        else:
            stalled = 0

    if snap and snap.get("mentions"):
        say_fn(f"{label} ℹ️ Page text mentions '{t_name}' but no result links to it: "
               + " | ".join(f"…{m}…" for m in snap["mentions"]))
    return None


def resolve_click_destination(raw: str, base: str = "") -> str:
    """Where a result link really goes: its href, with Google /url?q=... redirects decoded."""
    if not raw:
        return ""
    try:
        u = urlparse(urljoin(base or "https://www.google.com/", raw))
    except Exception:
        return ""
    if u.scheme not in ("http", "https"):
        return ""
    if is_google_internal_host(u.hostname or ""):
        if (u.path or "/").startswith(_GOOGLE_AD_PATHS):
            return ""  # ad click: never treated as the target
        qs = parse_qs(u.query)
        for k in ("url", "q", "adurl", "u", "target"):
            for v in qs.get(k, []):
                if v.lower().startswith(("http://", "https://")):
                    return v
    return u.geturl()


def open_marked_target(page, context, dest: str | None = None, referer: str | None = None,
                       say_fn=None, wait_s: float = 15.0, target_info: dict | None = None):
    """
    Scroll to and click the element tagged by the last snapshot. Returns the page
    showing the target website (same tab or new tab), or None.

    Strict: the element is re-checked right before the click, and it is clicked
    ONLY if its real destination is the exact target host. Any tab that ends up
    on another website is closed. The target is reached only by clicking the
    Google result: if the click does not navigate, None is returned and the
    caller searches again. The target URL is never opened directly.
    """
    say = say_fn or (lambda _m: None)
    t_info = target_info or normalize_target(dest or BASE_URL)
    allowed = t_info.get("allowed_hosts", ALLOWED_HOSTS)
    el = page.locator("[data-ca-target='1']").first
    pages_before = list(context.pages)

    # Google may re-render the results between the snapshot and the click, which
    # drops the marker. Re-scan instead of giving up on a result that is there.
    try:
        if el.count() == 0:
            again = _snapshot(page, [], target_info=t_info)
            if again.get("found"):
                say(f"    results re-rendered — target re-located: {again['dest']}")
                dest = again["dest"]
                el = page.locator("[data-ca-target='1']").first
    except Exception:
        pass

    if not dest or not is_allowed_site(dest, allowed):
        say(f"    🚫 Not clicking: {dest or 'link'} is not {t_info.get('root')}")
        return None
    try:
        raw = el.evaluate("(e) => e.getAttribute('href') || e.getAttribute('data-href') || e.getAttribute('data-url') || ''")
    except Exception:
        raw = ""
    real_dest = resolve_click_destination(raw, page.url or "")
    if not is_allowed_site(real_dest, allowed):
        say(f"    🚫 Not clicking: marked result really points to {real_dest or 'an unknown page'}, "
            f"not {t_info.get('root')}")
        return None

    def close_offsite_tabs():
        for p in list(context.pages):
            if p is page or p in pages_before:
                continue
            u = p.url or ""
            if u.startswith("http") and not is_allowed_site(u, allowed):
                try:
                    p.close()
                except Exception:
                    pass

    def reached():
        close_offsite_tabs()
        for p in context.pages:
            if p not in pages_before and is_allowed_site(p.url or "", allowed):
                p.bring_to_front()
                return p
        if is_allowed_site(page.url or "", allowed):
            return page
        return None

    def wait_reach(seconds: float):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                page.wait_for_timeout(400)
            except Exception:
                time.sleep(0.4)
            r = reached()
            if r:
                return r
        return None

    # 1) Real click on the verified result
    try:
        el.scroll_into_view_if_needed(timeout=4000)
        page.evaluate("() => { const e = document.querySelector('[data-ca-target=\"1\"]');"
                      " if (e) e.scrollIntoView({block: 'center', behavior: 'smooth'}); }")
        page.wait_for_timeout(700)
        el.click(timeout=8000)
    except Exception:
        say("    click was intercepted — retrying with a DOM click")
        try:
            el.evaluate("(e) => e.click()")
        except Exception:
            pass
    r = wait_reach(wait_s)
    if r:
        return r

    # 2) DOM click (if we are still on the results page)
    if is_google_internal_host(urlparse(page.url or "").hostname or ""):
        try:
            el.evaluate("(e) => e.click()")
            r = wait_reach(8)
            if r:
                return r
        except Exception:
            pass

    # Close any stray tabs the clicks opened
    for p in context.pages:
        if p not in pages_before:
            try:
                p.close()
            except Exception:
                pass

    # No direct opening of the target: report the failed click so the caller
    # searches again and reaches the site only through a real Google click.
    say(f"    click did not navigate to {dest} — not opening it directly")
    return None


_TOPUP_LOCK = threading.Lock()
TOPUP_BATCH = 10      # how many new proxies to fetch when unused IPs run out
MAX_TOPUPS_PER_RUN = 5


def _lease_fresh_proxy(proxy_manager, say, label: str, stop_event: threading.Event, topups: list):
    """
    Lease a proxy whose IP has not been used by any earlier search in this run.
    If every IP in the pool has been used, fetch more proxies (one worker at a
    time) and try again. Never falls back to re-using an IP.
    """
    if not hasattr(proxy_manager, "acquire_fresh_proxy"):
        return proxy_manager.acquire_unique_proxy(timeout=15.0)

    for _ in range(MAX_TOPUPS_PER_RUN + 1):
        if stop_event.is_set():
            return None
        leased = proxy_manager.acquire_fresh_proxy(timeout=5.0)
        if leased:
            return leased
        with _TOPUP_LOCK:
            # Another worker may have topped up while we waited for the lock
            if proxy_manager.unused_ip_count() > 0:
                continue
            if topups[0] >= MAX_TOPUPS_PER_RUN or stop_event.is_set():
                return None
            topups[0] += 1
            say(f"{label} All proxy IPs in the pool were already used this run. "
                f"Fetching {TOPUP_BATCH} new IPs (top-up {topups[0]}/{MAX_TOPUPS_PER_RUN})...")
            try:
                res = proxy_manager.refresh(target_valid=TOPUP_BATCH, merge=True)
                say(f"{label} Top-up added {proxy_manager.unused_ip_count()} unused IPs "
                    f"(pool now {res.get('valid', '?')}).")
            except Exception as err:
                say(f"{label} Proxy top-up failed: {err}")
    return None


def _execute_worker_task(
    worker_id: int,
    task_idx: int,
    total_tasks: int,
    current_task: dict,
    playwright,
    proxy_manager,
    search_first: bool,
    search_depth: int,
    seconds_per_page: int,
    keywords: list[str] | None,
    confirm_page,
    confirm_lock: threading.Lock,
    say,
    add_row,
    concurrent_workers: int = 5,
    stop_event: threading.Event | None = None,
    topups: list | None = None,
    headless: bool = False,
    target_info: dict | None = None,
) -> bool:
    stop_event = stop_event or threading.Event()
    topups = topups if topups is not None else [0]
    t_info = target_info or normalize_target(current_task.get("url") or BASE_URL)
    allowed = t_info.get("allowed_hosts", ALLOWED_HOSTS)

    def check_stop():
        if stop_event.is_set():
            raise AuditStopped()

    def nap(page_obj, ms: int):
        """wait_for_timeout in small slices so the Stop button reacts quickly."""
        end = time.monotonic() + ms / 1000.0
        while True:
            check_stop()
            left = end - time.monotonic()
            if left <= 0:
                return
            page_obj.wait_for_timeout(int(min(left, 0.25) * 1000))

    requested_url = current_task["url"].split("#")[0]
    target_kw = current_task["keyword"]
    model_name = PIXEL_MODELS[worker_id % len(PIXEL_MODELS)]
    win_x, win_y, win_w, win_h = get_window_layout(worker_id, concurrent_workers)

    completed = False
    last_error = "No proxy attempts were made."

    proxy = None
    search_round = 0  # full Google searches that ended without reaching the target
    for attempt in range(1, MAX_PROXY_ATTEMPTS + MAX_SEARCH_ROUNDS + 1):
        if stop_event.is_set():
            completed = True
            break
        # Every new search (and every retry) gets an IP never used before in this run
        proxy_tuple = _lease_fresh_proxy(
            proxy_manager, say, f"[Win #{worker_id + 1}]", stop_event, topups
        )
        if not proxy_tuple:
            if stop_event.is_set():
                completed = True
                break
            proxy = None
            last_error = "No unused proxy IP left (every IP was already used for a search this run)."
            say(f"[Win #{worker_id + 1}] ⚠️ {last_error} Skipping '{target_kw}' instead of re-using an IP.")
            break
        proxy, proxy_detail = proxy_tuple

        proxy_ip = proxy_detail.get("ip") or urlparse(proxy).hostname or proxy.replace("http://", "").replace("https://", "").split(":")[0]
        proxy_mode = getattr(proxy_manager, "mode", MODE_LOCAL)
        geo = search_profile(proxy_detail, proxy_mode)
        proxy_loc = geo["location_label"]
        ip_kind = "Indian" if proxy_mode == MODE_LOCAL else "International"

        browser = None
        context = None
        started = time.monotonic()
        page = None

        try:
            say(
                f"[Win #{worker_id + 1} | {model_name}] Keyword ({task_idx}/{total_tasks}): '{target_kw or 'direct'}' "
                f"via {ip_kind} IP {proxy_ip} ({proxy_loc})"
            )

            mobile_device = playwright.devices.get(model_name, playwright.devices["Pixel 7"])

            browser = playwright.chromium.launch(
                headless=headless,
                proxy={"server": proxy},
                args=[
                    "--disable-blink-features=AutomationControlled",
                    f"--window-size={win_w},{win_h}",
                    f"--window-position={win_x},{win_y}",
                    "--ignore-certificate-errors",
                    "--ignore-ssl-errors",
                ],
                ignore_default_args=["--enable-automation"],
            )
            context = browser.new_context(
                **mobile_device,
                ignore_https_errors=True,
                service_workers="block",  # SW requests would bypass the site guard
                **context_geo_kwargs(geo),
            )
            context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            """)
            # Only Google + the exact target website may ever be opened in this window
            guard = install_navigation_guard(context, allowed, lambda m: say(f"[Win #{worker_id + 1}]{m}"))
            page = context.new_page()
            page.set_default_navigation_timeout(35000)
            page.set_default_timeout(8000)

            def google_goto(url: str):
                """Open a Google URL; raise ProxyBlocked on Forbidden / error / not-secure pages."""
                check_stop()
                try:
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=25000)
                except PlaywrightTimeoutError as nav_err:
                    raise ProxyBlocked(f"Google did not load via this proxy (timeout): {str(nav_err)[:120]}")
                except PlaywrightError as nav_err:
                    raise ProxyBlocked(f"Google navigation error: {str(nav_err)[:160]}")
                check_stop()
                _dismiss_consent(page)
                reason = detect_google_block(page, resp)
                if reason:
                    raise ProxyBlocked(reason)
                if not handle_captcha_if_present(
                    page, say, max_wait=120, stop_event=stop_event, headless=headless
                ):
                    raise ProxyBlocked("CAPTCHA was not solved in time")
                return resp

            found_site = False
            found_on = ""
            if search_first and target_kw:
                try:
                    say(f"[Win #{worker_id + 1}] Searching Google ({geo['google_host']}, gl={geo['gl']}) for: '{target_kw}'")
                    for search_page_num in range(1, search_depth + 1):
                        check_stop()
                        label = f"[Win #{worker_id + 1}] [Google p{search_page_num}]"
                        search_url = build_search_url(geo, target_kw, (search_page_num - 1) * 10)
                        google_goto(search_url)

                        say(f"{label} Waiting for results to fully load...")
                        if not wait_for_results_loaded(page):
                            check_stop()
                            reason = detect_google_block(page)
                            if reason:
                                raise ProxyBlocked(reason)
                            say(f"{label} No results container found (blocked or empty). Trying next page.")
                            continue

                        excluded: set[str] = set()
                        click_fails: dict[str, int] = {}
                        for _click_try in range(4):
                            check_stop()
                            hit = scan_results_for_target(page, say, label, excluded, target_info=t_info)
                            if not hit:
                                break
                            dest, snap_no = hit
                            say(f"{label} 🎯 Clicking {dest} (seen in snapshot #{snap_no})...")
                            landing = open_marked_target(page, context, dest=dest, referer=search_url, say_fn=say, target_info=t_info)
                            if landing is not None:
                                if landing is not page:
                                    try:
                                        page.close()  # keep only the target window open
                                    except Exception:
                                        pass
                                page = landing
                                found_site = True
                                found_on = f"Google p{search_page_num} · snapshot #{snap_no}"
                                say(f"[Win #{worker_id + 1}] ✅ Target opened: {page.url}")
                                break
                            click_fails[dest] = click_fails.get(dest, 0) + 1
                            if click_fails[dest] >= CLICK_TRIES_PER_RESULT:
                                excluded.add(dest)
                                say(f"{label} ⚠️ {dest} failed {click_fails[dest]} clicks — trying other links "
                                    f"to the target. Re-loading results...")
                            else:
                                say(f"{label} ⚠️ Click on {dest} did not reach the target. Re-loading results "
                                    f"and clicking it again...")
                            google_goto(search_url)
                            wait_for_results_loaded(page)

                        if found_site:
                            break
                        if search_page_num < search_depth:
                            say(f"{label} End of results — target not present. Moving to Google page {search_page_num + 1}...")

                except (AuditStopped, ProxyBlocked):
                    raise
                except Exception as s_err:
                    say(f"[Win #{worker_id + 1}] Search phase note: {s_err}")

            if search_first and target_kw and not found_site:
                # Never fall back to opening the target directly: start the
                # whole search again (fresh browser, new IP, Google page 1).
                raise TargetNotFound(f"not reached in top {search_depth} Google pages")

            if not found_site:
                # Only reached when organic discovery is off (direct-visit mode).
                say(f"[Win #{worker_id + 1}] Opening target site {requested_url} directly via proxy {proxy}...")
                response = page.goto(requested_url, wait_until="domcontentloaded", timeout=40000)
            else:
                response = None

            say(f"[Win #{worker_id + 1}] Waiting for the target page to fully load...")
            try:
                page.wait_for_load_state("load", timeout=30000)
            except Exception:
                pass
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(1500)

            final_url = page.url
            if not is_allowed_site(final_url, allowed):
                raise RuntimeError(f"Domain mismatch / external redirect detected: {final_url}")

            title = page.title()
            status = 200 if found_site else (response.status if response else "loaded")

            links = page.locator("a[href]").evaluate_all("(els) => els.map(a => a.href).filter(Boolean)")
            same_site_links = [h for h in links if is_allowed_site(h, allowed)]
            button_count = page.locator("button, input[type=button], input[type=submit]").count()
            form_count = page.locator("form").count()

            matched_kws = []
            if keywords:
                try:
                    body_text = page.locator("body").inner_text(timeout=3000).lower()
                    matched_kws = [kw for kw in keywords if kw.strip() and kw.strip().lower() in body_text]
                except Exception:
                    pass
            keywords_summary = ", ".join(matched_kws) if matched_kws else "None"

            info = {
                "search_keyword": target_kw,
                "requested_url": requested_url,
                "final_url": final_url,
                "title": title,
                "http_status": status,
                "proxy": proxy,
                "proxy_ip": proxy_ip,
                "proxy_location": proxy_loc,
                "keywords_matched": keywords_summary,
            }

            say(
                f"[Win #{worker_id + 1} | {model_name}] BROWSER OPEN — keyword: '{target_kw or 'direct'}' | "
                f"host: {urlparse(final_url).hostname} | {ip_kind} Proxy IP: {proxy_ip} ({proxy_loc})"
            )

            check_stop()
            if confirm_page is not None:
                with confirm_lock:
                    if not confirm_page(info):
                        add_row(
                            search_keyword=target_kw,
                            requested_url=requested_url,
                            final_url=final_url,
                            page_title=title,
                            http_status=status,
                            proxy=proxy,
                            proxy_ip_seen_by_site=proxy_ip,
                            keywords_matched=keywords_summary,
                            same_site_links_found=len(same_site_links),
                            buttons_found=button_count,
                            forms_found=form_count,
                            found_on=found_on,
                            elapsed_seconds=round(time.monotonic() - started, 2),
                            result="Stopped by user: page/domain not confirmed",
                        )
                        say(f"[Win #{worker_id + 1}] Audit stopped: page was not confirmed by user.")
                        completed = True
                        break

            # Wander the target site for the user-defined time
            say(f"[Win #{worker_id + 1}] Wandering {final_url} for {seconds_per_page} seconds...")
            wander_start = time.monotonic()
            wander_deadline = wander_start + seconds_per_page
            visited_wander_urls = [final_url.split("#")[0].rstrip("/")]
            last_good_url = final_url  # where to return if the tab ever leaves the target

            while time.monotonic() < wander_deadline:
                check_stop()
                try:
                    page_height = page.locator("body").evaluate(
                        "(el) => Math.max(el.scrollHeight, document.documentElement.scrollHeight, 1000)"
                    )
                except Exception:
                    page_height = 2000

                current_y = 0
                direction = 1
                scroll_cycles = random.randint(3, 6)

                for _ in range(scroll_cycles):
                    if time.monotonic() >= wander_deadline:
                        break
                    step = random.randint(140, 280) * direction
                    current_y = max(0, min(current_y + step, page_height))
                    page.evaluate("(y) => window.scrollTo({top: y, behavior: 'smooth'})", current_y)
                    pause = random.uniform(1.5, 3.0)
                    nap(page, int(pause * 1000))
                    # Watchdog: a page script/timer must never move us to another website
                    if guard.ensure_on_target(page, last_good_url):
                        break

                    if current_y >= page_height - 300:
                        direction = -1
                        nap(page, 1000)
                    elif current_y <= 120:
                        direction = 1

                if time.monotonic() >= wander_deadline:
                    break

                try:
                    links = page.locator("a[href]").all()
                    candidates = []
                    for a in links:
                        try:
                            raw_href = (a.get_attribute("href") or "").strip()
                            if not raw_href or raw_href.startswith("javascript:") or raw_href.startswith("mailto:") or raw_href.startswith("tel:"):
                                continue
                            if any(ext in raw_href.lower() for ext in ["apple.com", "google.com", "linkedin.com", "play.google"]):
                                continue
                            if a.get_attribute("download") is not None:
                                continue
                            if raw_href.startswith("#") and len(raw_href) > 2:
                                section_key = f"{page.url.split('#')[0]}{raw_href}"
                                if section_key not in visited_wander_urls:
                                    candidates.append((a, section_key, True))
                                continue

                            full_cand = urljoin(page.url or t_info["base_url"], raw_href)
                            if target_attr := (a.get_attribute("target") or "").strip().lower():
                                if target_attr not in ("_self", "_top", "_parent"):
                                    continue  # avoid opening extra tabs

                            clean_cand = full_cand.split("#")[0].rstrip("/")
                            if is_allowed_site(clean_cand, allowed) and clean_cand not in visited_wander_urls:
                                candidates.append((a, clean_cand, False))
                        except Exception:
                            continue

                    if candidates and (wander_deadline - time.monotonic() > 4):
                        target_anchor, target_next_url, is_section = random.choice(candidates[:15])
                        say(f"[Win #{worker_id + 1}] Wandering to next section: {target_next_url}...")
                        try:
                            target_anchor.scroll_into_view_if_needed()
                            page.wait_for_timeout(500)
                            # No force-click: Playwright verifies the link itself receives the
                            # click (not an overlay/ad/banner sitting on top of it)
                            target_anchor.click(timeout=5000)
                        except Exception:
                            try:
                                # DOM click goes to the verified anchor itself, never to an overlay
                                target_anchor.evaluate("(el) => el.click()")
                            except Exception:
                                pass

                        nap(page, 1500)
                        if not is_section:
                            try:
                                page.wait_for_load_state("domcontentloaded", timeout=15000)
                            except Exception:
                                pass
                        # Close stray tabs; return if this tab is not on the target
                        if not guard.ensure_on_target(page, last_good_url):
                            last_good_url = page.url
                        visited_wander_urls.append(target_next_url)
                        nap(page, random.randint(1500, 2500))
                except AuditStopped:
                    raise
                except Exception as w_err:
                    say(f"[Win #{worker_id + 1}] Wander notice: {w_err}")
                    nap(page, 1500)

            add_row(
                search_keyword=target_kw,
                requested_url=requested_url,
                final_url=final_url,
                page_title=title,
                http_status=status,
                proxy=proxy,
                proxy_ip_seen_by_site=proxy_ip,
                keywords_matched=keywords_summary,
                same_site_links_found=len(same_site_links),
                buttons_found=button_count,
                forms_found=form_count,
                found_on=found_on,
                elapsed_seconds=round(time.monotonic() - started, 2),
                result="VISUALLY CONFIRMED" if confirm_page else "Loaded",
            )
            completed = True
            say(f"[Win #{worker_id + 1}] ✅ Wandered {seconds_per_page}s on {final_url} for '{target_kw or 'direct'}'. "
                f"Closing window.")
            break

        except AuditStopped:
            say(f"[Win #{worker_id + 1}] 🛑 Stopped by user — closing window for '{target_kw or 'direct'}'.")
            add_row(
                search_keyword=target_kw,
                requested_url=requested_url,
                proxy=proxy,
                proxy_ip_seen_by_site=proxy_ip,
                elapsed_seconds=round(time.monotonic() - started, 2),
                result="Stopped by user",
            )
            completed = True
            break
        except TargetNotFound as exc:
            search_round += 1
            last_error = f"Target {exc} for '{target_kw}'"
            if search_round >= MAX_SEARCH_ROUNDS:
                say(f"[Win #{worker_id + 1}] ❌ Target not found via Google for '{target_kw}' after "
                    f"{search_round} full search round(s). Not opening it directly — closing window.")
                add_row(
                    search_keyword=target_kw,
                    requested_url=requested_url,
                    http_status="N/A",
                    proxy=proxy,
                    proxy_ip_seen_by_site=proxy_ip,
                    elapsed_seconds=round(time.monotonic() - started, 2),
                    result=f"NOT FOUND in {search_depth} Google pages for '{target_kw}' "
                           f"after {search_round} search round(s)",
                )
                completed = True
                break
            say(f"[Win #{worker_id + 1}] 🔁 Target {exc} for '{target_kw}'. Restarting the search from the "
                f"start with a new IP (round {search_round + 1}/{MAX_SEARCH_ROUNDS})...")
        except ProxyBlocked as exc:
            last_error = f"Proxy blocked: {exc}"
            say(f"[Win #{worker_id + 1}] ⛔ Google blocked / not secure via {proxy_ip} ({exc}). "
                f"Closing window and retrying '{target_kw}' with another proxy "
                f"(attempt {attempt}/{MAX_PROXY_ATTEMPTS + MAX_SEARCH_ROUNDS})...")
        except PlaywrightTimeoutError as exc:
            last_error = f"Browser/navigation timeout: {str(exc)[:160]}"
            say(f"[Win #{worker_id + 1}] Proxy attempt failed: {last_error}")
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            say(f"[Win #{worker_id + 1}] Proxy/page attempt failed: {last_error}")
            if "Domain mismatch" in str(exc):
                add_row(
                    search_keyword=target_kw,
                    requested_url=requested_url,
                    final_url="",
                    proxy=proxy,
                    elapsed_seconds=round(time.monotonic() - started, 2),
                    result=last_error,
                )
                completed = True
                break
        finally:
            if hasattr(proxy_manager, "release_proxy"):
                proxy_manager.release_proxy(proxy)
            try:
                if context:
                    context.close()
            except Exception:
                pass
            try:
                if browser:
                    browser.close()
            except Exception:
                pass

    if not completed and not stop_event.is_set():
        add_row(
            search_keyword=target_kw,
            requested_url=requested_url,
            elapsed_seconds=0,
            result=f"FAILED after proxy retries: {last_error}",
        )
    return completed


def ensure_chromium_available(say_fn=None) -> bool:
    """Ensure Chromium browser binary is present. If missing on client's machine, install it automatically."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            exec_path = p.chromium.executable_path
            if os.path.exists(exec_path):
                return True
    except Exception:
        pass

    try:
        if say_fn:
            say_fn("⚙️ First-time setup: Installing required Chromium browser component...")
        from playwright._impl._driver import compute_driver_executable
        node, cli = compute_driver_executable()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env = os.environ.copy()
        subprocess.run([node, cli, "install", "chromium"], check=True, creationflags=flags, env=env)
        if say_fn:
            say_fn("✅ Chromium browser installed successfully!")
        return True
    except Exception as e:
        if say_fn:
            say_fn(f"⚠️ Notice on browser check: {e}")
        return False


def run_site_audit(
    target_url: str = "https://corporateactions.in/",
    max_pages: int = 10,
    seconds_per_page: int = 20,
    output_dir: str = "reports",
    progress=None,
    proxy_manager=None,
    confirm_page=None,
    keywords: list[str] | None = None,
    search_first: bool = True,
    search_depth: int = 10,
    on_record=None,
    concurrent_workers: int = 5,
    stop_event: threading.Event | None = None,
    headless: bool = False,
    computer_label: str = "",
) -> Path:
    """
    Run the audit in concurrent Chromium instances, optionally without visible windows.
    Each worker uses a different Pixel model and a distinct, verified proxy IP from
    the selected mode (Local = Indian IPs, International = foreign IPs).
    """
    if proxy_manager is None:
        raise RuntimeError("Proxy manager was not supplied.")
    if proxy_manager.status()["pool_size"] < 1:
        raise RuntimeError(
            "No validated free proxies are available. Scrape and validate proxies first."
        )

    # Normalize the targeted website URL
    target_info = normalize_target(target_url)
    base_url = target_info["base_url"]

    # Reset keyword assignments so every keyword receives a fresh, dedicated unique IP
    if hasattr(proxy_manager, "reset_keyword_assignments"):
        proxy_manager.reset_keyword_assignments()

    # Concurrent browser workers selectable from 1 to 20
    concurrent_workers = max(1, int(concurrent_workers))
    max_pages = max(1, min(int(max_pages), 100))
    seconds_per_page = max(5, min(int(seconds_per_page), MAX_PAGE_SECONDS))

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    # When several computers run at once, tag each report with its computer
    pc_tag = re.sub(r"[^A-Za-z0-9]+", "", computer_label.replace("Computer ", "PC").replace(" of ", "of"))
    report_path = out / (f"website_audit_{pc_tag}_{stamp}.csv" if pc_tag else f"website_audit_{stamp}.csv")

    rows: list[dict] = []
    rows_lock = threading.Lock()

    def say(message: str):
        if progress:
            progress(message)

    def add_row(**kwargs):
        row_data = {
            "computer": computer_label,
            "search_keyword": "",
            "requested_url": "",
            "final_url": "",
            "page_title": "",
            "http_status": "",
            "proxy": "",
            "proxy_ip_seen_by_site": "",
            "keywords_matched": "",
            "same_site_links_found": 0,
            "buttons_found": 0,
            "forms_found": 0,
            "found_on": "",
            "elapsed_seconds": 0,
            "result": "",
            **kwargs,
        }
        with rows_lock:
            rows.append(row_data)
        if on_record:
            try:
                on_record(row_data)
            except Exception:
                pass

    # Prepare keyword tasks if search discovery is enabled
    valid_kws = [k.strip() for k in keywords if k.strip()] if keywords else []
    if search_first and not valid_kws:
        # Without keywords there is nothing to search, and the target must not
        # be opened directly while organic discovery is on.
        raise RuntimeError(
            "Organic discovery is on but no keywords were given. Add at least one keyword, "
            "or turn organic discovery off to visit the site directly."
        )
    if search_first and valid_kws:
        tasks = [{"keyword": kw, "url": base_url} for kw in valid_kws]
        while len(tasks) < max(concurrent_workers, max_pages):
            tasks.extend([{"keyword": kw, "url": base_url} for kw in valid_kws])
        tasks = tasks[:max(max_pages, concurrent_workers)]
        say(
            f"Fired multi-worker automation: {concurrent_workers} concurrent "
            f"{'headless browsers' if headless else 'visible windows'} "
            f"targeting '{target_info['root']}' ({base_url}) using unique "
            f"{'Indian' if getattr(proxy_manager, 'mode', MODE_LOCAL) == MODE_LOCAL else 'International'} IPs."
        )
    else:
        tasks = [{"keyword": "", "url": base_url}] * max(max_pages, concurrent_workers)

    ensure_chromium_available(say)

    task_queue = queue.Queue()
    for idx, t in enumerate(tasks, start=1):
        task_queue.put((idx, t))

    topups = [0]  # shared count of mid-run proxy top-ups
    completed_counter = [0]
    counter_lock = threading.Lock()
    confirm_lock = threading.Lock()
    user_stop = stop_event or threading.Event()   # set by the UI "Stop" button
    stop_event = threading.Event()                # internal: also set when max_pages reached

    audit_done = threading.Event()

    def watch_user_stop():
        while not audit_done.is_set():
            if user_stop.wait(timeout=0.5):
                stop_event.set()
                return

    threading.Thread(target=watch_user_stop, daemon=True, name="AuditStopWatcher").start()

    def worker_thread(wid: int):
        with sync_playwright() as playwright:
            while not stop_event.is_set():
                try:
                    t_idx, current_task = task_queue.get_nowait()
                except queue.Empty:
                    break

                with counter_lock:
                    if completed_counter[0] >= max_pages:
                        task_queue.task_done()
                        break

                success = _execute_worker_task(
                    worker_id=wid,
                    task_idx=t_idx,
                    total_tasks=len(tasks),
                    current_task=current_task,
                    playwright=playwright,
                    proxy_manager=proxy_manager,
                    search_first=search_first,
                    search_depth=search_depth,
                    seconds_per_page=seconds_per_page,
                    keywords=keywords,
                    confirm_page=confirm_page,
                    confirm_lock=confirm_lock,
                    say=say,
                    add_row=add_row,
                    concurrent_workers=concurrent_workers,
                    stop_event=stop_event,
                    topups=topups,
                    headless=headless,
                    target_info=target_info,
                )

                task_queue.task_done()
                if success:
                    with counter_lock:
                        completed_counter[0] += 1
                        if completed_counter[0] >= max_pages:
                            stop_event.set()

    threads = []
    for wid in range(concurrent_workers):
        if stop_event.is_set():
            break
        t = threading.Thread(target=worker_thread, args=(wid,), name=f"AuditWindowWorker-{wid+1}")
        t.daemon = True
        threads.append(t)
        t.start()
        time.sleep(1.2)

    for t in threads:
        t.join()

    with report_path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=[
                "computer", "search_keyword", "requested_url", "final_url", "page_title",
                "http_status", "proxy", "proxy_ip_seen_by_site",
                "keywords_matched", "same_site_links_found",
                "buttons_found", "forms_found", "found_on",
                "elapsed_seconds", "result",
            ],
        )
        writer.writeheader()
        writer.writerows(rows)

    audit_done.set()  # release the watcher thread
    if user_stop.is_set():
        say(f"🛑 Audit stopped by user. Partial CSV report: {report_path}")
    else:
        say(f"Audit finished. CSV report: {report_path}")
    return report_path
