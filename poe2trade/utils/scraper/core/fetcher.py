import json
import queue
import threading
import time
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter

try:
    from ..config import (
        BACKOFF_FACTOR,
        FETCH_WORKERS,
        MAX_429_WAITS,
        MAX_RETRIES,
        MAX_SOFTBAN_WAITS,
        SOFTBAN_BACKOFF_BASE,
        SOFTBAN_BACKOFF_MAX,
        SOFTBAN_STATUSES,
        RATE_SAFETY_MARGIN,
        REQUEST_TIMEOUT,
        ROTATE_429_COUNT,
        ROTATE_429_WINDOW,
        ROTATE_RETRY_AFTER_THRESHOLD,
        TRANSIENT_BACKOFF_BASE,
        TRANSIENT_BACKOFF_MAX,
        TRANSIENT_HTTP_STATUSES,
        VPN_FLAG_FILE,
        VPN_FORBIDDEN_EGRESS_IPS,
        VPN_IP_CHECK_URL,
        VPN_ROTATE_COOLDOWN,
        VPN_ROTATE_ENABLED,
        VPN_ROTATE_PACING_THRESHOLD,
        VPN_ROTATE_TIMEOUT,
        VPN_VERIFY_URL,
    )
    from .limiter import AdaptiveRateLimiter, RateLimitMonitor
    from .progress import display
    from .vpn import VpnController
except ImportError:
    from config import (
        BACKOFF_FACTOR,
        FETCH_WORKERS,
        MAX_429_WAITS,
        MAX_RETRIES,
        MAX_SOFTBAN_WAITS,
        SOFTBAN_BACKOFF_BASE,
        SOFTBAN_BACKOFF_MAX,
        SOFTBAN_STATUSES,
        RATE_SAFETY_MARGIN,
        REQUEST_TIMEOUT,
        ROTATE_429_COUNT,
        ROTATE_429_WINDOW,
        ROTATE_RETRY_AFTER_THRESHOLD,
        TRANSIENT_BACKOFF_BASE,
        TRANSIENT_BACKOFF_MAX,
        TRANSIENT_HTTP_STATUSES,
        VPN_FLAG_FILE,
        VPN_FORBIDDEN_EGRESS_IPS,
        VPN_IP_CHECK_URL,
        VPN_ROTATE_COOLDOWN,
        VPN_ROTATE_ENABLED,
        VPN_ROTATE_PACING_THRESHOLD,
        VPN_ROTATE_TIMEOUT,
        VPN_VERIFY_URL,
    )
    from core.limiter import AdaptiveRateLimiter, RateLimitMonitor
    from core.progress import display
    from core.vpn import VpnController

stop_event = threading.Event()
get_request_queue = queue.Queue()


class RequestCancelled(Exception):
    """Raised when a graceful stop interrupts API pacing or retry waits."""

_counter_lock = threading.Lock()
total_posts = 0
total_gets = 0
errors = 0
critical_errors = 0
rate_limit_hits = 0
softban_hits = 0

# Coordinated soft-ban (403/405) state: all request threads pause behind one
# shared cooldown so a Cloudflare/anti-bot block self-heals instead of every
# thread hammering it and losing bands.
_softban_lock = threading.Lock()
_softban_until = 0.0
_softban_level = 0

# Shared circuit breaker for temporary trade-service outages. Once any request
# sees a 502/503/504, all workers wait and only one performs the next probe.
_outage_lock = threading.Lock()
_outage_probe_lock = threading.Lock()
_outage_until = 0.0
_outage_level = 0

session = requests.Session()


def _mount_adapters():
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=max(8, FETCH_WORKERS + 4))
    session.mount("https://", adapter)
    session.mount("http://", adapter)


def _reset_session():
    # Pooled connections are stale after the VPN tunnel flaps; remount fresh adapters.
    session.close()
    _mount_adapters()


_mount_adapters()

rate_monitor = RateLimitMonitor(
    window_seconds=ROTATE_429_WINDOW,
    max_429s=ROTATE_429_COUNT,
    retry_after_threshold=ROTATE_RETRY_AFTER_THRESHOLD,
)
# Conservative defaults matching the old hardcoded limits; replaced by the
# server-advertised policy after the first response.
search_limiter = AdaptiveRateLimiter("search", [(1, 1.0)], safety_margin=RATE_SAFETY_MARGIN, monitor=rate_monitor, log=display.log)
fetch_limiter = AdaptiveRateLimiter("fetch", [(4, 1.0)], safety_margin=RATE_SAFETY_MARGIN, monitor=rate_monitor, log=display.log)


def _abort_on_forbidden_ip(ip):
    """A leaked egress address is not recoverable in-process: stop everything and
    let the run exit rather than keep scraping from the wrong connection."""
    record_critical_error()
    stop_event.set()
    search_limiter.wake()
    fetch_limiter.wake()


vpn = VpnController(
    enabled=VPN_ROTATE_ENABLED,
    flag_path=VPN_FLAG_FILE,
    rotate_timeout=VPN_ROTATE_TIMEOUT,
    verify_url=VPN_VERIFY_URL,
    ip_check_url=VPN_IP_CHECK_URL,
    monitor=rate_monitor,
    limiters=[search_limiter, fetch_limiter],
    cooldown=VPN_ROTATE_COOLDOWN,
    on_reset=_reset_session,
    log=display.log,
    forbidden_ips=VPN_FORBIDDEN_EGRESS_IPS,
    on_forbidden_ip=_abort_on_forbidden_ip,
)


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _log_api_error(stage, error, context=None, response=None):
    details = {
        "time": _now_iso(),
        "stage": stage,
        "error": str(error),
        "context": context or {},
    }
    if response is not None:
        details["status_code"] = response.status_code
        details["url"] = response.url
        details["response_body"] = response.text[:2000]
    display.log("[API ERROR] " + json.dumps(details, ensure_ascii=False))


def record_error():
    global errors
    with _counter_lock:
        errors += 1


def record_critical_error():
    global critical_errors
    with _counter_lock:
        critical_errors += 1


def _softban_pause(status, name):
    """Coordinated escalating backoff on a soft-ban (403/405). All threads pause
    behind one shared cooldown; returns False once the cap is exceeded so the
    caller gives up on this request (the band is recorded failed, as before)."""
    global _softban_until, _softban_level, softban_hits
    with _counter_lock:
        softban_hits += 1
    with _softban_lock:
        now = time.monotonic()
        if now >= _softban_until:  # first thread of this episode arms the cooldown
            _softban_level += 1
            wait = min(SOFTBAN_BACKOFF_BASE * (2 ** (_softban_level - 1)), SOFTBAN_BACKOFF_MAX)
            _softban_until = now + wait
            display.log(
                f"[SoftBan] {status} on {name}; pausing all requests {wait:.0f}s "
                f"(attempt {_softban_level}/{MAX_SOFTBAN_WAITS})"
            )
        give_up = _softban_level > MAX_SOFTBAN_WAITS
        target = _softban_until
    while True:  # sleep outside the lock so all threads pause together
        remaining = target - time.monotonic()
        if remaining <= 0:
            break
        if stop_event.wait(min(remaining, 5.0)):
            raise RequestCancelled("stop requested during soft-ban wait")
    return not give_up


def _softban_clear():
    """Reset the soft-ban escalation after a clean (non-soft-ban) response."""
    global _softban_level
    if _softban_level:
        with _softban_lock:
            _softban_level = 0


def _outage_active():
    with _outage_lock:
        return _outage_level > 0


def _outage_wait():
    while True:
        with _outage_lock:
            remaining = _outage_until - time.monotonic()
        if remaining <= 0:
            return
        if stop_event.wait(min(remaining, 5.0)):
            raise RequestCancelled("stop requested during service-outage wait")


def _outage_record(status):
    global _outage_level, _outage_until
    with _outage_lock:
        _outage_level += 1
        wait = min(
            TRANSIENT_BACKOFF_BASE * (2 ** (_outage_level - 1)),
            TRANSIENT_BACKOFF_MAX,
        )
        _outage_until = max(_outage_until, time.monotonic() + wait)
        level = _outage_level
    display.log(
        f"[Service] Trade API returned {status}; pausing all requests {wait:.0f}s "
        f"before one shared probe (outage level {level})."
    )


def _outage_clear():
    global _outage_level, _outage_until
    with _outage_lock:
        if not _outage_level:
            return
        _outage_level = 0
        _outage_until = 0.0
    display.log("[Service] Trade API recovered; resuming workers.")


def rate_limited_request(method, url, limiter, headers=None, json_payload=None):
    """One HTTP call through the shared session, gated by `limiter`.

    429s are absorbed by the limiter (waits out Retry-After). 403/405 soft bans
    are absorbed too: all threads pause and retry with escalating backoff so a
    transient anti-bot block self-heals instead of dropping bands. Only after the
    backoff cap is a soft-ban response returned for the caller to record failed.
    Other errors are the caller's to handle.
    """
    global rate_limit_hits
    waits = 0
    vpn.capture_ip_baseline()
    while True:
        vpn.wait_if_paused()
        probe_held = False
        if _outage_active():
            _outage_wait()
            _outage_probe_lock.acquire()
            probe_held = True
            # Another probe may have recovered or extended the cooldown while
            # this worker waited for the probe lock.
            if not _outage_active():
                _outage_probe_lock.release()
                probe_held = False
                continue
            try:
                _outage_wait()
            except Exception:
                _outage_probe_lock.release()
                raise
        pacing_wait = limiter.seconds_until_available()
        if (
            pacing_wait >= VPN_ROTATE_PACING_THRESHOLD
            and vpn.recover_long_pacing(limiter.name, pacing_wait)
        ):
            if probe_held:
                _outage_probe_lock.release()
            continue
        if not limiter.acquire(cancel_event=stop_event):
            if probe_held:
                _outage_probe_lock.release()
            raise RequestCancelled("stop requested during API pacing wait")
        # The limiter reconciles its window against the server's count using
        # when we sent, not when the reply landed; a round trip's skew is
        # enough to cost a slot in every window.
        sent_at = time.monotonic()
        try:
            response = session.request(method, url, headers=headers, json=json_payload, timeout=REQUEST_TIMEOUT)
        except Exception:
            if probe_held:
                _outage_probe_lock.release()
            raise
        if response.status_code in SOFTBAN_STATUSES:
            if probe_held:
                _outage_probe_lock.release()
            if _softban_pause(response.status_code, limiter.name):
                vpn.maybe_rotate()
                continue
            return response  # capped out; caller records the band as failed
        _softban_clear()
        is_429 = limiter.update_from_response(response, sent_at=sent_at)
        if response.status_code in TRANSIENT_HTTP_STATUSES:
            _outage_record(response.status_code)
            if probe_held:
                _outage_probe_lock.release()
            continue
        _outage_clear()
        if probe_held:
            _outage_probe_lock.release()
        if not is_429:
            return response
        waits += 1
        with _counter_lock:
            rate_limit_hits += 1
        display.log(
            f"[RateLimit] 429 on {limiter.name} "
            f"(Retry-After: {response.headers.get('Retry-After', '?')}s, wait {waits}/{MAX_429_WAITS})"
        )
        if waits >= MAX_429_WAITS:
            response.raise_for_status()
        vpn.maybe_rotate()


def wait_for_fetch_readiness(max_predicted_wait=30.0):
    """Avoid creating temporary search IDs while fetches cannot run soon."""
    logged = False
    while True:
        wait = fetch_limiter.seconds_until_available()
        if wait <= max_predicted_wait:
            return True
        if wait >= VPN_ROTATE_PACING_THRESHOLD and vpn.recover_long_pacing("fetch", wait):
            continue
        if not logged:
            display.log(
                f"[Pipeline] Delaying next search until fetch capacity returns "
                f"(about {wait:.0f}s) so its query ID does not go stale."
            )
            logged = True
        if stop_event.wait(min(max(0.1, wait - max_predicted_wait), 5.0)):
            return False


def limited_get(url, headers):
    global total_gets
    with _counter_lock:
        total_gets += 1
    return rate_limited_request("GET", url, fetch_limiter, headers=headers)


def limited_post(url, payload, headers):
    global total_posts
    with _counter_lock:
        total_posts += 1
    response = rate_limited_request("POST", url, search_limiter, headers=headers, json_payload=payload)
    response.raise_for_status()
    return response.json()


def fetch_worker():
    while not stop_event.is_set():
        try:
            task = get_request_queue.get(timeout=1)
        except queue.Empty:
            continue

        if task is None:
            get_request_queue.task_done()
            break

        url, ids, query_id, headers, pending = task
        fetch_url = f"{url}{','.join(ids)}?query={query_id}&realm=poe2"

        result = None
        retries = 0
        wait_time = 1

        while retries < MAX_RETRIES:
            try:
                response = limited_get(fetch_url, headers)
                response.raise_for_status()
                result = response.json()
                break
            except RequestCancelled:
                break
            except Exception as e:
                _log_api_error(
                    "fetch",
                    e,
                    {"item_type": pending.task["base_type"], "ids": ids, "query_id": query_id, "url": fetch_url},
                    response=getattr(e, "response", None),
                )
                record_error()
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status is not None and 400 <= status < 500 and status != 429:
                    # The request itself is rejected; retrying cannot succeed.
                    record_critical_error()
                    display.log(f"[Worker] Fetch rejected ({status}) for {ids}; not retrying.")
                    break
                retries += 1
                if retries >= MAX_RETRIES:
                    record_critical_error()
                    display.log(f"[Worker] Max retries reached for {ids}")
                else:
                    display.log(f"[Worker] Retrying in {wait_time} seconds...")
                    if stop_event.wait(wait_time):
                        break
                    wait_time = min(wait_time * BACKOFF_FACTOR, 60)

        pending.deliver(ids, result)
        get_request_queue.task_done()


def start_fetch_workers(count=None):
    threads = []
    for _ in range(max(1, count if count is not None else FETCH_WORKERS)):
        t = threading.Thread(target=fetch_worker, daemon=True)
        t.start()
        threads.append(t)
    return threads


def reset_runtime_state():
    """Reset process globals so sequential category runs are independent."""
    global total_posts, total_gets, errors, critical_errors, rate_limit_hits, softban_hits
    global _softban_until, _softban_level, _outage_until, _outage_level
    stop_event.clear()
    while True:
        try:
            get_request_queue.get_nowait()
            get_request_queue.task_done()
        except queue.Empty:
            break
    with _counter_lock:
        total_posts = total_gets = errors = critical_errors = 0
        rate_limit_hits = softban_hits = 0
    with _softban_lock:
        _softban_until = 0.0
        _softban_level = 0
    with _outage_lock:
        _outage_until = 0.0
        _outage_level = 0
    search_limiter.reset()
    fetch_limiter.reset()
    rate_monitor.reset()
