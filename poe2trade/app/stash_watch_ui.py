"""Saved-watch dashboard with exact check snapshots and explicit settings edits."""
from __future__ import annotations

from collections import Counter
import datetime
import math
from pathlib import Path
import queue
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import customtkinter as ctk

from poe2trade.app.mispricings import PriceQuery, PricingWorker, agreement, price_bound, scan_watch
from poe2trade.app.stash_watch import PRICE_COLUMNS, WatchSpec
from poe2trade.app.stash_watch_results import category_label, price_text, previous_price_text, result_csv, CHANGE_LABELS, SALE_EVENT
from poe2trade.app.stash_watch_trade import catalog


INTERVALS = {"15 minutes": 15, "30 minutes": 30, "1 hour": 60, "2 hours": 120}
ALL_CATEGORIES = "All categories"
ARMED_DOT_COLOR = "#4CAF50"
DISARMED_DOT_COLOR = "#FF5C5C"
SCOPE_LABELS = {"merchant": "Merchant", "all": "Public"}
SCOPE_TYPES = {"Merchant": "merchant", "Public": "all"}


def interval_label(minutes):
    return next((name for name, value in INTERVALS.items() if value == minutes), f"{minutes} minutes (existing)")


def interval_minutes(label, existing=None):
    if label in INTERVALS:
        return INTERVALS[label]
    if type(existing) is int and 1 <= existing <= 10080 and label == interval_label(existing):
        return existing
    raise ValueError("Choose one of the four check intervals")


def _date(timestamp):
    return datetime.datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S") if timestamp is not None else "—"


def scope_text(settings):
    scope = "Merchant" if settings["listing_type"] == "merchant" else "All public listings"
    categories = ", ".join(category_label(name) for name in settings["categories"]) or "All categories"
    return f"{settings['account']} · {settings['league']} · {scope} · {categories}"


def event_text(event):
    row = event.get("after") or event.get("before") or {}
    price = lambda item: f"{item.get('price')} {item.get('currency', '')}" if item.get("price") is not None else "unpriced"
    kind = event["type"]
    if kind == "price_changed":
        text = f"price changed {price(event['before'])} → {price(event['after'])}"
    elif kind == SALE_EVENT:
        text = f"sold for {price(row)}"
    elif kind == "listing_no_longer_observed":
        text = f"no longer observed; last listed at {price(row)} (sale or delisting unknown)"
    elif kind == "listing_reappeared":
        text = f"appeared again at {price(row)}"
    else:
        text = f"listed at {price(row)}"
    return f"{_date(event['observed_at'])} · {row.get('item', event.get('listing_id', ''))} · {text}"


def _table(parent, columns, *, height=8):
    frame = ctk.CTkFrame(parent, fg_color="transparent")
    frame.pack(fill="both", expand=True)
    frame.grid_columnconfigure(0, weight=1)
    frame.grid_rowconfigure(0, weight=1)
    style = ttk.Style(parent)
    style.theme_use("clam")
    style.configure("Watch.Treeview", background="#202A33", foreground="#DCE5EE", fieldbackground="#202A33", rowheight=29)
    style.configure("Watch.Treeview.Heading", font=("Segoe UI", 10, "bold"), background="#2E3A46", foreground="white", padding=(8, 6), relief="flat")
    style.map("Watch.Treeview.Heading", background=[("active", "#3A4A59")])
    style.map("Watch.Treeview", background=[("selected", "#1F6AA5")], foreground=[("selected", "white")])
    tree = ttk.Treeview(frame, columns=[name for name, _, _ in columns], show="headings", height=height,
                        selectmode="browse", style="Watch.Treeview")
    for name, label, width in columns:
        tree.heading(name, text=label)
        tree.column(name, width=width, minwidth=75, stretch=name == "item")
    tree.grid(row=0, column=0, sticky="nsew")
    vertical = ttk.Scrollbar(frame, command=tree.yview)
    horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")
    tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    tree.tag_configure("missing", foreground="#A9B2BC")
    tree.tag_configure("changed", foreground="#E9BE75")
    tree.tag_configure("unknown", foreground="#C2B3DE")
    return tree


def _sync_table(tree, entries):
    """Keep identities, selection and scroll stable when saved results change."""
    selected, focus, scroll = tree.selection(), tree.focus(), tree.yview()
    keys = {key for key, _, _ in entries}
    for key in tree.get_children():
        if key not in keys:
            tree.delete(key)
    for index, (key, values, tags) in enumerate(entries):
        if tree.exists(key):
            if tuple(tree.item(key, "values")) != tuple(str(value) for value in values) or tuple(tree.item(key, "tags")) != tuple(tags):
                tree.item(key, values=values, tags=tags)
            if tree.index(key) != index:
                tree.move(key, "", index)
        else:
            tree.insert("", index, iid=key, values=values, tags=tags)
    retained = [key for key in selected if key in keys]
    if retained and tuple(retained) != tree.selection():
        tree.selection_set(retained)
    if focus in keys:
        tree.focus(focus)
    if scroll:
        tree.yview_moveto(scroll[0])


class WatchEditor(ctk.CTkToplevel):
    def __init__(self, parent, runtime, on_saved, watch_id=None):
        super().__init__(parent)
        self.runtime, self.on_saved, self.watch_id = runtime, on_saved, watch_id
        self.original = runtime.manager.store.get(watch_id) if watch_id else None
        self.title("Edit watch" if watch_id else "New watch")
        self.geometry("650x650")
        self.minsize(520, 480)
        self.transient(parent.winfo_toplevel())
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        form = ctk.CTkScrollableFrame(self)
        form.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)
        form.grid_columnconfigure(1, weight=1)
        values = self.original["settings"] if self.original else {}
        options = catalog()

        def field(label, widget, index):
            ctk.CTkLabel(form, text=label).grid(row=index, column=0, sticky="w", padx=10, pady=8)
            widget.grid(row=index, column=1, sticky="ew", padx=10, pady=8)
            return widget

        self.account = field("Account", ctk.CTkEntry(form, placeholder_text="Player#1234"), 0)
        self.account.insert(0, values.get("account", runtime.config.get("stash_scrape_username", "")))
        self.league = field("League", ctk.CTkComboBox(form, values=options["leagues"] or ["Enter trade league name"]), 1)
        self.league.set(values.get("league", options["leagues"][0] if options["leagues"] else ""))
        self.scope = field("Listings to watch", ctk.CTkOptionMenu(form, values=["Merchant", "All public listings"]), 2)
        self.scope.set("All public listings" if values.get("listing_type") == "all" else "Merchant")
        self.existing_interval = values.get("interval_minutes")
        intervals = list(INTERVALS)
        if self.existing_interval and self.existing_interval not in INTERVALS.values():
            intervals.append(interval_label(self.existing_interval))
        self.interval = field("Check every", ctk.CTkOptionMenu(form, values=intervals), 3)
        self.interval.set(interval_label(values.get("interval_minutes", 30)))
        self.all_categories = tk.BooleanVar(value=not values.get("categories"))
        ctk.CTkCheckBox(form, text="All categories", variable=self.all_categories,
                        command=self._categories_changed).grid(row=4, column=0, columnspan=2, sticky="w", padx=10, pady=12)
        category_frame = ctk.CTkFrame(form, fg_color="transparent")
        category_frame.grid(row=5, column=0, columnspan=2, sticky="ew", padx=4)
        self.category_vars = {}
        names = list(dict.fromkeys([*options["categories"], *values.get("categories", [])]))
        for index, name in enumerate(names):
            variable = tk.BooleanVar(value=name in values.get("categories", []))
            self.category_vars[name] = variable
            ctk.CTkCheckBox(category_frame, text=category_label(name), variable=variable,
                            command=lambda: self.all_categories.set(False)).grid(row=index // 2, column=index % 2, sticky="w", padx=8, pady=5)
        ctk.CTkLabel(form, text="Changing account, league, listing scope or categories ends any sales session and begins a new baseline. Earlier checks stay in history. Changing only the interval keeps the baseline.",
                     justify="left", wraplength=520, text_color="#9AA7B4").grid(row=6, column=0, columnspan=2, sticky="w", padx=10, pady=12)
        if not self.original:
            ctk.CTkLabel(form, text="Sold! starts paused. Use Check now once, or Start watching for repeated checks.",
                         justify="left", wraplength=520).grid(row=7, column=0, columnspan=2, sticky="w", padx=10, pady=8)
        self.message = ctk.CTkLabel(self, text="", text_color="#E9BE75", wraplength=600)
        self.message.grid(row=1, column=0, sticky="ew", padx=12)
        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.grid(row=2, column=0, sticky="ew", padx=12, pady=(4, 12))
        ctk.CTkButton(buttons, text="Save changes" if watch_id else "Create watch", command=self._save).pack(side="right")
        ctk.CTkButton(buttons, text="Cancel", command=self.destroy, fg_color="#354350").pack(side="right", padx=8)
        self.bind("<Escape>", lambda _event: self.destroy())

    def _categories_changed(self):
        if self.all_categories.get():
            for variable in self.category_vars.values():
                variable.set(False)

    def _spec(self):
        categories = () if self.all_categories.get() else tuple(name for name, variable in self.category_vars.items() if variable.get())
        if not self.all_categories.get() and not categories:
            raise ValueError("Choose categories or select All categories")
        return WatchSpec(account=self.account.get(), league=self.league.get(),
                         listing_type="merchant" if self.scope.get() == "Merchant" else "all",
                         categories=categories, interval_minutes=interval_minutes(self.interval.get(), self.existing_interval))

    def _save(self):
        try:
            spec = self._spec()
            if not self.original and any(WatchSpec(**watch["settings"]).scope == spec.scope
                                         for watch in self.runtime.manager.store.watches()):
                raise ValueError("A watch for these settings already exists. Select it or use Edit watch.")
            if self.original and spec == WatchSpec(**self.original["settings"]):
                current = self.runtime.manager.store.get(self.watch_id)
                if current["settings_version"] != self.original["settings_version"]:
                    raise ValueError("Watch settings changed; reopen Edit watch")
                watch = current
            else:
                watch = self.runtime.manager.save(spec, watch_id=self.watch_id,
                                                  expected_version=self.original["settings_version"] if self.original else None)
            self.on_saved(watch["id"])
            self.destroy()
        except (ValueError, KeyError, OSError) as exc:
            self.message.configure(text=str(exc))


class StashWatchView(ctk.CTkFrame):
    PAGE_SIZE = 100

    def __init__(self, parent, runtime):
        from poe2trade.app.stash_watch_stash import StashPanel

        super().__init__(parent, fg_color="transparent")
        self.runtime, self.manager = runtime, runtime.manager
        self.watch_id = None
        self._names, self._run_names, self._rows = {}, {}, {}
        self._selected_run = None
        self._offset = 0
        self._sort, self._descending = "percent", False
        self.price_worker = PricingWorker(self)
        self._price_key = self._scan = None
        self._prices, self._errors, self._rates = {}, {}, {}
        self._checks_before, self._activity_before = None, None
        self._check_pages, self._activity_pages = [], []
        self._checks_page, self._activity_page = [], []
        self._history_before, self._history_pages = None, []
        self._history_key = None
        self._history_visible = False
        self._stopping = None
        self._editor = None
        self._after_id = None
        self.pack(fill="both", expand=True)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(5, weight=1)
        header = ctk.CTkFrame(self, corner_radius=10, fg_color="#202A33")
        header.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 8))
        header.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(header, text="Sold!", font=("Segoe UI", 24, "bold")).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 2))
        sold_controls = ctk.CTkFrame(header, fg_color="transparent")
        sold_controls.grid(row=1, column=0, sticky="w", padx=12, pady=(0, 10))
        self.status_dot = ctk.CTkFrame(
            sold_controls, width=12, height=12, corner_radius=6, fg_color=DISARMED_DOT_COLOR
        )
        self.status_dot.pack(side="left", padx=(0, 8))
        self.session_enabled = tk.BooleanVar(master=self)
        self.session_switch = ctk.CTkSwitch(
            sold_controls, text="Arm Sold!", state="disabled",
            variable=self.session_enabled, command=self._toggle_session,
        )
        self.session_switch.pack(side="left", padx=(0, 10))
        self.scope_selector = ctk.CTkSegmentedButton(
            sold_controls, values=["Merchant", "Public"], state="disabled",
            command=self._scope_changed,
        )
        self.scope_selector.set(SCOPE_LABELS.get(self.runtime.control._default_listing_type(), "Merchant"))
        self.scope_selector.pack(side="left")
        self._scope_sync_key = None
        self.session_status = ctk.CTkLabel(header, text="", anchor="w", justify="left", wraplength=510)
        self.session_status.grid(row=1, column=1, sticky="ew", padx=12, pady=(0, 10))
        self.sold_indicator = ctk.CTkButton(header, text="", fg_color="#176B51", hover_color="#218264",
                                            command=lambda: self.tabs.set("Sold"))
        self.sale_toast = ctk.CTkLabel(self.winfo_toplevel(), text="", fg_color="#176B51", text_color="white",
                                       font=("Segoe UI", 14, "bold"), corner_radius=8, padx=16, pady=10, wraplength=440)
        self._sale_timer = self.after(250, self._show_next_sale)
        selector = ctk.CTkFrame(self, fg_color="transparent")
        selector.grid(row=1, column=0, sticky="ew", padx=12, pady=4)
        selector.grid_columnconfigure(0, weight=1)
        self.saved = ctk.CTkOptionMenu(selector, values=["No saved watches"], command=self._choose, dynamic_resizing=False)
        self.saved.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.new_button = ctk.CTkButton(selector, text="New watch", width=110, command=lambda: self._guard(self._new_watch))
        self.new_button.grid(row=0, column=1, padx=(0, 8))
        self.edit_button = ctk.CTkButton(selector, text="Edit watch", width=110, command=lambda: self._guard(self._edit_watch))
        self.edit_button.grid(row=0, column=2)
        controls = ctk.CTkFrame(self, fg_color="transparent")
        controls.grid(row=2, column=0, sticky="ew", padx=12, pady=4)
        controls.grid_columnconfigure(0, weight=1)
        self.status = ctk.CTkLabel(controls, text="", anchor="w", justify="left", wraplength=510)
        self.status.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.watch_button = ctk.CTkButton(controls, text="Start watching", width=140, command=lambda: self._guard(self._toggle_watching))
        self.watch_button.grid(row=0, column=1, padx=(0, 8))
        self.check_button = ctk.CTkButton(controls, text="Check now", width=110, command=lambda: self._guard(self._check))
        self.check_button.grid(row=0, column=2)
        self.timing = ctk.CTkLabel(self, text="", anchor="w", text_color="#9AA7B4")
        self.timing.grid(row=3, column=0, sticky="ew", padx=12)
        self.message = ctk.CTkLabel(self, text="", anchor="w", text_color="#E9BE75", wraplength=820, justify="left", height=20)
        self.message.grid(row=4, column=0, sticky="ew", padx=12)
        self.tabs = ctk.CTkTabview(self, command=self._tab_changed)
        self.tabs.grid(row=5, column=0, sticky="nsew", padx=12, pady=(0, 12))
        listings, sold, checks, activity = (self.tabs.add(name) for name in ("Listings", "Sold", "Checks", "Activity"))
        self.stash_panel = StashPanel(self.tabs.add("My Stash"))
        listings.grid_columnconfigure(0, weight=1)
        listings.grid_rowconfigure(3, weight=1)
        toolbar = ctk.CTkFrame(listings, fg_color="transparent")
        toolbar.grid(row=0, column=0, sticky="ew", pady=4)
        toolbar.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(toolbar, text="Check:").grid(row=0, column=0, padx=(0, 8))
        self.run_selector = ctk.CTkOptionMenu(toolbar, values=["Latest captured result"], command=self._choose_run, dynamic_resizing=False)
        self.run_selector.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self.rescan = ctk.CTkButton(toolbar, text="Rescan", width=90, state="disabled", command=self._rescan)
        self.rescan.grid(row=0, column=2, padx=(0, 8))
        self.export_button = ctk.CTkButton(toolbar, text="Export CSV", width=110, command=lambda: self._guard(self._export))
        self.export_button.grid(row=0, column=3)
        filters = ctk.CTkFrame(listings, fg_color="transparent")
        filters.grid(row=1, column=0, sticky="ew", pady=4)
        filters.grid_columnconfigure(0, weight=1)
        self.search_var = tk.StringVar(master=self)
        search_box = ctk.CTkFrame(filters, fg_color="transparent")
        search_box.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkLabel(search_box, text="Search").pack(side="left", padx=(0, 6))
        self.search = ctk.CTkEntry(search_box, textvariable=self.search_var, width=140)
        self.search.pack(side="left", fill="x", expand=True)
        self.search.bind("<Escape>", lambda _event: self.search_var.set(""))
        self.search_var.trace_add("write", self._filter_changed)
        self.filter = ctk.CTkOptionMenu(filters, values=["All", "Still listed", "No longer observed", "Changed", "Unknown"], command=lambda _value: self._filter_changed(), width=170)
        self.filter.grid(row=0, column=1, padx=(0, 8))
        self.category = ctk.CTkOptionMenu(filters, values=[ALL_CATEGORIES], command=self._filter_changed,
                                          width=150, dynamic_resizing=False)
        self.category.grid(row=0, column=2)
        self.minimum, self.maximum, self.threshold = (tk.StringVar(master=self) for _ in range(3))
        bounds = ctk.CTkFrame(filters, fg_color="transparent")
        bounds.grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        for label, var in (("Min XGB", self.minimum), ("Max XGB", self.maximum), ("Min |deviation| %", self.threshold)):
            ctk.CTkLabel(bounds, text=label).pack(side="left", padx=(0, 6))
            field = ctk.CTkEntry(bounds, width=70, textvariable=var)
            field.pack(side="left", padx=(0, 12))
            field.bind("<Escape>", lambda _e, v=var: v.set(""))
            var.trace_add("write", self._filter_changed)
            if var is self.maximum:
                ctk.CTkLabel(bounds, text="e / c / d", text_color="#9AA7B4").pack(side="left", padx=(0, 18))
        # CTkEntry also adds a write trace. Both callbacks keep the view alive
        # in Tcl after widget destruction. Snapshot only the traces we created.
        self._filter_traces = [
            (var, name) for var in (self.search_var, self.minimum, self.maximum, self.threshold)
            for modes, name in var.trace_info() if modes == ("write",)
        ]
        summary = ctk.CTkFrame(listings, fg_color="transparent")
        summary.grid(row=2, column=0, sticky="ew")
        self.result_status = ctk.CTkLabel(summary, text="", anchor="w", justify="left", wraplength=820)
        self.result_status.pack(fill="x")
        self.price_status = ctk.CTkLabel(summary, text="", anchor="w", justify="left", text_color="#A9C8DE", wraplength=510)
        self.price_status.pack(side="left", fill="x", expand=True)
        self.failures = ctk.CTkButton(summary, text="", command=self._show_reasons,
                                      fg_color="#523C2F", hover_color="#70503A")
        table = ctk.CTkFrame(listings, fg_color="transparent")
        table.grid(row=3, column=0, sticky="nsew")
        columns = [("item", "Item", 190), ("price", "Last listed price", 120), ("model", "Model (XGB)", 105),
                   ("percent", "Deviation %", 105), ("delta", "Deviation (currency)", 155),
                   ("confidence", "Confidence", 100), ("knn", "KNN median", 105),
                   ("remaining", "Still listed?", 95), ("previous_price", "Previous price", 120),
                   ("change", "Change", 155), ("stash_name", "Stash", 120)]
        self._headings = {name: label for name, label, _ in columns}
        self.tree = _table(table, columns)
        for name, label, _ in columns:
            self.tree.heading(name, text=label, command=lambda name=name: self._sort_by(name))
        self._update_headings()
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._listing_selected())
        self.page_label, self.previous_button, self.next_button = self._pager(listings, self._page, grid_row=4)
        self.history_toggle = ctk.CTkButton(self.page_label.master, text="Show history", width=110, command=self._toggle_history)
        self.history_toggle.pack(side="right", padx=8)
        self.detail = ctk.CTkLabel(listings, text="Select a listing to review its history. No longer observed does not confirm a sale.",
                                  anchor="w", justify="left", wraplength=820, text_color="#9AA7B4")
        self.detail.grid(row=5, column=0, sticky="ew", pady=4)
        self.history_panel = ctk.CTkFrame(listings, fg_color="transparent", height=100)
        self.history_panel.grid(row=6, column=0, sticky="ew")
        self.history = _table(self.history_panel, [("time", "Observation time", 170), ("price", "Listed price", 130),
                                       ("coverage", "Check coverage", 150)], height=3)
        self.history_label, self.history_previous, self.history_next = self._pager(listings, self._history_page, grid_row=7)
        self.history_panel.grid_remove()
        self.history_label.master.grid_remove()
        sold.grid_columnconfigure(0, weight=1)
        sold.grid_rowconfigure(1, weight=1)
        sold.grid_rowconfigure(2, weight=2)
        self.sales_total = ctk.CTkLabel(sold, text="No sales yet", anchor="w", font=("Segoe UI", 15, "bold"))
        self.sales_total.grid(row=0, column=0, sticky="ew", pady=4)
        sessions = ctk.CTkFrame(sold, fg_color="transparent")
        sessions.grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        self.sessions = _table(sessions, [("start", "Session started", 160), ("end", "Ended", 160),
                                         ("league", "League", 140), ("sold", "Sold", 75),
                                         ("take", "Exalted", 115), ("unconverted", "Unconverted", 110)], height=3)
        feed = ctk.CTkFrame(sold, fg_color="transparent")
        feed.grid(row=2, column=0, sticky="nsew")
        self.sales = _table(feed, [("sold", "Sold at", 160), ("item", "Item", 180), ("price", "Listed price", 125),
                                   ("first", "First seen", 160), ("session", "Session started", 160)], height=5)
        self.checks = _table(checks, [("time", "Time", 170), ("outcome", "Outcome", 135), ("captured", "Captured", 80),
                                    ("new", "New", 75), ("price_changed", "Price changed", 105), ("sold", "Sold", 75),
                                    ("no_longer_observed", "No longer observed", 145), ("scope", "Scope", 300)])
        self.checks.bind("<Double-1>", lambda _event: self._open_check())
        self.checks.bind("<Return>", lambda _event: self._open_check())
        ctk.CTkButton(checks, text="View selected check", command=lambda: self._guard(self._open_check), width=170).pack(anchor="w", pady=4)
        self.checks_label, self.checks_previous, self.checks_next = self._pager(checks, self._checks_paginate)
        self.activity = _table(activity, [("time", "Time", 170), ("item", "Item", 220), ("change", "Change", 170),
                                         ("before", "Before price", 120), ("after", "After price", 120)])
        self.activity.bind("<<TreeviewSelect>>", lambda _event: self._activity_selected())
        self.activity_detail = ctk.CTkLabel(activity, text="", anchor="w", justify="left", wraplength=820, text_color="#9AA7B4")
        self.activity_detail.pack(fill="x", pady=4)
        self.activity_label, self.activity_previous, self.activity_next = self._pager(activity, self._activity_paginate)
        self._activity_rows = {}
        self.bind("<Configure>", self._layout_changed)
        self._load_watches()
        self._refresh()

    def _pager(self, parent, action, grid_row=None):
        bar = ctk.CTkFrame(parent, fg_color="transparent")
        if grid_row is None:
            bar.pack(fill="x", pady=4)
        else:
            bar.grid(row=grid_row, column=0, sticky="ew", pady=4)
        label = ctk.CTkLabel(bar, text="", anchor="w")
        label.pack(side="left")
        next_button = ctk.CTkButton(bar, text="Older" if grid_row != 4 else "Next", width=80, command=lambda: action(1))
        next_button.pack(side="right")
        previous = ctk.CTkButton(bar, text="Newer" if grid_row != 4 else "Previous", width=80, command=lambda: action(-1))
        previous.pack(side="right", padx=8)
        return label, previous, next_button

    def _guard(self, action):
        try:
            self.message.configure(text="")
            return action()
        except (ValueError, KeyError, OSError) as exc:
            self.message.configure(text=str(exc))

    def _load_watches(self, selected=None):
        watches = self.manager.store.watches()
        self._names = {scope_text(watch["settings"]): watch["id"] for watch in watches}
        self.saved.configure(values=list(self._names) or ["No saved watches"], state="normal" if watches else "disabled")
        selected = selected or self.watch_id or (watches[0]["id"] if watches else None)
        label = next((name for name, key in self._names.items() if key == selected), "No saved watches")
        self.saved.set(label)
        if selected != self.watch_id:
            self._choose(label)

    def _choose(self, name):
        self.watch_id = self._names.get(name)
        self.runtime.selected_watch_id = self.watch_id
        self._selected_run, self._offset = None, 0
        self._checks_before, self._activity_before = None, None
        self._check_pages, self._activity_pages = [], []
        self._history_key = None
        self._refresh_data()

    def _open_editor(self, watch_id=None):
        if self._editor is not None and self._editor.winfo_exists():
            self._editor.lift()
            return self._editor
        self._editor = WatchEditor(self, self.runtime, self._saved_watch, watch_id)
        return self._editor

    def _new_watch(self):
        return self._open_editor()

    def _edit_watch(self):
        if not self.watch_id:
            raise ValueError("Create a watch first")
        return self._open_editor(self.watch_id)

    def _saved_watch(self, watch_id):
        self._selected_run, self._offset = None, 0
        self._load_watches(watch_id)
        self._refresh_data()

    def _start(self):
        if not self.watch_id:
            raise ValueError("Create a watch first")
        self.manager.start(self.watch_id)
        self.manager.tick()
        self._refresh_data()

    def _pause(self):
        if self.watch_id:
            active = self.manager.active_run()
            self.manager.pause(self.watch_id)
            if active and active["watch_id"] == self.watch_id:
                self._stopping = active["id"]
            self._refresh_data()

    def _toggle_watching(self):
        if not self.watch_id:
            return
        watch, active = self.manager.store.get(self.watch_id), self.manager.active_run()
        if watch["enabled"] or (active and active["watch_id"] == self.watch_id):
            self._pause()
        else:
            self._start()

    def _selected_listing_type(self):
        return SCOPE_TYPES.get(self.scope_selector.get(), "merchant")

    def _scope_changed(self, _value=None):
        if not self.watch_id or not self.session_switch.get():
            return
        listing_type = self._selected_listing_type()

        def rearm():
            status = self.runtime.control.arm_watch(
                watch_id=self.watch_id,
                listing_type=listing_type,
                source="desktop",
            )
            self._load_watches(status["watch_id"] or self.watch_id)

        self._guard(rearm)
        self._refresh_data()

    def _toggle_session(self):
        if self.session_switch.get():
            listing_type = self._selected_listing_type()

            def arm():
                status = self.runtime.control.arm_watch(
                    watch_id=self.watch_id,
                    listing_type=listing_type,
                    source="desktop",
                )
                self._load_watches(status["watch_id"] or self.watch_id)

            self._guard(arm)
        else:
            self._guard(lambda: self.runtime.control.disarm_watch(watch_id=self.watch_id, source="desktop"))
        self._refresh_data()

    def _check(self):
        if not self.watch_id:
            raise ValueError("Create a watch first")
        self.manager.check_now(self.watch_id)
        self._refresh_data()

    def _choose_run(self, name):
        self._select_run(self._run_names.get(name))

    def _select_run(self, run_id):
        self._selected_run, self._offset = run_id, 0
        self._history_key = None
        self.tabs.set("Listings")
        self._refresh_data()

    def _filter_changed(self, *_):
        self._offset = 0
        self._refresh_data()

    def _sort_by(self, name):
        self._descending = not self._descending if self._sort == name else (name in PRICE_COLUMNS and name != "percent")
        self._sort = name
        self._offset = 0
        self._update_headings()
        self._refresh_data()

    def _update_headings(self):
        for key, title in self._headings.items():
            arrow = (" ▼" if self._descending else " ▲") if key == self._sort else ""
            self.tree.heading(key, text=title + arrow)

    def _tab_changed(self):
        if self.tabs.get() == "My Stash":
            self.stash_panel.show()

    def on_show(self):
        from poe2trade.app import gui_tk as gui

        # Even the same saved "default" can resolve to a different bundled set.
        if self._scan:
            try:
                context = gui._mispricing_context()
            except ValueError:
                context = None
            if not context or self._scan.context != context:
                self._price_key = self._scan = None
        self._refresh_data()
        self._tab_changed()

    def _rescan(self):
        self._price_key = self._scan = None
        self._refresh_data()

    def _check_prices(self, result):
        from poe2trade.app import gui_tk as gui

        run = result["run"] or {}
        watch_id = self.watch_id
        key = (watch_id, run.get("revision"), run.get("id"), gui.state.config.get("active_model_set"))
        if self._price_key == key:
            return
        previous = self._scan if self._price_key and self._price_key[:2] == key[:2] else None
        self.price_worker.cancel()
        self._price_key = key
        self._scan, self._prices, self._errors = None, {}, {}
        self.failures.pack_forget()
        self.rescan.configure(state="disabled")
        if not result["captured"]:
            legacy = (f"Couldn’t price {result['total']:,} legacy records. Use Check now for item details."
                      if result["legacy"] and result["total"] else "")
            self.price_status.configure(text=legacy)
            return
        self.price_status.configure(text="Checking listing prices…")
        store = self.manager.store

        def work(progress):
            # Pin the check, and scan every page regardless of UI filters.
            snapshot = store.desktop_export(watch_id, run["id"])
            return scan_watch(snapshot, previous, progress)

        def done(scan):
            self._scan = scan
            self._scan_time = datetime.datetime.now().strftime("%H:%M:%S")
            categories = [ALL_CATEGORIES, *sorted(set(scan.categories.values()))]
            self.category.configure(values=categories)
            if self.category.get() not in categories:
                self.category.set(ALL_CATEGORIES)
            self.rescan.configure(state="normal")
            self.refresh_prices()

        def failed(message):
            self.rescan.configure(state="normal")
            self.price_status.configure(text=message)

        self.price_worker.start(work, lambda s: self.price_status.configure(text=s), done, failed)

    def refresh_prices(self):
        from poe2trade.app import gui_tk as gui

        if self._scan is None:
            return
        self._rates = (gui._live_display_conversion() or {}).get("conversions", {})
        self._prices, self._errors = self._scan.convert(self._rates)
        self.failures.pack_forget()
        if self._errors:
            self.failures.configure(text=f"Couldn’t price {len(self._errors):,} · Details")
            self.failures.pack(side="right")
        self._refresh_data()

    def _show_reasons(self):
        reasons = Counter(self._errors.values())
        text = "\n".join(f"{count} × {reason}" for reason, count in reasons.most_common())
        messagebox.showinfo("Couldn’t price", text, parent=self)

    def _price_query(self, *, exporting=False):
        if self._scan is None:
            if exporting and (self.category.get() != ALL_CATEGORIES or self.minimum.get()
                              or self.maximum.get() or self.threshold.get()):
                raise ValueError("Wait for the prices before exporting filtered listings.")
            return None
        try:
            minimum = price_bound(self.minimum.get(), self._rates)
            maximum = price_bound(self.maximum.get(), self._rates)
            if minimum is not None and maximum is not None and minimum > maximum:
                raise ValueError("Minimum price exceeds maximum.")
            limit = self.threshold.get().strip() or "0"
            if not limit.replace(".", "", 1).isdigit() or not math.isfinite(float(limit)):
                raise ValueError("Enter a non-negative deviation.")
        except ValueError as exc:
            if exporting:
                raise
            self.price_status.configure(text=str(exc))
            return None
        if not self._scan.context and self._errors:
            status = next(iter(self._errors.values()))
        else:
            status = f"Last scan {self._scan_time} · {len(self._prices):,} priced · − Underpriced   + Overpriced"
        self.price_status.configure(text=status)
        category = self.category.get()
        return PriceQuery(self._price_key[2], self._prices, self._scan.categories,
                          "" if category == ALL_CATEGORIES else category, minimum, maximum, float(limit))

    def _page(self, direction):
        self._offset = max(0, self._offset + direction * self.PAGE_SIZE)
        self._refresh_data()

    def _query_result(self, *, offset=None, run_id=None, limit=None):
        return self.manager.store.desktop_result(self.watch_id, run_id=self._selected_run if run_id is None else run_id,
                                                 limit=limit or self.PAGE_SIZE, offset=self._offset if offset is None else offset,
                                                 search=self.search_var.get(), status=self.filter.get(), sort=self._sort,
                                                 descending=self._descending, pricing=self._price_query())

    def _refresh_data(self):
        active = self.manager.active_run()
        busy = active is not None
        self.new_button.configure(state="disabled" if busy else "normal")
        self.edit_button.configure(state="normal" if self.watch_id and not busy else "disabled")
        self.check_button.configure(state="normal" if self.watch_id and not busy else "disabled")
        if not self.watch_id:
            self.session_enabled.set(False)
            self.session_switch.configure(text="Arm Sold!", state="disabled")
            self.status_dot.configure(fg_color=DISARMED_DOT_COLOR)
            self.scope_selector.configure(state="disabled")
            self.status.configure(text="Set up Sold! to start following your listings.")
            self.watch_button.configure(state="disabled", text="Start watching")
            self.export_button.configure(state="disabled")
            self.result_status.configure(text="No checks yet. Set up Sold! for your listings, then use Check now or Start watching.")
            return
        watch = self.manager.store.get(self.watch_id)
        self._refresh_sales(watch, busy)
        own_active = active and active["watch_id"] == self.watch_id
        stopping = own_active and (active["id"] == self._stopping or active["cancelling"])
        if not own_active:
            self._stopping = None
        label = "Stopping…" if stopping else "Pause watching" if watch["enabled"] else "Stop check" if own_active else "Start watching"
        self.watch_button.configure(text=label, state="disabled" if stopping or (busy and not own_active) else "normal")
        state = "Stopping" if stopping else "Checking" if own_active else "Watching" if watch["enabled"] else "Paused"
        self.status.configure(text=f"{state} · Every {watch['settings']['interval_minutes']} minutes")
        self.timing.configure(text=f"Last complete: {_date(watch['last_complete_at'])}   ·   Next check: {_date(watch['next_check'])}")
        result = self._query_result()
        self._check_prices(result)
        if self._offset and self._offset >= result["total"]:
            self._offset = max(0, (result["total"] - 1) // self.PAGE_SIZE * self.PAGE_SIZE)
            result = self._query_result()
        self._result = result
        run = result["run"]
        latest = result["watch"]["last_run"]
        if result["captured"]:
            counts = result["counts"]
            absence = counts["no_longer_observed"] if counts["no_longer_observed"] is not None else "unverified"
            prefix = "Baseline · " if run["baseline"] else ""
            summary = f"{prefix}{_date(run['observed_at'])} · {run['status'].capitalize()} · Captured {counts['captured']} · New {counts['new']} · Price changed {counts['price_changed']} · No longer observed {absence}"
            if counts.get("sold"):
                summary += f" · Sold {counts['sold']}"
            if not self._selected_run and latest and latest["id"] != run["id"]:
                summary += f"\nLatest attempt {latest['status']} at {_date(latest['started_at'])}; showing the preceding captured check."
            if run.get("error"):
                summary += f"\n{run['error']}"
            if self._selected_run:
                summary += f"\nScope: {scope_text(result['scope'])}"
        elif run:
            summary = f"{_date(run['started_at'])} · {run['status'].capitalize()} · No snapshot available for this check."
            if run.get("error"):
                summary += f"\n{run['error']}"
        elif result["total"]:
            summary = "Last-known legacy records · Exact check snapshots and change counts are unavailable for older checks."
        else:
            summary = "No captured check in this scope yet. Use Check now to capture listings."
        if not run and latest and latest["revision"] == watch["revision"]:
            summary += f"\nLatest attempt {latest['status']} at {_date(latest['started_at'])}."
            if latest.get("error"):
                summary += f" {latest['error']}"
        self.result_status.configure(text=summary)
        self.export_button.configure(state="normal" if result["captured"] or result["total"] else "disabled")
        self._rows = {row["listing_id"]: row for row in result["rows"]}
        entries = []
        for row in result["rows"]:
            tag = "unknown" if row["remaining"] == "Unknown" else "missing" if row["remaining"] == "No" else "changed" if row["change"] in ("New", "Price changed", "Appeared again") else ""
            key = row["listing_id"]
            values = (row.get("item", key), price_text(row.get("price"), row.get("currency", "")),
                      *self._price_cells(key), row["remaining"], previous_price_text(row),
                      row["change"], row.get("stash_name", ""))
            entries.append((key, values, (tag,) if tag else ()))
        _sync_table(self.tree, entries)
        self.page_label.configure(text=f"{self._offset + 1 if result['total'] else 0}–{min(self._offset + self.PAGE_SIZE, result['total'])} of {result['total']} listings")
        self.previous_button.configure(state="normal" if self._offset else "disabled")
        self.next_button.configure(state="normal" if self._offset + self.PAGE_SIZE < result["total"] else "disabled")
        self._refresh_ledgers()
        self._listing_selected()

    def _price_cells(self, key):
        row = self._prices.get(key)
        if row is None:
            return ("Unavailable" if key in self._errors else "—", "—", "—", "—", "—")
        delta = "—"
        if row.delta is not None:
            delta = ("+" if row.delta > 0 else "") + price_text(row.delta, row.currency)
        return (price_text(row.model, row.currency), f"{row.percent:+.1f}%" if row.percent is not None else "—",
                delta, agreement(row.model, row.knn), price_text(row.knn, row.currency) if row.knn is not None else "—")

    @staticmethod
    def _count(value):
        return value if value is not None else "—"

    def _show_next_sale(self):
        # Tk stays on the UI thread. Give each item in a batch its own toast,
        # even when a different watch or workspace is selected.
        try:
            sale = self.runtime.sale_notifications.get_nowait()
        except queue.Empty:
            self.sale_toast.place_forget()
            self._sale_timer = self.after(250, self._show_next_sale)
            return
        row = sale["before"]
        price = price_text(row.get("price"), row.get("currency", ""))
        item = row.get("item") or sale["listing_id"]
        self.sale_toast.configure(text=f"Sold! · {item} · {price}\n{sale['settings']['account']} · {sale['settings']['league']}")
        self.sale_toast.place(relx=1, x=-18, y=18, anchor="ne")
        self.sale_toast.lift()
        self._sale_timer = self.after(3000, self._show_next_sale)

    def _refresh_sales(self, watch, busy):
        report = self.manager.store.sales(watch["id"])
        sessions = {s["id"]: s for s in report["sessions"]}
        current = next((s for s in sessions.values() if s["ended_at"] is None), None)
        armed = current is not None
        self.session_enabled.set(armed)
        self.status_dot.configure(fg_color=ARMED_DOT_COLOR if armed else DISARMED_DOT_COLOR)
        self.session_switch.configure(text="Disarm Sold!" if armed else "Arm Sold!",
                                      state="disabled" if busy and not armed else "normal")
        self.scope_selector.configure(state="disabled" if busy else "normal")
        sync_key = (watch["id"], watch["settings"]["listing_type"], armed)
        if armed or sync_key != self._scope_sync_key:
            self._scope_sync_key = sync_key
            self.scope_selector.set(SCOPE_LABELS.get(watch["settings"]["listing_type"], "Merchant"))
        if current:
            if current["armed_at"] is None:
                status = "Waiting for a complete baseline"
            else:
                status = f"Sold! is armed · Since {_date(current['armed_at'])} · {current['sold']} sold"
            self.session_status.configure(text=status + " · Disarm Sold! before editing listings.", text_color="#79E2B4")
        else:
            self.session_status.configure(text="Disarmed · Arm Sold! while away to count sales. Disarm Sold! before editing listings.",
                                          text_color="#9AA7B4")
        total = report["total"]
        summary = f"Sold! sessions · {total['sold']:,} sold · {total['exalted']:,.2f} exalted"
        if total["unconverted"]:
            summary += f" · {total['unconverted']:,} excluded from take (missing price or rate)"
        self.sales_total.configure(text=summary)
        _sync_table(self.sessions, [
            (str(s["id"]), (_date(s["started_at"]), _date(s["ended_at"]) if s["ended_at"] is not None else "In progress",
                            s["league"], s["sold"], f"{s['exalted']:,.2f}", s["unconverted"]), ())
            for s in sessions.values()
        ])
        entries = []
        for sale in report["sales"]:
            row = sale["before"]
            values = (_date(sale["observed_at"]), row.get("item") or sale["listing_id"],
                      price_text(row.get("price"), row.get("currency", "")), _date(sale["first_seen_at"]),
                      _date(sessions[sale["session_id"]]["started_at"]))
            entries.append((str(sale["id"]), values, ()))
        _sync_table(self.sales, entries)
        if entries:
            sold_at, item, price, *_ = entries[0][1]
            self.sold_indicator.configure(text=f"Sold! · {item[:32]} · {price} · {sold_at}")
            self.sold_indicator.grid(row=0, column=1, sticky="e", padx=12, pady=(10, 2))
        else:
            self.sold_indicator.grid_remove()

    def _refresh_ledgers(self):
        store = self.manager.store
        runs = store.recent_runs(self.watch_id, limit=self.PAGE_SIZE, before=self._checks_before)
        self._checks_page = runs
        entries = []
        for run in runs:
            settings = run["settings"]
            counts = run["counts"]
            outcome = "Baseline" if run["baseline"] and run["status"] == "complete" else run["status"].capitalize()
            entries.append((run["id"], (_date(run["started_at"]), outcome, self._count(counts["captured"]), self._count(counts["new"]),
                                         self._count(counts["price_changed"]), counts.get("sold", 0) if run["status"] == "complete" else "—",
                                         self._count(counts["no_longer_observed"]), scope_text(settings) if settings else "Legacy · scope unavailable"), ()))
        _sync_table(self.checks, entries)
        self.checks_label.configure(text=f"Checks · page {len(self._check_pages) + 1} · Enter or View selected check to review")
        self.checks_previous.configure(state="normal" if self._check_pages else "disabled")
        self.checks_next.configure(state="normal" if len(runs) == self.PAGE_SIZE else "disabled")
        self._run_names = {f"{_date(run['started_at'])} · {run['status']} · Captured {self._count(run['counts']['captured'])} · Check {run['cursor']}": run["id"] for run in runs}
        if self._selected_run and self._selected_run not in self._run_names.values():
            selected = store.run(self._selected_run)
            self._run_names[f"{_date(selected['started_at'])} · {selected['status']} · Selected check"] = self._selected_run
        self.run_selector.configure(values=["Latest captured result", *self._run_names])
        self.run_selector.set(next((name for name, key in self._run_names.items() if key == self._selected_run), "Latest captured result"))
        events = store.recent_events(self.watch_id, limit=self.PAGE_SIZE, before=self._activity_before)
        self._activity_page = events
        self._activity_rows = {str(event["id"]): event for event in events}
        entries = []
        for event in events:
            before, after = event["before"], event["after"]
            row = after or before or {}
            change = "Baseline" if event["baseline"] else CHANGE_LABELS.get(event["type"], event["type"])
            entries.append((str(event["id"]), (_date(event["observed_at"]), row.get("item", event["listing_id"]), change,
                                              price_text(before.get("price"), before.get("currency", "")) if before else "—",
                                              price_text(after.get("price"), after.get("currency", "")) if after else "—"), ()))
        _sync_table(self.activity, entries)
        self.activity_label.configure(text=f"Activity · page {len(self._activity_pages) + 1} · No longer observed does not confirm a sale.")
        self.activity_previous.configure(state="normal" if self._activity_pages else "disabled")
        self.activity_next.configure(state="normal" if len(events) == self.PAGE_SIZE else "disabled")
        self._activity_selected()

    def _checks_paginate(self, direction):
        if direction > 0 and self._checks_page:
            self._check_pages.append(self._checks_before)
            self._checks_before = self._checks_page[-1]["cursor"]
        elif direction < 0 and self._check_pages:
            self._checks_before = self._check_pages.pop()
        self._refresh_data()

    def _activity_paginate(self, direction):
        if direction > 0 and self._activity_page:
            self._activity_pages.append(self._activity_before)
            self._activity_before = self._activity_page[-1]["id"]
        elif direction < 0 and self._activity_pages:
            self._activity_before = self._activity_pages.pop()
        self._refresh_data()

    def _open_check(self):
        selected = self.checks.selection()
        if selected:
            self._select_run(selected[0])

    def _activity_selected(self):
        selected = self.activity.selection()
        event = self._activity_rows.get(selected[0]) if selected else None
        self.activity_detail.configure(text=f"{scope_text(event['settings'])}\n{event_text(event)}" if event else "Select an event to see its recorded scope.")

    def _listing_selected(self):
        selected = self.tree.selection()
        row = self._rows.get(selected[0]) if selected else None
        if not row:
            self.history_toggle.configure(state="disabled")
            self.history_panel.grid_remove()
            self.history_label.master.grid_remove()
            self.detail.configure(text="Select a listing to review its history. No longer observed does not confirm a sale.")
            _sync_table(self.history, [])
            self.history_label.configure(text="Observation history")
            self.history_previous.configure(state="disabled")
            self.history_next.configure(state="disabled")
            self._history_key = None
            return
        self.history_toggle.configure(state="normal")
        if self._history_visible:
            self.history_panel.grid()
            self.history_label.master.grid()
        run = self._result["run"] or {}
        revision = run.get("revision") or self._result["watch"]["revision"]
        key = (self.watch_id, revision, row["listing_id"])
        if key != self._history_key:
            self._history_key, self._history_before, self._history_pages = key, None, []
        error = self._errors.get(row["listing_id"])
        self.detail.configure(text=f"Listing ID: {row['listing_id']} · First seen: {_date(row.get('first_seen_at'))} · Last seen: {_date(row.get('last_seen_at'))}\n"
                                  f"Absence observed: {_date(row.get('absent_at'))} · Still listed? {row['remaining']} · See Sold for sales recorded while Sold! is armed."
                                  + (f"\nCouldn’t price · {error}" if error else ""))
        observations = self.manager.store.listing_history(key[0], key[2], revision=key[1], limit=30, before=self._history_before)
        self._history_observations = observations
        entries = []
        for observation in observations:
            coverage = observation["status"] or "Legacy · unavailable"
            entries.append((str(observation["id"]), (_date(observation["observed_at"]), price_text(observation.get("price"), observation.get("currency", "")), coverage), ()))
        _sync_table(self.history, entries)
        self.history_label.configure(text=f"Observation history · page {len(self._history_pages) + 1}")
        self.history_previous.configure(state="normal" if self._history_pages else "disabled")
        self.history_next.configure(state="normal" if len(observations) == 30 else "disabled")

    def _toggle_history(self):
        self._history_visible = not self._history_visible
        self.history_toggle.configure(text="Hide history" if self._history_visible else "Show history")
        if self._history_visible:
            self._listing_selected()
        else:
            self.history_panel.grid_remove()
            self.history_label.master.grid_remove()

    def _layout_changed(self, event):
        if event.widget not in (self, self._canvas):
            return
        for label in (self.message, self.result_status, self.detail, self.activity_detail):
            label.configure(wraplength=max(300, event.width - 48))
        if event.height < 820 and self._history_visible:
            self._toggle_history()

    def _history_page(self, direction):
        if direction > 0 and self._history_observations:
            self._history_pages.append(self._history_before)
            self._history_before = self._history_observations[-1]["id"]
        elif direction < 0 and self._history_pages:
            self._history_before = self._history_pages.pop()
        self._listing_selected()

    def _export(self):
        if not self.watch_id:
            raise ValueError("Create a watch first")
        selected = self._result["run"]
        first = self.manager.store.desktop_export(self.watch_id, selected["id"] if selected else None, search=self.search_var.get(),
                                                  status=self.filter.get(), sort=self._sort, descending=self._descending,
                                                  pricing=self._price_query(exporting=True))
        if not first["captured"] and not first["total"]:
            raise ValueError("No snapshot is available to export")
        filename = filedialog.asksaveasfilename(parent=self, title="Export selected check", defaultextension=".csv",
                                               initialfile=f"stashwatch-{(first['run'] or {}).get('id', 'legacy')}.csv", filetypes=[("CSV", "*.csv")])
        if not filename:
            return
        Path(filename).write_text(result_csv(first), encoding="utf-8", newline="")
        self.message.configure(text=f"Exported {len(first['rows'])} matching listings from the selected check.")

    def _refresh(self):
        if self._after_id:
            self.after_cancel(self._after_id)
        self._guard(self._load_watches)
        self._guard(self._refresh_data)
        self._after_id = self.after(3000, self._refresh)

    def destroy(self):
        self.price_worker.cancel()
        for var, name in self._filter_traces:
            var.trace_remove("write", name)
        self._filter_traces.clear()
        # CustomTkinter 5.2.2 leaves each destroyed dropdown registered for
        # scaling changes on the shared root, retaining its entire parent view.
        for selector in (self.saved, self.run_selector, self.filter, self.category):
            dropdown = selector._dropdown_menu
            ctk.ScalingTracker.remove_widget(dropdown._set_scaling, dropdown)
        self.after_cancel(self._sale_timer)
        self.sale_toast.destroy()
        if self._after_id:
            self.after_cancel(self._after_id)
        if self._editor is not None and self._editor.winfo_exists():
            self._editor.destroy()
        super().destroy()
