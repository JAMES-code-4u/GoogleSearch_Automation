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

from selenium import webdriver
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException as SeleniumTimeoutError,
    WebDriverException as SeleniumError,
    NoSuchElementException,
    StaleElementReferenceException,
)

from proxy_manager import MODE_LOCAL, build_search_url, context_geo_kwargs, search_profile
from stealth_enhancements import (
    wait_for_network_idle,
    inject_mouse_movements_in_page
)

BASE_URL = "https://corporateactions.in/"
ALLOWED_HOSTS = ["corporateactions.in", "www.corporateactions.in"]
ALLOWED_HOST = "corporateactions.in"
MAX_PAGE_SECONDS = 300
MAX_PROXY_ATTEMPTS = 25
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
    "sign in to confirm", "sign in to verify", "verify that you are human",
    "verify you are human", "confirm you're not a robot", "confirm you are not a robot",
    "unusual traffic",
)


def _eval_js(driver, fn_src: str, *args):
    """Invoke a JS function expression `(arg) => { ... }` via Selenium execute_script."""
    return driver.execute_script(f"return ({fn_src}).apply(null, arguments);", *args)


def _eval_async_js(driver, fn_src: str, *args):
    """Invoke an async JS function expression `async (arg) => { ... }` via execute_async_script."""
    script = (
        "const __done = arguments[arguments.length - 1];"
        "const __args = Array.prototype.slice.call(arguments, 0, -1);"
        f"Promise.resolve(({fn_src}).apply(null, __args))"
        ".then(__done)"
        ".catch(err => __done({error: String(err)}));"
    )
    return driver.execute_async_script(script, *args)


def _wait_ready(driver, timeout_s: float = 20.0):
    """Wait until document.readyState is interactive or complete."""
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        try:
            state = driver.execute_script("return document.readyState")
            if state in ("interactive", "complete"):
                return
        except Exception:
            pass
        time.sleep(0.2)


def detect_google_block(driver, response=None) -> str | None:
    """
    Returns a reason string if the current Google page is a Forbidden / error /
    insecure-connection page served via a bad proxy, otherwise None.
    """
    try:
        url = (driver.current_url or "").lower()
    except Exception:
        url = ""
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
        return f"insecure (http://, 'Not secure') connection: {url}"
    if parsed.hostname and not re.search(r"(^|\.)google\.[a-z]{2,3}(\.[a-z]{2})?$", parsed.hostname):
        return f"proxy redirected to non-Google host: {parsed.hostname}"

    # Only inspect page text when there is no real results container,
    # so words like "forbidden" in normal search snippets don't trigger it.
    try:
        if driver.find_elements(By.CSS_SELECTOR, "#search, #rso, #center_col"):
            return None
    except Exception:
        pass
    if "/sorry/" in url:
        return None  # CAPTCHA page - handled separately
    try:
        title = (driver.title or "").lower()
    except Exception:
        title = ""
    try:
        body = (driver.execute_script("return document.body ? document.body.innerText : ''") or "")[:3000].lower()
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

PIXEL_DEVICES = {
    "Pixel 7": (412, 915, 2.625, "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"),
    "Pixel 8": (412, 915, 2.625, "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Mobile Safari/537.36"),
    "Pixel 7 Pro": (412, 892, 3.5, "Mozilla/5.0 (Linux; Android 13; Pixel 7 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"),
    "Pixel 8 Pro": (448, 998, 3.0, "Mozilla/5.0 (Linux; Android 14; Pixel 8 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Mobile Safari/537.36"),
    "Pixel 6": (412, 915, 2.625, "Mozilla/5.0 (Linux; Android 13; Pixel 6) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Mobile Safari/537.36"),
    "Pixel 6 Pro": (412, 892, 3.5, "Mozilla/5.0 (Linux; Android 13; Pixel 6 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Mobile Safari/537.36"),
    "Pixel 5": (393, 851, 2.75, "Mozilla/5.0 (Linux; Android 12; Pixel 5) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Mobile Safari/537.36"),
    "Pixel 4a (5G)": (393, 851, 2.75, "Mozilla/5.0 (Linux; Android 12; Pixel 4a (5G)) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Mobile Safari/537.36"),
    "Pixel 9": (412, 915, 2.625, "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"),
    "Pixel 9 Pro": (427, 952, 3.0, "Mozilla/5.0 (Linux; Android 15; Pixel 9 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"),
}


_DRIVER_INIT_LOCK = threading.Lock()
_CACHED_DRIVER_PATH: str | None = None
_CACHED_BROWSER_PATH: str | None = None


def _resolve_chrome_paths() -> tuple[str | None, str | None]:
    """Resolve Chrome & ChromeDriver once per process so concurrent windows launch fast."""
    global _CACHED_DRIVER_PATH, _CACHED_BROWSER_PATH
    with _DRIVER_INIT_LOCK:
        if _CACHED_DRIVER_PATH and os.path.exists(_CACHED_DRIVER_PATH):
            return _CACHED_DRIVER_PATH, _CACHED_BROWSER_PATH
        try:
            from selenium.webdriver.common.selenium_manager import SeleniumManager
            res = SeleniumManager().binary_paths(["--browser", "chrome"])
            dp = res.get("driver_path") if isinstance(res, dict) else None
            bp = res.get("browser_path") if isinstance(res, dict) else None
            if dp and os.path.exists(dp):
                _CACHED_DRIVER_PATH = dp
            if bp and os.path.exists(bp):
                _CACHED_BROWSER_PATH = bp
        except Exception:
            pass
        return _CACHED_DRIVER_PATH, _CACHED_BROWSER_PATH


def create_chrome_driver(
    model_name: str = "Pixel 7",
    proxy: str | None = None,
    geo_kwargs: dict | None = None,
    headless: bool = False,
    win_rect: tuple[int, int, int, int] | None = None,
    page_load_timeout: int = 35,
) -> webdriver.Chrome:
    """Create a configured Selenium Chrome WebDriver with Pixel emulation, proxy, geo, and stealth."""
    w, h, pr, ua = PIXEL_DEVICES.get(model_name, PIXEL_DEVICES["Pixel 7"])
    opts = ChromeOptions()
    if headless:
        opts.add_argument("--headless=new")
    if proxy:
        opts.add_argument(f"--proxy-server={proxy}")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--ignore-certificate-errors")
    opts.add_argument("--ignore-ssl-errors")
    opts.add_argument("--no-first-run")
    opts.add_argument("--no-default-browser-check")
    opts.add_argument("--disable-popup-blocking")
    # Human-like preferences
    opts.add_experimental_option("prefs", {
        "profile.default_content_setting_values.notifications": 2,  # Block notifications
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
        "webrtc.ip_handling_policy": "disable_non_proxied_udp",
        "webrtc.multiple_routes_enabled": False,
        "webrtc.nonproxied_udp_enabled": False
    })
    # Efficiency & smooth 60fps rendering across 5 concurrent windows even when overlapped
    opts.add_argument("--disable-background-timer-throttling")
    opts.add_argument("--disable-renderer-backgrounding")
    opts.add_argument("--disable-backgrounding-occluded-windows")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-background-networking")
    opts.add_argument("--mute-audio")
    if win_rect:
        wx, wy, ww, wh = win_rect
        opts.add_argument(f"--window-size={ww},{wh}")
        opts.add_argument(f"--window-position={wx},{wy}")
    else:
        opts.add_argument("--window-size=430,940")

    geo_kwargs = geo_kwargs or {}
    locale = geo_kwargs.get("locale") or "en-US"
    opts.add_argument(f"--lang={locale}")
    opts.accept_insecure_certs = True
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    driver_path, browser_path = _resolve_chrome_paths()
    major_match = re.search(r"[/\\](\d{2,3})\.\d+\.\d+\.\d+[/\\]", driver_path or "")
    chrome_major = major_match.group(1) if major_match else "131"
    synced_ua = re.sub(r"Chrome/\d+(?:\.\d+)*", f"Chrome/{chrome_major}.0.0.0", ua)

    opts.add_experimental_option("mobileEmulation", {
        "deviceMetrics": {"width": w, "height": h, "pixelRatio": pr},
        "userAgent": synced_ua,
        "clientHints": {"platform": "Android", "mobile": True},
    })

    if browser_path and not opts.binary_location:
        opts.binary_location = browser_path
    service = ChromeService(executable_path=driver_path) if driver_path else ChromeService()
    driver = webdriver.Chrome(service=service, options=opts)
    driver.set_page_load_timeout(page_load_timeout)
    driver.set_script_timeout(30)

    if win_rect and not headless:
        try:
            wx, wy, ww, wh = win_rect
            driver.set_window_rect(x=wx, y=wy, width=ww, height=wh)
        except Exception:
            pass

    # Sync mobile User-Agent Chrome version + Client Hints to the actual Chrome binary
    # so TLS fingerprint, Sec-CH-UA headers, and navigator.userAgent all match 100%.
    try:
        real_ver = str(driver.capabilities.get("browserVersion") or "131.0.0.0")
        major = real_ver.split(".")[0] if real_ver else "131"
        synced_ua = re.sub(r"Chrome/\d+(?:\.\d+)*", f"Chrome/{major}.0.0.0", ua)
        android_ver = "14" if "Android 14" in synced_ua else ("15" if "Android 15" in synced_ua else "13")
        driver.execute_cdp_cmd(
            "Emulation.setUserAgentOverride",
            {
                "userAgent": synced_ua,
                "acceptLanguage": f"{locale},en;q=0.9",
                "platform": "Linux armv81",
                "userAgentMetadata": {
                    "brands": [
                        {"brand": "Chromium", "version": major},
                        {"brand": "Google Chrome", "version": major},
                        {"brand": "Not=A?Brand", "version": "24"},
                    ],
                    "fullVersionList": [
                        {"brand": "Chromium", "version": real_ver},
                        {"brand": "Google Chrome", "version": real_ver},
                        {"brand": "Not=A?Brand", "version": "24.0.0.0"},
                    ],
                    "platform": "Android",
                    "platformVersion": f"{android_ver}.0.0",
                    "architecture": "",
                    "model": model_name,
                    "mobile": True,
                },
            },
        )
    except Exception:
        pass

    tz = geo_kwargs.get("timezone_id")
    if tz:
        try:
            driver.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": tz})
        except Exception:
            pass

    geo = geo_kwargs.get("geolocation")
    if geo and "latitude" in geo and "longitude" in geo:
        try:
            driver.execute_cdp_cmd(
                "Emulation.setGeolocationOverride",
                {
                    "latitude": float(geo["latitude"]),
                    "longitude": float(geo["longitude"]),
                    "accuracy": 100,
                },
            )
            driver.execute_cdp_cmd(
                "Browser.grantPermissions",
                {"permissions": ["geolocation"]},
            )
        except Exception:
            pass

    return driver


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
    driver,
    say_fn,
    max_wait: int = 120,
    stop_event: threading.Event | None = None,
    headless: bool = False,
) -> bool:
    """
    Detects if Google presents a CAPTCHA / 'sign in to verify you are human' challenge.
    Immediately returns False so the caller closes this window and retries the same
    keyword with a different IP.
    """
    captcha_present = False
    reason = "CAPTCHA / human verification challenge"
    try:
        url_lower = (driver.current_url or "").lower()
        if "/sorry/" in url_lower:
            captcha_present = True
            reason = "Google /sorry/ verification page"
        elif "accounts.google." in url_lower:
            captcha_present = True
            reason = "Google sign-in verification page"
        elif driver.find_elements(By.CSS_SELECTOR, "form#captcha-form, iframe[src*='recaptcha'], div.g-recaptcha, #recaptcha"):
            captcha_present = True
        else:
            body_sample = (driver.execute_script("return document.body ? document.body.innerText : ''") or "").lower()
            for marker in (
                "sign in to confirm",
                "sign in to verify",
                "verify that you are human",
                "verify you are human",
                "confirm you're not a robot",
                "confirm you are not a robot",
                "unusual traffic",
                "not a robot",
                "recaptcha",
            ):
                if marker in body_sample:
                    captcha_present = True
                    reason = f"'{marker}'"
                    break
    except Exception:
        pass

    if captcha_present:
        say_fn(f"⚠️ [HUMAN VERIFY / SIGN-IN DETECTED] Google showed {reason} — closing window and retrying same keyword with a different IP.")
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
    Keeps a Selenium WebDriver session on Google + the exact target website, nothing else.

    Layer 1 - Pre-click destination verification: Google redirect links (/url?q=...)
              are decoded and Google ad clicks (/aclk, /pagead) are refused.
    Layer 2 - Watchdog: any tab that ends up on another website or opens a blank
              popup is closed, and if the active tab leaves the target site,
              ensure_on_target() navigates it back to fallback_url.
    """

    def __init__(self, driver, allowed_hosts: list[str], say_fn=None):
        self.driver = driver
        self.allowed = [_clean_host(h) for h in allowed_hosts]
        self.say = say_fn or (lambda _m: None)
        self.blocked: list[str] = []
        self.offsite_seen: list[str] = []

    def url_ok(self, url: str) -> bool:
        """Allowed top-level URL: exact target host or Google. Non-web URLs (about:, data:, chrome-error:) are inert."""
        parsed = urlparse(url or "")
        if parsed.scheme not in ("http", "https"):
            return True
        host = _clean_host(parsed.hostname or "")
        return host in self.allowed or is_google_internal_host(host)

    def is_target(self, url: str) -> bool:
        return is_allowed_site(url, self.allowed)

    def close_offsite_tabs(self, keep_handle: str | None = None) -> None:
        try:
            handles = list(self.driver.window_handles)
            current = keep_handle or self.driver.current_window_handle
        except Exception:
            return
        for h in handles:
            if h == current:
                continue
            try:
                self.driver.switch_to.window(h)
                u = self.driver.current_url or ""
                if u in ("about:blank", "") or not self.url_ok(u):
                    if u.startswith("http"):
                        self.offsite_seen.append(u)
                    self.driver.close()
            except Exception:
                pass
        try:
            if current in self.driver.window_handles:
                self.driver.switch_to.window(current)
            elif self.driver.window_handles:
                self.driver.switch_to.window(self.driver.window_handles[0])
        except Exception:
            pass

    def ensure_on_target(self, driver, fallback_url: str) -> bool:
        """Close stray tabs; if `driver` is not on the target, send it back. Returns True if it had to correct."""
        try:
            current_handle = driver.current_window_handle
        except Exception:
            current_handle = None
        self.close_offsite_tabs(keep_handle=current_handle)
        try:
            cur_url = driver.current_url or ""
        except Exception:
            cur_url = ""
        if self.is_target(cur_url):
            return False
        self.say(f"    ↩️ Not on the target ({cur_url}) — returning to {fallback_url}")
        try:
            driver.get(fallback_url)
            _wait_ready(driver, 15.0)
        except Exception:
            pass
        return True


def install_navigation_guard(driver, allowed_hosts: list[str], say_fn=None) -> SiteGuard:
    """Attach a SiteGuard to a Selenium WebDriver (see SiteGuard)."""
    return SiteGuard(driver, allowed_hosts, say_fn)


# In-memory snapshot of the WHOLE window (nothing is written to disk).
# Finds the targeted website anywhere in the results using every signal Google uses:
#   only links whose real destination (href, Google /url?q= / url= / adurl= decoded)
#   is EXACTLY the target host. Keyword / brand-name text matches are never clicked.
# The chosen element is tagged data-ca-target="1" so Selenium can scroll to and click it.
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
        const h = u.hostname.toLowerCase();
        if (/(^|\.)(googleadservices|doubleclick|googlesyndication|googleusercontent)\./i.test(h)) return '';
        if (isGoogle(h)) {
            if (/^\/(aclk|pagead\/|adservice)/.test(u.pathname)) return '';  // ads are never clicked
            for (const k of ['url', 'q', 'u', 'target']) {
                const v = u.searchParams.get(k);
                if (v && /^https?:/i.test(v)) return v;
            }
            return u.href;  // Google-internal link (not the target)
        }
        return u.href;
    };
    const BREADCRUMB_RE = new RegExp('(?:^|\\s|https?:\\/\\/)(?:www\\.)?' + ESC_ROOT + '(?:\\s|\\/|›|$)', 'i');
    const NOT_PREFIX_RE = new RegExp('[a-z0-9.\\/-]' + ESC_ROOT, 'i');

    const destOf = (el) => {
        const attrs = [
            el.getAttribute('href'),
            el.getAttribute('data-href'),
            el.getAttribute('data-url'),
            el.getAttribute('data-lpage'),
            el.getAttribute('data-original-click-url'),
            el.getAttribute('ping'),
        ].filter(Boolean);
        let fallback = '';
        for (const raw of attrs) {
            const r = resolve(raw);
            if (!r) continue;
            const h = hostOf(r);
            if (isTarget(h)) return r;
            if (!isGoogle(h) && !fallback) fallback = r;
            if (!fallback) fallback = r;
        }
        return fallback;
    };

    const rectOf = (el) => {
        const b = el.getBoundingClientRect();
        if (b && b.width > 1 && b.height > 1) return b;
        let rects = Array.from(el.getClientRects()).filter(r => r.width > 1 && r.height > 1);
        if (!rects.length) {
            for (const c of el.querySelectorAll('*')) {
                const cb = c.getBoundingClientRect();
                if (cb && cb.width > 1 && cb.height > 1) return cb;
                rects = Array.from(c.getClientRects()).filter(r => r.width > 1 && r.height > 1);
                if (rects.length) break;
            }
        }
        return rects[0] || null;
    };
    const rendered = (el) => {
        const cs = getComputedStyle(el);
        return cs.display !== 'none' && cs.visibility !== 'hidden' && cs.opacity !== '0' && !!rectOf(el);
    };
    const inView = (el) => {
        const r = rectOf(el);
        return !!r && r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
    };

    document.querySelectorAll('[data-ca-target]').forEach(e => e.removeAttribute('data-ca-target'));
    document.querySelectorAll('[data-ca-method]').forEach(e => e.removeAttribute('data-ca-method'));
    const cands = [];
    let visibleLinks = 0;

    // Signal 1: Any clickable element whose REAL destination (href, data-*, ping, or decoded
    // Google /url?q= redirect) has a host that EXACTLY matches TARGETS.
    const clickables = document.querySelectorAll('a[href], a[ping], [data-href], [data-url], [data-lpage], [role="link"]');
    for (const el of clickables) {
        if (!rendered(el)) continue;
        if (el.closest('#tads, #tadsb, #bottomads, [data-text-ad], [data-ad-slot], [aria-label="Ads"], [aria-label="Sponsored"]')) continue;
        const view = inView(el);
        if (view) visibleLinks++;
        const dest = destOf(el);
        if (!dest) continue;
        const destHost = hostOf(dest);
        if (!isTarget(destHost) || (excluded && excluded.includes(dest))) continue;
        const inResults = !!el.closest('#rso, #search, #center_col, #main');
        const hasTitle = !!el.querySelector('h3, [role="heading"]');
        cands.push({ el, dest, view, inResults, title: hasTitle, method: 'link' });
    }

    // Signal 2: Google mobile/desktop breadcrumb or <cite> whose domain EXACTLY matches TARGETS
    // (used when Google wraps the card click in a JS handler or #/internal URL).
    if (!cands.length) {
        for (const el of document.querySelectorAll('cite, span, div')) {
            const txt = (el.textContent || '').trim();
            if (!txt || txt.length > 180 || !BREADCRUMB_RE.test(txt) || NOT_PREFIX_RE.test(txt.replace(/https?:\/\/(www\.)?/i, '')) || !rendered(el)) continue;
            if (el.closest('#tads, #tadsb, #bottomads, [data-text-ad], [data-ad-slot], [aria-label="Ads"], [aria-label="Sponsored"]')) continue;
            let link = el.closest('a[href], a[ping], [data-href], [data-url], [role="link"]');
            if (!link) {
                let node = el.parentElement;
                for (let i = 0; node && i < 10 && !link; i++, node = node.parentElement) {
                    const titled = Array.from(node.querySelectorAll('a[href], [data-href], [role="link"]'))
                        .filter(a => a.querySelector('h3, [role="heading"]'));
                    if (titled.length === 1) link = titled[0];
                    else if (titled.length > 1) break;
                }
            }
            if (!link || !rendered(link)) continue;
            const dest = destOf(link);
            const h = hostOf(dest);
            if (h && !isGoogle(h) && !isTarget(h)) continue;  // belongs to a different domain
            const finalDest = isTarget(h) ? dest : baseUrl;
            if (excluded && excluded.includes(finalDest)) continue;
            const inResults = !!link.closest('#rso, #search, #center_col, #main');
            cands.push({ el: link, dest: finalDest, view: inView(link), inResults, title: true, method: 'breadcrumb' });
        }
    }

    cands.sort((a, b) => (b.inResults - a.inResults) || (b.title - a.title) || (b.view - a.view));
    const hit = cands[0] || null;
    if (hit) {
        hit.el.setAttribute('data-ca-target', '1');
        hit.el.setAttribute('data-ca-method', hit.method);
    }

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


_ACCEPT_COOKIES_JS = r"""() => {
    document.querySelectorAll('[data-ca-cookie]').forEach(e => e.removeAttribute('data-ca-cookie'));
    const selectors = [
        'button#L2AGLb',
        '#onetrust-accept-btn-handler',
        '.cky-btn-accept',
        '#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll',
        '[data-testid*="accept-cookie"]',
        '[data-testid*="cookie-accept"]',
        'button[id*="accept-cookie"]',
        'button[class*="accept-cookie"]',
        'a[id*="accept-cookie"]',
        'a[class*="accept-cookie"]',
    ];
    const isVis = (el) => {
        if (!el) return false;
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;
        const r = el.getBoundingClientRect();
        return r.width > 10 && r.height > 10;
    };
    const acceptRe = /^(?:✓\s*)?(accept|accept all|accept all cookies|accept cookies|accept & continue|accept and continue|allow all|allow all cookies|allow cookies|i agree|yes, i agree|agree|agree & continue|agree to all|got it|ok, got it|i understand|consent)$/i;
    const cookieBoxRe = /cookie|consent|gdpr|privacy/i;

    const scanRoot = (root, inShadow) => {
        for (const sel of selectors) {
            const el = root.querySelector(sel);
            if (isVis(el)) {
                const label = (el.innerText || el.textContent || el.value || sel).replace(/\s+/g, ' ').trim().slice(0, 40);
                if (inShadow) { el.click(); return { label, clickedInShadow: true }; }
                el.setAttribute('data-ca-cookie', '1');
                return { label, clickedInShadow: false };
            }
        }
        for (const el of root.querySelectorAll('button, a, [role="button"], input[type="button"], input[type="submit"]')) {
            if (!isVis(el)) continue;
            const txt = (el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
            if (!txt || txt.length > 45) continue;
            const inCookieBox = !!el.closest('[class*="cookie" i], [id*="cookie" i], [class*="consent" i], [id*="consent" i], [class*="gdpr" i], [id*="gdpr" i], [role="dialog"]');
            if (acceptRe.test(txt) || (inCookieBox && (/^(ok|okay|continue|yes)$/i.test(txt) || (cookieBoxRe.test(el.className + ' ' + el.id) && /accept|allow|agree/i.test(txt))))) {
                if (inShadow) { el.click(); return { label: txt, clickedInShadow: true }; }
                el.setAttribute('data-ca-cookie', '1');
                return { label: txt, clickedInShadow: false };
            }
        }
        for (const host of root.querySelectorAll('*')) {
            if (host.shadowRoot) {
                const hit = scanRoot(host.shadowRoot, true);
                if (hit) return hit;
            }
        }
        return null;
    };
    return scanRoot(document, false);
}"""


def _click_marked_cookie(driver) -> bool:
    try:
        els = driver.find_elements(By.CSS_SELECTOR, "[data-ca-cookie='1']")
        if not els:
            return False
        el = els[0]
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'instant'});", el)
            time.sleep(0.25)
            ActionChains(driver).move_to_element(el).pause(0.2).click().perform()
        except Exception:
            try:
                el.click()
            except Exception:
                driver.execute_script("arguments[0].click();", el)
        return True
    except Exception:
        return False


def accept_cookies_if_present(driver, say_fn=None, label: str = "") -> bool:
    """Accept cookie/consent banners on Google or the target website and log when clicked."""
    prefix = f"{label} " if label else ""
    try:
        hit = _eval_js(driver, _ACCEPT_COOKIES_JS)
        if isinstance(hit, dict) and hit.get("label"):
            if hit.get("clickedInShadow") or _click_marked_cookie(driver):
                if say_fn:
                    say_fn(f"{prefix}🍪 Accepted cookies (clicked '{hit['label']}')")
                time.sleep(0.5)
                return True
    except Exception:
        pass

    # Check common consent iframes (Google / CMP)
    try:
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe[src*='consent'], iframe[id*='sp_message_iframe'], iframe[title*='consent' i]")
        for fr in frames[:3]:
            try:
                driver.switch_to.frame(fr)
                hit = _eval_js(driver, _ACCEPT_COOKIES_JS)
                clicked = bool(isinstance(hit, dict) and hit.get("label") and (hit.get("clickedInShadow") or _click_marked_cookie(driver)))
                driver.switch_to.default_content()
                if clicked:
                    if say_fn:
                        say_fn(f"{prefix}🍪 Accepted cookies in iframe (clicked '{hit['label']}')")
                    time.sleep(0.5)
                    return True
            except Exception:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
    except Exception:
        pass
    return False


def _dismiss_consent(driver, say_fn=None, label: str = ""):
    accept_cookies_if_present(driver, say_fn=say_fn, label=label)


def human_type_google_search(
    driver,
    geo: dict,
    keyword: str,
    say_fn=None,
    stop_event: threading.Event | None = None,
    headless: bool = False,
) -> None:
    """
    Open the Google homepage and type the keyword character-by-character into the
    search input field so Google treats it as natural human input (reducing CAPTCHAs).
    """
    say = say_fn or (lambda _m: None)
    host = (geo or {}).get("google_host") or "www.google.com"
    # Genuine human mobile search starts on the clean Google homepage (no ?hl=&gl= bot params)
    home_url = f"https://{host}/"

    def check_stop():
        if stop_event is not None and stop_event.is_set():
            raise AuditStopped()

    check_stop()
    
    # Add random delay before navigation (like opening a new tab)
    time.sleep(random.uniform(0.5, 1.2))
    
    try:
        driver.get(home_url)
        _wait_ready(driver, 25.0)
    except SeleniumTimeoutError as nav_err:
        raise ProxyBlocked(f"Google homepage did not load via this proxy (timeout): {str(nav_err)[:120]}")
    except SeleniumError as nav_err:
        raise ProxyBlocked(f"Google homepage navigation error: {str(nav_err)[:160]}")

    # Natural pause after page load (reading/orienting)
    time.sleep(random.uniform(1.2, 2.3))
    check_stop()
    _dismiss_consent(driver, say_fn=say)
    reason = detect_google_block(driver)
    if reason:
        raise ProxyBlocked(reason)
    if not handle_captcha_if_present(driver, say, max_wait=120, stop_event=stop_event, headless=headless):
        raise ProxyBlocked("CAPTCHA was not solved in time")

    search_box = None
    try:
        search_box = WebDriverWait(driver, 12).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, "textarea[name='q'], input[name='q']"))
        )
    except Exception:
        pass

    if search_box is None:
        # Fallback if homepage search box is unavailable
        search_url = build_search_url(geo, keyword, 0)
        driver.get(search_url)
        _wait_ready(driver, 25.0)
    else:
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", search_box)
        except Exception:
            pass
        
        # Natural mouse movement before clicking search box
        try:
            # Move cursor around a bit first (natural hesitation)
            ActionChains(driver).move_by_offset(
                random.randint(10, 40), 
                random.randint(10, 40)
            ).pause(random.uniform(0.15, 0.35)).perform()
            
            # Reset mouse position (Selenium limitation workaround)
            ActionChains(driver).move_by_offset(
                -random.randint(10, 40), 
                -random.randint(10, 40)
            ).perform()
            
            # Now move to search box with slight pause
            ActionChains(driver).move_to_element(search_box).pause(
                random.uniform(0.3, 0.6)
            ).click().perform()
        except Exception:
            search_box.click()
        
        # Delay after clicking (cursor blinks in input)
        time.sleep(random.uniform(0.4, 0.8))
        
        try:
            search_box.clear()
        except Exception:
            pass

        # Type with realistic variable delays
        for idx_ch, ch in enumerate(keyword):
            check_stop()
            search_box.send_keys(ch)
            
            # Variable typing speed - more realistic
            if ch == " ":
                # Longer pause after space (natural word break)
                time.sleep(random.uniform(0.25, 0.45))
            elif ch in ",.;:!?":
                # Slight pause after punctuation
                time.sleep(random.uniform(0.20, 0.38))
            elif idx_ch > 0 and keyword[idx_ch-1:idx_ch+1].isupper() and idx_ch % 2 == 0:
                # Caps lock or shift key (slight delay)
                time.sleep(random.uniform(0.12, 0.25))
            elif idx_ch > 0 and idx_ch % random.randint(5, 9) == 0:
                # Occasional mid-word thinking pause
                time.sleep(random.uniform(0.22, 0.42))
            else:
                # Normal character typing
                # 60% fast, 30% medium, 10% slow
                r = random.random()
                if r < 0.6:
                    time.sleep(random.uniform(0.08, 0.15))
                elif r < 0.9:
                    time.sleep(random.uniform(0.15, 0.28))
                else:
                    time.sleep(random.uniform(0.30, 0.55))

        # Let Google autocomplete settle - humans glance at suggestions
        time.sleep(random.uniform(0.9, 1.6))
        
        # Sometimes accidentally click a suggestion, then continue (10% chance)
        if random.random() < 0.1 and not headless:
            try:
                # Move mouse down as if checking suggestions
                ActionChains(driver).move_by_offset(0, random.randint(30, 60)).pause(
                    random.uniform(0.2, 0.4)
                ).perform()
                time.sleep(random.uniform(0.3, 0.6))
                # Move back to search box area
                ActionChains(driver).move_by_offset(0, -random.randint(30, 60)).perform()
            except Exception:
                pass
        
        search_box.send_keys(Keys.RETURN)

        # Wait for Google to navigate to the search results page
        end = time.monotonic() + 15.0
        while time.monotonic() < end:
            check_stop()
            try:
                if "/search" in (driver.current_url or "").lower() or driver.find_elements(By.CSS_SELECTOR, "#search, #rso"):
                    break
            except Exception:
                pass
            time.sleep(0.25)
        _wait_ready(driver, 25.0)
        
        # Natural pause after results load (looking at page)
        time.sleep(random.uniform(1.0, 1.8))

    check_stop()
    _dismiss_consent(driver, say_fn=say)
    reason = detect_google_block(driver)
    if reason:
        raise ProxyBlocked(reason)
    if not handle_captcha_if_present(driver, say, max_wait=120, stop_event=stop_event, headless=headless):
        raise ProxyBlocked("CAPTCHA was not solved in time")


def advance_to_next_google_page(
    driver,
    geo: dict,
    keyword: str,
    next_page_num: int,
    say_fn=None,
    stop_event: threading.Event | None = None,
    headless: bool = False,
) -> None:
    """Click Google's 'Next' button when available, falling back to the page URL."""
    say = say_fn or (lambda _m: None)
    clicked_next = False
    for sel in ("a#pnnext", "a[aria-label='Next page']", "a[aria-label*='Next']"):
        try:
            els = driver.find_elements(By.CSS_SELECTOR, sel)
            if els and els[0].is_displayed():
                driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", els[0])
                time.sleep(random.uniform(0.4, 0.8))
                els[0].click()
                clicked_next = True
                break
        except Exception:
            continue

    if not clicked_next:
        next_url = build_search_url(geo, keyword, (next_page_num - 1) * 10)
        try:
            driver.get(next_url)
        except SeleniumTimeoutError as nav_err:
            raise ProxyBlocked(f"Google page {next_page_num} timed out: {str(nav_err)[:120]}")
        except SeleniumError as nav_err:
            raise ProxyBlocked(f"Google page {next_page_num} error: {str(nav_err)[:160]}")

    _wait_ready(driver, 25.0)
    if stop_event is not None and stop_event.is_set():
        raise AuditStopped()
    _dismiss_consent(driver, say_fn=say)
    reason = detect_google_block(driver)
    if reason:
        raise ProxyBlocked(reason)
    if not handle_captcha_if_present(driver, say, max_wait=120, stop_event=stop_event, headless=headless):
        raise ProxyBlocked("CAPTCHA was not solved in time")


def wait_for_results_loaded(driver, timeout_ms: int = 20000) -> bool:
    """Wait until the Google results page is fully loaded and its DOM has stopped changing."""
    timeout_s = max(1.0, timeout_ms / 1000.0)
    _wait_ready(driver, timeout_s)
    has_results = True
    try:
        WebDriverWait(driver, timeout_s).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "#search, #rso, #center_col, #main"))
        )
    except Exception:
        has_results = False
    # Settle: link count stable across two checks
    last = -1
    for _ in range(12):
        try:
            n = driver.execute_script("return document.querySelectorAll('a[href]').length")
        except Exception:
            break
        if n == last and n > 0:
            break
        last = n
        time.sleep(0.4)
    return has_results


def _snapshot(driver, excluded_list, target_info: dict | None = None):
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
            snap = _eval_js(driver, _SNAPSHOT_JS, payload)
            snap["error"] = False
            return snap
        except Exception:
            time.sleep(0.5)  # DOM was mid-navigation/re-render; retry
    # Could not read the page: say so, so the scan retries instead of
    # treating it as "end of results" and skipping the rest of the page.
    return {"found": False, "dest": "", "inView": False, "method": "", "candidates": 0,
            "visibleLinks": 0, "mentions": [], "scrollY": 0, "atBottom": False, "error": True}


# Scroll one single website result at a time and wait until the scroll and DOM settle.
_SCROLL_AND_SETTLE_JS = r"""async () => {
    const sleep = (ms) => new Promise(r => setTimeout(r, ms));
    const before = Math.round(window.scrollY);
    let step = 120;
    const headings = Array.from(document.querySelectorAll('#rso h3, #search h3, #main h3, [role="heading"]'));
    for (const h of headings) {
        const r = h.getBoundingClientRect();
        if (r.height > 4 && r.top > 95 && r.top <= 360) {
            step = Math.max(85, Math.min(180, Math.round(r.top - 75)));
            break;
        }
    }
    window.scrollBy({top: step, behavior: 'smooth'});
    let last = -1, same = 0;
    const t0 = performance.now();
    while (performance.now() - t0 < 1200) {          // scroll finished?
        await sleep(70);
        const y = Math.round(window.scrollY);
        if (y === last) { if (++same >= 2) break; } else { same = 0; last = y; }
    }
    let links = -1;
    for (let i = 0; i < 6; i++) {                     // DOM stopped changing?
        const n = document.querySelectorAll('a[href]').length;
        if (n === links) break;
        links = n;
        await sleep(120);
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
    driver,
    say_fn,
    label: str,
    excluded: set | None = None,
    max_snapshots: int = 150,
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
        driver.execute_script("window.scrollTo(0, 0)")
        time.sleep(0.3)
    except Exception:
        pass

    stalled = 0
    snap = None
    errors = 0
    for snap_no in range(1, max_snapshots + 1):
        snap = _snapshot(driver, excluded_list, target_info=t_info)
        when = "after load, before scrolling" if snap_no == 1 else f"after scroll #{snap_no - 1}"
        if snap.get("error"):
            errors += 1
            say_fn(f"{label} 📸 Snapshot #{snap_no} ({when}) could not read the page — retrying")
            if errors >= 3:
                break
            time.sleep(0.8)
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
                grew = _eval_async_js(driver, _WAIT_FOR_MORE_JS, 2500)
                if isinstance(grew, dict) and grew.get("error"):
                    grew = False
            except Exception:
                grew = False
            snap = _snapshot(driver, excluded_list, target_info=t_info)
            if snap["found"]:
                say_fn(f"{label} 📸 Snapshot #{snap_no + 1} (bottom, after lazy load): TARGET FOUND via "
                       f"{snap['method']} → {snap['dest']}")
                return snap["dest"], snap_no + 1
            if not grew and snap["atBottom"] and not snap.get("error"):
                break

        try:
            moved = _eval_async_js(driver, _SCROLL_AND_SETTLE_JS)
            if not isinstance(moved, dict) or "before" not in moved:
                time.sleep(0.6)
                continue
            before, after = moved["before"], moved["after"]
        except Exception:
            time.sleep(0.6)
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


def open_marked_target(driver, dest: str | None = None, referer: str | None = None,
                       say_fn=None, wait_s: float = 15.0, target_info: dict | None = None):
    """
    Scroll to and click the element tagged by the last snapshot. Returns the
    window handle showing the target website (same tab or new tab), or None.

    Strict: the element is re-checked right before the click, and it is clicked
    ONLY if its real destination is the exact target host. Any tab that ends up
    on another website is closed. The target is reached only by clicking the
    Google result: if the click does not navigate, None is returned and the
    caller searches again. The target URL is never opened directly.
    """
    say = say_fn or (lambda _m: None)
    t_info = target_info or normalize_target(dest or BASE_URL)
    allowed = t_info.get("allowed_hosts", ALLOWED_HOSTS)
    orig_handle = driver.current_window_handle
    handles_before = set(driver.window_handles)

    els = driver.find_elements(By.CSS_SELECTOR, "[data-ca-target='1']")
    # Google may re-render the results between the snapshot and the click, which
    # drops the marker. Re-scan instead of giving up on a result that is there.
    if not els:
        try:
            again = _snapshot(driver, [], target_info=t_info)
            if again.get("found"):
                say(f"    results re-rendered — target re-located: {again['dest']}")
                dest = again["dest"]
                els = driver.find_elements(By.CSS_SELECTOR, "[data-ca-target='1']")
        except Exception:
            pass

    if not els:
        return None
    el = els[0]

    if not dest or not is_allowed_site(dest, allowed):
        say(f"    🚫 Not clicking: {dest or 'link'} is not {t_info.get('root')}")
        return None
    try:
        raw_vals = driver.execute_script(
            """const e = arguments[0];
               return {
                   method: e.getAttribute('data-ca-method') || '',
                   urls: [e.getAttribute('href'), e.getAttribute('data-href'), e.getAttribute('data-url'),
                          e.getAttribute('data-lpage'), e.getAttribute('data-original-click-url'), e.getAttribute('ping')].filter(Boolean)
               };""",
            el,
        ) or {}
    except Exception:
        raw_vals = {}
    try:
        cur_u = driver.current_url or ""
    except Exception:
        cur_u = ""
    method = raw_vals.get("method", "")
    resolved_urls = [resolve_click_destination(u, cur_u) for u in raw_vals.get("urls", [])]
    matching_dest = next((u for u in resolved_urls if is_allowed_site(u, allowed)), "")
    external_wrong = next(
        (u for u in resolved_urls if u.startswith(("http://", "https://")) and not is_allowed_site(u, allowed) and not is_google_internal_host(urlparse(u).hostname or "")),
        "",
    )
    if external_wrong and not matching_dest:
        say(f"    🚫 Not clicking: marked result really points to {external_wrong}, not {t_info.get('root')}")
        return None
    if not matching_dest and method != "breadcrumb":
        say(f"    🚫 Not clicking: marked result really points to an unknown page, not {t_info.get('root')}")
        return None

    def close_offsite_tabs():
        for h in list(driver.window_handles):
            if h == orig_handle or h in handles_before:
                continue
            try:
                driver.switch_to.window(h)
                u = driver.current_url or ""
                if u.startswith("http") and not is_allowed_site(u, allowed):
                    driver.close()
            except Exception:
                pass
        try:
            if orig_handle in driver.window_handles:
                driver.switch_to.window(orig_handle)
        except Exception:
            pass

    def reached():
        close_offsite_tabs()
        for h in list(driver.window_handles):
            if h not in handles_before:
                try:
                    driver.switch_to.window(h)
                    if is_allowed_site(driver.current_url or "", allowed):
                        return h
                except Exception:
                    pass
        try:
            if orig_handle in driver.window_handles:
                driver.switch_to.window(orig_handle)
                if is_allowed_site(driver.current_url or "", allowed):
                    return orig_handle
        except Exception:
            pass
        return None

    def wait_reach(seconds: float):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(0.4)
            r = reached()
            if r:
                return r
        return None

    # 1) Real click on the verified result
    try:
        driver.execute_script(
            "arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});",
            el,
        )
        time.sleep(0.7)
        el.click()
    except Exception:
        say("    click was intercepted — retrying with a DOM click")
        try:
            driver.execute_script("arguments[0].click();", el)
        except Exception:
            pass
    r = wait_reach(wait_s)
    if r:
        return r

    # 2) DOM click (if we are still on the results page)
    try:
        cur_host = urlparse(driver.current_url or "").hostname or ""
    except Exception:
        cur_host = ""
    if is_google_internal_host(cur_host):
        try:
            el2 = driver.find_elements(By.CSS_SELECTOR, "[data-ca-target='1']")
            if el2:
                driver.execute_script("arguments[0].click();", el2[0])
                r = wait_reach(8)
                if r:
                    return r
        except Exception:
            pass

    # Close any stray tabs the clicks opened
    for h in list(driver.window_handles):
        if h not in handles_before:
            try:
                driver.switch_to.window(h)
                driver.close()
            except Exception:
                pass
    try:
        if orig_handle in driver.window_handles:
            driver.switch_to.window(orig_handle)
    except Exception:
        pass

    # No direct opening of the target: report the failed click so the caller
    # searches again and reaches the site only through a real Google click.
    say(f"    click did not navigate to {dest} — not opening it directly")
    return None


_TOPUP_LOCK = threading.Lock()
_WORKER_TOPUP_LOCKS: dict[int, threading.Lock] = {}
TOPUP_BATCH = 15      # how many new proxies to fetch for shared top-ups
WIN_TOPUP_BATCH = 6   # smaller fast batch per window so Chrome launches quickly
MAX_TOPUPS_PER_RUN = 50


def _get_worker_topup_lock(worker_id: int | None) -> threading.Lock:
    if worker_id is None:
        return _TOPUP_LOCK
    with _TOPUP_LOCK:
        lock = _WORKER_TOPUP_LOCKS.get(worker_id)
        if lock is None:
            lock = threading.Lock()
            _WORKER_TOPUP_LOCKS[worker_id] = lock
        return lock


def _lease_fresh_proxy(
    proxy_manager,
    say,
    label: str,
    stop_event: threading.Event,
    topups: list,
    worker_id: int | None = None,
    worker_count: int = 1,
):
    """
    Lease a proxy whose IP has not been used by any earlier search in this cycle.
    When worker_id is provided, each window fetches from and leases exclusively
    from its own dedicated proxy source(s) without interfering with other windows.
    If every IP for this window has been used, fetch more from its assigned sources.
    """
    if not hasattr(proxy_manager, "acquire_fresh_proxy"):
        return proxy_manager.acquire_unique_proxy(timeout=15.0)

    src_labels = []
    if worker_id is not None and hasattr(proxy_manager, "describe_window_sources"):
        try:
            src_labels = proxy_manager.describe_window_sources(worker_id, worker_count)
        except Exception:
            src_labels = []
    src_desc = f" from [{', '.join(src_labels)}]" if src_labels else ""

    def _unused_count() -> int:
        try:
            return proxy_manager.unused_ip_count(worker_id=worker_id)
        except TypeError:
            return proxy_manager.unused_ip_count()

    def _acquire() -> tuple[str, dict] | None:
        try:
            return proxy_manager.acquire_fresh_proxy(timeout=3.0, worker_id=worker_id)
        except TypeError:
            return proxy_manager.acquire_fresh_proxy(timeout=3.0)

    wlock = _get_worker_topup_lock(worker_id)
    for _ in range(4):
        if stop_event.is_set():
            return None
        leased = _acquire()
        if leased:
            return leased
        with wlock:
            if _unused_count() > 0:
                continue
            if stop_event.is_set():
                return None
            with _TOPUP_LOCK:
                topups[0] += 1
                tu_num = topups[0]
            batch_size = WIN_TOPUP_BATCH if worker_id is not None else TOPUP_BATCH
            say(f"{label} Fetching {batch_size} fresh IPs{src_desc} (top-up #{tu_num})...")
            try:
                try:
                    res = proxy_manager.refresh(
                        target_valid=batch_size,
                        merge=True,
                        worker_id=worker_id,
                        worker_count=worker_count,
                    )
                except TypeError:
                    res = proxy_manager.refresh(target_valid=batch_size, merge=True)
                say(f"{label} Top-up added {_unused_count()} unused IPs{src_desc} "
                    f"(pool now {res.get('valid', '?')}).")
            except Exception as err:
                say(f"{label} Proxy top-up note: {err}")

            # If fresh online sources yielded no unused IPs for this window, recycle its healthy IPs
            if _unused_count() == 0 and hasattr(proxy_manager, "recycle_used_ips"):
                try:
                    recycled = proxy_manager.recycle_used_ips(worker_id=worker_id)
                except TypeError:
                    recycled = proxy_manager.recycle_used_ips()
                if recycled > 0:
                    say(f"{label} ♻️ Recycled {recycled} healthy non-blocked IPs{src_desc} so cycles never run out.")

    # Final fallback: acquire any currently idle unique IP
    return proxy_manager.acquire_unique_proxy(timeout=12.0)


def _wander_target_site(
    driver,
    guard: SiteGuard,
    start_url: str,
    allowed: list[str],
    base_url: str,
    seconds_per_page: int,
    worker_label: str,
    say,
    nap,
    check_stop,
) -> None:
    """
    Human-like site wandering:
    - Slowly scrolls down and up (supports both window and inner SPA scroll containers)
    - Prioritizes and clicks 'HOT' marked IPOs, IPO list rows/cards, and feature pages
    - Switches to newly opened target-domain tabs if an IPO opens in a new tab
    - Scrolls each newly opened page down and up slowly and inspects IPO graphs/charts
    - Strictly keeps the browser on the target domain via SiteGuard
    """
    wander_deadline = time.monotonic() + seconds_per_page
    visited_urls = {start_url.split("#")[0].rstrip("/")}
    clicked_ipo_keys: set[str] = set()
    last_good_url = start_url

    _RAF_GLIDE_JS = r"""async (arg) => {
        const delta = arg.delta || 0;
        const duration = Math.max(250, arg.duration || 850);
        const se = document.scrollingElement || document.documentElement;
        const candidates = [];
        if (se) candidates.push(se);
        if (document.documentElement && document.documentElement !== se) candidates.push(document.documentElement);
        if (document.body && document.body !== se) candidates.push(document.body);
        for (const el of document.querySelectorAll('main, #root, #app, div, section')) {
            const cs = getComputedStyle(el);
            if (/(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 20) {
                candidates.push(el);
            }
        }
        let targetEl = null, startY = 0, maxY = 0;
        for (const el of candidates) {
            const m = el.scrollHeight - el.clientHeight;
            if (m <= 20) continue;
            const cur = el.scrollTop;
            if ((delta > 0 && cur < m - 2) || (delta < 0 && cur > 2)) {
                targetEl = el;
                startY = cur;
                maxY = m;
                break;
            }
        }
        if (!targetEl) {
            return { moved: false, before: 0, after: 0, maxY: 0 };
        }
        const goalY = Math.max(0, Math.min(startY + delta, maxY));
        const dist = goalY - startY;
        if (Math.abs(dist) < 2) {
            return { moved: false, before: Math.round(startY), after: Math.round(startY), maxY: Math.round(maxY) };
        }
        const ease = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
        await new Promise((resolve) => {
            const t0 = performance.now();
            const step = (now) => {
                const p = Math.min(1, (now - t0) / duration);
                targetEl.scrollTop = startY + dist * ease(p);
                if (p < 1) {
                    requestAnimationFrame(step);
                } else {
                    resolve();
                }
            };
            requestAnimationFrame(step);
        });
        const afterY = Math.round(targetEl.scrollTop);
        return { moved: afterY !== Math.round(startY), before: Math.round(startY), after: afterY, maxY: Math.round(maxY) };
    }"""

    _RAF_CENTER_EL_JS = r"""async (el) => {
        if (!el) return;
        const r = el.getBoundingClientRect();
        const dy = (r.top + r.height / 2) - (window.innerHeight / 2);
        if (Math.abs(dy) < 40) return;
        const se = document.scrollingElement || document.documentElement;
        let scroller = se;
        if (!se || se.scrollHeight <= window.innerHeight + 20) {
            for (const c of document.querySelectorAll('main, #root, #app, div, section')) {
                const cs = getComputedStyle(c);
                if (/(auto|scroll)/.test(cs.overflowY) && c.scrollHeight > c.clientHeight + 20 && c.contains(el)) {
                    scroller = c;
                    break;
                }
            }
        }
        if (!scroller) return;
        const startY = scroller.scrollTop;
        const maxY = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
        const goalY = Math.max(0, Math.min(startY + dy, maxY));
        const dist = goalY - startY;
        const ease = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
        await new Promise((resolve) => {
            const t0 = performance.now();
            const dur = 480;
            const step = (now) => {
                const p = Math.min(1, (now - t0) / dur);
                scroller.scrollTop = startY + dist * ease(p);
                if (p < 1) requestAnimationFrame(step);
                else resolve();
            };
            requestAnimationFrame(step);
        });
    }"""

    def slow_scroll_page(down_steps: int = 3, up_steps: int = 2):
        """Native 60fps cubic-eased slow glide down and back up the page."""
        for _ in range(down_steps):
            if time.monotonic() >= wander_deadline:
                return
            check_stop()
            delta = random.randint(240, 380)
            dur = random.randint(850, 1250)
            res = _eval_async_js(driver, _RAF_GLIDE_JS, {"delta": delta, "duration": dur}) or {}
            nap(random.randint(450, 800))
            if guard.ensure_on_target(driver, last_good_url):
                return
            if not res.get("moved"):
                break

        for _ in range(up_steps):
            if time.monotonic() >= wander_deadline:
                return
            check_stop()
            delta = -random.randint(240, 380)
            dur = random.randint(850, 1250)
            res = _eval_async_js(driver, _RAF_GLIDE_JS, {"delta": delta, "duration": dur}) or {}
            nap(random.randint(400, 750))
            if guard.ensure_on_target(driver, last_good_url):
                return
            if not res.get("moved") or res.get("after", 0) <= 5:
                break

    _COLLECT_WANDER_JS = r"""(arg) => {
        const allowed = (arg.allowed || []).map(h => h.toLowerCase());
        const visited = new Set(arg.visited || []);
        const clickedKeys = new Set(arg.clickedKeys || []);
        const baseUrl = arg.baseUrl || location.origin;

        document.querySelectorAll('[data-ca-w]').forEach(e => e.removeAttribute('data-ca-w'));
        document.querySelectorAll('[data-ca-chart]').forEach(e => e.removeAttribute('data-ca-chart'));

        const isVisible = (el) => {
            const cs = getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;
            const r = el.getBoundingClientRect();
            return r.width > 4 && r.height > 4;
        };
        const isAllowedUrl = (u) => {
            try {
                const p = new URL(u, location.href);
                if (!/^https?:$/.test(p.protocol)) return false;
                const h = p.hostname.toLowerCase().replace(/[.]$/, '');
                return allowed.includes(h);
            } catch (e) { return false; }
        };
        const isHot = (txt, cls) => /\bhot\b|🔥|\blive\b|\btrending\b/i.test((txt || '') + ' ' + (cls || ''));

        const hotIpos = [], ipos = [], buttons = [], links = [];
        let chartCount = 0;

        // Tag visible charts/graphs
        for (const c of document.querySelectorAll("canvas, svg[class*='chart'], svg[class*='recharts'], [class*='chart'], [class*='graph'], [id*='chart'], [id*='graph'], [class*='apexcharts']")) {
            if (chartCount >= 5) break;
            if (!isVisible(c)) continue;
            const r = c.getBoundingClientRect();
            if (r.width >= 120 && r.height >= 80) {
                c.setAttribute('data-ca-chart', String(chartCount));
                chartCount++;
            }
        }

        // Collect links (fast single pass in DOM)
        for (const a of document.querySelectorAll('a[href]')) {
            if (!isVisible(a)) continue;
            const raw = (a.getAttribute('href') || '').trim();
            if (!raw || /^(javascript:|mailto:|tel:)/i.test(raw)) continue;
            if (/(apple\.com|google\.com|linkedin\.com|play\.google|twitter\.com|facebook\.com)/i.test(raw)) continue;
            if (a.hasAttribute('download')) continue;

            if (raw.startsWith('#') && raw.length > 2) {
                const key = location.href.split('#')[0] + raw;
                if (!visited.has(key) && links.length < 15) {
                    const tag = 'lnk-' + links.length;
                    a.setAttribute('data-ca-w', tag);
                    links.push({ tag, key, isSection: true, label: (a.innerText || raw).trim().slice(0, 35) });
                }
                continue;
            }
            let full;
            try { full = new URL(raw, location.href).href; } catch (e) { continue; }
            const clean = full.split('#')[0].replace(/\/$/, '');
            if (!isAllowedUrl(clean) || visited.has(clean)) continue;

            const txt = (a.innerText || '').replace(/\s+/g, ' ').trim();
            const parentTxt = a.parentElement ? (a.parentElement.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120) : txt;
            const cls = a.className || '';
            const combined = txt + ' ' + parentTxt;

            if (isHot(combined, cls) && hotIpos.length < 12) {
                const tag = 'hot-' + hotIpos.length;
                a.setAttribute('data-ca-w', tag);
                hotIpos.push({ tag, key: clean, isSection: false, label: '🔥 HOT IPO: ' + (txt || clean).slice(0, 35) });
            } else if ((/ipo/i.test(clean) || /ipo/i.test(combined) || a.closest('table, tbody')) && ipos.length < 15) {
                const tag = 'ipo-' + ipos.length;
                a.setAttribute('data-ca-w', tag);
                ipos.push({ tag, key: clean, isSection: false, label: 'IPO: ' + (txt || clean).slice(0, 35) });
            } else if (links.length < 15) {
                const tag = 'lnk-' + links.length;
                a.setAttribute('data-ca-w', tag);
                links.push({ tag, key: clean, isSection: false, label: (txt || clean).slice(0, 35) });
            }
        }

        // Collect clickable IPO cards/rows without <a>
        for (const row of document.querySelectorAll("table tbody tr, [role='row'], [class*='ipo'][role='button'], [class*='ipo-card'], [data-href*='ipo'], div[class*='cursor-pointer']")) {
            if (!isVisible(row)) continue;
            if (row.querySelector('a[href]')) continue;
            const txt = (row.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60);
            if (!txt || clickedKeys.has(txt)) continue;
            const cls = row.className || '';
            if (isHot(txt, cls) && hotIpos.length < 12) {
                const tag = 'hot-' + hotIpos.length;
                row.setAttribute('data-ca-w', tag);
                hotIpos.push({ tag, key: txt, isSection: false, label: '🔥 HOT IPO row: ' + txt.slice(0, 35) });
            } else if (/ipo|ltd|limited|gmp|sme|mainboard/i.test(txt) && ipos.length < 15) {
                const tag = 'ipo-' + ipos.length;
                row.setAttribute('data-ca-w', tag);
                ipos.push({ tag, key: txt, isSection: false, label: 'IPO row: ' + txt.slice(0, 35) });
            }
        }

        // Collect safe interactive buttons / tabs (avoid auth/submit/close)
        for (const btn of document.querySelectorAll("button, [role='tab'], [role='button']")) {
            if (buttons.length >= 12) break;
            if (!isVisible(btn) || btn.disabled) continue;
            const txt = (btn.innerText || '').replace(/\s+/g, ' ').trim();
            if (!txt || txt.length > 40 || clickedKeys.has('btn:' + txt)) continue;
            if (/sign\s*in|log\s*in|sign\s*up|register|submit|close|dismiss|accept|reject|cookie/i.test(txt)) continue;
            const tag = 'btn-' + buttons.length;
            btn.setAttribute('data-ca-w', tag);
            buttons.push({ tag, key: 'btn:' + txt, isSection: true, label: 'Button: ' + txt.slice(0, 30) });
        }

        return { hotIpos, ipos, buttons, links, chartCount };
    }"""

    def inspect_graphs_on_page(chart_count: int):
        if chart_count <= 0 or wander_deadline - time.monotonic() < 2.5:
            return
        try:
            idx = random.randint(0, min(chart_count - 1, 3))
            els = driver.find_elements(By.CSS_SELECTOR, f"[data-ca-chart='{idx}']")
            if els:
                say(f"{worker_label} 📊 Inspecting IPO chart / graph...")
                driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'instant'});", els[0])
                nap(random.randint(1200, 2200))
                guard.ensure_on_target(driver, last_good_url)
        except AuditStopped:
            raise
        except Exception:
            pass

    # Initial slow scroll down & up on the landing page
    say(f"{worker_label} 👇 Scrolling landing page slowly down and up...")
    slow_scroll_page(down_steps=3, up_steps=2)
    accept_cookies_if_present(driver, say_fn=say, label=worker_label)

    clicks_done = 0
    while time.monotonic() < wander_deadline:
        check_stop()
        if wander_deadline - time.monotonic() <= 2.5:
            break

        try:
            cur_url = driver.current_url or base_url
            scan = _eval_js(
                driver,
                _COLLECT_WANDER_JS,
                {
                    "allowed": allowed,
                    "visited": list(visited_urls),
                    "clickedKeys": list(clicked_ipo_keys),
                    "baseUrl": base_url,
                },
            ) or {}
            inspect_graphs_on_page(scan.get("chartCount", 0))
            if wander_deadline - time.monotonic() <= 2.5:
                break

            hot = scan.get("hotIpos") or []
            ipos = scan.get("ipos") or []
            btns = scan.get("buttons") or []
            lnks = scan.get("links") or []

            # Pick: HOT IPO first, then IPO list item, then alternate buttons and links (1-2+ clicks)
            if hot:
                choice = random.choice(hot[:6])
            elif ipos and (clicks_done == 0 or not btns or random.random() < 0.55):
                choice = random.choice(ipos[:8])
            elif btns and (clicks_done % 2 == 1 or not lnks):
                choice = random.choice(btns[:8])
            elif lnks:
                choice = random.choice(lnks[:10])
            else:
                slow_scroll_page(down_steps=2, up_steps=2)
                continue

            els = driver.find_elements(By.CSS_SELECTOR, f"[data-ca-w='{choice['tag']}']")
            if not els:
                slow_scroll_page(down_steps=2, up_steps=1)
                continue
            target_el = els[0]
            target_key = choice["key"]
            is_section = choice.get("isSection", False)

            say(f"{worker_label} 🖱️ Clicking {choice['label']}...")
            handles_before = set(driver.window_handles)
            prev_url = cur_url

            try:
                _eval_async_js(driver, _RAF_CENTER_EL_JS, target_el)
                nap(280)
                ActionChains(driver).move_to_element(target_el).pause(0.15).click().perform()
            except Exception:
                try:
                    target_el.click()
                except Exception:
                    try:
                        driver.execute_script("arguments[0].click();", target_el)
                    except Exception:
                        pass

            clicks_done += 1
            nap(1100)

            handles_after = list(driver.window_handles)
            new_handles = [h for h in handles_after if h not in handles_before]
            if new_handles:
                for nh in new_handles:
                    try:
                        driver.switch_to.window(nh)
                        if is_allowed_site(driver.current_url or "", allowed):
                            break
                    except Exception:
                        pass

            if not is_section:
                _wait_ready(driver, 12.0)
                accept_cookies_if_present(driver, say_fn=say, label=worker_label)

            if not guard.ensure_on_target(driver, last_good_url):
                last_good_url = driver.current_url or last_good_url
            if target_key.startswith("http"):
                visited_urls.add(target_key)
            else:
                clicked_ipo_keys.add(target_key)

            new_url = driver.current_url or prev_url
            say(f"{worker_label} 📄 Active page: {new_url} — scrolling up and down slowly...")
            slow_scroll_page(down_steps=3, up_steps=2)
        except AuditStopped:
            raise
        except Exception as w_err:
            say(f"{worker_label} Wander notice: {w_err}")
            nap(800)


def _run_window_wander_worker(
    driver,
    guard: SiteGuard,
    start_url: str,
    allowed: list[str],
    base_url: str,
    seconds_per_page: int,
    worker_id: int,
    say,
    nap,
    check_stop,
) -> None:
    """Run wandering in a dedicated per-window worker thread so concurrent windows never block each other."""
    err_holder: list[Exception] = []

    def _runner():
        try:
            _wander_target_site(
                driver=driver,
                guard=guard,
                start_url=start_url,
                allowed=allowed,
                base_url=base_url,
                seconds_per_page=seconds_per_page,
                worker_label=f"[Win #{worker_id + 1}]",
                say=say,
                nap=nap,
                check_stop=check_stop,
            )
        except Exception as exc:
            err_holder.append(exc)

    t = threading.Thread(target=_runner, name=f"WanderWorker-Win{worker_id + 1}", daemon=True)
    t.start()
    t.join(timeout=max(10.0, seconds_per_page + 20.0))
    if err_holder:
        raise err_holder[0]


_POSTHOG_TAG_JS = r"""
const payload = arguments[0] || {};
if (window.__qa_ph_tagged) return "already_tagged";
const applyTag = (ph) => {
    try {
        if (typeof ph.register === "function") {
            ph.register({
                traffic_type: "qa_automation",
                qa_worker: payload.worker || "",
                qa_computer: payload.computer || "",
                qa_keyword: payload.keyword || "",
            });
        }
        if (typeof ph.capture === "function") {
            ph.capture("qa_automation_visit", {
                traffic_type: "qa_automation",
                run_type: "automation",
                keyword: payload.keyword || "",
                worker: payload.worker || "",
                computer: payload.computer || "",
                device_model: payload.device_model || "",
                proxy_ip: payload.proxy_ip || "",
                source: payload.source || "google_organic",
            });
        }
        window.__qa_ph_tagged = true;
        return true;
    } catch (e) {
        return false;
    }
};
if (window.posthog && typeof window.posthog.capture === "function") {
    return applyTag(window.posthog) ? "tagged" : "error";
}
// PostHog may still be loading asynchronously; poll quietly in background for up to 8s
if (!window.__qa_ph_polling) {
    window.__qa_ph_polling = true;
    let tries = 0;
    const timer = setInterval(() => {
        tries += 1;
        if (window.__qa_ph_tagged || tries > 32) {
            clearInterval(timer);
            return;
        }
        if (window.posthog && typeof window.posthog.capture === "function") {
            if (applyTag(window.posthog)) clearInterval(timer);
        }
    }, 250);
}
return "polling";
"""


def _tag_posthog_session(
    driver,
    allowed_hosts,
    *,
    keyword: str,
    worker_label: str,
    computer_label: str,
    device_model: str,
    proxy_ip: str,
    search_first: bool,
    say_fn=None,
) -> None:
    """
    Tag the target site's PostHog session (register traffic_type='qa_automation' +
    capture 'qa_automation_visit'). Runs ONLY on allowed target hosts, never on Google.
    """
    try:
        cur = driver.current_url or ""
        if not is_allowed_site(cur, allowed_hosts):
            return
        payload = {
            "keyword": keyword or "",
            "worker": worker_label,
            "computer": computer_label or "",
            "device_model": device_model,
            "proxy_ip": proxy_ip,
            "source": "google_organic" if search_first else "direct",
        }
        result = driver.execute_script(_POSTHOG_TAG_JS, payload)
        if say_fn and result == "tagged":
            say_fn(f"{worker_label} 📊 Tagged PostHog session (qa_automation_visit | keyword='{keyword or 'direct'}')")
        elif say_fn and result == "polling":
            say_fn(f"{worker_label} 📊 Waiting for PostHog to load so session can be tagged (qa_automation_visit)...")
    except Exception:
        pass


def _execute_worker_task(
    worker_id: int,
    task_idx: int,
    total_tasks: int,
    current_task: dict,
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
    computer_label: str = "",
) -> bool:
    stop_event = stop_event or threading.Event()
    topups = topups if topups is not None else [0]
    t_info = target_info or normalize_target(current_task.get("url") or BASE_URL)
    allowed = t_info.get("allowed_hosts", ALLOWED_HOSTS)

    def check_stop():
        if stop_event.is_set():
            raise AuditStopped()

    def nap(ms: int):
        """Sleep in small slices so the Stop button reacts quickly."""
        end = time.monotonic() + ms / 1000.0
        while True:
            check_stop()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.25))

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
            proxy_manager,
            say,
            f"[Win #{worker_id + 1}]",
            stop_event,
            topups,
            worker_id=worker_id,
            worker_count=concurrent_workers,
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

        driver = None
        started = time.monotonic()

        try:
            src_label = proxy_detail.get("source_label") or ""
            src_tag = f" [src: {src_label}]" if src_label else ""
            say(
                f"[Win #{worker_id + 1} | {model_name}] Keyword ({task_idx}/{total_tasks}): '{target_kw or 'direct'}' "
                f"via {ip_kind} IP {proxy_ip} ({proxy_loc}){src_tag}"
            )

            driver = create_chrome_driver(
                model_name=model_name,
                proxy=proxy,
                geo_kwargs=context_geo_kwargs(geo),
                headless=headless,
                win_rect=(win_x, win_y, win_w, win_h),
                page_load_timeout=35,
            )
            # Only Google + the exact target website may ever remain open in this window
            guard = install_navigation_guard(driver, allowed, lambda m: say(f"[Win #{worker_id + 1}]{m}"))

            def google_goto(url: str):
                """Open a Google URL; raise ProxyBlocked on Forbidden / error / not-secure pages."""
                check_stop()
                try:
                    driver.get(url)
                    _wait_ready(driver, 25.0)
                except SeleniumTimeoutError as nav_err:
                    raise ProxyBlocked(f"Google did not load via this proxy (timeout): {str(nav_err)[:120]}")
                except SeleniumError as nav_err:
                    raise ProxyBlocked(f"Google navigation error: {str(nav_err)[:160]}")
                check_stop()
                _dismiss_consent(driver, say_fn=say, label=f"[Win #{worker_id + 1}]")
                reason = detect_google_block(driver)
                if reason:
                    raise ProxyBlocked(reason)
                if not handle_captcha_if_present(
                    driver, say, max_wait=120, stop_event=stop_event, headless=headless
                ):
                    raise ProxyBlocked("CAPTCHA was not solved in time")

            found_site = False
            found_on = ""
            if search_first and target_kw:
                try:
                    say(f"[Win #{worker_id + 1}] Typing '{target_kw}' letter-by-letter on Google ({geo['google_host']}, gl={geo['gl']})...")
                    for search_page_num in range(1, search_depth + 1):
                        check_stop()
                        label = f"[Win #{worker_id + 1}] [Google p{search_page_num}]"
                        if search_page_num == 1:
                            human_type_google_search(
                                driver, geo, target_kw, say_fn=say, stop_event=stop_event, headless=headless
                            )
                        else:
                            advance_to_next_google_page(
                                driver, geo, target_kw, search_page_num, say_fn=say, stop_event=stop_event, headless=headless
                            )
                        search_url = driver.current_url or build_search_url(geo, target_kw, (search_page_num - 1) * 10)

                        say(f"{label} Waiting for results to fully load...")
                        if not wait_for_results_loaded(driver):
                            check_stop()
                            reason = detect_google_block(driver)
                            if reason:
                                raise ProxyBlocked(reason)
                            say(f"{label} No results container found (blocked or empty). Trying next page.")
                            continue

                        excluded: set[str] = set()
                        click_fails: dict[str, int] = {}
                        for _click_try in range(4):
                            check_stop()
                            hit = scan_results_for_target(driver, say, label, excluded, target_info=t_info)
                            if not hit:
                                break
                            dest, snap_no = hit
                            say(f"{label} 🎯 Clicking {dest} (seen in snapshot #{snap_no})...")
                            orig_handle = driver.current_window_handle
                            landing_handle = open_marked_target(driver, dest=dest, referer=search_url, say_fn=say, target_info=t_info)
                            if landing_handle is not None:
                                if landing_handle != orig_handle:
                                    try:
                                        driver.switch_to.window(orig_handle)
                                        driver.close()
                                    except Exception:
                                        pass
                                    try:
                                        driver.switch_to.window(landing_handle)
                                    except Exception:
                                        pass
                                found_site = True
                                found_on = f"Google p{search_page_num} · snapshot #{snap_no}"
                                say(f"[Win #{worker_id + 1}] ✅ Target opened: {driver.current_url}")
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
                            wait_for_results_loaded(driver)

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
                driver.get(requested_url)

            say(f"[Win #{worker_id + 1}] Waiting for the target page to fully load...")
            _wait_ready(driver, 30.0)
            accept_cookies_if_present(driver, say_fn=say, label=f"[Win #{worker_id + 1}]")
            nap(1200)

            final_url = driver.current_url
            if not is_allowed_site(final_url, allowed):
                raise RuntimeError(f"Domain mismatch / external redirect detected: {final_url}")

            _tag_posthog_session(
                driver,
                allowed,
                keyword=target_kw,
                worker_label=f"[Win #{worker_id + 1}]",
                computer_label=computer_label,
                device_model=model_name,
                proxy_ip=proxy_ip,
                search_first=search_first,
                say_fn=say,
            )

            title = driver.title
            status = 200 if found_site else "loaded"

            links = driver.execute_script(
                "return Array.from(document.querySelectorAll('a[href]')).map(a => a.href).filter(Boolean);"
            ) or []
            same_site_links = [h for h in links if is_allowed_site(h, allowed)]
            button_count = len(driver.find_elements(By.CSS_SELECTOR, "button, input[type=button], input[type=submit]"))
            form_count = len(driver.find_elements(By.CSS_SELECTOR, "form"))

            matched_kws = []
            if keywords:
                try:
                    body_text = (driver.execute_script("return document.body ? document.body.innerText : ''") or "").lower()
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

            # Launch a dedicated wander worker thread for this opened window
            say(f"[Win #{worker_id + 1}] Wandering {final_url} for {seconds_per_page} seconds (dedicated worker)...")
            _run_window_wander_worker(
                driver=driver,
                guard=guard,
                start_url=final_url,
                allowed=allowed,
                base_url=t_info["base_url"],
                seconds_per_page=seconds_per_page,
                worker_id=worker_id,
                say=say,
                nap=nap,
                check_stop=check_stop,
            )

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
            if hasattr(proxy_manager, "mark_blocked"):
                proxy_manager.mark_blocked(proxy)
            say(f"[Win #{worker_id + 1}] ⛔ Google blocked / human-verify via {proxy_ip} ({exc}). "
                f"Closing window and retrying '{target_kw}' with another IP "
                f"(attempt {attempt}/{MAX_PROXY_ATTEMPTS + MAX_SEARCH_ROUNDS})...")
        except SeleniumTimeoutError as exc:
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
                if driver:
                    driver.quit()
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
    """Resolve and cache Chrome / ChromeDriver once before concurrent workers launch."""
    dp, bp = _resolve_chrome_paths()
    if dp and os.path.exists(dp):
        return True
    if say_fn:
        say_fn("⚙️ Selenium Manager will resolve Chrome/ChromeDriver automatically on first launch.")
    return True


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
                computer_label=computer_label,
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
        time.sleep(random.uniform(2.0, 3.5))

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
