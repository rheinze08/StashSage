"""Adaptive rate limiting driven by the trade API's X-Rate-Limit headers.

The PoE trade API reports its policy on every response:

    X-Rate-Limit-Rules: Ip
    X-Rate-Limit-Ip: 8:10:60,15:60:120        (max hits : period s : penalty s)
    X-Rate-Limit-Ip-State: 1:10:0,3:60:0      (current hits : period s : active restriction s)
    Retry-After: 60                            (on 429 only)

`AdaptiveRateLimiter` starts from conservative defaults and replaces them with
the server-advertised limits as soon as the first response arrives, so the
scraper runs at the real budget instead of a hardcoded guess.
"""

import collections
import threading
import time


def _parse_seconds(value, fallback=60.0):
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return fallback


class _Window:
    __slots__ = ("max_hits", "period", "penalty", "hits")

    def __init__(self, max_hits, period, penalty=0.0):
        self.max_hits = max_hits
        self.period = period
        self.penalty = penalty
        self.hits = collections.deque()


class AdaptiveRateLimiter:
    """Thread-safe sliding-window limiter that syncs itself from response headers."""

    # A pacing pause longer than this is re-logged on this interval instead of
    # being announced once. Suppressing for the whole predicted wait silenced
    # the log for hours after a multi-hour window filled, including across the
    # reset that cancelled the wait.
    WAIT_LOG_INTERVAL = 300.0

    def __init__(self, name, default_rules, safety_margin=1, monitor=None, log=None):
        self.name = name
        self._cond = threading.Condition()
        self._safety = max(0, safety_margin)
        self._monitor = monitor
        self._log = log
        self._rules = {"default": {period: _Window(max_hits, period) for max_hits, period in default_rules}}
        self._learned = False
        self._blocked_until = 0.0
        self._last_wait_log = 0.0

    def acquire(self, cancel_event=None):
        """Block until a request slot is available in every active window."""
        with self._cond:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return False
                now = time.monotonic()
                wait = self._blocked_until - now
                binding = None
                if wait <= 0:
                    wait = 0.0
                    for windows in self._rules.values():
                        for w in windows.values():
                            while w.hits and now - w.hits[0] >= w.period:
                                w.hits.popleft()
                            allowed = max(1, w.max_hits - self._safety)
                            if len(w.hits) >= allowed:
                                w_wait = w.hits[0] + w.period - now
                                if w_wait > wait:
                                    wait = w_wait
                                    binding = w
                    if wait <= 0:
                        for windows in self._rules.values():
                            for w in windows.values():
                                w.hits.append(now)
                        return True
                # Surface long pacing pauses so a "slow" scrape is explainable
                # from the console (one log per wait episode, not per re-check).
                if self._log is not None and wait > 15 and now >= self._last_wait_log:
                    self._last_wait_log = now + min(wait, self.WAIT_LOG_INTERVAL)
                    reason = (
                        f"{binding.max_hits} per {binding.period:g}s window full"
                        if binding is not None else "server Retry-After/restriction"
                    )
                    self._log(f"[RateLimit] pacing {self.name}: waiting {wait:.0f}s ({reason})")
                # Cap the sleep so header updates and resets are picked up promptly.
                self._cond.wait(min(wait + 0.01, 0.25 if cancel_event is not None else 5.0))

    def wake(self):
        """Wake blocked acquirers so they can observe cancellation promptly."""
        with self._cond:
            self._cond.notify_all()

    def update_from_response(self, response, sent_at=None):
        """Sync limits from a response's headers. Returns True if it was a 429.

        `sent_at` is when the request being answered was put on the wire. The
        server counted it on arrival, so its window covers the same span as
        ours did at `sent_at` -- see `_reconcile_window`.
        """
        headers = response.headers
        is_429 = response.status_code == 429
        retry_after = 0.0
        with self._cond:
            rules_header = headers.get("X-Rate-Limit-Rules")
            if rules_header:
                parsed_any = False
                ref = sent_at if sent_at is not None else time.monotonic()
                for rule in (r.strip() for r in rules_header.split(",")):
                    limits_raw = headers.get(f"X-Rate-Limit-{rule}")
                    if not rule or not limits_raw:
                        continue
                    state_raw = headers.get(f"X-Rate-Limit-{rule}-State", "")
                    self._apply_rule(rule, limits_raw, state_raw, ref)
                    parsed_any = True
                if parsed_any and not self._learned:
                    self._rules.pop("default", None)
                    self._learned = True
                    if self._log is not None:
                        self._log(f"[RateLimit] learned server policy: {self._describe_locked()}")
            if is_429:
                retry_after = _parse_seconds(headers.get("Retry-After"), fallback=60.0)
                self._blocked_until = max(self._blocked_until, time.monotonic() + retry_after)
            self._cond.notify_all()
        if is_429 and self._monitor is not None:
            self._monitor.record_429(retry_after)
        return is_429

    def seconds_until_available(self):
        """Return the currently known pacing/restriction wait without blocking."""
        with self._cond:
            now = time.monotonic()
            wait = max(0.0, self._blocked_until - now)
            for windows in self._rules.values():
                for window in windows.values():
                    while window.hits and now - window.hits[0] >= window.period:
                        window.hits.popleft()
                    allowed = max(1, window.max_hits - self._safety)
                    if len(window.hits) >= allowed:
                        wait = max(wait, window.hits[0] + window.period - now)
            return max(0.0, wait)

    @staticmethod
    def _reconcile_window(w, current, ref):
        """Align our hit log for `w` with the server's own count of it.

        The deque holds send times, but the server counted `current` when the
        request landed. Measuring against "now" (a round trip later) prunes
        hits the server still counts and then pads them back with a fresh
        timestamp, pinning a slot for another full period -- so the limiter
        settles one slot below its own budget in every window.

        The server's count is authoritative in *both* directions. Padding up
        covers other clients on this IP and responses we never saw. Trimming
        down releases quota we no longer owe: once the public IP changes, the
        fresh IP's counters are what we must pace against, not the dead one's.
        """
        # Hits issued after the server took this measurement are not in
        # `current`; hold them aside so a slow response cannot discard them.
        newer = collections.deque()
        while w.hits and w.hits[-1] > ref:
            newer.appendleft(w.hits.pop())
        while w.hits and ref - w.hits[0] >= w.period:
            w.hits.popleft()
        while len(w.hits) < current:
            w.hits.append(ref)
        while len(w.hits) > current:
            w.hits.popleft()  # surplus is oldest-first, so it ages out first
        w.hits.extend(newer)

    def _apply_rule(self, rule, limits_raw, state_raw, ref=None):
        now = time.monotonic()
        if ref is None:
            ref = now
        windows = self._rules.setdefault(rule, {})

        states = {}
        for part in state_raw.split(","):
            fields = part.strip().split(":")
            if len(fields) < 2:
                continue
            try:
                current = int(float(fields[0]))
                period = float(fields[1])
                restricted = _parse_seconds(fields[2], 0.0) if len(fields) > 2 else 0.0
            except ValueError:
                continue
            states[period] = (current, restricted)

        seen = set()
        for part in limits_raw.split(","):
            fields = part.strip().split(":")
            if len(fields) < 2:
                continue
            try:
                max_hits = int(float(fields[0]))
                period = float(fields[1])
                penalty = _parse_seconds(fields[2], 0.0) if len(fields) > 2 else 0.0
            except ValueError:
                continue
            seen.add(period)
            w = windows.get(period)
            if w is None:
                w = windows[period] = _Window(max_hits, period, penalty)
            else:
                w.max_hits = max_hits
                w.penalty = penalty
            current, restricted = states.get(period, (None, 0.0))
            if current is not None:
                self._reconcile_window(w, current, ref)
            if restricted > 0:
                self._blocked_until = max(self._blocked_until, now + restricted)
        for period in [p for p in windows if p not in seen]:
            del windows[period]

    def reset(self):
        """Forget request history and penalties (e.g. after the IP changed)."""
        with self._cond:
            self._blocked_until = 0.0
            for windows in self._rules.values():
                for w in windows.values():
                    w.hits.clear()
            # The wait this reset just cancelled must not keep suppressing
            # pacing logs: a multi-hour predicted wait used to silence them
            # long after the limiter had been cleared and requests resumed.
            self._last_wait_log = 0.0
            self._cond.notify_all()

    def describe(self):
        with self._cond:
            return self._describe_locked()

    def _describe_locked(self):
        parts = []
        for rule, windows in self._rules.items():
            spec = ",".join(f"{w.max_hits}:{w.period:g}" for w in windows.values())
            parts.append(f"{rule}={spec}")
        return f"{self.name}[{' '.join(parts)}]"


class RateLimitMonitor:
    """Tracks 429 events so the VPN controller can decide when to rotate."""

    def __init__(self, window_seconds=300.0, max_429s=5, retry_after_threshold=120.0):
        self._lock = threading.Lock()
        self._events = collections.deque()
        self._window = window_seconds
        self._max_429s = max(1, max_429s)
        self._retry_after_threshold = retry_after_threshold
        self.total_429s = 0

    def _prune(self, now):
        while self._events and now - self._events[0][0] >= self._window:
            self._events.popleft()

    def record_429(self, retry_after):
        with self._lock:
            now = time.monotonic()
            self._events.append((now, retry_after))
            self.total_429s += 1
            self._prune(now)

    def should_rotate(self):
        with self._lock:
            self._prune(time.monotonic())
            if any(ra >= self._retry_after_threshold for _, ra in self._events):
                return True
            return len(self._events) >= self._max_429s

    def reset(self):
        with self._lock:
            self._events.clear()

    def describe(self):
        with self._lock:
            self._prune(time.monotonic())
            worst = max((ra for _, ra in self._events), default=0.0)
            return (
                f"{len(self._events)} rate-limit responses in the last "
                f"{self._window:g}s (worst Retry-After: {worst:g}s)"
            )
