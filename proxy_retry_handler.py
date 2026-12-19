"""
Enhanced proxy retry logic with exponential backoff and smart IP rotation.
Handles connection failures, blocks, and CAPTCHAs intelligently.
"""
import time
import random
from typing import Optional, Callable, Any


class ProxyRetryHandler:
    """
    Manages proxy retries with intelligent failure handling.
    """
    
    def __init__(self, proxy_manager, max_retries=5):
        self.proxy_manager = proxy_manager
        self.max_retries = max_retries
        self.failed_ips = set()
        
    def execute_with_retry(
        self,
        func: Callable,
        operation_name: str = "operation",
        *args,
        **kwargs
    ) -> Optional[Any]:
        """
        Execute a function with automatic proxy retry on failure.
        
        Args:
            func: Function to execute (should accept driver as first arg)
            operation_name: Description for logging
            *args, **kwargs: Arguments to pass to func
            
        Returns:
            Result from func, or None if all retries exhausted
        """
        for attempt in range(1, self.max_retries + 1):
            current_proxy = None
            driver = None
            
            try:
                # Get fresh proxy for this attempt
                if self.proxy_manager:
                    proxy_tuple = self.proxy_manager.acquire_fresh_proxy()
                    if not proxy_tuple:
                        print(f"   ⚠️ No unused proxies available, refreshing pool...")
                        self.proxy_manager.refresh(target_valid=5, merge=True)
                        proxy_tuple = self.proxy_manager.acquire_fresh_proxy()
                    
                    if proxy_tuple:
                        current_proxy, proxy_details = proxy_tuple
                        proxy_ip = proxy_details.get('ip', 'unknown')
                        
                        # Skip if this IP already failed
                        if proxy_ip in self.failed_ips:
                            print(f"   ⚠️ Skipping known bad IP: {proxy_ip}")
                            if current_proxy:
                                self.proxy_manager.mark_blocked(current_proxy)
                            continue
                        
                        print(f"   🔄 Attempt {attempt}/{self.max_retries} with IP: {proxy_ip}")
                    else:
                        print(f"   ⚠️ No proxy available for attempt {attempt}")
                        time.sleep(random.uniform(2, 5))
                        continue
                
                # Execute the operation
                result = func(*args, proxy=current_proxy, **kwargs)
                
                # Success! Release proxy and return
                if current_proxy and self.proxy_manager:
                    self.proxy_manager.release_proxy(current_proxy)
                
                return result
                
            except ConnectionError as e:
                error_msg = str(e).lower()
                print(f"   ❌ Connection error on attempt {attempt}: {str(e)[:100]}")
                
                if current_proxy and self.proxy_manager:
                    proxy_ip = self.proxy_manager.get_proxy_info(current_proxy).get('ip', 'unknown')
                    self.failed_ips.add(proxy_ip)
                    self.proxy_manager.mark_blocked(current_proxy)
                
                # Connection errors often indicate bad proxy - try next one quickly
                if attempt < self.max_retries:
                    delay = random.uniform(1, 3)
                    print(f"   ⏱️ Retrying in {delay:.1f}s...")
                    time.sleep(delay)
                    
            except TimeoutError as e:
                print(f"   ⏱️ Timeout on attempt {attempt}: {str(e)[:100]}")
                
                if current_proxy and self.proxy_manager:
                    proxy_ip = self.proxy_manager.get_proxy_info(current_proxy).get('ip', 'unknown')
                    self.failed_ips.add(proxy_ip)
                    self.proxy_manager.mark_blocked(current_proxy)
                
                # Timeouts might indicate network congestion - wait longer
                if attempt < self.max_retries:
                    delay = random.uniform(3, 7)
                    print(f"   ⏱️ Retrying in {delay:.1f}s...")
                    time.sleep(delay)
                    
            except Exception as e:
                error_msg = str(e).lower()
                print(f"   ❌ Error on attempt {attempt}: {str(e)[:150]}")
                
                # Check for specific error types
                is_captcha = any(x in error_msg for x in ['captcha', 'verify', 'unusual traffic'])
                is_blocked = any(x in error_msg for x in ['blocked', 'forbidden', '403', '407'])
                is_connection = any(x in error_msg for x in ['tunnel', 'connection', 'err_', 'timed out'])
                
                if current_proxy and self.proxy_manager:
                    if is_captcha or is_blocked or is_connection:
                        proxy_ip = self.proxy_manager.get_proxy_info(current_proxy).get('ip', 'unknown')
                        self.failed_ips.add(proxy_ip)
                        self.proxy_manager.mark_blocked(current_proxy)
                        print(f"   🚫 Marked IP as blocked: {proxy_ip}")
                
                # Exponential backoff for retries
                if attempt < self.max_retries:
                    if is_captcha or is_blocked:
                        # Blocked/CAPTCHA = need new IP immediately
                        delay = random.uniform(1, 2)
                    else:
                        # Other errors = exponential backoff
                        delay = min(30, 2 ** attempt + random.uniform(0, 3))
                    
                    print(f"   ⏱️ Retrying in {delay:.1f}s...")
                    time.sleep(delay)
            
            finally:
                # Always clean up driver
                if driver:
                    try:
                        driver.quit()
                    except:
                        pass
        
        # All retries exhausted
        print(f"   ❌ All {self.max_retries} retry attempts failed for {operation_name}")
        return None
    
    def reset_failed_ips(self):
        """Clear the failed IPs list (for new session)."""
        self.failed_ips.clear()
        print("   ✓ Reset failed IPs list")


def smart_proxy_refresh(proxy_manager, target_count=10, max_attempts=3):
    """
    Intelligently refresh proxy pool with retries.
    
    Args:
        proxy_manager: ProxyManager instance
        target_count: Target number of valid proxies
        max_attempts: Maximum refresh attempts
        
    Returns:
        Number of valid proxies obtained
    """
    for attempt in range(1, max_attempts + 1):
        print(f"\n🔄 Proxy refresh attempt {attempt}/{max_attempts}...")
        
        try:
            result = proxy_manager.refresh(
                target_valid=target_count,
                progress_callback=lambda valid, target: print(
                    f"   ✓ Found {valid}/{target} valid proxies...", end='\r'
                )
            )
            
            valid_count = result.get('valid', 0)
            print(f"\n   ✓ Refresh complete: {valid_count} valid proxies")
            
            if valid_count >= target_count * 0.6:  # Accept 60% of target
                return valid_count
            
            if valid_count > 0:
                print(f"   ⚠️ Only got {valid_count}/{target_count}, trying merge refresh...")
                # Try to add more
                result2 = proxy_manager.refresh(
                    target_valid=target_count - valid_count,
                    merge=True,
                    keep_on_empty=True
                )
                valid_count = result2.get('valid', valid_count)
                print(f"   ✓ After merge: {valid_count} valid proxies")
                
                if valid_count >= max(3, target_count * 0.4):
                    return valid_count
            
            # Not enough proxies, wait before retry
            if attempt < max_attempts:
                wait_time = 10 * attempt
                print(f"   ⏱️ Waiting {wait_time}s before retry...")
                time.sleep(wait_time)
                
        except Exception as e:
            print(f"   ❌ Refresh error: {str(e)[:150]}")
            if attempt < max_attempts:
                time.sleep(5 * attempt)
    
    # Return whatever we have
    status = proxy_manager.status()
    final_count = len(status.get('proxies', []))
    print(f"   ⚠️ Final proxy count: {final_count}")
    return final_count


def check_proxy_health(proxy_manager):
    """
    Check health of current proxy pool.
    
    Returns:
        dict with health metrics
    """
    if not proxy_manager:
        return {"healthy": True, "reason": "No proxy manager (direct connection)"}
    
    status = proxy_manager.status()
    total = len(status.get('proxies', []))
    available = total - len(status.get('in_use', []))
    
    if total == 0:
        return {"healthy": False, "reason": "No proxies in pool", "available": 0}
    
    if available == 0:
        return {"healthy": False, "reason": "All proxies in use", "available": 0}
    
    if available < 3:
        return {
            "healthy": False,
            "reason": f"Low proxy count ({available} available)",
            "available": available
        }
    
    return {"healthy": True, "available": available, "total": total}
