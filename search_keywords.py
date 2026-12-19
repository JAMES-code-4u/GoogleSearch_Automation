"""
Automated Keyword Search & Rank Inspector for GoogleSearch Automation

Features:
1. Searches keywords on Google sequentially using Selenium Chrome WebDriver.
2. Tracks the position/rank of the target website (exact domain only) on each search page.
3. Clicks the search result ONLY if it links to the exact target domain; any other
   website is never clicked or opened, even if it matches the keyword.
4. Generates an automated search audit report.
5. Uses human-like behavior patterns to avoid detection.
6. Enhanced proxy retry logic with intelligent failure handling.
"""
from __future__ import annotations

import csv
import random
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from selenium.webdriver.common.by import By

from proxy_manager import MODE_LOCAL, MODE_INTERNATIONAL, build_search_url, context_geo_kwargs, search_profile
from site_audit import (
    CLICK_TRIES_PER_RESULT,
    _wait_ready,
    advance_to_next_google_page,
    create_chrome_driver,
    install_navigation_guard,
    is_allowed_site,
    normalize_target,
    open_marked_target,
    scan_results_for_target,
    wait_for_results_loaded,
)

try:
    from site_audit import ProxyBlocked, TargetNotFound
except ImportError:
    # Define fallback exceptions if not in site_audit
    class ProxyBlocked(Exception):
        pass
    class TargetNotFound(Exception):
        pass

from human_behavior import HumanBehavior, add_random_delays_between_searches, add_session_startup_delay

try:
    from proxy_retry_handler import smart_proxy_refresh, check_proxy_health
except ImportError:
    # Fallback if proxy_retry_handler has issues
    def smart_proxy_refresh(pm, target_count=10, max_attempts=3):
        try:
            return pm.refresh(target_valid=target_count)
        except:
            return 0
    
    def check_proxy_health(pm):
        return {"healthy": True, "available": 0, "total": 0}

try:
    from site_audit import human_type_google_search
except ImportError:
    # This shouldn't happen, but adding safety
    def human_type_google_search(driver, geo, kw, say_fn=None, headless=False):
        from site_audit import build_search_url
        url = build_search_url(geo, kw, 0)
        driver.get(url)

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
    """
    Run automated Google keyword searches with human-like behavior.
    
    Args:
        keywords: List of keywords to search
        target_url: Target website URL to find in results
        max_pages_per_kw: Maximum Google pages to scan per keyword
        click_result: Whether to click and visit found results
        visible: Show browser window (True) or run headless (False)
        dwell_seconds: Base time to spend on target pages
        proxy: Single proxy to use (optional)
        proxy_manager: ProxyManager instance for automatic rotation
        
    Returns:
        Path to the generated CSV report
    """
    t_info = normalize_target(target_url)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_file = REPORTS_DIR / f"keyword_search_report_{stamp}.csv"

    results = []
    failed_keywords = []
    successful_searches = 0
    
    # Check proxy health before starting
    if proxy_manager:
        health = check_proxy_health(proxy_manager)
        if not health['healthy']:
            print(f"⚠️ Proxy pool issue: {health.get('reason', 'Unknown')}")
            print("🔄 Attempting to refresh proxies...")
            smart_proxy_refresh(proxy_manager, target_count=max(5, len(keywords)))

    for kw_idx, kw in enumerate(keywords, 1):
        kw = kw.strip()
        if not kw:
            continue

        # Retry mechanism for each keyword
        max_attempts = 3
        keyword_success = False
        
        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                print(f"\n🔄 Retry attempt {attempt}/{max_attempts} for keyword '{kw}'...")
                # Wait before retry
                time.sleep(random.uniform(5, 10))
                
                # Check if we need more proxies
                if proxy_manager:
                    health = check_proxy_health(proxy_manager)
                    if not health['healthy']:
                        print(f"   ⚠️ {health.get('reason', 'Unknown')}, refreshing...")
                        smart_proxy_refresh(proxy_manager, target_count=5, max_attempts=2)
            
            kw_proxy = proxy
            kw_detail = {}
            
            # Get proxy for this search
            if proxy_manager and hasattr(proxy_manager, "acquire_fresh_proxy"):
                # A different, never-used IP for every search
                p_tuple = proxy_manager.acquire_fresh_proxy()
                if not p_tuple:
                    print(f"  ⚠️ No unused proxy IP available, attempting refresh...")
                    proxy_manager.refresh(target_valid=5, merge=True)
                    p_tuple = proxy_manager.acquire_fresh_proxy()
                if not p_tuple:
                    if attempt < max_attempts:
                        print(f"  ⚠️ Still no proxy available, will retry...")
                        continue
                    else:
                        print(f"  ❌ No unused proxy IP left after {max_attempts} attempts — skipping '{kw}'.")
                        failed_keywords.append(kw)
                        break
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
                # Vary device model for each search (more realistic)
                device_models = ["Pixel 7", "Pixel 8", "Pixel 7 Pro", "Pixel 6", "Pixel 9"]
                device_model = random.choice(device_models)
                
                print(f"\n[{kw_idx}/{len(keywords)}] Attempt {attempt}/{max_attempts} - Typing '{kw}' via {ip_kind} IP: {proxy_ip} ({proxy_loc}) using {device_model}...")
                
                driver = create_chrome_driver(
                    model_name=device_model,
                    proxy=kw_proxy,
                    geo_kwargs=context_geo_kwargs(geo),
                    headless=not visible,
                    page_load_timeout=35,
                )
                guard = install_navigation_guard(driver, t_info["allowed_hosts"], print)
                
                # Initialize human behavior simulator
                human = HumanBehavior(driver)
                
                # Natural startup delay (browser just opened)
                add_session_startup_delay()
                
                # Pre-search behavior (thinking time)
                human.pre_search_behavior()
                
                human_type_google_search(driver, geo, kw, say_fn=print, headless=not visible)
                
                # Post-search behavior (examining results)
                human.post_search_behavior()

                found_page = None
                found_url = None

                # Scan up to max_pages_per_kw sequentially (never skipping)
                for page_num in range(1, max_pages_per_kw + 1):
                    print(f"  Scanning Google page {page_num} of {max_pages_per_kw}...")
                    current_search_page_url = driver.current_url or build_search_url(geo, kw, (page_num - 1) * 10)
                    
                    # Human-like examination of page before looking for target
                    if page_num == 1:
                        human.pause_reading(1.5, 3.0)
                    else:
                        human.pause_reading(0.8, 1.8)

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
                        
                        # Natural behavior before clicking result
                        try:
                            target_element = driver.find_element(By.CSS_SELECTOR, '[data-ca-target="1"]')
                            human.before_click(target_element)
                        except Exception:
                            # Element might not be found, continue anyway
                            pass
                        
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
                        
                        # Use varied dwell time instead of fixed
                        actual_dwell = human.vary_dwell_time(dwell_seconds)
                        print(f"  --> Natural dwell time: {actual_dwell:.1f}s")
                        
                        # Natural exploration instead of just scrolling
                        good_url = cur_u
                        human.natural_page_exploration(actual_dwell)
                        guard.ensure_on_target(driver, good_url)
                        
                        print("  --> Wander complete. Closing window.")
                        break

                    if found_on_this_page:
                        break

                    # Advance to next Google page
                    if page_num < max_pages_per_kw:
                        print(f"  Advancing to Google results Page {page_num + 1}...")
                        # Natural pause before clicking next page
                        time.sleep(random.uniform(1.5, 3.0))
                        advance_to_next_google_page(driver, geo, kw, page_num + 1, say_fn=print, headless=not visible)
                        # Pause after new page loads (examining results)
                        time.sleep(random.uniform(1.0, 2.0))

                results.append({
                    "keyword": kw,
                    "found": bool(found_page),
                    "google_page": found_page or "Not found",
                    "target_url": found_url or "",
                    "proxy_ip": proxy_ip,
                    "proxy_location": proxy_loc,
                    "ip_mode": proxy_mode if proxy_manager else "direct",
                    "timestamp": datetime.now().isoformat(),
                    "attempts": attempt,
                })
                
                # Mark success
                keyword_success = True
                successful_searches += 1
                print(f"✅ Keyword '{kw}' completed successfully on attempt {attempt}")
                
                # Add natural delay between keywords
                if kw_idx < len(keywords):
                    add_random_delays_between_searches(kw_idx, len(keywords))
                
                # Break out of retry loop on success
                break
                
            except ProxyBlocked as e:
                print(f"🚫 Proxy blocked: {str(e)[:200]}")
                if proxy_manager and kw_proxy:
                    print(f"   Marking proxy {proxy_ip} as blocked...")
                    proxy_manager.mark_blocked(kw_proxy)
                # Will retry with new proxy
                if attempt >= max_attempts:
                    print(f"❌ Failed to complete '{kw}' after {max_attempts} attempts due to proxy blocks")
                    failed_keywords.append(kw)
                continue
                
            except (ConnectionError, TimeoutError) as e:
                print(f"⚠️ Connection issue: {str(e)[:200]}")
                if proxy_manager and kw_proxy:
                    print(f"   Marking proxy {proxy_ip} as potentially bad...")
                    proxy_manager.mark_blocked(kw_proxy)
                if attempt >= max_attempts:
                    print(f"❌ Failed to complete '{kw}' after {max_attempts} attempts due to connection issues")
                    failed_keywords.append(kw)
                continue
                
            except Exception as e:
                print(f"❌ Unexpected error: {str(e)[:200]}")
                import traceback
                traceback.print_exc()
                if attempt >= max_attempts:
                    print(f"❌ Failed to complete '{kw}' after {max_attempts} attempts")
                    failed_keywords.append(kw)
                continue
                    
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
        writer = csv.DictWriter(f, fieldnames=["keyword", "found", "google_page", "target_url", "proxy_ip", "proxy_location", "ip_mode", "timestamp", "attempts"])
        writer.writeheader()
        writer.writerows(results)

    print(f"\n{'='*70}")
    print(f"📊 SEARCH SESSION SUMMARY")
    print(f"{'='*70}")
    print(f"✅ Successful: {successful_searches}/{len(keywords)} keywords")
    if failed_keywords:
        print(f"❌ Failed: {len(failed_keywords)} keywords")
        print(f"   {', '.join(failed_keywords)}")
    print(f"📄 Report saved: {report_file}")
    print(f"{'='*70}")
    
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
