"""Value unlisted items from the latest local StashScrape inside StashWatch."""

from collections import Counter
from datetime import datetime
from tkinter import messagebox

import customtkinter as ctk

from poe2trade.app import gui_tk as gui
from poe2trade.app.mispricing_stash import load_items, stash_snapshot
from poe2trade.app.mispricings import PricingWorker, agreement, price_items
from poe2trade.app.stash_watch_results import category_label, price_text


class StashPanel(ctk.CTkFrame):
    def __init__(self, parent):
        from poe2trade.app.stash_watch_ui import _table

        super().__init__(parent, fg_color="transparent")
        self.pack(fill="both", expand=True)
        self.worker = PricingWorker(self)
        self._key = None
        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.pack(fill="x", pady=4)
        self.rescan = ctk.CTkButton(toolbar, text="Rescan", width=90, command=lambda: self.show(force=True))
        self.rescan.pack(side="right")
        self.status = ctk.CTkLabel(toolbar, text="", anchor="w", justify="left", wraplength=550)
        self.status.pack(side="left", fill="x", expand=True)
        self.failures = ctk.CTkButton(self, text="", command=self._show_reasons, fg_color="#523C2F",
                                      hover_color="#70503A", anchor="w")
        self.table = ctk.CTkFrame(self, fg_color="transparent")
        self.tree = _table(self.table, [
            ("item", "Item", 210), ("category", "Category", 110), ("model", "Model (XGB)", 125),
            ("knn", "KNN median", 120), ("confidence", "Confidence", 100),
        ])

    def show(self, force=False):
        self.rescan.configure(state="disabled")
        self.status.configure(text="Checking the latest StashScrape…")
        # A different league may have been selected while this tab was hidden.
        self.table.pack_forget()
        self.failures.pack_forget()
        previous = self._key
        save_dir = (gui.state.config.get("stash_scrape_save_dir")
                    or gui.config_manager.DEFAULT_CONFIG["stash_scrape_save_dir"])

        def work(progress):
            snapshot = stash_snapshot(save_dir)
            if snapshot is None:
                raise ValueError("No saved items found. Run StashScrape first.")
            selection = gui.state.config.get("active_model_set")
            context = gui._mispricing_context()
            key = (snapshot, context)
            if key == previous and not force:
                return None
            progress("Reading unlisted items…")
            items = [item for item in load_items(snapshot) if item.listed is None and not item.listing_error]

            def report(done, total):
                if gui.state.config.get("active_model_set") != selection:
                    raise ValueError("The selected league changed during the scan. Rescan to update prices.")
                progress(f"Pricing unlisted items · {done:,} of {total:,}")

            report(0, len(items))
            estimates = price_items(items, gui._prediction_worker_payload_builder, report)
            if context != gui._mispricing_context():
                raise ValueError("The selected league changed during the scan. Rescan to update prices.")
            failures = Counter(e.error for e in estimates if e.xgb is None)
            priced = sorted((e for e in estimates if e.xgb is not None), key=lambda e: e.xgb, reverse=True)
            rows = [(e.item.name, category_label(e.item.category), price_text(e.xgb, "exalted"),
                     price_text(e.knn, "exalted") if e.knn is not None else "—", agreement(e.xgb, e.knn))
                    for e in priced]
            return key, rows, failures

        self.worker.start(work, lambda message: self.status.configure(text=message), self._done, self._error)

    def _error(self, message):
        self._key = None
        self.tree.delete(*self.tree.get_children())
        self.rescan.configure(state="normal")
        self.status.configure(text=message)

    def _done(self, result):
        if result is not None:
            self._key, rows, self._reasons = result
            snapshot, (_, league) = self._key
            self.tree.delete(*self.tree.get_children())
            for values in rows:
                self.tree.insert("", "end", values=values)
            self._summary = (f"Priced {len(rows):,} unlisted items · {league} · Last scan {datetime.now():%Y-%m-%d %H:%M:%S}"
                             f"\n{snapshot.run_dir.name}")
        self.status.configure(text=self._summary)
        self.rescan.configure(state="normal")
        if self._reasons:
            reason = self._reasons.most_common(1)[0][0]
            self.failures.configure(text=f"Couldn’t price {self._reasons.total()} · {reason[:60]} · Details")
            self.failures.pack(fill="x", pady=(0, 4))
        self.table.pack(fill="both", expand=True)

    def _show_reasons(self):
        message = "\n".join(f"{count} × {reason}" for reason, count in self._reasons.most_common())
        messagebox.showinfo("Couldn’t price", message, parent=self)

    def destroy(self):
        self.worker.cancel()
        super().destroy()
