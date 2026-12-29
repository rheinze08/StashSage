"""VPN rotation coordination.

The scraper cannot control ExpressVPN directly (it runs in a separate
container), so rotation is a handshake over the shared output volume:

1. When the rate-limit monitor reports sustained throttling, all request
   threads are paused and a flag file is written to the shared volume.
2. The `vpn-rotator.sh` watcher inside the expressvpn container sees the flag,
   reconnects to the next region, and removes the flag when done.
3. The scraper verifies connectivity again, resets its rate limiters (a new
   IP has a fresh budget), and resumes.

If the flag is never consumed (rotator not running, local run without Docker),
the scraper falls back to simply waiting out the server's Retry-After.
"""

import json
import os
import threading
import time
from datetime import datetime, timezone

import requests


class VpnController:
    def __init__(
        self,
        enabled,
        flag_path,
        rotate_timeout,
        verify_url,
        ip_check_url,
        monitor,
        limiters,
        cooldown=120.0,
        on_reset=None,
        log=print,
        forbidden_ips=(),
        on_forbidden_ip=None,
    ):
        # Egress addresses the scrape must never originate from -- normally the
        # host's own address. The container shares the VPN container's network
        # namespace, so a tunnel that drops without the container dying silently
        # re-routes over the host. Worse, the IP-change path below would read
        # that as a brand new address and hand the limiter a fresh quota, so the
        # scrape would speed *up* on the leaked connection. Treat a match as
        # fatal instead.
        self._forbidden_ips = {str(ip).strip() for ip in forbidden_ips if str(ip).strip()}
        self._on_forbidden_ip = on_forbidden_ip
        self.enabled = enabled
        self.rotations = 0
        self._flag_path = flag_path
        self._rotate_timeout = rotate_timeout
        self._verify_url = verify_url
        self._ip_check_url = ip_check_url
        self._monitor = monitor
        self._limiters = limiters
        self._cooldown = cooldown
        self._on_reset = on_reset
        self._log = log
        self._last_rotation = 0.0
        self._last_seen_ip = None
        self._rotate_lock = threading.Lock()
        self._resume = threading.Event()
        self._resume.set()

    def wait_if_paused(self):
        """Request threads call this before every network operation."""
        self._resume.wait()

    def check_egress_ip(self, ip, where):
        """Abort the scrape if `ip` is one the run must never originate from.

        Returns True when the address is acceptable (including unknown, since a
        failed lookup is not evidence of a leak).
        """
        if not ip or ip not in self._forbidden_ips:
            return True
        self._log(
            f"[Rotator] FATAL: egress IP {ip} is in SCRAPER_FORBIDDEN_EGRESS_IP "
            f"(detected during {where}). The VPN tunnel is down and traffic is "
            "leaving over the forbidden connection; stopping the scrape."
        )
        if self._on_forbidden_ip is not None:
            self._on_forbidden_ip(ip)
        return False

    def capture_ip_baseline(self):
        """Remember the current public IP once, before limiter state accumulates."""
        if self._last_seen_ip is not None:
            return self._last_seen_ip
        with self._rotate_lock:
            if self._last_seen_ip is None:
                ip = self._current_ip()
                self.check_egress_ip(ip, "startup baseline")
                self._last_seen_ip = ip
            return self._last_seen_ip

    def recover_long_pacing(self, limiter_name, wait_seconds):
        """Clear stale IP limits or force a rotation for an hours-long wait.

        This also detects a VPN change made outside the scraper. Without it,
        the in-memory limiter continues waiting on the previous IP's window.
        """
        if not self._rotate_lock.acquire(blocking=False):
            self._resume.wait()
            return True
        try:
            self._resume.clear()
            current_ip = self._current_ip()
            # Check before the reset below, never after: an unnoticed tunnel
            # drop looks exactly like a successful rotation from here.
            if not self.check_egress_ip(current_ip, f"{limiter_name} pacing"):
                return False
            if self._last_seen_ip and current_ip and current_ip != self._last_seen_ip:
                old_ip = self._last_seen_ip
                self._last_seen_ip = current_ip
                self._log(
                    f"[Rotator] External IP change detected during {limiter_name} pacing "
                    f"({old_ip} -> {current_ip}); clearing stale rate limits."
                )
                self._reset_after_ip_change()
                return True

            if current_ip and self._last_seen_ip is None:
                self._last_seen_ip = current_ip
            if not self.enabled:
                return False
            if self._last_rotation and time.monotonic() - self._last_rotation < self._cooldown:
                return False

            self._log(
                f"[Rotator] Rotation triggered by long {limiter_name} pacing wait "
                f"({wait_seconds:.0f}s)."
            )
            changed = self._do_rotate(reason=f"{limiter_name} pacing wait {wait_seconds:.0f}s")
            if changed:
                self._last_rotation = time.monotonic()
            return changed
        finally:
            self._resume.set()
            self._rotate_lock.release()

    def maybe_rotate(self):
        """Rotate the VPN if the monitor's thresholds are exceeded.

        Safe to call from any worker thread after a 429. Only one thread
        performs the rotation; the rest block until it finishes.
        """
        if not self.enabled or not self._monitor.should_rotate():
            return False
        if self._last_rotation and time.monotonic() - self._last_rotation < self._cooldown:
            return False
        if not self._rotate_lock.acquire(blocking=False):
            self._resume.wait()
            return True
        try:
            if not self._monitor.should_rotate():
                return False
            self._resume.clear()
            self._log(f"[Rotator] Rotation triggered: {self._monitor.describe()}")
            changed = self._do_rotate(reason=self._monitor.describe())
            if changed:
                self._last_rotation = time.monotonic()
            return changed
        finally:
            self._resume.set()
            self._rotate_lock.release()

    def force_reconnect(self, reason):
        """Reconnect the tunnel when the API is unreachable, not just throttled.

        A dropped tunnel (connection refused, timeouts) never trips the 429
        monitor, so `maybe_rotate` would never fire. The cooldown still applies
        so repeated connection errors cannot churn the VPN.
        """
        if not self.enabled:
            return False
        if self._last_rotation and time.monotonic() - self._last_rotation < self._cooldown:
            return False
        if not self._rotate_lock.acquire(blocking=False):
            self._resume.wait()
            return True
        try:
            self._resume.clear()
            self._log(f"[Rotator] Reconnect requested: {reason}")
            changed = self._do_rotate(reason=reason)
            # Count the attempt even when the IP did not change: the tunnel may
            # be back on the same address, and the cooldown must still hold.
            self._last_rotation = time.monotonic()
            return bool(changed)
        finally:
            self._resume.set()
            self._rotate_lock.release()

    def _do_rotate(self, reason=None):
        old_ip = self._current_ip() or self._last_seen_ip
        try:
            os.makedirs(os.path.dirname(self._flag_path), exist_ok=True)
            with open(self._flag_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "requested_at": datetime.now(timezone.utc).isoformat(),
                        "reason": reason or self._monitor.describe(),
                        "old_ip": old_ip,
                    },
                    f,
                )
        except OSError as e:
            self._log(f"[Rotator] Could not write rotation flag {self._flag_path}: {e}")
            return

        self._log(
            f"[Rotator] Request sent; waiting for VPN reconnect "
            f"(old IP: {old_ip or '?'}, flag: {self._flag_path})."
        )
        deadline = time.monotonic() + self._rotate_timeout
        while os.path.exists(self._flag_path) and time.monotonic() < deadline:
            time.sleep(2)

        if os.path.exists(self._flag_path):
            self._log(
                "[Rotator] Rotation flag was not consumed in time; is vpn-rotator.sh "
                "running? Falling back to waiting out the rate limit."
            )
            try:
                os.remove(self._flag_path)
            except OSError:
                pass
            return False
        else:
            if not self._await_connectivity():
                return False
            new_ip = self._current_ip()
            if not self.check_egress_ip(new_ip, "post-rotation verification"):
                return False
            if not old_ip or not new_ip:
                self._log(
                    "[Rotator] Could not verify both the old and new public IP; "
                    "keeping existing rate-limit state."
                )
                return False
            if old_ip == new_ip:
                self._log(f"[Rotator] Warning: VPN reconnected but IP is unchanged ({new_ip}).")
                return False
            self._log(f"[Rotator] VPN reconnected: {old_ip} -> {new_ip}.")
            self._last_seen_ip = new_ip
            self.rotations += 1

        # Never discard an IP quota unless a different public IP was verified.
        self._reset_after_ip_change()
        return True

    def _reset_after_ip_change(self):
        if self._on_reset is not None:
            self._on_reset()
        for limiter in self._limiters:
            limiter.reset()
        self._monitor.reset()
        self._log("[Rotator] Cleared rate-limit state; API requests resumed.")

    def _await_connectivity(self):
        for _ in range(45):
            try:
                requests.head(self._verify_url, timeout=5)
                return True
            except requests.RequestException:
                time.sleep(2)
        self._log("[Rotator] Connectivity check failed after rotation; keeping existing rate-limit state.")
        return False

    def _current_ip(self):
        if not self._ip_check_url:
            return None
        try:
            return requests.get(self._ip_check_url, timeout=5).text.strip()[:64]
        except requests.RequestException:
            return None
