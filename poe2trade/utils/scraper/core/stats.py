import time

try:
    from . import fetcher
    from .progress import display
except ImportError:
    import core.fetcher as fetcher
    from core.progress import display

def calculate_statistics(start_time, total_items, total_categories):
    elapsed = time.time() - start_time
    display.log("--- Statistics ---")
    display.log(f"Total items processed: {total_items}")
    display.log(f"Total categories processed: {total_categories}")
    display.log(f"Total errors: {fetcher.errors}")
    display.log(f"Total critical errors: {fetcher.critical_errors}")
    display.log(f"POST requests: {fetcher.total_posts}")
    display.log(f"GET requests: {fetcher.total_gets}")
    display.log(f"Rate-limited (429) responses: {fetcher.rate_limit_hits}")
    display.log(f"Soft-ban (403/405) responses: {fetcher.softban_hits}")
    display.log(f"Learned limits: {fetcher.search_limiter.describe()} {fetcher.fetch_limiter.describe()}")
    if fetcher.vpn.enabled:
        display.log(f"VPN rotations: {fetcher.vpn.rotations}")
    display.log(f"Elapsed time: {elapsed:.2f}s")
    if total_categories > 0:
        display.log(f"Items per category: {total_items / total_categories:.2f}")
    if elapsed > 0:
        display.log(f"Items per second: {total_items / elapsed:.2f}")
