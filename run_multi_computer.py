"""
Run searches from multiple computers on the same network.
Each computer gets its own slice of the proxy pool.

USAGE:
    Computer 1: python run_multi_computer.py --computer 1 --total 3
    Computer 2: python run_multi_computer.py --computer 2 --total 3
    Computer 3: python run_multi_computer.py --computer 3 --total 3

Each computer will use different proxies automatically!
"""
import argparse
from search_keywords import run_google_keyword_search
from proxy_manager import FreeProxyManager, MODE_LOCAL, MODE_INTERNATIONAL

def main():
    parser = argparse.ArgumentParser(description="Multi-Computer Search Distribution")
    parser.add_argument("--computer", type=int, required=True, help="This computer's number (1-based)")
    parser.add_argument("--total", type=int, required=True, help="Total number of computers")
    parser.add_argument("--keywords", nargs="+", required=True, help="Keywords to search")
    parser.add_argument("--mode", choices=["local", "international"], default="local")
    parser.add_argument("--max-pages", type=int, default=3)
    parser.add_argument("--dwell", type=int, default=20)
    parser.add_argument("--target-url", default="https://corporateactions.in/")
    
    args = parser.parse_args()
    
    print(f"\n{'='*70}")
    print(f"🖥️  COMPUTER {args.computer} OF {args.total}")
    print(f"{'='*70}")
    print(f"Mode: {args.mode}")
    print(f"Keywords: {len(args.keywords)}")
    print(f"{'='*70}\n")
    
    # Create proxy manager with computer slot
    pm = FreeProxyManager(mode=args.mode)
    
    # Set this computer's slot - CRITICAL!
    pm.set_slot(computer_number=args.computer, total_computers=args.total)
    
    print(f"✅ Assigned to: {pm.slot_label}")
    print(f"   This computer will use 1/{args.total} of all proxies\n")
    
    # Refresh proxies for this computer's slot
    print(f"🔄 Fetching proxies for {pm.slot_label}...")
    result = pm.refresh(target_valid=max(5, len(args.keywords)))
    
    print(f"✅ Found {result['valid']} proxies for this computer\n")
    
    # Run searches
    report = run_google_keyword_search(
        keywords=args.keywords,
        target_url=args.target_url,
        max_pages_per_kw=args.max_pages,
        dwell_seconds=args.dwell,
        proxy_manager=pm
    )
    
    print(f"\n✅ Computer {args.computer} completed!")
    print(f"📄 Report: {report}")


if __name__ == "__main__":
    main()
