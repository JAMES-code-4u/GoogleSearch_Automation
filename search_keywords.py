"""
Automated Keyword Search & Rank Inspector for GoogleSearch Automation

Features:
1. Searches keywords on Google sequentially using Selenium Chrome WebDriver.
2. Tracks the position/rank of the target website (exact domain only) on each search page.
3. Clicks the search result ONLY if it links to the exact target domain; any other
   website is never clicked or opened, even if it matches the keyword.
4. Generates an automated search audit report.
"""
from __future__ import annotations

import csv
import random
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from proxy_manager import MODE_LOCAL, MODE_INTERNATIONAL, build_search_url, context_geo_kwargs, search_profile
from site_audit import (
    CLICK_TRIES_PER_RESULT,
    _dismiss_consent,
    _wait_ready,
    advance_to_next_google_page,
    create_chrome_driver,
    handle_captcha_if_present,
    human_type_google_search,
    install_navigation_guard,
    is_allowed_site,
    normalize_target,
    open_marked_target,
    scan_results_for_target,
    wait_for_results_loaded,
)

REPORTS_DIR = Path("reports")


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

        driver = None
        try:
            driver = create_chrome_driver(
                model_name="Pixel 7",
                proxy=kw_proxy,
                geo_kwargs=context_geo_kwargs(geo),
                headless=not visible,
                page_load_timeout=35,
            )
            guard = install_navigation_guard(driver, t_info["allowed_hosts"], print)

            print(f"\n[{kw_idx}/{len(keywords)}] Typing '{kw}' letter-by-letter on Google via {ip_kind} IP: {proxy_ip} ({proxy_loc}) on {geo['google_host']} (gl={geo['gl']})...")
            human_type_google_search(driver, geo, kw, say_fn=print, headless=not visible)

            found_page = None
            found_url = None

            # Scan up to max_pages_per_kw sequentially (never skipping)
            for page_num in range(1, max_pages_per_kw + 1):
                print(f"  Scanning Google page {page_num} of {max_pages_per_kw}...")
                current_search_page_url = driver.current_url or build_search_url(geo, kw, (page_num - 1) * 10)

                found_on_this_page = False
                label = f"  [p{page_num}]"
                wait_for_results_loaded(driver)
                excluded: set[str] = set()
                click_fails: dict[str, int] = {}
                for _attempt in range(4):
                    hit = scan_results_for_target(driver, print, label, excluded, target_info=t_info)
                    if not hit:
                        break
                    dest, snap_no = hit
                    found_page = page_num
                    found_url = dest
                    if not click_result:
                        found_on_this_page = True
                        break
                    print(f"{label} Clicking {dest} (snapshot #{snap_no})...")
                    orig_handle = driver.current_window_handle
                    landing_handle = open_marked_target(driver, dest=dest, referer=current_search_page_url, say_fn=print, target_info=t_info)
                    if landing_handle is None:
                        click_fails[dest] = click_fails.get(dest, 0) + 1
                        if click_fails[dest] >= CLICK_TRIES_PER_RESULT:
                            excluded.add(dest)
                        print(f"{label} Click did not reach the target (try {click_fails[dest]}). Re-loading results...")
                        driver.get(current_search_page_url)
                        wait_for_results_loaded(driver)
                        continue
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
                    found_on_this_page = True
                    _wait_ready(driver, 30.0)
                    cur_u = driver.current_url or ""
                    if not is_allowed_site(cur_u, t_info["allowed_hosts"]):
                        print(f"{label} 🚫 Landed on {cur_u}, not the target. Ignoring this result.")
                        excluded.add(dest)
                        driver.get(current_search_page_url)
                        wait_for_results_loaded(driver)
                        continue
                    print(f"  --> Verified target reached: {cur_u}. Wandering for {dwell_seconds}s...")
                    deadline = time.monotonic() + dwell_seconds
                    good_url = cur_u
                    while time.monotonic() < deadline:
                        driver.execute_script("window.scrollBy({top: 300, behavior: 'smooth'});")
                        time.sleep(random.uniform(1.2, 2.5))
                        guard.ensure_on_target(driver, good_url)
                    print("  --> Wander complete. Closing window.")
                    break

                if found_on_this_page:
                    break

                # Advance to next Google page
                if page_num < max_pages_per_kw:
                    print(f"  Advancing to Google results Page {page_num + 1}...")
                    advance_to_next_google_page(driver, geo, kw, page_num + 1, say_fn=print, headless=not visible)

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
                if driver:
                    driver.quit()
            except Exception:
                pass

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
