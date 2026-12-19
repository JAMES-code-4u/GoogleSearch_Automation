"""
Run multiple search instances in parallel from the same computer.
Each instance uses different proxies and device models automatically.
"""
import subprocess
import sys
from pathlib import Path

def run_parallel_searches(keyword_groups, mode="local", max_pages=3, dwell=20):
    """
    Run multiple search instances in parallel.
    
    Args:
        keyword_groups: List of keyword lists, e.g. [["kw1", "kw2"], ["kw3", "kw4"]]
        mode: "local" or "international"
        max_pages: Max Google pages to scan
        dwell: Base dwell time in seconds
    """
    processes = []
    
    print(f"🚀 Starting {len(keyword_groups)} parallel search instances...")
    print(f"{'='*70}")
    
    for idx, keywords in enumerate(keyword_groups, 1):
        kw_str = " ".join([f'"{kw}"' for kw in keywords])
        
        cmd = [
            sys.executable,
            "search_keywords.py",
            "--keywords", *keywords,
            "--mode", mode,
            "--max-pages", str(max_pages),
            "--dwell", str(dwell)
        ]
        
        print(f"\n📱 Instance {idx}: {len(keywords)} keywords")
        print(f"   Keywords: {', '.join(keywords)}")
        
        # Start process
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1
        )
        processes.append((idx, process, keywords))
    
    print(f"\n{'='*70}")
    print(f"✅ All {len(processes)} instances started!")
    print(f"{'='*70}\n")
    
    # Wait for all to complete
    results = []
    for idx, process, keywords in processes:
        stdout, stderr = process.communicate()
        returncode = process.returncode
        
        if returncode == 0:
            print(f"✅ Instance {idx} completed successfully")
        else:
            print(f"❌ Instance {idx} failed with code {returncode}")
            if stderr:
                print(f"   Error: {stderr[:200]}")
        
        results.append({
            "instance": idx,
            "keywords": keywords,
            "success": returncode == 0,
            "stdout": stdout,
            "stderr": stderr
        })
    
    # Summary
    print(f"\n{'='*70}")
    print(f"📊 PARALLEL EXECUTION SUMMARY")
    print(f"{'='*70}")
    successful = sum(1 for r in results if r["success"])
    print(f"✅ Successful instances: {successful}/{len(results)}")
    print(f"{'='*70}\n")
    
    return results


if __name__ == "__main__":
    # Example: Split keywords across 3 parallel instances
    keyword_groups = [
        ["corporate actions india", "stock splits india"],
        ["dividend calendar india", "bonus shares india"],
        ["rights issue india", "demerger india"],
    ]
    
    # Run all in parallel
    results = run_parallel_searches(
        keyword_groups,
        mode="local",
        max_pages=3,
        dwell=20
    )
    
    print("All parallel searches completed!")
