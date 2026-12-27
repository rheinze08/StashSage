import json
import os
import socket
import sys
import threading
from datetime import datetime, timezone


# Five times the default 30s heartbeat: long enough to ride out a slow refresh,
# short enough that a dead run does not wedge its category for a whole cycle.
HEARTBEAT_STALE_SECONDS = 150

# Captured once: the liveness probe has to know the platform, and tests need to
# force it without mutating sys.platform for the whole interpreter.
_ON_WINDOWS = sys.platform == "win32"

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5


def _windows_pid_alive(pid):
    """Query a Windows process by handle rather than signalling it.

    OpenProcess + GetExitCodeProcess is the Windows liveness check. A process
    we are not allowed to open still exists, so access-denied counts as alive;
    any other failure -- chiefly a pid that names nothing -- counts as dead. A
    process whose exit code cannot be read is treated as alive: breaking a lock
    that is still held is worse than waiting out its heartbeat.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid > 0xFFFFFFFF:
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


class LockHeldError(RuntimeError):
    pass


class CategoryLock:
    def __init__(self, path, run_id, heartbeat_seconds=30):
        self.path = os.fspath(path)
        self.run_id = run_id
        self.acquired = False
        self.heartbeat_seconds = heartbeat_seconds
        self._stop = threading.Event()
        self._thread = None

    def inspect(self):
        try:
            with open(self.path, "r", encoding="utf-8") as stream:
                return json.load(stream)
        except (OSError, json.JSONDecodeError):
            return None

    @staticmethod
    def _pid_alive(pid):
        """Whether ``pid`` names a live process on this host.

        Never os.kill(pid, 0) on Windows. signal.CTRL_C_EVENT is 0 there, so
        os.kill takes its console-event branch and calls
        GenerateConsoleCtrlEvent: instead of probing, it delivers Ctrl+C to
        every process sharing the caller's console. Three lock tests reach this
        with the test's own pid, so running the suite in a real console
        interrupted it -- the release gate died with KeyboardInterrupt and
        PowerShell reported "The pipeline has been stopped" with nobody at the
        keyboard. Native scraper runs carried the same trap on lock contention
        and on `state release --break-lock`. POSIX keeps the signal-0 probe,
        which is correct there.
        """
        if _ON_WINDOWS:
            return _windows_pid_alive(pid)
        try:
            os.kill(int(pid), 0)
            return True
        except (OSError, ValueError, TypeError):
            return False

    @staticmethod
    def _heartbeat_age(record):
        """Seconds since the holder last refreshed, or None if unknowable."""
        stamp = record.get("heartbeat_at") or record.get("acquired_at")
        if not stamp:
            return None
        try:
            seen = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            return None
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - seen).total_seconds()

    @classmethod
    def is_stale(cls, record, max_age_seconds=HEARTBEAT_STALE_SECONDS):
        """Whether a lock record belongs to a run that is no longer alive.

        The heartbeat is authoritative; host and pid are only corroborating.
        That ordering matters under Docker, where the previous rule failed both
        ways: every container gets a fresh random hostname, so a lock left by a
        dead container never matched the host check and could never be
        auto-recovered -- and the scraper is pid 1 inside a container, so
        os.kill(1, 0) succeeds and a corpse looked alive.
        """
        if not record:
            return False
        age = cls._heartbeat_age(record)
        if age is None or age > max_age_seconds:
            return True
        # Heartbeat is fresh. A dead pid on this host is faster evidence, but
        # only where the pid means something: pid 1 is the container's own
        # init, alive by definition, and says nothing about another container.
        pid = record.get("pid")
        if record.get("host") == socket.gethostname() and pid not in (None, 1):
            return not cls._pid_alive(pid)
        return False

    def _recover_stale(self):
        record = self.inspect()
        if not self.is_stale(record):
            return False
        try:
            os.unlink(self.path)
            return True
        except FileNotFoundError:
            return True

    def _write_payload(self, acquired_at=None):
        payload = {
            "schema_version": 1,
            "run_id": self.run_id,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "acquired_at": acquired_at or datetime.now(timezone.utc).isoformat(),
            "heartbeat_at": datetime.now(timezone.utc).isoformat(),
        }
        temporary = self.path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
        os.replace(temporary, self.path)

    def _heartbeat(self):
        while not self._stop.wait(self.heartbeat_seconds):
            record = self.inspect()
            if not record or record.get("run_id") != self.run_id:
                return
            self._write_payload(record.get("acquired_at"))

    def acquire(self, _attempt=0):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        now = datetime.now(timezone.utc).isoformat()
        payload = {
            "schema_version": 1,
            "run_id": self.run_id,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "acquired_at": now,
            # Stamped here, not only by the heartbeat thread: a run that died
            # inside the first heartbeat interval otherwise left a record with
            # no heartbeat at all, and its age was unknowable.
            "heartbeat_at": now,
        }
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError as exc:
            # Bounded: recovering only to lose the race to another worker must
            # not spin.
            if _attempt < 2 and self._recover_stale():
                return self.acquire(_attempt + 1)
            raise LockHeldError(f"Category lock is already held: {self.path}") from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2)
        except Exception:
            os.unlink(self.path)
            raise
        self.acquired = True
        self._thread = threading.Thread(target=self._heartbeat, daemon=True, name="category-lock-heartbeat")
        self._thread.start()
        return self

    def release(self):
        if self.acquired:
            self._stop.set()
            if self._thread:
                self._thread.join(timeout=max(0.1, self.heartbeat_seconds))
            try:
                record = self.inspect()
                if record is None or record.get("run_id") == self.run_id:
                    os.unlink(self.path)
            except FileNotFoundError:
                pass
            self.acquired = False

    @classmethod
    def break_lock(cls, path, force=False):
        lock = cls(path, "inspection")
        record = lock.inspect()
        if record is None:
            return False
        if not cls.is_stale(record) and not force:
            age = cls._heartbeat_age(record)
            raise LockHeldError(
                "Lock is still being refreshed"
                + (f" ({age:.0f}s ago)" if age is not None else "")
                + "; pass --break-lock to override."
            )
        os.unlink(os.fspath(path))
        return True

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_args):
        self.release()
