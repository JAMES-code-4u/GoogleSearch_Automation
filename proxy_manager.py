"""
Free-only proxy pool utility with two geo modes.

  * LOCAL mode         -> only Indian (IN) exit IPs are kept.
  * INTERNATIONAL mode -> only foreign (non-IN) exit IPs are kept.

Scrapes public proxy lists, validates connectivity rapidly using lightweight IP
services (ip-api.com, ipify), filters by the selected mode, and supplies proxies
(plus a matching browser "search profile": locale, timezone, geolocation and the
Google host) to the Selenium WebDriver runners.

Multi-computer runs: give each computer a slot ("computer N of M"). Every IP is
owned by exactly one slot (stable hash of the IP), so computers running at the
same time never use the same proxy IP. No server or shared folder is needed.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import logging
import platform
import random
import threading
import time
import uuid
from typing import Optional
from urllib.parse import quote_plus, urlparse

import requests
import urllib3

# Suppress insecure HTTPS warnings when validating public proxies
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

log = logging.getLogger("free_proxy_manager")

MODE_LOCAL = "local"
MODE_INTERNATIONAL = "international"
MODES = (MODE_LOCAL, MODE_INTERNATIONAL)
MODE_LABELS = {
    MODE_LOCAL: "Local (India IPs)",
    MODE_INTERNATIONAL: "International (Foreign IPs)",
}

HOME_COUNTRY = "IN"

# ip-api fields requested during validation (timezone/lat/lon feed the browser profile)
_IP_API_FIELDS = "status,country,countryCode,city,isp,query,timezone,lat,lon"


def normalize_mode(mode: str | None) -> str:
    m = (mode or "").strip().lower()
    if m in ("international", "intl", "foreign", "global"):
        return MODE_INTERNATIONAL
    return MODE_LOCAL


def _ip_of(proxy: str, details: dict | None) -> str:
    details = details or {}
    return (
        details.get("ip")
        or urlparse(proxy).hostname
        or proxy.replace("http://", "").replace("https://", "").split(":")[0]
    )


def _source_label(url: str) -> str:
    """Short human-readable name for a proxy source URL."""
    u = (url or "").lower()
    if "proxifly" in u:
        return "proxifly/IN" if "/in/" in u else "proxifly/global"
    if "proxyscrape.com/v2" in u:
        proto = "https" if "protocol=https" in u else "http"
        return f"proxyscrape-v2/{proto}"
    if "proxyscrape.com/v3" in u:
        return "proxyscrape-v3/IN" if "country=in" in u else "proxyscrape-v3"
    if "geonode.com" in u:
        page = "p2" if "page=2" in u else "p1"
        scope = "IN" if "country=in" in u else "global"
        return f"geonode-{page}/{scope}"
    if "proxy-list.download" in u:
        proto = "https" if "type=https" in u else "http"
        scope = "/IN" if "country=in" in u else ""
        return f"proxy-list.download/{proto}{scope}"
    if "openproxylist.xyz" in u:
        return "openproxylist.xyz"
    if "vakhov" in u:
        return "vakhov"
    if "kangproxy" in u:
        return "KangProxy"
    if "mmpx12" in u:
        return "mmpx12"
    if "thespeedx" in u:
        return "TheSpeedX"
    if "monosans" in u:
        return "monosans"
    if "ercindedeoglu" in u:
        return "ErcinDedeoglu"
    if "clarketm" in u:
        return "clarketm"
    if "sunny9577" in u:
        return "sunny9577"
    if "roosterkid" in u:
        return "roosterkid"
    if "zaeem20" in u:
        return "Zaeem20"
    if "prxchk" in u:
        return "prxchk"
    return urlparse(url).netloc or url[:30]


MAX_COMPUTERS = 50


def _machine_seed() -> int:
    """Stable per-PC seed so even unconfigured PCs vary their source/candidate order."""
    raw = f"{platform.node()}:{uuid.getnode()}".encode("utf-8", errors="ignore")
    return int.from_bytes(hashlib.blake2b(raw, digest_size=4).digest(), "big")


_MACHINE_SEED = _machine_seed()
_GEO_CACHE: dict[str, dict] = {}
_GEO_CACHE_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# Polite source fetching, so many computers on a short schedule (e.g. every
# 5 min) do not hammer or get banned by the same free proxy-list websites.
#   * each list is reused for SOURCE_CACHE_TTL instead of re-downloaded every run
#   * a list that answers 429 / 403 / 5xx / errors is paused (Retry-After or
#     exponential back-off) and its last good copy is used meanwhile
#   * requests are spread out with a small random delay
#   * direct ip-api.com lookups are rate-limited below its 45/min free limit
# ---------------------------------------------------------------------------
SOURCE_CACHE_TTL = 600        # scheduled/manual refresh: reuse a list for 10 min
TOPUP_CACHE_TTL = 120         # mid-run top-up: lists may be re-read after 2 min
SOURCE_STALE_MAX = 3600       # a paused list may serve a copy up to 1 h old
SOURCE_BACKOFF_BASE = 60      # first pause after a failure (seconds)
SOURCE_BACKOFF_MAX = 1800     # longest pause (30 min)
SOURCE_FETCH_JITTER = 0.15    # small random delay before each list request (seconds)
SOURCE_HTTP_TIMEOUT = 4.0     # fail fast on slow/dead proxy-list endpoints
_RATE_LIMIT_STATUSES = {403, 408, 425, 429, 500, 502, 503, 504}


class _SourceCache:
    """Process-wide cache + back-off state for the public proxy-list URLs."""

    def __init__(self):
        self._lock = threading.Lock()
        self._items: dict[str, tuple[float, list[str]]] = {}
        self._cooldown: dict[str, tuple[float, int]] = {}  # url -> (until, fail_count)

    def fresh(self, url: str, max_age: float) -> Optional[list[str]]:
        with self._lock:
            hit = self._items.get(url)
            if hit and time.time() - hit[0] < max_age:
                return hit[1]
        return None

    def stale(self, url: str) -> list[str]:
        with self._lock:
            hit = self._items.get(url)
            if hit and time.time() - hit[0] < SOURCE_STALE_MAX:
                return hit[1]
        return []

    def cooling_down(self, url: str) -> float:
        """Seconds left in this source's pause (0 if it may be fetched)."""
        with self._lock:
            until, _ = self._cooldown.get(url, (0.0, 0))
        return max(0.0, until - time.time())

    def store(self, url: str, items: list[str]):
        with self._lock:
            self._items[url] = (time.time(), items)
            self._cooldown.pop(url, None)

    def fail(self, url: str, retry_after: Optional[float] = None) -> float:
        with self._lock:
            _, fails = self._cooldown.get(url, (0.0, 0))
            fails += 1
            wait = retry_after if retry_after else SOURCE_BACKOFF_BASE * (2 ** (fails - 1))
            wait = min(SOURCE_BACKOFF_MAX, max(10.0, wait)) * random.uniform(1.0, 1.25)
            self._cooldown[url] = (time.time() + wait, fails)
            return wait


SOURCE_CACHE = _SourceCache()


class _RateLimiter:
    """Simple sliding-window limiter (thread-safe) for direct ip-api.com calls."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._lock = threading.Lock()
        self._stamps: list[float] = []
        self._paused_until = 0.0

    def pause(self, seconds: float):
        with self._lock:
            self._paused_until = max(self._paused_until, time.time() + seconds)

    def acquire(self, timeout: float) -> bool:
        deadline = time.time() + timeout
        while True:
            with self._lock:
                now = time.time()
                self._stamps = [t for t in self._stamps if now - t < 60]
                if now >= self._paused_until and len(self._stamps) < self.per_minute:
                    self._stamps.append(now)
                    return True
                wait = max(self._paused_until - now, 60 - (now - self._stamps[0]) if self._stamps else 0.5)
            if time.time() + min(wait, 0.5) > deadline:
                return False
            time.sleep(min(max(wait, 0.05), 0.5))


# ip-api.com free tier allows 45 requests/min per caller IP; stay safely below it
IP_API_DIRECT_LIMITER = _RateLimiter(per_minute=35)


def _retry_after_seconds(resp) -> Optional[float]:
    try:
        val = resp.headers.get("Retry-After")
        return float(val) if val else None
    except Exception:
        return None


def ip_in_slot(ip: str, slot_index: int, slot_count: int) -> bool:
    """True if this IP belongs to computer slot_index (0-based) of slot_count.
    Uses a stable hash so every computer computes the same split."""
    if slot_count <= 1:
        return True
    digest = hashlib.sha1((ip or "").strip().lower().encode("utf-8")).hexdigest()
    return int(digest, 16) % slot_count == slot_index


def search_profile(details: dict | None, mode: str = MODE_LOCAL) -> dict:
    """
    Browser + Google settings that match where the proxy actually exits, so the
    search is performed "from" that location.

    Returns keys: locale, timezone_id, geolocation, google_host, gl, location_label.
    """
    details = details or {}
    mode = normalize_mode(mode)
    cc = (details.get("country_code") or "").upper()
    country = details.get("country") or ""
    city = details.get("city") or ""

    if mode == MODE_LOCAL:
        lat = details.get("lat")
        lon = details.get("lon")
        return {
            "locale": "en-IN",
            "timezone_id": details.get("timezone") or "Asia/Kolkata",
            "geolocation": {
                "latitude": float(lat) if lat is not None else 19.0760,
                "longitude": float(lon) if lon is not None else 72.8777,
            },
            "google_host": "www.google.co.in",
            "gl": "in",
            "location_label": f"{city}, {country or 'India'}" if city else (country or "India"),
        }

    # International: follow the proxy's own country; English UI keeps result parsing stable.
    lat = details.get("lat")
    lon = details.get("lon")
    profile = {
        "locale": "en-US",
        "timezone_id": details.get("timezone") or "UTC",
        "geolocation": None,
        "google_host": "www.google.com",
        "gl": cc.lower() if cc else "us",
        "location_label": ", ".join(x for x in (city, country) if x) or "International",
    }
    if lat is not None and lon is not None:
        profile["geolocation"] = {"latitude": float(lat), "longitude": float(lon)}
    return profile


def build_search_url(profile: dict, keyword: str, start: int = 0) -> str:
    """Google search URL for the given profile (country-specific host + gl, English UI)."""
    host = (profile or {}).get("google_host") or "www.google.com"
    gl = (profile or {}).get("gl") or ""
    url = f"https://{host}/search?q={quote_plus(keyword)}&hl=en"
    if gl:
        url += f"&gl={gl}"
    if start:
        url += f"&start={int(start)}"
    return url


def context_geo_kwargs(profile: dict) -> dict:
    """Browser locale/timezone/geolocation kwargs derived from a search profile."""
    kwargs = {
        "locale": profile.get("locale") or "en-US",
        "timezone_id": profile.get("timezone_id") or "UTC",
    }
    if profile.get("geolocation"):
        kwargs["geolocation"] = profile["geolocation"]
        kwargs["permissions"] = ["geolocation"]
    return kwargs


_DATACENTER_ISP_TOKENS = (
    "amazon", "aws", "microsoft", "azure", "google", "digitalocean", "linode",
    "vultr", "ovh", "hetzner", "oracle", "alibaba", "tencent", "contabo",
    "choopa", "scaleway", "leaseweb", "clouvider", "kamatera", "akamai",
)


def _is_datacenter_isp(isp: str) -> bool:
    low = (isp or "").lower()
    return any(tok in low for tok in _DATACENTER_ISP_TOKENS)


class FreeProxyManager:
    # Dedicated India-specific proxy sources (LOCAL mode) — 12+ distinct feeds
    # so 10 devices can each fetch from their own assigned source(s) without collision.
    INDIA_SOURCES = [
        "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/IN/data.txt",
        "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=10000&country=IN&ssl=all&anonymity=all",
        "https://api.proxyscrape.com/v3/free-proxy-list/get?request=displayproxies&protocol=http&proxy_format=ipport&format=text&country=IN",
        "https://proxylist.geonode.com/api/proxy-list?country=IN&protocols=http%2Chttps&limit=100&page=1&sort_by=lastChecked&sort_type=desc",
        "https://proxylist.geonode.com/api/proxy-list?country=IN&protocols=http%2Chttps&limit=100&page=2&sort_by=lastChecked&sort_type=desc",
        "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=https&timeout=10000&country=IN",
        "https://www.proxy-list.download/api/v1/get?type=http&country=IN",
        "https://www.proxy-list.download/api/v1/get?type=https&country=IN",
        "https://api.openproxylist.xyz/http.txt",
        "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/http.txt",
        "https://raw.githubusercontent.com/officialputuid/KangProxy/KangProxy/http/http.txt",
        "https://raw.githubusercontent.com/mmpx12/proxy-list/master/http.txt",
    ]

    # Worldwide sources (INTERNATIONAL mode, and LOCAL-mode top-up) — 14+ distinct feeds
    GLOBAL_SOURCES = [
        "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
        "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
        "https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/http.txt",
        "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
        "https://api.proxyscrape.com/v3/free-proxy-list/get?request=displayproxies&protocol=http&proxy_format=ipport&format=text",
        "https://proxylist.geonode.com/api/proxy-list?protocols=http%2Chttps&limit=150&page=1&sort_by=lastChecked&sort_type=desc",
        "https://proxylist.geonode.com/api/proxy-list?protocols=http%2Chttps&limit=150&page=2&sort_by=lastChecked&sort_type=desc",
        "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
        "https://raw.githubusercontent.com/sunny9577/proxy-scraper/master/generated/http_proxies.txt",
        "https://raw.githubusercontent.com/roosterkid/openproxylist/main/HTTPS_RAW.txt",
        "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/http.txt",
        "https://raw.githubusercontent.com/prxchk/proxy-list/main/http.txt",
        "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=10000&ssl=all&anonymity=all",
        "https://www.proxy-list.download/api/v1/get?type=http",
    ]

    def __init__(
        self,
        timeout: float = 3.0,
        max_candidates: int = 1200,
        workers: int = 100,
        mode: str | None = None,
        country_filter: str | None = None,
    ):
        self.timeout = timeout
        self.max_candidates = max_candidates
        self.workers = workers
        # Back-compat: country_filter="IN" == local mode
        if mode is None:
            mode = MODE_LOCAL if (country_filter or "IN").upper() == HOME_COUNTRY else MODE_INTERNATIONAL
        self.mode = normalize_mode(mode)
        self._pool: list[str] = []
        self._proxy_details: dict[str, dict] = {}
        self._in_use_ips: set[str] = set()
        self._in_use_proxies: set[str] = set()
        self._assigned_keyword_ips: set[str] = set()
        self._assigned_keyword_proxies: set[str] = set()
        self._keyword_proxies: dict[str, tuple[str, dict]] = {}
        # IPs already used by a search in the current run - never handed out again
        self._run_used_ips: set[str] = set()
        self._run_used_proxies: set[str] = set()
        self._lock = threading.Lock()
        self._rr = 0
        self.last_refresh: Optional[float] = None
        # Multi-computer split: this computer only uses IPs in its own slot
        self.slot_index = 0
        self.slot_count = 1

    # ------------------------------------------------------------------ mode

    @property
    def country_filter(self) -> str:
        """Kept for compatibility: 'IN' in local mode, '!IN' in international mode."""
        return HOME_COUNTRY if self.mode == MODE_LOCAL else f"!{HOME_COUNTRY}"

    @property
    def mode_label(self) -> str:
        return MODE_LABELS[self.mode]

    def set_mode(self, mode: str) -> bool:
        """
        Switch between LOCAL and INTERNATIONAL. Clears the pool and all leases so
        proxies from the previous mode are never used. Returns True if it changed.
        """
        new_mode = normalize_mode(mode)
        with self._lock:
            if new_mode == self.mode:
                return False
            self.mode = new_mode
            self._clear_pool_locked()
            return True

    def _clear_pool_locked(self):
        self._pool = []
        self._proxy_details = {}
        self._in_use_ips.clear()
        self._in_use_proxies.clear()
        self._assigned_keyword_ips.clear()
        self._assigned_keyword_proxies.clear()
        self._keyword_proxies.clear()
        self._run_used_ips.clear()
        self._run_used_proxies.clear()
        self._rr = 0
        self.last_refresh = None

    # ------------------------------------------------------- multi-computer

    def set_slot(self, computer_number: int, total_computers: int) -> bool:
        """
        Set which share of the IPs this computer uses: computer_number (1-based)
        of total_computers. Clears the pool when it changes, because the old
        pool may hold IPs that now belong to another computer. Returns True if changed.
        """
        total = max(1, min(int(total_computers), MAX_COMPUTERS))
        number = max(1, min(int(computer_number), total))
        with self._lock:
            if (number - 1, total) == (self.slot_index, self.slot_count):
                return False
            self.slot_index, self.slot_count = number - 1, total
            self._clear_pool_locked()
            return True

    @property
    def slot_label(self) -> str:
        """e.g. 'Computer 2 of 3', or '' when only one computer is used."""
        if self.slot_count <= 1:
            return ""
        return f"Computer {self.slot_index + 1} of {self.slot_count}"

    def _ip_in_my_slot(self, ip: str) -> bool:
        return ip_in_slot(ip, self.slot_index, self.slot_count)

    def _country_allowed(self, country_code: str) -> bool:
        cc = (country_code or "").upper()
        if not cc:
            return False
        if self.mode == MODE_LOCAL:
            return cc == HOME_COUNTRY
        return cc != HOME_COUNTRY

    def search_profile_for(self, proxy: str | None) -> dict:
        details = self._proxy_details.get(proxy, {}) if proxy else {}
        return search_profile(details, self.mode)

    # ------------------------------------------------------------ scraping

    @staticmethod
    def _parse_source(url: str, resp) -> list[str]:
        """All proxies in one list response, in the order the list gives them."""
        out: list[str] = []
        if "geonode.com" in url:
            try:
                for item in resp.json().get("data", []):
                    ip = item.get("ip")
                    port = item.get("port")
                    protocols = item.get("protocols", ["http"])
                    proto = "https" if "https" in protocols else "http"
                    if ip and port:
                        out.append(f"{proto}://{ip}:{port}")
            except Exception:
                pass
            return out

        for line in resp.text.splitlines():
            candidate = line.strip()
            if not candidate:
                continue
            if candidate.startswith(("http://", "https://")):
                out.append(candidate)
            elif candidate.count(":") == 1:
                host, port = candidate.rsplit(":", 1)
                if host and port.isdigit() and 1 <= int(port) <= 65535:
                    out.append(f"http://{host}:{port}")
        return out

    def _source_items(self, url: str, max_age: float) -> list[str]:
        """One list's proxies: cached copy if recent, else a polite fetch with back-off."""
        cached = SOURCE_CACHE.fresh(url, max_age)
        if cached is not None:
            return cached
        if SOURCE_CACHE.cooling_down(url) > 0:
            return SOURCE_CACHE.stale(url)
        if SOURCE_FETCH_JITTER > 0:
            time.sleep(random.uniform(0, SOURCE_FETCH_JITTER))
        try:
            r = requests.get(url, timeout=SOURCE_HTTP_TIMEOUT, headers={"User-Agent": "Mozilla/5.0"})
        except Exception:
            wait = SOURCE_CACHE.fail(url)
            log.info("proxy list %s unreachable; pausing it %.0fs", url, wait)
            return SOURCE_CACHE.stale(url)
        if r.status_code in _RATE_LIMIT_STATUSES or not r.ok:
            wait = SOURCE_CACHE.fail(url, _retry_after_seconds(r))
            log.info("proxy list %s answered %s; pausing it %.0fs", url, r.status_code, wait)
            return SOURCE_CACHE.stale(url)
        items = self._parse_source(url, r)
        if items:
            SOURCE_CACHE.store(url, items)
            return items
        SOURCE_CACHE.fail(url)
        return SOURCE_CACHE.stale(url)

    def _fetch_sources(self, sources: list[str], found: set[str], line_limit: int | None = None,
                       max_age: float = SOURCE_CACHE_TTL, source_map: dict[str, str] | None = None):
        map_lock = threading.Lock()

        def fetch(url: str):
            try:
                items = self._source_items(url, max_age)
                chosen = items[:line_limit] if line_limit else items
                with map_lock:
                    found.update(chosen)
                    if source_map is not None:
                        for c in chosen:
                            source_map.setdefault(c, url)
            except Exception:
                pass

        # Fetch assigned sources concurrently so windows start fast
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max(len(sources), 1), 8)) as ex:
            list(ex.map(fetch, sources))

    def _sources_for_slot(self, sources: list[str]) -> tuple[list[str], list[str]]:
        """
        Assign each device (slot_index out of slot_count) its own dedicated source(s)
        so 10 devices running at the same interval fetch from different sources
        and never rate-limit or disrupt each other.
        """
        if not sources:
            return [], []
        if self.slot_count <= 1:
            return list(sources), []
        primary = [sources[i] for i in range(self.slot_index, len(sources), self.slot_count)]
        if not primary:
            primary = [sources[self.slot_index % len(sources)]]
        primary_set = set(primary)
        # Rotate secondary sources per slot so even fallback order differs per device
        rotated = [sources[(self.slot_index + k) % len(sources)] for k in range(len(sources))]
        secondary = [u for u in rotated if u not in primary_set]
        return primary, secondary

    def _sources_for_window(
        self,
        sources: list[str],
        worker_id: int | None = None,
        worker_count: int = 1,
    ) -> tuple[list[str], list[str]]:
        """
        Assign each concurrent window its own distinct proxy source(s).
        Combines slot offset (for multi-PC runs) with window partitioning so no two
        windows running side-by-side fetch from the same primary source.
        """
        if not sources:
            return [], []
        if worker_id is None or worker_count <= 1:
            return self._sources_for_slot(sources)

        wid = worker_id % worker_count
        # Rotate sources by device slot so different PCs also start at different feeds
        slot_rotated = [sources[(self.slot_index + k) % len(sources)] for k in range(len(sources))]
        primary = [slot_rotated[i] for i in range(wid, len(slot_rotated), worker_count)]
        if not primary:
            primary = [slot_rotated[wid % len(slot_rotated)]]
        primary_set = set(primary)
        # Secondary fallback rotated uniquely per (slot, window)
        fb_start = (self.slot_index + wid + 1) % len(sources)
        fb_rotated = [sources[(fb_start + k) % len(sources)] for k in range(len(sources))]
        secondary = [u for u in fb_rotated if u not in primary_set]
        return primary, secondary

    def describe_window_sources(self, worker_id: int, worker_count: int = 1) -> list[str]:
        """Short labels of the primary proxy sources assigned to a specific window."""
        sources = self.INDIA_SOURCES if self.mode == MODE_LOCAL else self.GLOBAL_SOURCES
        primary, _ = self._sources_for_window(sources, worker_id=worker_id, worker_count=worker_count)
        return [_source_label(u) for u in primary]

    def scrape_candidates(
        self,
        max_age: float = SOURCE_CACHE_TTL,
        worker_id: int | None = None,
        worker_count: int = 1,
    ) -> list[str]:
        candidates, _ = self.scrape_candidates_with_sources(
            max_age=max_age, worker_id=worker_id, worker_count=worker_count
        )
        return candidates

    def scrape_candidates_with_sources(
        self,
        max_age: float = SOURCE_CACHE_TTL,
        worker_id: int | None = None,
        worker_count: int = 1,
    ) -> tuple[list[str], dict[str, str]]:
        found: set[str] = set()
        source_map: dict[str, str] = {}

        if self.mode == MODE_LOCAL:
            primary_in, secondary_in = self._sources_for_window(
                self.INDIA_SOURCES, worker_id=worker_id, worker_count=worker_count
            )
            self._fetch_sources(primary_in, found, max_age=max_age, source_map=source_map)
            my_slot_count = sum(1 for c in found if self._ip_in_my_slot(urlparse(c).hostname or ""))
            # Only touch secondary lists if this window's own dedicated sources are sparse
            min_primary = 20 if worker_id is not None else 80
            if my_slot_count < min_primary and secondary_in:
                self._fetch_sources(
                    secondary_in[:2] if worker_id is not None else secondary_in,
                    found,
                    max_age=max_age,
                    source_map=source_map,
                )
                my_slot_count = sum(1 for c in found if self._ip_in_my_slot(urlparse(c).hostname or ""))
            # Top up from this window's assigned global lists (validation still enforces IN-only)
            min_global = 40 if worker_id is not None else 120
            if my_slot_count < min_global:
                primary_gl, secondary_gl = self._sources_for_window(
                    self.GLOBAL_SOURCES, worker_id=worker_id, worker_count=worker_count
                )
                self._fetch_sources(primary_gl, found, line_limit=500 if worker_id is not None else 800, max_age=max_age, source_map=source_map)
                my_slot_count = sum(1 for c in found if self._ip_in_my_slot(urlparse(c).hostname or ""))
                if my_slot_count < min_global and secondary_gl:
                    self._fetch_sources(
                        secondary_gl[:2] if worker_id is not None else secondary_gl[:4],
                        found,
                        line_limit=400 if worker_id is not None else 500,
                        max_age=max_age,
                        source_map=source_map,
                    )
        else:
            primary_gl, secondary_gl = self._sources_for_window(
                self.GLOBAL_SOURCES, worker_id=worker_id, worker_count=worker_count
            )
            self._fetch_sources(primary_gl, found, line_limit=1500, max_age=max_age, source_map=source_map)
            my_slot_count = sum(1 for c in found if self._ip_in_my_slot(urlparse(c).hostname or ""))
            min_primary = 40 if worker_id is not None else 150
            if my_slot_count < min_primary and secondary_gl:
                self._fetch_sources(
                    secondary_gl[:2] if worker_id is not None else secondary_gl,
                    found,
                    line_limit=800 if worker_id is not None else 1200,
                    max_age=max_age,
                    source_map=source_map,
                )

        # Keep only proxies whose host belongs to this computer's slot
        candidates = [c for c in found if self._ip_in_my_slot(urlparse(c).hostname or "")]
        wid_seed = (worker_id + 1) * 7919 if worker_id is not None else 0
        rng = random.Random(_MACHINE_SEED ^ wid_seed ^ int(time.time() // 60))
        rng.shuffle(candidates)
        limit = min(self.max_candidates, 300) if worker_id is not None else self.max_candidates
        return candidates[:limit], source_map

    # ---------------------------------------------------------- validation

    def _details_from_geo(self, ip: str, geo: dict) -> dict:
        return {
            "ip": ip,
            "country": geo.get("country", ""),
            "country_code": (geo.get("countryCode") or "").upper(),
            "city": geo.get("city", ""),
            "isp": geo.get("isp", ""),
            "timezone": geo.get("timezone", ""),
            "lat": geo.get("lat"),
            "lon": geo.get("lon"),
        }

    def _validate_one(self, proxy: str) -> Optional[tuple[str, dict]]:
        """
        Validate proxy connectivity via ip-api.com and check that the exit IP's
        country matches the selected mode (IN for local, non-IN for international).
        """
        if not (proxy.startswith("http://") or proxy.startswith("https://")):
            return None

        proxies_dict = {"http": proxy, "https": proxy}
        
        # Rotate through realistic mobile user agents
        user_agents = [
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36",
            "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Mobile Safari/537.36",
            "Mozilla/5.0 (Linux; Android 14; Pixel 8 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36",
            "Mozilla/5.0 (Linux; Android 13; Pixel 7 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Mobile Safari/537.36",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
            "Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Mobile Safari/537.36",
        ]
        headers = {
            "User-Agent": random.choice(user_agents),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "DNT": "1",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1"
        }

        # Fast timeout so dead proxies fail immediately and fast live IPs win
        probe_timeout = min(self.timeout, 2.0)

        # Step 1: ip-api through the proxy (returns exit IP + geo in one call)
        try:
            r = requests.get(
                f"http://ip-api.com/json?fields={_IP_API_FIELDS}",
                proxies=proxies_dict,
                timeout=probe_timeout,
                headers=headers,
                verify=False,
            )
            if r.ok:
                data = r.json()
                if data.get("status", "success") == "success" and data.get("query"):
                    if self._country_allowed(data.get("countryCode", "")):
                        return proxy, self._details_from_geo(data["query"], data)
                    return None  # reachable but wrong country for this mode
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ProxyError, requests.exceptions.ConnectionError):
            return None  # dead/unreachable proxy — skip Step 2 immediately
        except Exception:
            pass

        # Step 2: ipify through the proxy, then cached/multi-provider geo lookup
        try:
            r = requests.get(
                "http://api.ipify.org?format=json",
                proxies=proxies_dict,
                timeout=probe_timeout,
                headers=headers,
                verify=False,
            )
            if r.ok:
                ip = r.json().get("ip")
                if not ip:
                    return None
                with _GEO_CACHE_LOCK:
                    cached_geo = _GEO_CACHE.get(ip)
                if cached_geo:
                    if self._country_allowed(cached_geo.get("countryCode", "")):
                        return proxy, self._details_from_geo(ip, cached_geo)
                    return None

                geo = None
                if IP_API_DIRECT_LIMITER.acquire(timeout=0.5):
                    try:
                        g = requests.get(
                            f"http://ip-api.com/json/{ip}?fields={_IP_API_FIELDS}", timeout=2
                        )
                        if g.status_code == 429:
                            IP_API_DIRECT_LIMITER.pause(_retry_after_seconds(g) or 60)
                        elif g.ok:
                            geo = g.json()
                    except Exception:
                        pass
                # Fallback geo provider so 10 PCs sharing 1 public IP never stall on ip-api 429
                if not geo or geo.get("status") == "fail":
                    try:
                        g2 = requests.get(f"https://ipwho.is/{ip}", timeout=2)
                        if g2.ok:
                            d2 = g2.json()
                            if d2.get("success", True) and d2.get("country_code"):
                                geo = {
                                    "country": d2.get("country", ""),
                                    "countryCode": d2.get("country_code", ""),
                                    "city": d2.get("city", ""),
                                    "isp": (d2.get("connection") or {}).get("isp", ""),
                                    "timezone": (d2.get("timezone") or {}).get("id", ""),
                                    "lat": d2.get("latitude"),
                                    "lon": d2.get("longitude"),
                                }
                    except Exception:
                        pass
                if geo and geo.get("countryCode"):
                    with _GEO_CACHE_LOCK:
                        _GEO_CACHE[ip] = geo
                    if self._country_allowed(geo.get("countryCode", "")):
                        return proxy, self._details_from_geo(ip, geo)
        except Exception:
            pass

        return None

    def refresh(
        self,
        progress_callback=None,
        target_valid: int = 15,
        merge: bool = False,
        keep_on_empty: bool = False,
        worker_id: int | None = None,
        worker_count: int = 1,
    ) -> dict:
        """
        Fetch candidates and validate proxies for the current mode.
        When worker_id is provided, fetches strictly from that window's assigned
        proxy sources and tags every validated proxy with source_worker/source_label.
        merge=True adds the new proxies to the existing pool (used mid-run to top up
        with fresh IPs) instead of replacing it.
        keep_on_empty=True keeps the current pool if this refresh finds nothing
        (e.g. the lists are rate-limited right now) instead of emptying it.
        """
        mode_at_start = self.mode
        candidates, source_map = self.scrape_candidates_with_sources(
            max_age=TOPUP_CACHE_TTL if merge else SOURCE_CACHE_TTL,
            worker_id=worker_id,
            worker_count=worker_count,
        )
        if merge:
            with self._lock:
                known_ips = {_ip_of(p, self._proxy_details.get(p)) for p in self._pool} | set(self._run_used_ips)
                known = set(self._pool) | set(self._run_used_proxies)
            candidates = [c for c in candidates if c not in known and (urlparse(c).hostname or c) not in known_ips]
        valid_proxies = []
        details_map = {}

        val_start = time.monotonic()
        deadline_s = 6.0 if worker_id is not None else 20.0
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(self.workers, max(len(candidates), 1))) as ex:
            futures = [ex.submit(self._validate_one, p) for p in candidates]
            for f in concurrent.futures.as_completed(futures):
                res = f.result()
                # The exit IP must also belong to this computer's slot
                if res and self._ip_in_my_slot(res[1].get("ip", "")):
                    proxy_str, detail = res
                    src_url = source_map.get(proxy_str, "")
                    if src_url:
                        detail["source_url"] = src_url
                        detail["source_label"] = _source_label(src_url)
                    if worker_id is not None:
                        detail["source_worker"] = worker_id
                    valid_proxies.append(proxy_str)
                    details_map[proxy_str] = detail
                    if progress_callback:
                        progress_callback(len(valid_proxies), target_valid)
                    if len(valid_proxies) >= target_valid:
                        ex.shutdown(wait=False, cancel_futures=True)
                        break
                if time.monotonic() - val_start >= deadline_s:
                    ex.shutdown(wait=False, cancel_futures=True)
                    break

        with self._lock:
            if self.mode != mode_at_start:
                # Mode was switched while validating; discard results from the old mode.
                return {"candidates": len(candidates), "valid": 0, "country": self.country_filter,
                        "mode": self.mode, "stale": True}
            kept_previous = False
            if merge:
                combined = list(dict.fromkeys(self._pool + valid_proxies))
                self._proxy_details = {**self._proxy_details, **details_map}
                # Put residential / broadband / mobile ISPs ahead of datacenter IPs
                self._pool = sorted(combined, key=lambda p: _is_datacenter_isp(self._proxy_details.get(p, {}).get("isp", "")))
            elif not valid_proxies and keep_on_empty and self._pool:
                kept_previous = True  # nothing new found: keep the pool we already have
            else:
                self._proxy_details = details_map
                self._pool = sorted(
                    list(dict.fromkeys(valid_proxies)),
                    key=lambda p: _is_datacenter_isp(self._proxy_details.get(p, {}).get("isp", "")),
                )
            self._rr = 0
            if not kept_previous:
                self.last_refresh = time.time()
            countries = sorted({d.get("country_code", "") for d in details_map.values() if d.get("country_code")})
            return {
                "candidates": len(candidates),
                "valid": len(self._pool),
                "country": self.country_filter,
                "mode": self.mode,
                "countries": countries,
                "kept_previous": kept_previous,
            }

    # -------------------------------------------------------------- leasing

    def get_proxy(self) -> Optional[str]:
        """Round-robin proxy selection."""
        with self._lock:
            if not self._pool:
                return None
            proxy = self._pool[self._rr % len(self._pool)]
            self._rr += 1
            return proxy

    def acquire_unique_proxy(self, timeout: float = 12.0) -> Optional[tuple[str, dict]]:
        """
        Thread-safe acquisition of a proxy whose IP is not currently leased by any
        other worker. Returns (proxy_url, details) or None.
        """
        start = time.monotonic()
        while time.monotonic() - start <= timeout:
            with self._lock:
                for proxy in self._pool:
                    details = self._proxy_details.get(proxy, {})
                    ip = _ip_of(proxy, details)
                    if proxy not in self._in_use_proxies and ip not in self._in_use_ips:
                        self._in_use_proxies.add(proxy)
                        self._in_use_ips.add(ip)
                        return proxy, details
            time.sleep(0.4)
        return None

    def release_proxy(self, proxy: str):
        """Release a leased proxy and its IP so other workers can use it."""
        with self._lock:
            self._in_use_proxies.discard(proxy)
            self._in_use_ips.discard(_ip_of(proxy, self._proxy_details.get(proxy)))

    def mark_blocked(self, proxy: str):
        """Evict a burned/CAPTCHA proxy from the active pool so it is not reused."""
        if not proxy:
            return
        with self._lock:
            self._in_use_proxies.discard(proxy)
            ip = _ip_of(proxy, self._proxy_details.get(proxy))
            self._in_use_ips.discard(ip)
            self._pool = [p for p in self._pool if p != proxy]
            self._run_used_proxies.add(proxy)
            if ip:
                self._run_used_ips.add(ip)

    def recycle_used_ips(self, worker_id: int | None = None) -> int:
        """
        Clear the used-IP history (keeping currently in-use IPs locked) so healthy
        pooled IPs can be reused for new cycles when fresh sources are exhausted.
        When worker_id is given, only recycles proxies fetched for that window.
        Returns the number of recycled proxies now available.
        """
        with self._lock:
            if worker_id is None:
                self._run_used_ips.clear()
                self._run_used_proxies.clear()
                return len(self._pool)
            recycled = 0
            for p in self._pool:
                d = self._proxy_details.get(p, {})
                if d.get("source_worker") == worker_id:
                    ip = _ip_of(p, d)
                    if p in self._run_used_proxies or ip in self._run_used_ips:
                        self._run_used_proxies.discard(p)
                        self._run_used_ips.discard(ip)
                        recycled += 1
            return recycled

    def acquire_keyword_proxy(self, keyword: str, timeout: float = 15.0) -> Optional[tuple[str, dict]]:
        """
        Assigns and locks a unique proxy IP (from the current mode's pool) dedicated
        to this keyword. No two keywords share an IP during one run.
        """
        kw_key = (keyword or "").strip().lower()

        start = time.monotonic()
        while time.monotonic() - start <= timeout:
            with self._lock:
                if kw_key in self._keyword_proxies:
                    proxy, details = self._keyword_proxies[kw_key]
                    ip = _ip_of(proxy, details)
                    if proxy not in self._in_use_proxies and ip not in self._in_use_ips:
                        self._in_use_proxies.add(proxy)
                        self._in_use_ips.add(ip)
                        return proxy, details
                else:
                    for proxy in self._pool:
                        details = self._proxy_details.get(proxy, {})
                        ip = _ip_of(proxy, details)
                        if (
                            ip not in self._assigned_keyword_ips
                            and proxy not in self._assigned_keyword_proxies
                            and ip not in self._in_use_ips
                            and proxy not in self._in_use_proxies
                        ):
                            self._assigned_keyword_ips.add(ip)
                            self._assigned_keyword_proxies.add(proxy)
                            self._in_use_ips.add(ip)
                            self._in_use_proxies.add(proxy)
                            self._keyword_proxies[kw_key] = (proxy, details)
                            return proxy, details
            time.sleep(0.3)
        return None

    def replace_keyword_proxy(self, keyword: str, failed_proxy: str | None = None) -> Optional[tuple[str, dict]]:
        """Replace a failed proxy for a keyword with a fresh, never-assigned IP."""
        kw_key = (keyword or "").strip().lower()
        with self._lock:
            self._keyword_proxies.pop(kw_key, None)
            if failed_proxy:
                self._in_use_proxies.discard(failed_proxy)
                f_ip = _ip_of(failed_proxy, self._proxy_details.get(failed_proxy))
                self._in_use_ips.discard(f_ip)
                # Keep the bad IP marked as assigned so no later keyword receives it
                self._assigned_keyword_ips.add(f_ip)
                self._assigned_keyword_proxies.add(failed_proxy)
        return self.acquire_keyword_proxy(keyword)

    def reset_keyword_assignments(self):
        """Reset keyword-to-IP mappings and the used-IP history for a fresh run."""
        with self._lock:
            self._assigned_keyword_ips.clear()
            self._assigned_keyword_proxies.clear()
            self._keyword_proxies.clear()
            self._run_used_ips.clear()
            self._run_used_proxies.clear()

    def acquire_fresh_proxy(
        self,
        timeout: float = 5.0,
        worker_id: int | None = None,
    ) -> Optional[tuple[str, dict]]:
        """
        Lease a proxy whose IP has NOT been used by any search in this run.
        When worker_id is provided, only leases proxies fetched from that window's
        dedicated proxy sources (source_worker == worker_id).
        Every call returns a different IP; once handed out, an IP is never
        returned again until reset_keyword_assignments(). Returns None when
        no unused IP is left (caller should top up the pool with refresh(merge=True)).
        """
        start = time.monotonic()
        while True:
            with self._lock:
                any_unused = False
                for proxy in self._pool:
                    details = self._proxy_details.get(proxy, {})
                    if worker_id is not None and details.get("source_worker") != worker_id:
                        continue
                    ip = _ip_of(proxy, details)
                    if ip in self._run_used_ips or proxy in self._run_used_proxies:
                        continue
                    any_unused = True
                    if proxy not in self._in_use_proxies and ip not in self._in_use_ips:
                        self._run_used_ips.add(ip)
                        self._run_used_proxies.add(proxy)
                        self._in_use_proxies.add(proxy)
                        self._in_use_ips.add(ip)
                        return proxy, details
            # Nothing unused at all -> waiting won't help
            if not any_unused or time.monotonic() - start > timeout:
                return None
            time.sleep(0.3)

    def unused_ip_count(self, worker_id: int | None = None) -> int:
        """How many pool IPs have not been used by a search in this run."""
        with self._lock:
            return sum(
                1 for p in self._pool
                if (worker_id is None or self._proxy_details.get(p, {}).get("source_worker") == worker_id)
                and p not in self._run_used_proxies
                and _ip_of(p, self._proxy_details.get(p)) not in self._run_used_ips
            )

    def get_proxy_info(self, proxy: str) -> dict:
        """Returns verified IP, country, city, timezone and lat/lon for the proxy."""
        with self._lock:
            return self._proxy_details.get(
                proxy,
                {
                    "ip": urlparse(proxy).hostname or proxy,
                    "country": "India" if self.mode == MODE_LOCAL else "",
                    "country_code": HOME_COUNTRY if self.mode == MODE_LOCAL else "",
                    "city": "",
                },
            )

    def status(self) -> dict:
        with self._lock:
            return {
                "mode": self.mode,
                "mode_label": MODE_LABELS[self.mode],
                "computer": self.slot_index + 1,
                "computers": self.slot_count,
                "pool_size": len(self._pool),
                "last_refresh": self.last_refresh,
                "proxies": list(self._pool),
                "country_filter": self.country_filter,
                "countries": sorted({d.get("country_code", "") for d in self._proxy_details.values() if d.get("country_code")}),
                "in_use_count": len(self._in_use_proxies),
                "in_use_ips": list(self._in_use_ips),
                "available_unique": max(0, len(self._pool) - len(self._in_use_proxies)),
            }
