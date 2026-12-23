"""Desktop estimates for StashWatch listings and unlisted StashScrape items."""

from __future__ import annotations

import math
import queue
import re
import threading
from dataclasses import dataclass
from typing import Callable, Mapping

from poe2trade.app import prediction_worker
from poe2trade.app.mispricing_stash import StashItem
from poe2trade.pricing import CurrencyConversions


class PricingWorker:
    """Run a batch off Tk and discard callbacks from superseded checks."""

    def __init__(self, widget):
        self.widget = widget
        self._after = None
        self._stop = None

    @property
    def running(self):
        return self._after is not None

    def cancel(self):
        if self.running:
            self._stop.set()
            self.widget.after_cancel(self._after)
            self._after = None

    def start(self, work, on_progress, on_done, on_error):
        self.cancel()
        stop = self._stop = threading.Event()
        events = queue.SimpleQueue()

        def progress(message):
            if stop.is_set():
                raise InterruptedError
            events.put(("progress", message))

        def run():
            try:
                events.put(("done", work(progress)))
            except Exception as exc:
                events.put(("error", str(exc) or type(exc).__name__))

        def poll():
            latest = None
            while not events.empty():
                kind, data = events.get_nowait()
                if kind != "progress":
                    self._after = None
                    (on_done if kind == "done" else on_error)(data)
                    return
                latest = data
            if latest is not None:
                on_progress(latest)
            self._after = self.widget.after(60, poll)

        threading.Thread(target=run, name="StashWatch pricing", daemon=True).start()
        self._after = self.widget.after(40, poll)


def agreement(xgb: float, knn: float | None) -> str:
    """High within 10% of XGB, Med within 25%, Low beyond that."""
    if knn is None:
        return "—"
    # A currency conversion can leave an exact boundary a few ulps above it.
    gap = abs(xgb - knn) / xgb
    if gap <= 0.10 or math.isclose(gap, 0.10):
        return "High"
    if gap <= 0.25 or math.isclose(gap, 0.25):
        return "Med"
    return "Low"


def deviation(listed: float, model: float) -> tuple[float, float]:
    """Return signed listed-minus-model amount and percent of model value."""
    delta = listed - model
    return delta, 100 * delta / model


@dataclass(frozen=True)
class Estimate:
    item: StashItem
    xgb: float | None = None
    knn: float | None = None
    error: str = ""


def _positive(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def price_items(
    items: list[StashItem],
    build_payload: Callable[[dict], Mapping],
    progress: Callable[[int, int], None],
) -> list[Estimate]:
    """Use the dashboard builder without consuming the hotkey worker's events."""
    estimates = []
    for index, item in enumerate(items, 1):
        try:
            if item.error:
                raise ValueError(item.error)
            payload = build_payload({
                "kind": prediction_worker.PREDICT, "text": item.text, "show_viz": False,
            })
            if payload.get("model_category") == "default_model":
                raise ValueError("Unknown base")
            # display_value may be an aggregate fallback. This column is XGB only.
            predictions = payload["ml_super"].get("predictions") or {}
            xgb = _positive(predictions.get("xgb"))
            if xgb is None:
                raise ValueError(f"No usable XGB prediction for {item.category}")
            knn = _positive(payload["price_summary"].get("median"))
            estimates.append(Estimate(item, xgb, knn))
        except FileNotFoundError:
            estimates.append(Estimate(item, error=f"Missing model for {item.category}"))
        except Exception as exc:
            estimates.append(Estimate(item, error=str(exc) or type(exc).__name__))
        progress(index, len(items))
    return estimates


def _rate(currency: str, rates: Mapping[str, float]) -> float:
    if not currency:
        raise ValueError("Missing listing currency")
    if currency in {"exa", "exalts"}:
        currency = "exalted"
    unit = CurrencyConversions._normalize(currency)
    if unit == "exalted":
        return 1.0
    factor = _positive(rates.get(unit))
    if factor is None:
        raise ValueError(f"No live {unit} rate for this league")
    return factor


def price_bound(text: str, rates: Mapping[str, float]) -> float | None:
    """Accept the overlay's e/c/d shorthand. Bare numbers are exalts."""
    if not text.strip():
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([ecd]?)", text.strip().lower())
    if not match:
        raise ValueError("Enter a price like 50e, 10c or 2d.")
    return float(match[1]) * _rate(match[2] or "e", rates)


@dataclass(frozen=True)
class Row:
    item: StashItem
    model: float
    knn: float | None
    currency: str
    factor: float
    delta: float | None = None
    percent: float | None = None

    def sort_value(self, column: str) -> float | None:
        # Compare amounts in one unit, even if rows are displayed in mixed units.
        if column == "delta":
            return abs(self.delta) * self.factor if self.delta is not None else None
        if column == "percent":
            return self.percent
        if column == "knn":
            return self.knn * self.factor if self.knn is not None else None
        if column == "confidence":
            return {"High": 3, "Med": 2, "Low": 1}.get(agreement(self.model, self.knn))
        return self.model * self.factor


def compare(estimate: Estimate, rates: Mapping[str, float]) -> Row:
    item = estimate.item
    if estimate.xgb is None:
        raise ValueError(estimate.error or "Missing XGB prediction")
    if item.listing_error:
        raise ValueError(item.listing_error)
    if item.listed is None:
        return Row(item, estimate.xgb, estimate.knn, "exalted", 1.0)
    factor = _rate(item.currency, rates)
    model = estimate.xgb / factor
    knn = estimate.knn / factor if estimate.knn is not None else None
    delta, percent = deviation(item.listed, model)
    return Row(item, model, knn, item.currency, factor, delta, percent)


@dataclass
class WatchScan:
    context: tuple[str, str] | None
    categories: dict[str, str]
    estimates: dict[str, Estimate]

    def convert(self, rates):
        rows, errors = {}, {}
        for key, estimate in self.estimates.items():
            try:
                rows[key] = compare(estimate, rates)
            except ValueError as exc:
                errors[key] = str(exc)
        return rows, errors


def scan_watch(snapshot, previous: WatchScan | None, progress) -> WatchScan:
    """Price the observed rows of one immutable check, independently of its events."""
    from poe2trade.app import gui_tk as gui
    from poe2trade.app.stash_watch_results import category_label

    categories, items = {}, {}
    for row in snapshot["rows"]:
        key = row["listing_id"]
        inputs = row.get("_pricing") or {}
        categories[key] = category_label(inputs.get("category") or row.get("category") or "Unknown")
        if row["remaining"] != "Yes":
            continue
        text = inputs.get("text", "")
        error = inputs.get("error") or ("" if text else "No item details in this check. Use Check now.")
        items[key] = StashItem(row.get("item", key), categories[key], text, row.get("price"),
                               row.get("currency") or "", error)

    selection = gui.state.config.get("active_model_set")
    try:
        context = gui._mispricing_context()
        league = snapshot["scope"]["league"]
        if league.casefold() != context[1].casefold():
            raise ValueError(f"Select {league} in Home to price this watch. Active league is {context[1]}.")
    except ValueError as exc:
        return WatchScan(None, categories, {k: Estimate(item, error=str(exc)) for k, item in items.items()})

    # Compare the actual inputs, including modifiers. A watch's "Unchanged"
    # concerns the asking price only, and cannot establish model-input equality.
    cached = previous.estimates if previous and previous.context == context else {}
    estimates = {k: cached[k] for k, item in items.items() if k in cached and cached[k].item == item}
    pending = {k: item for k, item in items.items() if k not in estimates}

    def report(done, total):
        if gui.state.config.get("active_model_set") != selection:
            raise ValueError("The selected league changed. Rescan to update prices.")
        progress(f"Pricing listings · {done:,} of {total:,}")

    if pending:
        report(0, len(pending))
        fresh = price_items(list(pending.values()), gui._prediction_worker_payload_builder, report)
        estimates.update(zip(pending, fresh))
    if context != gui._mispricing_context():
        raise ValueError("The selected league changed. Rescan to update prices.")
    return WatchScan(context, categories, estimates)


@dataclass
class PriceQuery:
    """Read-only lookups for filtering and ordering a whole check before paging."""

    run_id: str
    rows: dict[str, Row]
    categories: dict[str, str]
    category: str
    minimum: float | None
    maximum: float | None
    threshold: float

    def matches(self, key):
        if self.category and self.category != self.categories.get(key):
            return False
        if self.minimum is None and self.maximum is None and not self.threshold:
            return True
        row = self.rows.get(key)
        if row is None:
            return False
        model = row.model * row.factor
        return ((self.minimum is None or model >= self.minimum)
                and (self.maximum is None or model <= self.maximum)
                and (not self.threshold or row.percent is not None and abs(row.percent) >= self.threshold))

    def value(self, key, column):
        row = self.rows.get(key)
        return row.sort_value(column) if row else None
