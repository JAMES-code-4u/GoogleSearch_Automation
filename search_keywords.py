"""
Automated Keyword Search & Rank Inspector for CorporateActions.ai

Features:
1. Searches keywords on Google sequentially using visible Playwright Chromium.
2. Tracks the position/rank of the target website (exact domain only) on each search page.
3. Clicks the search result ONLY if it links to the exact target domain; any other
   website is never clicked or opened, even if it matches the keyword.
4. Generates an automated search audit report.
"""
from __future__ import annotations

import csv
import json
import random
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_plus, urlparse, parse_qs, unquote

from playwright.sync_api import sync_playwright

from proxy_manager import MODE_LOCAL, MODE_INTERNATIONAL, build_search_url, context_geo_kwargs, search_profile
from site_audit import (
    CLICK_TRIES_PER_RESULT,
    install_navigation_guard,
    is_allowed_site,
    normalize_target,
    open_marked_target,
    scan_results_for_target,
    wait_for_results_loaded,
)

REPORTS_DIR = Path("reports")


def handle_captcha_if_present(page, max_wait: int = 120) -> bool:
    """Detects if Google presents a CAPTCHA and pauses so the user can solve it."""
    captcha_present = False
    try:
        url_lower = (page.url or "").lower()
        if "/sorry/" in url_lower:
            captcha_present = True
        elif page.locator("form#captcha-form, iframe[src*='recaptcha'], div.g-recaptcha, #recaptcha").count() > 0:
            captcha_present = True
        else:
            body_sample = page.locator("body").inner_text(timeout=800).lower()
            if "unusual traffic" in body_sample or "not a robot" in body_sample:
                captcha_present = True
    except Exception:
        pass

    if captcha_present:
        print("\n" + "=" * 60)
        print("⚠️ [CAPTCHA / 'NOT A ROBOT' DETECTED] Google presented a verification challenge!")
        print("👉 Please solve the puzzle / checkbox in the open Chromium window.")
        print(f"The system is paused and waiting up to {max_wait}s for you to complete it...")
        print("=" * 60 + "\n")
        try:
            page.bring_to_front()
        except Exception:
            pass

        try:
            page.wait_for_selector("#search, div#rso, div#search", timeout=max_wait * 1000)
            print("✅ CAPTCHA solved by user! Resuming search automation...\n")
            page.wait_for_timeout(2000)
            return True
        except Exception:
            print("Timed out waiting for CAPTCHA resolution. Moving to next page/task...")
            return False

    return True


def run_google_keyword_search(
    keywords: list[str],
    target_url: str = "https://corporateactions.in/",
    max_pages_per_kw: int = 3,
    click_result: bool = True,
    visible: bool = True,
    dwell_seconds: int = 15,
    proxy: str | None = None,
    proxy_manager=None,
) -> Path:
    t_info = normalize_target(target_url)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_file = REPORTS_DIR / f"keyword_search_report_{stamp}.csv"

    results = []

    with sync_playwright() as p:
        mobile_device = p.devices["Pixel 7"]
        launch_kwargs = {
            "headless": not visible,
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--window-size=430,940",
                "--ignore-certificate-errors",
                "--ignore-ssl-errors",
            ],
            "ignore_default_args": ["--enable-automation"],
        }
        # If a global fallback proxy was passed without proxy_manager
        if proxy and not proxy_manager:
            launch_kwargs["proxy"] = {"server": proxy}

        browser = p.chromium.launch(**launch_kwargs)

        for kw_idx, kw in enumerate(keywords, 1):
            kw = kw.strip()
            if not kw:
                continue

            kw_proxy = proxy
            kw_detail = {}
            if proxy_manager and hasattr(proxy_manager, "acquire_fresh_proxy"):
                # A different, never-used IP for every search
                p_tuple = proxy_manager.acquire_fresh_proxy()
                if not p_tuple:
                    proxy_manager.refresh(target_valid=5, merge=True)
                    p_tuple = proxy_manager.acquire_fresh_proxy()
                if not p_tuple:
                    print(f"  ⚠️ No unused proxy IP left — skipping '{kw}' instead of re-using an IP.")
                    continue
                kw_proxy, kw_detail = p_tuple
                proxy_manager.release_proxy(kw_proxy)  # IP stays marked as used for this run
            elif proxy_manager and hasattr(proxy_manager, "acquire_keyword_proxy"):
                p_tuple = proxy_manager.acquire_keyword_proxy(kw)
                if p_tuple:
                    kw_proxy, kw_detail = p_tuple
                else:
                    kw_proxy = proxy_manager.get_proxy()
                    kw_detail = proxy_manager.get_proxy_info(kw_proxy) if hasattr(proxy_manager, "get_proxy_info") else {}

            proxy_mode = getattr(proxy_manager, "mode", MODE_LOCAL)
            geo = search_profile(kw_detail, proxy_mode)
            proxy_ip = kw_detail.get("ip") or (urlparse(kw_proxy).hostname if kw_proxy else "Direct")
            proxy_loc = geo["location_label"]
            ip_kind = "Indian" if proxy_mode == MODE_LOCAL else "International"

            context_kwargs = {
                **mobile_device,
                **context_geo_kwargs(geo),
                "ignore_https_errors": True,
                "service_workers": "block",  # SW requests would bypass the site guard
            }
            if kw_proxy:
                context_kwargs["proxy"] = {"server": kw_proxy}

            context = browser.new_context(**context_kwargs)
            context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            """)
            guard = install_navigation_guard(context, t_info["allowed_hosts"], print)
            page = context.new_page()
            page.set_default_navigation_timeout(35000)

            try:
                print(f"\n[{kw_idx}/{len(keywords)}] Searching Google for: '{kw}' via {ip_kind} IP: {proxy_ip} ({proxy_loc}) on {geo['google_host']} (gl={geo['gl']})...")
                search_url = build_search_url(geo, kw)
                page.goto(search_url, wait_until="domcontentloaded")
                page.wait_for_timeout(1000)

                # Check if Google presented a CAPTCHA and wait for human to solve it
                handle_captcha_if_present(page, max_wait=120)

                # Auto-dismiss cookie consent banner if shown
                try:
                    for sel in ["button#L2AGLb", "button:has-text('Accept all')", "button:has-text('I agree')"]:
                        btn = page.locator(sel)
                        if btn.count() > 0 and btn.first.is_visible():
                            btn.first.click()
                            page.wait_for_timeout(1000)
                            break
                except Exception:
                    pass

                found_rank = None
                found_page = None
                found_url = None

                # Scan up to max_pages_per_kw sequentially (never skipping)
                for page_num in range(1, max_pages_per_kw + 1):
                    print(f"  Scanning Google page {page_num} of {max_pages_per_kw}...")
                    current_search_page_url = build_search_url(geo, kw, (page_num - 1) * 10)

                    found_on_this_page = False
                    label = f"  [p{page_num}]"
                    wait_for_results_loaded(page)
                    excluded: set[str] = set()
                    click_fails: dict[str, int] = {}
                    for _attempt in range(4):
                        hit = scan_results_for_target(page, print, label, excluded, target_info=t_info)
                        if not hit:
                            break
                        dest, snap_no = hit
                        found_page = page_num
                        found_url = dest
                        if not click_result:
                            found_on_this_page = True
                            break
                        print(f"{label} Clicking {dest} (snapshot #{snap_no})...")
                        landing = open_marked_target(page, context, dest=dest, referer=current_search_page_url, say_fn=print, target_info=t_info)
                        if landing is None:
                            click_fails[dest] = click_fails.get(dest, 0) + 1
                            if click_fails[dest] >= CLICK_TRIES_PER_RESULT:
                                excluded.add(dest)
                            print(f"{label} Click did not reach the target (try {click_fails[dest]}). Re-loading results...")
                            page.goto(current_search_page_url, wait_until="domcontentloaded", timeout=25000)
                            wait_for_results_loaded(page)
                            continue
                        found_on_this_page = True
                        try:
                            landing.wait_for_load_state("load", timeout=30000)
                        except Exception:
                            pass
                        if not is_allowed_site(landing.url or "", t_info["allowed_hosts"]):
                            print(f"{label} 🚫 Landed on {landing.url}, not the target. Ignoring this result.")
                            excluded.add(dest)
                            page.goto(current_search_page_url, wait_until="domcontentloaded", timeout=25000)
                            wait_for_results_loaded(page)
                            continue
                        print(f"  --> Verified target reached: {landing.url}. Wandering for {dwell_seconds}s...")
                        deadline = time.monotonic() + dwell_seconds
                        good_url = landing.url
                        while time.monotonic() < deadline:
                            landing.evaluate("window.scrollBy({top: 300, behavior: 'smooth'})")
                            landing.wait_for_timeout(int(random.uniform(1.2, 2.5) * 1000))
                            guard.ensure_on_target(landing, good_url)
                        print("  --> Wander complete. Closing window.")
                        break

                    if found_on_this_page:
                        break

                    # Instantly switch to next Google page
                    if page_num < max_pages_per_kw:
                        start_offset = page_num * 10
                        next_search_url = build_search_url(geo, kw, start_offset)
                        print(f"  Advancing to Google results Page {page_num + 1} (start={start_offset})...")
                        page.goto(next_search_url, wait_until="domcontentloaded", timeout=25000)
                        page.wait_for_timeout(400)
                        handle_captcha_if_present(page, max_wait=120)

                results.append({
                    "keyword": kw,
                    "found": bool(found_page),
                    "google_page": found_page or "Not found",
                    "target_url": found_url or "",
                    "proxy_ip": proxy_ip,
                    "proxy_location": proxy_loc,
                    "ip_mode": proxy_mode if proxy_manager else "direct",
                    "timestamp": datetime.now().isoformat(),
                })
            finally:
                if proxy_manager and kw_proxy:
                    proxy_manager.release_proxy(kw_proxy)
                try:
                    context.close()
                except Exception:
                    pass

        browser.close()

    # Save CSV
    with report_file.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=["keyword", "found", "google_page", "target_url", "proxy_ip", "proxy_location", "ip_mode", "timestamp"])
        writer.writeheader()
        writer.writerows(results)

    print(f"\nKeyword search completed! Report: {report_file}")
    return report_file


if __name__ == "__main__":
    import argparse
    from proxy_manager import FreeProxyManager

    parser = argparse.ArgumentParser(description="Keyword Discovery & Rank Inspector")
    parser.add_argument("--target-url", default="https://corporateactions.in/", help="Target website URL to discover and verify")
    parser.add_argument("--keywords", nargs="+", default=["corporate actions ai", "corporate actions automation india"])
    parser.add_argument("--max-pages", type=int, default=3)
    parser.add_argument("--dwell", type=int, default=10)
    parser.add_argument(
        "--mode",
        choices=[MODE_LOCAL, MODE_INTERNATIONAL],
        default=MODE_LOCAL,
        help="local = fetch & search via Indian IPs; international = fetch & search via foreign IPs",
    )
    parser.add_argument("--no-proxy", action="store_true", help="Search directly without any proxy")
    parser.add_argument("--interval-hours", type=float, default=0.0, help="Repeat every N hours (e.g. 1.0 or 0.5)")
    parser.add_argument("--interval-minutes", type=float, default=0.0, help="Repeat every N minutes (e.g. 30)")
    parser.add_argument("--repeat", type=int, default=1, help="Number of repetitions (0 for infinite loop throughout the day)")
    args = parser.parse_args()

    # Calculate interval in seconds
    interval_sec = 0.0
    if args.interval_hours > 0:
        interval_sec = args.interval_hours * 3600
    elif args.interval_minutes > 0:
        interval_sec = args.interval_minutes * 60

    pm = None if args.no_proxy else FreeProxyManager(mode=args.mode)
    kind = "Indian" if args.mode == MODE_LOCAL else "International"
    run_cycle = 0

    while True:
        run_cycle += 1
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n{'='*70}\n[SCHEDULED CYCLE #{run_cycle}] Starting at {now_str}\n{'='*70}")

        selected_proxy = None
        if pm:
            print(f"Refreshing and validating fast {kind} proxies (target: {max(5, len(args.keywords))})...")
            pm.reset_keyword_assignments()
            pm.refresh(target_valid=max(5, len(args.keywords)))
            selected_proxy = pm.get_proxy()
            if selected_proxy:
                detail = pm.get_proxy_info(selected_proxy)
                print(f"Base pool active ({len(pm.status()['proxies'])} proxies ready). Each keyword will receive a strictly unique {kind} IP.")
            else:
                print(f"No {kind} proxy available; attempting direct fallback.")

        report_path = run_google_keyword_search(
            args.keywords,
            target_url=args.target_url,
            max_pages_per_kw=args.max_pages,
            dwell_seconds=args.dwell,
            proxy=selected_proxy,
            proxy_manager=pm,
        )

        # Check if we should stop repeating
        if args.repeat > 0 and run_cycle >= args.repeat:
            print(f"\nAll {run_cycle} scheduled run(s) completed successfully.")
            break

        if interval_sec <= 0:
            break

        next_run_ts = time.time() + interval_sec
        next_run_clock = datetime.fromtimestamp(next_run_ts).strftime("%H:%M:%S")
        print(f"\nCycle #{run_cycle} finished. Waiting until {next_run_clock} for Cycle #{run_cycle + 1}...")

        try:
            while time.time() < next_run_ts:
                rem = max(0, int(next_run_ts - time.time()))
                mins, secs = divmod(rem, 60)
                hours, mins = divmod(mins, 60)
                time_str = f"{hours}h {mins:02d}m {secs:02d}s" if hours > 0 else f"{mins:02d}m {secs:02d}s"
                print(f"\rNext scheduled run in: {time_str}  ", end="", flush=True)
                time.sleep(1)
            print()
        except KeyboardInterrupt:
            print("\nScheduler interrupted by user. Exiting cleanly.")
            break
