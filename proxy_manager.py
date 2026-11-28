"""
Free-only proxy pool utility with two geo modes.

  * LOCAL mode         -> only Indian (IN) exit IPs are kept.
  * INTERNATIONAL mode -> only foreign (non-IN) exit IPs are kept.

Scrapes public proxy lists, validates connectivity rapidly using lightweight IP
services (ip-api.com, ipify), filters by the selected mode, and supplies proxies
(plus a matching browser "search profile": locale, timezone, geolocation and the
Google host) to the Playwright runners.
"""
from __future__ import annotations

import concurrent.futures
import logging
import random
import threading
import time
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
    """Playwright new_context() kwargs derived from a search profile."""
    kwargs = {
        "locale": profile.get("locale") or "en-US",
        "timezone_id": profile.get("timezone_id") or "UTC",
    }
    if profile.get("geolocation"):
        kwargs["geolocation"] = profile["geolocation"]
        kwargs["permissions"] = ["geolocation"]
    return kwargs


class FreeProxyManager:
    # Dedicated India-specific proxy sources (LOCAL mode)
    INDIA_SOURCES = [
        "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/IN/data.txt",
        "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=10000&country=IN&ssl=all&anonymity=all",
        "https://api.proxyscrape.com/v3/free-proxy-list/get?request=displayproxies&protocol=http&proxy_format=ipport&format=text&country=IN",
        "https://proxylist.geonode.com/api/proxy-list?country=IN&protocols=http%2Chttps&limit=100&page=1&sort_by=lastChecked&sort_type=desc",
    ]

    # Worldwide sources (INTERNATIONAL mode, and LOCAL-mode top-up)
    GLOBAL_SOURCES = [
        "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
        "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
        "https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/http.txt",
        "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
        "https://api.proxyscrape.com/v3/free-proxy-list/get?request=displayproxies&protocol=http&proxy_format=ipport&format=text",
        "https://proxylist.geonode.com/api/proxy-list?protocols=http%2Chttps&limit=150&page=1&sort_by=lastChecked&sort_type=desc",
    ]

    def __init__(
        self,
        timeout: float = 3.0,
        max_candidates: int = 400,
        workers: int = 80,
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
            return True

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
    def _parse_source(url: str, text_or_json, found: set[str], line_limit: int | None = None):
        if "geonode.com" in url:
            try:
                for item in text_or_json.json().get("data", []):
                    ip = item.get("ip")
                    port = item.get("port")
                    protocols = item.get("protocols", ["http"])
                    proto = "https" if "https" in protocols else "http"
                    if ip and port:
                        found.add(f"{proto}://{ip}:{port}")
            except Exception:
                pass
            return

        lines = text_or_json.text.splitlines()
        if line_limit:
            lines = lines[:line_limit]
        for line in lines:
            candidate = line.strip()
            if not candidate:
                continue
            if candidate.startswith(("http://", "https://")):
                found.add(candidate)
            elif candidate.count(":") == 1:
                host, port = candidate.rsplit(":", 1)
                if host and port.isdigit() and 1 <= int(port) <= 65535:
                    found.add(f"http://{host}:{port}")

    def _fetch_sources(self, sources: list[str], found: set[str], line_limit: int | None = None):
        def fetch(url: str):
            try:
                r = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
                if r.ok:
                    self._parse_source(url, r, found, line_limit)
            except Exception:
                pass

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(sources), 10)) as ex:
            list(ex.map(fetch, sources))

    def scrape_candidates(self) -> list[str]:
        found: set[str] = set()

        if self.mode == MODE_LOCAL:
            self._fetch_sources(self.INDIA_SOURCES, found)
            # Top up from global lists (validation still enforces IN-only)
            if len(found) < 100:
                self._fetch_sources(self.GLOBAL_SOURCES, found, line_limit=500)
        else:
            # Global lists; validation rejects any IN exit IP
            self._fetch_sources(self.GLOBAL_SOURCES, found, line_limit=1500)

        candidates = list(found)
        random.shuffle(candidates)
        return candidates[: self.max_candidates]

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
        headers = {
            "User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"
        }

        # Step 1: ip-api through the proxy (returns exit IP + geo in one call)
        try:
            r = requests.get(
                f"http://ip-api.com/json?fields={_IP_API_FIELDS}",
                proxies=proxies_dict,
                timeout=self.timeout,
                headers=headers,
                verify=False,
            )
            if r.ok:
                data = r.json()
                if data.get("status", "success") == "success" and data.get("query"):
                    if self._country_allowed(data.get("countryCode", "")):
                        return proxy, self._details_from_geo(data["query"], data)
                    return None  # reachable but wrong country for this mode
        except Exception:
            pass

        # Step 2: ipify through the proxy, then geo-lookup the IP directly
        try:
            r = requests.get(
                "http://api.ipify.org?format=json",
                proxies=proxies_dict,
                timeout=self.timeout,
                headers=headers,
                verify=False,
            )
            if r.ok:
                ip = r.json().get("ip")
                if ip:
                    geo = requests.get(
                        f"http://ip-api.com/json/{ip}?fields={_IP_API_FIELDS}", timeout=3
                    ).json()
                    if self._country_allowed(geo.get("countryCode", "")):
                        return proxy, self._details_from_geo(ip, geo)
        except Exception:
            pass

        return None

    def refresh(self, progress_callback=None, target_valid: int = 15, merge: bool = False) -> dict:
        """
        Fetch candidates and validate proxies for the current mode.
        merge=True adds the new proxies to the existing pool (used mid-run to top up
        with fresh IPs) instead of replacing it.
        """
        mode_at_start = self.mode
        candidates = self.scrape_candidates()
        if merge:
            with self._lock:
                known_ips = {_ip_of(p, self._proxy_details.get(p)) for p in self._pool} | set(self._run_used_ips)
                known = set(self._pool) | set(self._run_used_proxies)
            candidates = [c for c in candidates if c not in known and (urlparse(c).hostname or c) not in known_ips]
        valid_proxies = []
        details_map = {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as ex:
            futures = [ex.submit(self._validate_one, p) for p in candidates]
            for f in concurrent.futures.as_completed(futures):
                res = f.result()
                if res:
                    proxy_str, detail = res
                    valid_proxies.append(proxy_str)
                    details_map[proxy_str] = detail
                    if progress_callback:
                        progress_callback(len(valid_proxies), target_valid)
                    if len(valid_proxies) >= target_valid:
                        ex.shutdown(wait=False, cancel_futures=True)
                        break

        with self._lock:
            if self.mode != mode_at_start:
                # Mode was switched while validating; discard results from the old mode.
                return {"candidates": len(candidates), "valid": 0, "country": self.country_filter,
                        "mode": self.mode, "stale": True}
            if merge:
                self._pool = list(dict.fromkeys(self._pool + valid_proxies))
                self._proxy_details = {**self._proxy_details, **details_map}
            else:
                self._pool = list(dict.fromkeys(valid_proxies))
                self._proxy_details = details_map
            self._rr = 0
            self.last_refresh = time.time()
            countries = sorted({d.get("country_code", "") for d in details_map.values() if d.get("country_code")})
            return {
                "candidates": len(candidates),
                "valid": len(self._pool),
                "country": self.country_filter,
                "mode": self.mode,
                "countries": countries,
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

    def acquire_fresh_proxy(self, timeout: float = 5.0) -> Optional[tuple[str, dict]]:
        """
        Lease a proxy whose IP has NOT been used by any search in this run.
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

    def unused_ip_count(self) -> int:
        """How many pool IPs have not been used by a search in this run."""
        with self._lock:
            return sum(
                1 for p in self._pool
                if p not in self._run_used_proxies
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
                "pool_size": len(self._pool),
                "last_refresh": self.last_refresh,
                "proxies": list(self._pool),
                "country_filter": self.country_filter,
                "countries": sorted({d.get("country_code", "") for d in self._proxy_details.values() if d.get("country_code")}),
                "in_use_count": len(self._in_use_proxies),
                "in_use_ips": list(self._in_use_ips),
                "available_unique": max(0, len(self._pool) - len(self._in_use_proxies)),
            }
