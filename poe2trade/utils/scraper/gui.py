"""CustomTkinter monitor for the PoE2 scraper.

A small dev tool (we run it, not end users): it launches the scraper in a
background thread and renders live progress bars, an ETA, throughput, per
category progress, API-health counters, and a scrolling log. All data comes
from the scraper's own ``display`` singleton (see ``core/progress.py``), which
we subscribe to as an observer, so the terminal path is unaffected.

Run with::

    python -m poe2trade.utils.scraper.gui
"""

from __future__ import annotations

import argparse
import queue
import threading
import time
import os
from collections import deque

import customtkinter as ctk

try:  # package-relative (python -m poe2trade.utils.scraper.gui)
    from . import audit_divine_tail
    from . import main as scraper_main
    from .config import DEFAULT_CATEGORIES, DEFAULT_RANGE, ECONOMY_BANDS
    from .core import fetcher
    from .core.progress import display
    from .core.utils import load_types_data, resolve_categories
except ImportError:  # run directly from the scraper directory
    import audit_divine_tail
    import main as scraper_main
    from config import DEFAULT_CATEGORIES, DEFAULT_RANGE, ECONOMY_BANDS
    from core import fetcher
    from core.progress import display
    from core.utils import load_types_data, resolve_categories


POLL_MS = 250
GUI_FULLSCREEN = os.getenv("SCRAPER_GUI_FULLSCREEN", "0").lower() in {"1", "true", "yes"}
# ETA blends lifetime progress with a longer recent window. A short window was
# too jumpy because tasks complete in bursts after searches/fetches stall.
ETA_WINDOW_SAMPLES = 240  # ~60s at POLL_MS=250
ETA_MIN_DONE = 3
ETA_RECENT_WEIGHT_MAX = 0.45
ETA_RECENT_WEIGHT_MIN = 0.15
LOG_MAX_LINES = 800
LOG_TRIM_TO = 600
_FETCHER_COUNTERS = (
    "total_posts",
    "total_gets",
    "errors",
    "critical_errors",
    "rate_limit_hits",
    "softban_hits",
)


def _fmt_duration(seconds: float) -> str:
    if seconds is None or seconds < 0 or seconds != seconds:  # NaN guard
        return "--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m {s:02d}s"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


class ScraperMonitor(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        self.title("StashSage Scraper Monitor")
        self.geometry("880x760")
        self.minsize(720, 640)
        self.after_idle(self._fill_screen if GUI_FULLSCREEN else self._center_window)

        # Cross-thread plumbing: the display listener (any worker thread) only
        # enqueues log lines; all Tk widget access happens on the main thread in
        # the _poll loop, which reads numeric state via display.snapshot().
        self._log_queue: "queue.Queue[str]" = queue.Queue()
        self._worker: threading.Thread | None = None
        self._running = False
        self._eta_samples: "deque[tuple[float, int]]" = deque(maxlen=ETA_WINDOW_SAMPLES)
        self._shown_eta_seconds: float | None = None
        self._eta_deadline: float | None = None
        self._eta_revision: int | None = None
        self._cat_keys: tuple[str, ...] = ()
        self._cat_rows: dict[str, tuple[ctk.CTkProgressBar, ctk.CTkLabel]] = {}
        self._log_lines = 0

        self._build_controls()
        self._build_overall()
        self._build_stats()
        self._build_health()
        self._build_categories()
        self._build_log()

        display.add_listener(self._on_display_event)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(POLL_MS, self._poll)

    def _center_window(self) -> None:
        width = 880
        height = 760
        x = max((self.winfo_screenwidth() - width) // 2, 0)
        y = max((self.winfo_screenheight() - height) // 2, 0)
        self.geometry(f"{width}x{height}+{x}+{y}")

    def _fill_screen(self) -> None:
        self.geometry(f"{self.winfo_screenwidth()}x{self.winfo_screenheight()}+0+0")

    # --- Layout -----------------------------------------------------------
    def _build_controls(self) -> None:
        bar = ctk.CTkFrame(self)
        bar.pack(fill="x", padx=12, pady=(12, 6))
        selectors = ctk.CTkFrame(bar, fg_color="transparent")
        selectors.pack(fill="x", padx=6, pady=(4, 0))
        actions = ctk.CTkFrame(bar, fg_color="transparent")
        actions.pack(fill="x", padx=6, pady=(0, 4))

        ctk.CTkLabel(selectors, text="Job").pack(side="left", padx=(4, 4))
        self.job_var = ctk.StringVar(value="Scrape")
        ctk.CTkOptionMenu(
            selectors, width=120, variable=self.job_var,
            values=["Scrape", "Divine audit"],
        ).pack(side="left", padx=4)

        ctk.CTkLabel(selectors, text="Categories").pack(side="left", padx=(10, 4))
        self.cat_entry = ctk.CTkEntry(
            selectors, width=190, placeholder_text="modeled / all / comma list"
        )
        self.cat_entry.pack(side="left", padx=4, pady=8)

        ctk.CTkLabel(selectors, text="Rarity").pack(side="left", padx=(12, 4))
        self.rarity_var = ctk.StringVar(value="rare")
        ctk.CTkOptionMenu(
            selectors, width=100, variable=self.rarity_var,
            values=["normal", "magic", "rare", "unique"],
        ).pack(side="left", padx=4)

        self.fresh_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(actions, text="Fresh", variable=self.fresh_var).pack(
            side="left", padx=(4, 8), pady=8
        )
        self.economy_var = ctk.BooleanVar(value=bool(ECONOMY_BANDS))
        ctk.CTkCheckBox(actions, text="Economy bands", variable=self.economy_var).pack(
            side="left", padx=8, pady=8
        )

        self.stop_btn = ctk.CTkButton(
            actions, text="Stop", width=90, command=self._stop, state="disabled",
            fg_color="#8a2f2f", hover_color="#a53d3d",
        )
        self.stop_btn.pack(side="right", padx=(4, 4), pady=8)
        self.start_btn = ctk.CTkButton(actions, text="Start", width=90, command=self._start)
        self.start_btn.pack(side="right", padx=4)

    def _build_overall(self) -> None:
        frame = ctk.CTkFrame(self)
        frame.pack(fill="x", padx=12, pady=6)
        header = ctk.CTkFrame(frame, fg_color="transparent")
        header.pack(fill="x", padx=10, pady=(8, 0))
        ctk.CTkLabel(
            header, text="Overall", font=ctk.CTkFont(weight="bold")
        ).pack(side="left")
        self.overall_label = ctk.CTkLabel(header, text="0 / 0 (0.0%)")
        self.overall_label.pack(side="right")
        self.overall_bar = ctk.CTkProgressBar(frame)
        self.overall_bar.set(0)
        self.overall_bar.pack(fill="x", padx=10, pady=(4, 6))
        self.current_label = ctk.CTkLabel(
            frame, text="Idle", anchor="w", text_color=("gray30", "gray70")
        )
        self.current_label.pack(fill="x", padx=10, pady=(0, 8))

    def _build_stats(self) -> None:
        frame = ctk.CTkFrame(self)
        frame.pack(fill="x", padx=12, pady=6)
        self._stat_values: dict[str, ctk.CTkLabel] = {}
        cells = ["Elapsed", "ETA", "Items/s", "Tasks/s", "Found", "Skipped"]
        for i, name in enumerate(cells):
            frame.grid_columnconfigure(i, weight=1)
            cell = ctk.CTkFrame(frame, fg_color="transparent")
            cell.grid(row=0, column=i, sticky="ew", padx=6, pady=8)
            ctk.CTkLabel(
                cell, text=name, font=ctk.CTkFont(size=11),
                text_color=("gray30", "gray70"),
            ).pack()
            value = ctk.CTkLabel(cell, text="--", font=ctk.CTkFont(size=18, weight="bold"))
            value.pack()
            self._stat_values[name] = value

    def _build_health(self) -> None:
        frame = ctk.CTkFrame(self)
        frame.pack(fill="x", padx=12, pady=6)
        self.health_label = ctk.CTkLabel(
            frame, text="API health: idle", anchor="w", justify="left"
        )
        self.health_label.pack(fill="x", padx=10, pady=6)
        self.limits_label = ctk.CTkLabel(
            frame, text="", anchor="w", justify="left",
            font=ctk.CTkFont(size=11), text_color=("gray30", "gray70"),
        )
        self.limits_label.pack(fill="x", padx=10, pady=(0, 6))

    def _build_categories(self) -> None:
        self.cat_frame = ctk.CTkScrollableFrame(self, label_text="Per-category progress")
        self.cat_frame.pack(fill="both", expand=False, padx=12, pady=6, ipady=2)
        self.cat_frame.configure(height=170)

    def _build_log(self) -> None:
        frame = ctk.CTkFrame(self)
        frame.pack(fill="both", expand=True, padx=12, pady=(6, 12))
        header = ctk.CTkFrame(frame, fg_color="transparent")
        header.pack(fill="x", padx=8, pady=(6, 0))
        ctk.CTkLabel(header, text="Log", font=ctk.CTkFont(weight="bold")).pack(side="left")
        ctk.CTkButton(header, text="Clear", width=70, command=self._clear_log).pack(
            side="right"
        )
        self.log_box = ctk.CTkTextbox(frame, wrap="none", font=ctk.CTkFont(family="Consolas", size=12))
        self.log_box.pack(fill="both", expand=True, padx=8, pady=8)
        self.log_box.configure(state="disabled")

    # --- Run control ------------------------------------------------------
    def _start(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        raw = self.cat_entry.get().strip()
        categories = [c for c in raw.replace(",", " ").split() if c]
        job = self.job_var.get()
        rarity = self.rarity_var.get()
        fresh = bool(self.fresh_var.get())
        economy = bool(self.economy_var.get())

        self._running = True
        self._eta_samples.clear()
        self._shown_eta_seconds = None
        self._eta_deadline = None
        self._eta_revision = None
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal", text="Stop")
        for widget in (self.cat_entry,):
            widget.configure(state="disabled")

        self._worker = threading.Thread(
            target=self._run_job,
            args=(job, categories, rarity, fresh, economy),
            name="scraper-gui-worker",
            daemon=True,
        )
        self._worker.start()

    def _stop(self) -> None:
        fetcher.stop_event.set()
        fetcher.search_limiter.wake()
        fetcher.fetch_limiter.wake()
        self.stop_btn.configure(state="disabled", text="Stopping...")

    def _run_job(self, job, categories, rarity, fresh, economy) -> None:
        # Clear cross-run state: without this a second run stops immediately
        # (stop_event still set) and the health counters keep last run's totals.
        fetcher.stop_event.clear()
        for name in _FETCHER_COUNTERS:
            setattr(fetcher, name, 0)
        if job == "Divine audit":
            self._run_divine_audit(categories, rarity, fresh)
        else:
            self._run_scrape(categories, rarity, fresh, economy)

    def _run_scrape(self, categories, rarity, fresh, economy) -> None:
        scraper_main.ECONOMY_BANDS = economy
        try:
            types_data = load_types_data()
            scraper_main.types_data = types_data
            resolved = self._resolve_categories(categories, types_data)
            display.log(f"[GUI] Starting scrape: {resolved} (rarity={rarity}, fresh={fresh})")
            scraper_main.main(
                resolved, DEFAULT_RANGE, rarity=rarity, reset_progress=fresh
            )
            display.log("[GUI] Scrape finished.")
        except Exception as exc:  # surface crashes in the log instead of dying silently
            display.log(f"[GUI] Scrape failed: {exc!r}")

    def _run_divine_audit(self, categories, rarity, fresh) -> None:
        try:
            requested = categories or ["modeled"]
            # Same layout as the CLI workers: a per-worker report and the shared
            # per-slot progress directory, so GUI containers for different
            # workers never rewrite one progress file over each other.
            paths = audit_divine_tail.default_paths()
            args = argparse.Namespace(
                categories=requested,
                mode="sample",
                sample_size=8,
                bands=None,
                rarity=rarity,
                delay=2.0,
                min_total=10,
                output=paths["output"],
                progress_dir=paths["progress_dir"],
                progress=None,
                fresh=fresh,
                preflight_token=None,
            )
            display.log(
                f"[GUI] Starting divine tail audit: {requested} "
                f"(rarity={rarity}, fresh={fresh})"
            )
            audit_divine_tail.run_audit(
                args,
                log=lambda message: display.log(f"[Audit] {message}"),
                should_stop=fetcher.stop_event.is_set,
            )
            display.log("[GUI] Divine tail audit finished.")
        except Exception as exc:
            display.log(f"[GUI] Divine tail audit failed: {exc!r}")

    def _resolve_categories(self, categories, types_data):
        presets = scraper_main.MODEL_CATEGORY_PRESETS
        requested = {c.lower() for c in categories}
        if not categories:
            cats = DEFAULT_CATEGORIES or list(types_data["dirs"].keys())
        elif requested & presets:
            if not DEFAULT_CATEGORIES:
                raise ValueError("Model-supported preset requires categories in season.json.")
            cats = list(DEFAULT_CATEGORIES)
        elif any(c.lower() == "all" for c in categories):
            cats = list(types_data["dirs"].keys())
        else:
            cats = list(categories)
        return resolve_categories(cats, types_data["entries"])

    # --- Event pump -------------------------------------------------------
    def _on_display_event(self, kind: str, payload) -> None:
        # Runs on scraper threads; only touch the thread-safe queue here.
        if kind == "log":
            try:
                self._log_queue.put_nowait(payload)
            except queue.Full:
                pass

    def _poll(self) -> None:
        self._drain_logs()
        snap = display.snapshot()
        self._apply_state(snap)
        self._refresh_health()

        if self._worker is not None and not self._worker.is_alive():
            self._finalize_run()
        self.after(POLL_MS, self._poll)

    def _apply_state(self, snap: dict) -> None:
        total = snap["total_tasks"]
        done = snap["done_tasks"]
        elapsed = snap["elapsed"]
        ratio = (done / total) if total else 0.0
        self.overall_bar.set(ratio)
        self.overall_label.configure(text=f"{done} / {total} ({ratio * 100:.1f}%)")

        if self._running:
            item = snap["current_item"] or "-"
            cat = snap["current_category"] or "-"
            detail = snap["current_detail"]
            current = f"{cat}  |  {item}"
            if detail:
                current += f"  |  {detail}"
            self.current_label.configure(text=current)

        items_per_s = snap["total_found"] / elapsed if elapsed > 0 else 0.0
        self._stat_values["Elapsed"].configure(text=_fmt_duration(elapsed))
        self._stat_values["ETA"].configure(text=self._estimate_eta(done, total, elapsed))
        self._stat_values["Items/s"].configure(text=f"{items_per_s:.2f}")
        self._stat_values["Tasks/s"].configure(text=f"{self._tasks_per_s():.2f}")
        self._stat_values["Found"].configure(text=str(snap["total_found"]))
        self._stat_values["Skipped"].configure(text=str(snap["skipped_tasks"]))

        self._sync_categories(snap["category_totals"], snap["category_done"])

    def _estimate_eta(self, done: int, total: int, elapsed: float) -> str:
        if not self._running or total <= 0 or done >= total:
            self._shown_eta_seconds = None
            self._eta_deadline = None
            self._eta_revision = None
            return "--"
        now = time.time()
        self._eta_samples.append((now, done))
        learned_eta, revision = display.estimate_remaining()
        if learned_eta is not None and learned_eta > 0:
            if self._eta_deadline is None or revision != self._eta_revision:
                current = max(0.0, self._eta_deadline - now) if self._eta_deadline else learned_eta
                calibrated = learned_eta if self._eta_revision is None else (current * 0.35) + (learned_eta * 0.65)
                self._eta_deadline = now + calibrated
                self._eta_revision = revision
            self._shown_eta_seconds = max(
                max(0.0, self._eta_deadline - now),
                self._known_rate_wait_seconds(),
            )
            return _fmt_duration(self._shown_eta_seconds)

        if len(self._eta_samples) < 2 or done < ETA_MIN_DONE or elapsed <= 0:
            return "--"

        lifetime_rate = done / elapsed
        t0, d0 = self._eta_samples[0]
        dt = now - t0
        dd = done - d0
        recent_rate = (dd / dt) if dt > 0 and dd > 0 else None
        if lifetime_rate <= 0 and not recent_rate:
            return "--"

        if recent_rate is None:
            rate = lifetime_rate
        else:
            progress = done / total
            confidence = min(1.0, done / max(ETA_MIN_DONE, total * 0.25))
            recent_weight = ETA_RECENT_WEIGHT_MAX - (
                (ETA_RECENT_WEIGHT_MAX - ETA_RECENT_WEIGHT_MIN) * max(progress, confidence)
            )
            recent_weight = max(ETA_RECENT_WEIGHT_MIN, min(ETA_RECENT_WEIGHT_MAX, recent_weight))
            rate = (lifetime_rate * (1.0 - recent_weight)) + (recent_rate * recent_weight)

        if rate <= 0:
            return "--"
        fallback_eta = (total - done) / rate
        if self._shown_eta_seconds is None:
            self._shown_eta_seconds = fallback_eta
        else:
            self._shown_eta_seconds = (self._shown_eta_seconds * 0.85) + (fallback_eta * 0.15)
        return _fmt_duration(self._shown_eta_seconds)

    @staticmethod
    def _known_rate_wait_seconds() -> float:
        try:
            return max(
                fetcher.search_limiter.seconds_until_available(),
                fetcher.fetch_limiter.seconds_until_available(),
            )
        except Exception:
            return 0.0

    def _tasks_per_s(self) -> float:
        if len(self._eta_samples) < 2:
            return 0.0
        t0, d0 = self._eta_samples[0]
        tn, dn = self._eta_samples[-1]
        dt = tn - t0
        return (dn - d0) / dt if dt > 0 else 0.0

    def _sync_categories(self, totals: dict, done: dict) -> None:
        keys = tuple(sorted(totals))
        if keys != self._cat_keys:
            for child in self.cat_frame.winfo_children():
                child.destroy()
            self._cat_rows.clear()
            for key in keys:
                row = ctk.CTkFrame(self.cat_frame, fg_color="transparent")
                row.pack(fill="x", padx=4, pady=2)
                ctk.CTkLabel(row, text=key, width=150, anchor="w").pack(side="left")
                label = ctk.CTkLabel(row, text="0 / 0", width=90, anchor="e")
                label.pack(side="right")
                bar = ctk.CTkProgressBar(row)
                bar.set(0)
                bar.pack(side="left", fill="x", expand=True, padx=8)
                self._cat_rows[key] = (bar, label)
            self._cat_keys = keys

        for key in keys:
            total = totals.get(key, 0)
            d = done.get(key, 0)
            bar, label = self._cat_rows[key]
            bar.set((d / total) if total else 0.0)
            label.configure(text=f"{d} / {total}")

    def _refresh_health(self) -> None:
        r429 = getattr(fetcher, "rate_limit_hits", 0)
        soft = getattr(fetcher, "softban_hits", 0)
        errs = getattr(fetcher, "errors", 0)
        crit = getattr(fetcher, "critical_errors", 0)
        gets = getattr(fetcher, "total_gets", 0)
        posts = getattr(fetcher, "total_posts", 0)
        warn = r429 or soft or errs or crit
        self.health_label.configure(
            text=(
                f"API health: 429s {r429}  |  soft-bans {soft}  |  errors {errs}  |  "
                f"critical {crit}  |  POST {posts}  |  GET {gets}"
            ),
            text_color=("#b04a2f", "#e0a03c") if warn else ("gray30", "gray70"),
        )
        try:
            limits = f"{fetcher.search_limiter.describe()}  |  {fetcher.fetch_limiter.describe()}"
        except Exception:
            limits = ""
        self.limits_label.configure(text=limits)

    # --- Log pane ---------------------------------------------------------
    def _drain_logs(self) -> None:
        lines = []
        try:
            while True:
                lines.append(self._log_queue.get_nowait())
        except queue.Empty:
            pass
        if not lines:
            return
        self.log_box.configure(state="normal")
        self.log_box.insert("end", "\n".join(lines) + "\n")
        self._log_lines += len(lines)
        if self._log_lines > LOG_MAX_LINES:
            drop = self._log_lines - LOG_TRIM_TO
            self.log_box.delete("1.0", f"{drop + 1}.0")
            self._log_lines = LOG_TRIM_TO
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")
        self._log_lines = 0

    # --- Lifecycle --------------------------------------------------------
    def _finalize_run(self) -> None:
        self._worker = None
        self._running = False
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled", text="Stop")
        self.cat_entry.configure(state="normal")
        self.current_label.configure(text="Done")

    def _on_close(self) -> None:
        fetcher.stop_event.set()
        display.remove_listener(self._on_display_event)
        self.destroy()


def run() -> None:
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    app = ScraperMonitor()
    app.mainloop()


if __name__ == "__main__":
    run()
