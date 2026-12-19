import logging
from logging.handlers import RotatingFileHandler
import shutil
import sys
import threading
import time
from collections import defaultdict


def _bar(done, total, width=28):
    if total <= 0:
        return "[" + ("-" * width) + "]"
    ratio = max(0.0, min(1.0, done / total))
    filled = int(ratio * width)
    return "[" + ("#" * filled) + ("-" * (width - filled)) + "]"


class ProgressDisplay:
    def __init__(self):
        # Searches, fetch workers, and the completion writer all report here.
        self._lock = threading.RLock()
        self.enabled = sys.stdout.isatty()
        self.started = False
        self.finished = False
        self.footer_lines = 0
        self.last_render = 0
        self.render_interval = 0.5
        self.start_time = time.time()
        self.total_tasks = 0
        self.done_tasks = 0
        self.skipped_tasks = 0
        self.total_found = 0
        self.category_totals = {}
        self.category_done = {}
        self.current_category = ""
        self.current_item = ""
        self.current_detail = ""
        self.current_found = 0
        self._remaining_group_buckets = defaultdict(int)
        self._timing_buckets = {}
        self._timing_global = {"count": 0, "avg": 0.0}
        self._eta_revision = 0
        # Observers (e.g. a GUI) receive ("state", snapshot) and ("log", text)
        # events. They never affect terminal rendering and are isolated so a
        # misbehaving listener can't break a scrape.
        self._listeners = []
        self._file_logger = None

    def configure_log_file(self, path, max_bytes=20 * 1024 * 1024, backup_count=5):
        """Persist console/GUI log messages to a bounded, append-only log."""
        with self._lock:
            if not path:
                self._file_logger = None
                return
            logger = logging.getLogger(f"poe2trade.scraper.{id(self)}")
            logger.setLevel(logging.INFO)
            logger.propagate = False
            for handler in logger.handlers[:]:
                handler.close()
                logger.removeHandler(handler)
            handler = RotatingFileHandler(
                path,
                maxBytes=max(1, int(max_bytes)),
                backupCount=max(0, int(backup_count)),
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            logger.addHandler(handler)
            self._file_logger = logger

    # --- Observer API -----------------------------------------------------
    def add_listener(self, callback):
        with self._lock:
            self._listeners.append(callback)

    def remove_listener(self, callback):
        with self._lock:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    def snapshot(self):
        with self._lock:
            now = time.time()
            return {
                "total_tasks": self.total_tasks,
                "done_tasks": self.done_tasks,
                "skipped_tasks": self.skipped_tasks,
                "total_found": self.total_found,
                "current_found": self.current_found,
                "current_category": self.current_category,
                "current_item": self.current_item,
                "current_detail": self.current_detail,
                "category_totals": dict(self.category_totals),
                "category_done": dict(self.category_done),
                "start_time": self.start_time,
                "elapsed": max(0.0, now - self.start_time),
                "started": self.started,
                "finished": self.finished,
            }

    # --- ETA model --------------------------------------------------------
    def _band_width_class(self, min_price, max_price):
        if max_price is None:
            return "open"
        try:
            width = max_price - min_price + 1
        except TypeError:
            return "unknown"
        if width <= 2:
            return "narrow"
        if width <= 10:
            return "medium"
        if width <= 100:
            return "wide"
        return "huge"

    def _group_bucket(self, group):
        task = group.task
        size = len(group.members)
        if size <= 1:
            group_class = "solo"
        elif size <= 4:
            group_class = "merged-small"
        else:
            group_class = "merged-large"
        return (
            task.get("slot", ""),
            task.get("currency", ""),
            self._band_width_class(group.min_price, group.max_price),
            group_class,
        )

    def set_remaining_groups(self, groups):
        with self._lock:
            self._remaining_group_buckets = defaultdict(int)
            for group in groups:
                self._remaining_group_buckets[self._group_bucket(group)] += 1
            self._eta_revision += 1
            self._notify_state()

    def record_group_result(self, group, duration, requeued_groups=None):
        if duration is None or duration < 0:
            duration = 0.0
        requeued_groups = requeued_groups or []
        with self._lock:
            bucket = self._group_bucket(group)
            if self._remaining_group_buckets.get(bucket, 0) > 0:
                self._remaining_group_buckets[bucket] -= 1
                if self._remaining_group_buckets[bucket] <= 0:
                    self._remaining_group_buckets.pop(bucket, None)

            stat = self._timing_buckets.get(bucket, {"count": 0, "avg": 0.0})
            count = stat["count"] + 1
            stat["avg"] = stat["avg"] + ((duration - stat["avg"]) / count)
            stat["count"] = count
            self._timing_buckets[bucket] = stat

            global_count = self._timing_global["count"] + 1
            self._timing_global["avg"] = self._timing_global["avg"] + (
                (duration - self._timing_global["avg"]) / global_count
            )
            self._timing_global["count"] = global_count

            for requeued in requeued_groups:
                self._remaining_group_buckets[self._group_bucket(requeued)] += 1
            self._eta_revision += 1
            self._notify_state()

    def estimate_remaining_seconds(self):
        estimate, _revision = self.estimate_remaining()
        return estimate

    def estimate_remaining(self):
        """Return ``(seconds, revision)`` for deadline-based GUI countdowns."""
        with self._lock:
            if not self._remaining_group_buckets:
                return None, self._eta_revision
            global_avg = self._timing_global.get("avg", 0.0)
            if self._timing_global.get("count", 0) <= 0 or global_avg <= 0:
                return None, self._eta_revision
            estimate = 0.0
            for bucket, count in self._remaining_group_buckets.items():
                stat = self._timing_buckets.get(bucket)
                estimate += count * (stat["avg"] if stat and stat["count"] > 0 else global_avg)
            return estimate, self._eta_revision

    def _notify(self, kind, payload):
        for callback in list(self._listeners):
            try:
                callback(kind, payload)
            except Exception:
                pass

    def _notify_state(self):
        if self._listeners:
            self._notify("state", self.snapshot())

    # --- State transitions ------------------------------------------------
    def configure(self, total_tasks, category_totals):
        with self._lock:
            self.total_tasks = total_tasks
            self.category_totals = dict(category_totals)
            self.category_done = {key: 0 for key in category_totals}
            # Reset per-run accumulators so a second scrape in the same process
            # (e.g. launched again from the GUI) starts from a clean slate.
            self.done_tasks = 0
            self.skipped_tasks = 0
            self.total_found = 0
            self.current_found = 0
            self.current_category = ""
            self.current_item = ""
            self.current_detail = ""
            self._remaining_group_buckets = defaultdict(int)
            self._timing_buckets = {}
            self._timing_global = {"count": 0, "avg": 0.0}
            self._eta_revision += 1
            self.finished = False
            self.start_time = time.time()
            self._notify_state()

    def start(self):
        with self._lock:
            self.started = True
            if self.enabled:
                self.render(force=True)
            self._notify_state()

    def set_current(self, category, item_name, detail=""):
        with self._lock:
            self.current_category = category
            self.current_item = item_name
            self.current_detail = detail
            self.render()
            self._notify_state()

    def advance(self, category, found=0, skipped=False):
        with self._lock:
            self.done_tasks += 1
            self.total_found += found
            self.current_found = found
            if skipped:
                self.skipped_tasks += 1
            self.category_done[category] = self.category_done.get(category, 0) + 1
            self.render()
            self._notify_state()

    def note_skip(self):
        with self._lock:
            self.skipped_tasks += 1
            self.render()
            self._notify_state()

    def finish(self):
        with self._lock:
            self.finished = True
            if self.enabled and self.started:
                self.render(force=True)
                sys.stdout.write("\n")
                sys.stdout.flush()
            self._notify_state()

    def log(self, message):
        with self._lock:
            if self.enabled and self.started:
                self._clear_footer()
            print(message)
            if self._file_logger is not None:
                try:
                    self._file_logger.info(str(message))
                except Exception:
                    # Diagnostic persistence must never stop a scrape.
                    pass
            if self.enabled and self.started:
                self.render(force=True)
            self._notify("log", str(message))

    def render(self, force=False):
        if not self.enabled:
            return
        with self._lock:
            self._render_locked(force)

    def _render_locked(self, force):
        now = time.time()
        if not force and now - self.last_render < self.render_interval:
            return
        self.last_render = now

        elapsed = now - self.start_time
        overall_bar = _bar(self.done_tasks, self.total_tasks)
        overall_pct = (100 * self.done_tasks / self.total_tasks) if self.total_tasks else 0.0

        category_total = self.category_totals.get(self.current_category, 0)
        category_done = self.category_done.get(self.current_category, 0)
        category_bar = _bar(category_done, category_total)
        category_pct = (100 * category_done / category_total) if category_total else 0.0

        width = shutil.get_terminal_size((100, 20)).columns
        line1 = (
            f"Overall {overall_bar} {self.done_tasks}/{self.total_tasks} "
            f"({overall_pct:5.1f}%)"
        )
        line2 = (
            f"Category {self.current_category or '-'} {category_bar} "
            f"{category_done}/{category_total} ({category_pct:5.1f}%)"
        )
        line3 = f"Current {self.current_item or '-'}"
        if self.current_detail:
            line3 += f" | {self.current_detail}"
        rate = self.total_found / elapsed if elapsed > 0 else 0.0
        line4 = (
            f"Found {self.total_found} | Last {self.current_found} | "
            f"Skipped {self.skipped_tasks} | {rate:.2f} items/s | "
            f"Elapsed {elapsed:.0f}s"
        )

        lines = [line1[:width], line2[:width], line3[:width], line4[:width]]
        self._clear_footer()
        for line in lines:
            sys.stdout.write("\r\x1b[2K" + line + "\n")
        sys.stdout.flush()
        self.footer_lines = len(lines)

    def _clear_footer(self):
        for _ in range(self.footer_lines):
            sys.stdout.write("\x1b[1A\r\x1b[2K")
        self.footer_lines = 0


display = ProgressDisplay()
