"""
Bind searches to specific network interfaces (IP addresses).
Useful if you have multiple network connections on one PC.

WINDOWS EXAMPLE:
    - Ethernet: 192.168.1.100
    - WiFi: 192.168.1.101
    - Virtual NIC: 192.168.1.102

Each can search independently!
"""
import socket
import requests
from search_keywords import run_google_keyword_search

def get_local_ips():
    """Get all local IP addresses on this machine."""
    import socket
    hostname = socket.gethostname()
    
    try:
        # Get all addresses
        ips = socket.gethostbyname_ex(hostname)[2]
        # Filter out loopback
        ips = [ip for ip in ips if not ip.startswith("127.")]
        return ips
    except Exception as e:
        print(f"Error getting IPs: {e}")
        return []


def bind_to_ip(ip_address):
    """
    Bind outgoing connections to a specific local IP.
    This makes all requests appear to come from that IP.
    """
    # Monkey-patch socket to bind to specific IP
    original_socket = socket.socket
    
    def bound_socket(*args, **kwargs):
        sock = original_socket(*args, **kwargs)
        try:
            sock.bind((ip_address, 0))
        except Exception as e:
            print(f"Warning: Could not bind to {ip_address}: {e}")
        return sock
    
    socket.socket = bound_socket
    print(f"✅ Bound to IP: {ip_address}")


def run_from_specific_ip(ip_address, keywords, **kwargs):
    """
    Run searches that appear to come from a specific local IP.
    
    Args:
        ip_address: Local IP to bind to (e.g., "192.168.1.100")
        keywords: List of keywords
        **kwargs: Other arguments for run_google_keyword_search
    """
    print(f"\n{'='*70}")
    print(f"🌐 Running searches from IP: {ip_address}")
    print(f"{'='*70}\n")
    
    # Bind to this IP
    bind_to_ip(ip_address)
    
    # Run searches
    return run_google_keyword_search(keywords=keywords, **kwargs)


if __name__ == "__main__":
    # Example: Get all IPs and use them
    local_ips = get_local_ips()
    
    print(f"Found {len(local_ips)} local IP addresses:")
    for idx, ip in enumerate(local_ips, 1):
        print(f"  {idx}. {ip}")
    
    if not local_ips:
        print("No local IPs found. Using default.")
        run_google_keyword_search(["test keyword"])
    elif len(local_ips) == 1:
        print(f"\nOnly one IP available: {local_ips[0]}")
        print("For multi-IP, add more network interfaces or use proxies.")
        run_from_specific_ip(
            local_ips[0],
            ["test keyword"],
            target_url="https://corporateactions.in/"
        )
    else:
        # Multiple IPs - use different one for different keywords
        print(f"\n✅ Multiple IPs available - can distribute searches!")
        
        # Example: Rotate through IPs for different keyword groups
        keyword_groups = [
            ["corporate actions india", "stock splits"],
            ["dividend calendar", "bonus shares"],
            ["rights issue", "demerger"],
        ]
        
        for idx, keywords in enumerate(keyword_groups):
            ip = local_ips[idx % len(local_ips)]
            print(f"\nGroup {idx+1} using IP: {ip}")
            run_from_specific_ip(
                ip,
                keywords,
                target_url="https://corporateactions.in/",
                max_pages_per_kw=2,
                dwell_seconds=15
            )
