import argparse
import json
import os
import queue
import sys
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

try:
    from .config import (
        DATA_DIR,
        DATASET_ID,
        DEFAULT_CATEGORIES,
        DEFAULT_RANGE,
        BROAD_FIRST_SEARCH,
        CATEGORY_PRICE_TOP_ENDS,
        ECONOMY_BANDS,
        EMPTY_RECHECK_DAYS,
        FETCH_DEPTH_NARROW,
        FETCH_URL,
        FETCH_WIDTH_THRESHOLD,
        HEADERS,
        HISTORY_FILE,
        JSONL_CONSOLIDATE,
        LEAGUE,
        LOG_BACKUP_COUNT,
        LOG_FILE,
        LOG_MAX_BYTES,
        MERGE_BANDS,
        MERGE_BUDGET,
        MERGE_DEFAULT_GUESS,
        MERGE_MAX_BANDS,
        OUTPUT_DIR,
        OUTPUT_FORMAT,
        PIPELINE_DEPTH,
        PROGRESS_FILE,
        PROGRESS_SAVE_EVERY,
        PROGRESS_SAVE_SECONDS,
        RATES_CACHE_FILE,
        RESET_PROGRESS,
        RETRY_FAILED,
        SCRAPER_STATE_DIR,
        SEARCH_URL,
        SEASON_FILE,
        SKIP_BASES,
        SKIP_EMPTY_STREAK,
        STARTUP_DELAY_SECONDS,
        TYPES_FILE,
        STATE_BACKEND,
        WORKER_ID,
    )
    from .core.fetcher import (
        RequestCancelled,
        get_request_queue,
        reset_runtime_state,
        start_fetch_workers,
        stop_event,
        wait_for_fetch_readiness,
    )
    from .core.planner import ScrapeHistory, SearchGroup, attribute_by_price, build_search_groups
    from .core.rates import RATES_TTL, generate_bands, get_rates
    from .core.progress import display
    from .core.processor import (
        OutputSaver,
        consolidate_jsonl_outputs,
        group_fetch_results,
        search_item_type,
    )
    from .core.file_io import replace_with_retry
    from .core.stats import calculate_statistics
    from .core.utils import load_types_data, resolve_categories
    from .state.completion import write_completion, write_json, write_rate_snapshot
    from .state.history_store import EventScrapeHistory, HistoryStore
    from .state.identity import band_key, canonical_category
    from .state.layout import StateLayout
    from .state.locks import CategoryLock, LockHeldError
    from .state.progress_store import ProgressStore
    from .state.run_state import build_provenance, new_run, write_run
    from .state import commands as state_commands
except ImportError:
    from config import (
        DATA_DIR,
        DATASET_ID,
        DEFAULT_CATEGORIES,
        DEFAULT_RANGE,
        BROAD_FIRST_SEARCH,
        CATEGORY_PRICE_TOP_ENDS,
        ECONOMY_BANDS,
        EMPTY_RECHECK_DAYS,
        FETCH_DEPTH_NARROW,
        FETCH_URL,
        FETCH_WIDTH_THRESHOLD,
        HEADERS,
        HISTORY_FILE,
        JSONL_CONSOLIDATE,
        LEAGUE,
        LOG_BACKUP_COUNT,
        LOG_FILE,
        LOG_MAX_BYTES,
        MERGE_BANDS,
        MERGE_BUDGET,
        MERGE_DEFAULT_GUESS,
        MERGE_MAX_BANDS,
        OUTPUT_DIR,
        OUTPUT_FORMAT,
        PIPELINE_DEPTH,
        PROGRESS_FILE,
        PROGRESS_SAVE_EVERY,
        PROGRESS_SAVE_SECONDS,
        RATES_CACHE_FILE,
        RESET_PROGRESS,
        RETRY_FAILED,
        SCRAPER_STATE_DIR,
        SEARCH_URL,
        SEASON_FILE,
        SKIP_BASES,
        SKIP_EMPTY_STREAK,
        STARTUP_DELAY_SECONDS,
        TYPES_FILE,
        STATE_BACKEND,
        WORKER_ID,
    )
    from core.fetcher import (
        RequestCancelled,
        get_request_queue,
        reset_runtime_state,
        start_fetch_workers,
        stop_event,
        wait_for_fetch_readiness,
    )
    from core.planner import ScrapeHistory, SearchGroup, attribute_by_price, build_search_groups
    from core.rates import RATES_TTL, generate_bands, get_rates
    from core.progress import display
    from core.processor import (
        OutputSaver,
        consolidate_jsonl_outputs,
        group_fetch_results,
        search_item_type,
    )
    from core.file_io import replace_with_retry
    from core.stats import calculate_statistics
    from core.utils import load_types_data, resolve_categories
    from state.completion import write_completion, write_json, write_rate_snapshot
    from state.history_store import EventScrapeHistory, HistoryStore
    from state.identity import band_key, canonical_category
    from state.layout import StateLayout
    from state.locks import CategoryLock, LockHeldError
    from state.progress_store import ProgressStore
    from state.run_state import build_provenance, new_run, write_run
    from state import commands as state_commands

types_data = None

MODEL_CATEGORY_PRESETS = {"models", "model_supported", "modeled"}

FETCH_BATCH_SIZE = 10
RESULT_CAP = 100  # trade API returns at most 100 ids per search


def _search_is_capped(search_result, item_ids, result_cap=RESULT_CAP):
    """Return whether a search result is known or suspected to be truncated."""
    raw_total = search_result.get("total")
    try:
        total = float(raw_total)
    except (TypeError, ValueError):
        total = None
    if total is not None:
        return total > len(item_ids)
    return len(item_ids) >= result_cap


def _price_amount(item, fallback=None):
    try:
        amount = item["listing"]["price"].get("amount", fallback)
    except (AttributeError, KeyError, TypeError):
        return fallback
    try:
        return float(amount)
    except (TypeError, ValueError):
        return fallback


def _group_amounts(save_data, fallback=None):
    amounts = []
    reliable = True
    for items in save_data.values():
        for item in items:
            amount = _price_amount(item, fallback=None)
            if amount is None:
                reliable = False
            else:
                amounts.append(amount)
    return amounts, reliable


def _frontier_band_index(group, frontier):
    for i, (_idx, task) in enumerate(group.members):
        hi = float("inf") if task["max_price"] is None else task["max_price"]
        if frontier <= hi:
            return i
    return len(group.members) - 1


def _smaller_retry_groups(group):
    """Split an unresolved group without reproducing the same recursive search."""
    if len(group.members) <= 1:
        return []
    midpoint = max(1, len(group.members) // 2)
    return [SearchGroup(group.members[:midpoint]), SearchGroup(group.members[midpoint:])]


def _band_is_narrow(task, threshold):
    """True when a band spans at most `threshold` price units (a ~single price
    point). Open-ended top bands (no max_price) span a wide range and count as
    wide. Used to decide where the fetch-depth cap applies (see FETCH_DEPTH_NARROW)."""
    max_price = task["max_price"]
    if max_price is None:
        return False
    return (max_price - task["min_price"] + 1) <= threshold


def _types_file_path():
    path = TYPES_FILE
    return path if os.path.isabs(path) else os.path.join(DATA_DIR, path)


def _config_snapshot():
    """Resolved scraper settings for this run, for the config digest.

    Imported lazily and both ways, matching this module's dual package/script
    import at the top: `python main.py` runs it as a top-level module, the
    tests and GUI import it as poe2trade.utils.scraper.main.
    """
    try:
        from . import config as _cfg_mod
    except ImportError:
        import config as _cfg_mod
    return {
        name: getattr(_cfg_mod, name)
        for name in dir(_cfg_mod)
        if name.isupper() and not name.startswith("_")
    }


def _load_progress(path, reset=False):
    if reset and os.path.exists(path):
        os.remove(path)
    if not os.path.exists(path):
        return {"completed": {}, "failed": {}, "cursor": None}
    with open(path, "r", encoding="utf-8") as f:
        progress = json.load(f)
    progress.setdefault("completed", {})
    progress.setdefault("failed", {})
    progress.setdefault("cursor", None)
    return progress


def _save_progress(path, progress):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(progress, f, indent=2)
    replace_with_retry(tmp_path, path)


def _task_key(base_type, currency, min_price, max_price, rarity="rare"):
    if STATE_BACKEND == "v2" and base_type.get("slot"):
        return band_key(
            LEAGUE, base_type["slot"], rarity, base_type["type"],
            currency, min_price, max_price,
        )
    parts = [
        base_type["type"],
        currency,
        str(min_price),
        "" if max_price is None else str(max_price),
    ]
    if rarity != "rare":
        parts.append(rarity)
    return "|".join(parts)


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _base_is_skipped(base_type, skip_terms):
    """True when a base type's name contains any skip term (case-insensitive).
    Substring match, so a single term ("Runemastered") drops a whole tier."""
    name = base_type.lower()
    return any(term in name for term in skip_terms)


def _ranges_for_slot(ranges, slot, category_top_ends=None):
    """Return the shared ranges trimmed to the configured ceiling for *slot*."""
    top_ends = (category_top_ends or {}).get(slot, {})
    selected = {}
    for currency, bands in ranges.items():
        ceiling = top_ends.get(currency)
        if ceiling is None or str(ceiling).lower() == "open":
            selected[currency] = bands
            continue
        ceiling = float(ceiling)
        selected[currency] = [
            band for band in bands
            if band[0] <= ceiling and (band[1] is None or band[1] <= ceiling)
        ]
    return selected


def _planned_work(
    items, item_categories, ranges, rarity="rare", skip_bases=None,
    category_top_ends=None,
):
    """Flatten the scrape plan. Bands are the innermost dimension so that a
    base type's price bands are contiguous and can merge into one search.

    Base types matching `skip_bases` are dropped from the plan entirely (not
    searched, not counted); the third return value maps each excluded base to
    the number of bands it would have cost, for logging."""
    skip_terms = [term.lower() for term in (skip_bases or []) if term]
    skipped_bases = {}
    planned_tasks = []
    category_totals = {slot: 0 for slot in item_categories}
    for category in items:
        for slot in item_categories:
            if slot not in items[category]:
                continue
            slot_ranges = _ranges_for_slot(ranges, slot, category_top_ends)
            bands_per_base = sum(len(bands) for bands in slot_ranges.values())
            for base_type in items[category][slot]:
                if skip_terms and _base_is_skipped(base_type["type"], skip_terms):
                    skipped_bases[base_type["type"]] = bands_per_base
                    continue
                for currency, currency_bands in slot_ranges.items():
                    for min_price, max_price in currency_bands:
                        task = {
                            "parent": category,
                            "slot": slot,
                            "base_type": base_type["type"],
                            "currency": currency,
                            "min_price": min_price,
                            "max_price": max_price,
                            "rarity": rarity,
                        }
                        task["key"] = _task_key(
                            {"type": task["base_type"], "slot": task["slot"]},
                            currency,
                            min_price,
                            max_price,
                            rarity,
                        )
                        planned_tasks.append(task)
                        category_totals[slot] += 1
    return planned_tasks, category_totals, skipped_bases


def _split_pending(planned_tasks, progress, retry_failed=False):
    """Partition the plan into already-done and still-pending (index, task)."""
    resume_after = None
    override_key = os.getenv("SCRAPER_RESUME_AFTER_KEY")
    if override_key:
        indexes = {task["key"]: idx for idx, task in enumerate(planned_tasks)}
        if override_key not in indexes:
            raise ValueError(f"SCRAPER_RESUME_AFTER_KEY is not in the current task list: {override_key}")
        resume_after = indexes[override_key]

    pending = []
    done_counts = {}
    for index, task in enumerate(planned_tasks):
        key = task["key"]
        # A failed search is evidence that work remains, never evidence that a
        # band is complete. Keep the argument for compatibility with callers
        # from the v1 CLI, but failure retry is now unconditional.
        done = key in progress["completed"]
        if resume_after is not None and index <= resume_after:
            done = True
        if done:
            done_counts[task["slot"]] = done_counts.get(task["slot"], 0) + 1
        else:
            pending.append((index, task))
    return pending, done_counts


def _same_unfinished_region(left, right):
    return (
        left["max_price"] is not None
        and left["base_type"] == right["base_type"]
        and left["currency"] == right["currency"]
        and left["rarity"] == right["rarity"]
        and left["slot"] == right["slot"]
        and right["min_price"] == left["max_price"] + 1
    )


def _partition_trusted_empty_regions(pending, history, streak_threshold, recheck_days):
    """Return (searchable, skipped_empty) while allowing empty bands to bridge.

    A contiguous unfinished region that is entirely trusted-empty is skipped.
    If any band in the region still needs a search, trusted-empty bands remain
    in the region so a broad query can rediscover and reset them.
    """
    trusted_empty = {
        task["key"]
        for _index, task in pending
        if history.should_skip_empty(task["key"], streak_threshold, recheck_days)
    }
    skipped_empty = []
    searchable = []
    region = []

    def flush_region():
        nonlocal region
        if not region:
            return
        target = skipped_empty if all(task["key"] in trusted_empty for _idx, task in region) else searchable
        target.extend(region)
        region = []

    for member in pending:
        if region and not _same_unfinished_region(region[-1][1], member[1]):
            flush_region()
        region.append(member)
    flush_region()
    return searchable, skipped_empty


class PendingSearch:
    """A dispatched search unit (one or more bands) with fetches in flight.

    kind: "failed" (search never succeeded), "empty" (no listings),
    "skipped_empty" (skipped from history), or "fetched" (batches queued;
    completes when every batch delivers).
    """

    def __init__(self, group, kind, total_batches=0, found=0, capped=False, started_at=None):
        self.group = group
        self.kind = kind
        self.found = found
        self.capped = capped
        self.started_at = started_at if started_at is not None else time.monotonic()
        self.results = []
        self.remaining = total_batches
        self.failed_batches = 0
        self.on_complete = None
        self._lock = threading.Lock()

    @property
    def task(self):
        return self.group.task

    def deliver(self, ids, result):
        with self._lock:
            if result is None:
                self.failed_batches += 1
            else:
                self.results.append(result)
            self.remaining -= 1
            done = self.remaining <= 0
        if done and self.on_complete is not None:
            self.on_complete(self)


class CompletionWriter(threading.Thread):
    """Single consumer that persists finished search units: saves items,
    records per-band progress, and feeds observations back into the scrape
    history that plans the next run."""

    def __init__(self, progress, progress_path, saver, history, inflight, store=None):
        super().__init__(daemon=True, name="completion-writer")
        # v2 routes every band outcome through ProgressStore, which appends to
        # an O(1) journal before applying it to the same in-memory dict. v1
        # keeps mutating the dict and rewriting the whole snapshot each time.
        self.store = store
        self.queue = queue.Queue()
        # One message per handled unit: a (possibly empty) list of solo
        # SearchGroups that still need searching (truncated-merge tails).
        self.feedback = queue.Queue()
        self.progress = progress
        self.progress_path = progress_path
        self.saver = saver
        self.history = history
        self.inflight = inflight
        self.total_items = 0
        self.total_categories = 0
        self.skipped_empty = 0
        self.salvage_events = 0
        self.recursive_suffixes = 0
        self.dense_bands = 0
        self.fetch_failure_requeues = 0
        self.persistence_errors = 0
        self._progress_dirty = 0
        self._last_progress_save = time.monotonic()

    def submit(self, pending):
        self.queue.put(pending)

    def close(self):
        self.queue.put(None)

    def run(self):
        while True:
            pending = self.queue.get()
            if pending is None:
                break
            requeue = []
            try:
                requeue = self._handle_pending(pending) or []
            except Exception as e:
                self.persistence_errors += 1
                display.log(f"[Writer] Failed to persist {pending.task['key']}: {e!r}\n{traceback.format_exc()}")
            finally:
                self.feedback.put(requeue)
                self.inflight.release()
        try:
            self._checkpoint(force=True)
            self.history.save(force=True)
        except Exception:
            self.persistence_errors += 1
            display.log(f"[Writer] Final persistence failed:\n{traceback.format_exc()}")

    def _checkpoint(self, force=False):
        now = time.monotonic()
        due = (
            self._progress_dirty >= max(1, PROGRESS_SAVE_EVERY)
            or now - self._last_progress_save >= PROGRESS_SAVE_SECONDS
        )
        if not force and not due:
            return False
        if self.store is not None:
            self.store.checkpoint()
        else:
            _save_progress(self.progress_path, self.progress)
        self._progress_dirty = 0
        self._last_progress_save = now
        return True

    def _write_state(self, key, state, record):
        """Record one band outcome. Journal-backed under v2, dict-only under v1."""
        if self.store is not None:
            self.store.record(key, state, record, cursor=self.progress.get("cursor"))
            return
        if state in {"completed", "skipped_empty"}:
            self.progress["completed"][key] = record
            self.progress["failed"].pop(key, None)
        elif state == "failed":
            self.progress["failed"][key] = record

    def _record(self, task, extra=None):
        record = {
            "base_type": task["base_type"],
            "currency": task["currency"],
            "min_price": task["min_price"],
            "max_price": task["max_price"],
            "rarity": task["rarity"],
            "updated_at": _now_iso(),
        }
        if extra:
            record.update(extra)
        return record

    def _handle_pending(self, pending):
        group = pending.group
        members = group.members
        requeue = []
        duration = max(0.0, time.monotonic() - pending.started_at)

        if pending.kind == "failed":
            for _index, task in members:
                self._write_state(task["key"], "failed", self._record(task))
                if hasattr(self.history, "record_failure"):
                    self.history.record_failure(task["key"], {"kind": "retries_exhausted"})
                display.advance(task["slot"], found=0)
        elif pending.kind == "skipped_empty":
            for _index, task in members:
                self._write_state(
                    task["key"], "skipped_empty",
                    self._record(task, {"found": 0, "processed": 1, "skipped_empty": True}),
                )
                self.total_categories += 1
                self.skipped_empty += 1
                display.advance(task["slot"], found=0)
        else:
            per_band = {i: 0 for i in range(len(members))}
            amounts = []
            save_data = {}
            if pending.kind == "fetched":
                save_data = group_fetch_results(pending.results)
                if save_data:
                    self.saver.save(save_data, slot=members[0][1].get("slot"))
                amounts, reliable_amounts = _group_amounts(save_data)
                if pending.failed_batches:
                    self.fetch_failure_requeues += 1
                    display.log(
                        f"[Planner] Fetch failed for {pending.failed_batches} batch(es) in "
                        f"{group.describe_detail()}; saved partial data but leaving bands unfinished."
                    )
                    display.record_group_result(group, duration, [group])
                    return [group]
                if len(members) > 1:
                    per_band = attribute_by_price(amounts, group)
                else:
                    per_band[0] = pending.found
            else:
                reliable_amounts = True

            requeue = []
            complete = list(range(len(members)))
            if pending.capped and len(members) > 1:
                # Truncated broad search: results are price-ascending, so every
                # band strictly below the highest fetched listing is complete.
                # The band containing that frontier and every band above it
                # remain unresolved and are requeued as one broad suffix.
                frontier = max(amounts) if amounts and reliable_amounts else None
                if frontier is None:
                    complete = []
                    requeue = _smaller_retry_groups(group)
                    if not requeue:
                        for _index, task in members:
                            self._write_state(
                                task["key"], "failed",
                                self._record(task, {"reason": "unreliable_frontier"}),
                            )
                        display.log(
                            f"[Planner] {group.describe_detail()} capped but no reliable frontier; "
                            "marking solo band failed for retry policy."
                        )
                else:
                    frontier_index = _frontier_band_index(group, frontier)
                    complete = [
                        i for i, (_idx, t) in enumerate(members)
                        if t["max_price"] is not None and t["max_price"] < frontier
                    ]
                    if not complete and frontier_index == 0:
                        # The first member alone supplied the cheapest page.
                        # Accept it as a dense capped band so recursion advances.
                        complete = [0]
                        requeue = [group.suffix_from(1)] if len(members) > 1 else []
                        self.dense_bands += 1
                        display.log(
                            f"[Planner] {members[0][1]['base_type']} {members[0][1]['currency']} "
                            f"{members[0][1]['min_price']}-{members[0][1]['max_price']} is dense; "
                            "accepting capped band and recursing over suffix."
                        )
                    else:
                        requeue = [group.suffix_from(frontier_index)]
                self.recursive_suffixes += len(requeue)
                self.salvage_events += 1
                task = pending.task
                if frontier is not None:
                    display.log(
                        f"[Planner] {task['base_type']} {task['currency']} "
                        f"{group.min_price}-{group.max_price} truncated at {frontier}; "
                        f"completed {len(complete)} band(s), re-searching "
                        f"{sum(len(g.members) for g in requeue)} as {len(requeue)} suffix group(s)."
                    )

            for i in complete:
                _index, task = members[i]
                found = per_band[i]
                self._write_state(
                    task["key"], "completed",
                    self._record(task, {"found": found, "processed": 1}),
                )
                # A truncated solo band is recorded as capped so the planner
                # can remain cautious if the legacy planner is enabled.
                self.history.update(task["key"], found, capped=pending.capped)
                self.total_categories += 1
                display.advance(task["slot"], found=found)
            if pending.capped and len(members) > 1:
                self.total_items += sum(per_band[i] for i in complete)
            else:
                self.total_items += pending.found

        last_task = members[-1][1]
        self.progress["cursor"] = self._record(last_task, {"key": last_task["key"]})
        self._progress_dirty += max(1, len(members))
        self._checkpoint()
        self.history.save()
        if pending.kind != "skipped_empty":
            display.record_group_result(group, duration, requeue)
        return requeue


def _run(item_categories, currency_ranges, rarity, reset_progress, progress_path, log_path,
         history=None, journal_path=None, run_id=None):
    if STARTUP_DELAY_SECONDS > 0:
        print(f"Waiting {STARTUP_DELAY_SECONDS:.0f}s before scraping...")
        time.sleep(STARTUP_DELAY_SECONDS)

    os.makedirs(_dataset_dir(), exist_ok=True)
    display.configure_log_file(log_path, LOG_MAX_BYTES, LOG_BACKUP_COUNT)
    if journal_path is not None and run_id is not None:
        # Journal-backed progress: each band appends one line, and the snapshot
        # is a periodic checkpoint rather than a full rewrite per batch.
        store = ProgressStore(progress_path, journal_path, run_id)
        if reset_progress:
            store.fresh()
        progress = store.progress
    else:
        store = None
        progress = _load_progress(progress_path, reset=reset_progress)
    history = history or ScrapeHistory(HISTORY_FILE)
    # Completed progress records carry found counts; use them to seed the
    # planner when a band has no history yet (e.g. first run after upgrade).
    seeded = 0
    for key, record in progress["completed"].items():
        if "found" in record and history.get(key) is None:
            history.update(key, record.get("found", 0), capped=record.get("found", 0) >= RESULT_CAP)
            seeded += 1
    if seeded:
        history.save(force=True)
    start_time = time.time()

    display.log(f"Processing categories: {item_categories}")
    display.log(f"Using output directory: {OUTPUT_DIR} (format: {OUTPUT_FORMAT})")
    display.log(f"Using progress file: {progress_path}")
    display.log(
        f"Using history: {history.describe()} "
        f"(planner: {'broad-first' if BROAD_FIRST_SEARCH else 'legacy-budget'}, "
        f"merging: {'on' if MERGE_BANDS else 'off'})"
    )
    if seeded:
        display.log(f"Seeded scrape history from {seeded} completed progress records.")
    workers = start_fetch_workers()

    items = types_data["entries"]
    if ECONOMY_BANDS or (currency_ranges == "economy" and "economy" not in types_data["price_lists"]):
        # Rebuild bands from live rates each run (overrides the requested range
        # set). Fixed-grid edges keep history keys stable as the economy moves.
        rates = get_rates(LEAGUE, cache_path=RATES_CACHE_FILE, log=display.log)
        ranges = generate_bands(rates)
        display.log(
            f"[Economy] live bands for {rates['league']} "
            f"(rates: {rates['source']}, 1c={rates['chaos']:.1f}e 1d={rates['divine']:.1f}e) — "
            f"{sum(len(v) for v in ranges.values())} bands/base, overriding --ranges {currency_ranges!r}"
        )
    else:
        ranges = types_data["price_lists"].get(currency_ranges)
        if ranges is None:
            raise ValueError(f"Unknown range set: {currency_ranges}")
    planned_tasks, category_totals, skipped_bases = _planned_work(
        items, item_categories, ranges, rarity=rarity, skip_bases=SKIP_BASES,
        category_top_ends=CATEGORY_PRICE_TOP_ENDS,
    )
    if skipped_bases:
        display.log(
            f"Skip-bases: excluded {len(skipped_bases)} base types "
            f"({sum(skipped_bases.values())} bands) matching {SKIP_BASES}"
        )
    total_tasks = len(planned_tasks)
    pending, done_counts = _split_pending(planned_tasks, progress, retry_failed=RETRY_FAILED)
    display.configure(total_tasks, category_totals)
    display.done_tasks = total_tasks - len(pending)
    display.category_done.update(done_counts)
    display.start()
    if pending:
        first = pending[0][1]
        display.log(
            "Resuming at "
            f"{first['base_type']} | {first['currency']} | "
            f"{first['min_price']} | {first['max_price']}"
        )
    else:
        display.log("All planned tasks are already completed.")

    # Trusted-empty bands are zero-cost only when an unfinished contiguous
    # region contains nothing else. If active bands sit on either side, keep the
    # empty band in the broad query as a bridge; a rediscovered listing will
    # reset its empty history when the band completes.
    searchable, skipped_empty_units = _partition_trusted_empty_regions(
        pending, history, SKIP_EMPTY_STREAK, EMPTY_RECHECK_DAYS
    )

    groups = build_search_groups(
        searchable,
        history,
        merge=MERGE_BANDS,
        budget=MERGE_BUDGET,
        max_bands=MERGE_MAX_BANDS,
        default_guess=MERGE_DEFAULT_GUESS,
        broad_first=BROAD_FIRST_SEARCH,
    )
    display.set_remaining_groups(groups)
    merged_bands = sum(len(g.members) for g in groups if len(g.members) > 1)
    avoided_searches = max(0, len(searchable) - len(groups))
    display.log(
        f"Planned {len(groups)} initial broad searches for {len(searchable)} unfinished bands "
        f"({merged_bands} bands merged, {len(skipped_empty_units)} trusted-empty skipped, "
        f"~{avoided_searches} searches avoided vs solo)"
    )

    saver = OutputSaver(_dataset_dir(), OUTPUT_FORMAT)
    inflight = threading.BoundedSemaphore(PIPELINE_DEPTH)
    writer = CompletionWriter(progress, progress_path, saver, history, inflight, store=store)
    writer.start()

    for index, task in skipped_empty_units:
        inflight.acquire()
        writer.submit(PendingSearch(SearchGroup([(index, task)]), "skipped_empty"))

    work = deque(groups)
    dispatched = len(skipped_empty_units)  # units already submitted to the writer
    handled = 0
    depth_capped = 0  # solo narrow bands whose fetch was truncated to FETCH_DEPTH_NARROW
    slot_held = False
    interrupted = False
    try:
        while True:
            # Fold in re-search requests from truncated merges (the writer
            # sends one feedback message per handled unit).
            while True:
                try:
                    requeued = writer.feedback.get_nowait()
                except queue.Empty:
                    break
                handled += 1
                work.extend(requeued)
            if not work:
                if handled >= dispatched:
                    break
                # In-flight units may still requeue uncovered bands; wait.
                requeued = writer.feedback.get()
                handled += 1
                work.extend(requeued)
                continue

            group = work.popleft()
            task = group.task

            inflight.acquire()
            slot_held = True
            started_at = time.monotonic()
            base_type = {"type": task["base_type"], "slot": task["slot"]}
            try:
                if not wait_for_fetch_readiness():
                    display.log("Stop requested while waiting for fetch capacity.")
                    inflight.release()
                    slot_held = False
                    break
                search_result = search_item_type(
                    base_type,
                    SEARCH_URL,
                    HEADERS,
                    task["currency"],
                    group.min_price,
                    group.max_price,
                    rarity_option=task["rarity"],
                    detail=group.describe_detail(),
                )
            except RequestCancelled:
                display.log("Stop requested; leaving the current search unfinished for resume.")
                inflight.release()
                slot_held = False
                break

            if search_result is None:
                writer.submit(PendingSearch(group, "failed", started_at=started_at))
                dispatched += 1
                slot_held = False
            else:
                item_ids = search_result.get("result") or []
                capped = _search_is_capped(search_result, item_ids)
                # Fetch-depth cap: on a solo narrow (single-price-point) band the
                # price-ascending results are near-duplicate prices past the first
                # few, so fetch only the cheapest FETCH_DEPTH_NARROW and skip the
                # redundant tail. Wide bands and merged groups keep the full set;
                # `capped`/`total` above are read from the untruncated result so
                # the band is still recorded as dense and stays solo next run.
                if (
                    FETCH_DEPTH_NARROW
                    and len(group.members) == 1
                    and len(item_ids) > FETCH_DEPTH_NARROW
                    and _band_is_narrow(task, FETCH_WIDTH_THRESHOLD)
                ):
                    item_ids = item_ids[:FETCH_DEPTH_NARROW]
                    depth_capped += 1
                if not item_ids:
                    writer.submit(PendingSearch(group, "empty", started_at=started_at))
                    dispatched += 1
                    slot_held = False
                else:
                    # Truncated merged groups are still fetched: the results
                    # are the cheapest listings, so the writer completes the
                    # fully-covered bands and requeues only the tail.
                    query_id = search_result["id"]
                    batches = [
                        item_ids[i:i + FETCH_BATCH_SIZE]
                        for i in range(0, len(item_ids), FETCH_BATCH_SIZE)
                    ]
                    pending_search = PendingSearch(
                        group, "fetched", total_batches=len(batches),
                        found=len(item_ids), capped=capped, started_at=started_at,
                    )
                    pending_search.on_complete = writer.submit
                    for batch in batches:
                        get_request_queue.put((FETCH_URL, batch, query_id, HEADERS, pending_search))
                    dispatched += 1
                    slot_held = False

            if stop_event.is_set():
                break
    except KeyboardInterrupt:
        # Stop dispatching but let in-flight fetches finish and persist, so an
        # interrupted run leaves consistent output and progress files.
        display.log("Interrupted; persisting in-flight work before exit (Ctrl+C again to force)...")
        interrupted = True
        if slot_held:
            try:
                inflight.release()
            except ValueError:
                pass

    # Drain: every in-flight unit must be persisted before shutdown.
    for _ in range(PIPELINE_DEPTH):
        inflight.acquire()
    writer.close()
    writer.join()

    for _ in workers:
        get_request_queue.put(None)
    stop_event.set()
    for w in workers:
        w.join()

    if OUTPUT_FORMAT == "jsonl" and JSONL_CONSOLIDATE:
        converted = consolidate_jsonl_outputs(_dataset_dir())
        display.log(f"Consolidated {converted} JSONL files into JSON.")

    calculate_statistics(start_time, writer.total_items, writer.total_categories)
    display.finish()
    display.log(
        f"Initial unfinished bands: {len(searchable)} | initial broad groups: {len(groups)} | "
        f"broad searches performed: {dispatched - len(skipped_empty_units)} | "
        f"recursive suffix searches: {writer.recursive_suffixes} | "
        f"truncation/frontier events: {writer.salvage_events} | "
        f"dense bands accepted: {writer.dense_bands} | "
        f"known-empty skipped: {writer.skipped_empty} | "
        f"fetch-failure requeues: {writer.fetch_failure_requeues} | "
        f"estimated searches avoided vs solo: {avoided_searches} | "
        f"narrow bands depth-capped @{FETCH_DEPTH_NARROW}: {depth_capped}"
    )

    planned_keys = {task["key"] for task in planned_tasks}
    failed = {key: value for key, value in progress["failed"].items() if key in planned_keys}
    completed = sum(key in progress["completed"] for key in planned_keys)
    return {
        "interrupted": interrupted,
        "failed": writer.persistence_errors > 0,
        "exit_reason": "storage_failure" if writer.persistence_errors else "normal",
        "duration_seconds": max(0.0, time.time() - start_time),
        "counts": {
            "planned": total_tasks,
            "searched": writer.total_categories + len(failed),
            "completed": completed,
            "skipped_empty": writer.skipped_empty,
            "failed": len(failed),
            "pending": max(0, total_tasks - completed - len(failed)),
            "items_saved": writer.total_items,
            "persistence_errors": writer.persistence_errors,
        },
        "progress": progress,
    }


def _dataset_dir():
    """Where this run's listings land.

    Kept a function rather than a constant so it follows OUTPUT_DIR, which tests
    and one-off runs override at runtime.
    """
    return os.path.join(OUTPUT_DIR, "sweeps", DATASET_ID) if DATASET_ID else OUTPUT_DIR


# Waits between rate-capture attempts. The first attempt is immediate; the rest
# cover a tunnel that is up but not yet passing TLS.
#
# The ladder has to outlive a VPN rotation, not just a slow handshake. The
# 2026-09-12 sweep lost amulets' and belts' snapshots to exactly that: the
# rotator swapped IPs at 02:10:27Z and reconnected at 02:11:04Z, and a ladder
# ending ~50s after run start gave up seconds before the network returned.
_RATE_CAPTURE_DELAYS = (0, 5, 15, 30, 60, 120)


def _sibling_cached_rates():
    """The freshest reading another worker cached for this league, or None.

    The cache is per worker (STATE_DIR carries WORKER_ID), so a reading one
    worker just took is invisible to the next. amulets and belts recorded no
    rates at all while a 53-minute-old reading for the same league sat in the
    shared cache one directory away.

    Only same-league readings inside RATES_TTL are eligible: a stale worker
    cache still held Runes of Aldur rates (1d=389.7e) that would be badly wrong
    to write down as Forbidden Rites.
    """
    own = Path(RATES_CACHE_FILE)
    candidates = [Path(OUTPUT_DIR) / ".rates_cache.json"]
    state_root = Path(SCRAPER_STATE_DIR)
    if state_root.is_dir():
        candidates.extend(sorted(state_root.glob("*/.rates_cache.json")))

    best = None
    for path in candidates:
        try:
            if not path.is_file() or path.resolve() == own.resolve():
                continue
            cached = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(cached, dict):
            continue
        if str(cached.get("league") or "").casefold() != str(LEAGUE).casefold():
            continue
        if str(cached.get("source") or "") == "fallback":
            continue
        fetched_at = cached.get("fetched_at")
        if not isinstance(fetched_at, (int, float)):
            continue
        if time.time() - float(fetched_at) >= RATES_TTL:
            continue
        if any(
            not isinstance(cached.get(key), (int, float)) or cached.get(key) <= 0
            for key in ("chaos", "divine")
        ):
            continue
        if best is None or float(fetched_at) > best[0]:
            best = (float(fetched_at), path, cached)

    if best is None:
        return None
    fetched_at, path, cached = best
    rates = dict(cached)
    # Named so a snapshot never claims a live reading it did not take.
    rates["source"] = "sibling-cache"
    display.log(
        f"[Rates] no live rates; reusing {path.parent.name}'s cache "
        f"({(time.time() - fetched_at) / 60:.0f} min old): "
        f"1c={rates['chaos']:.2f}e 1d={rates['divine']:.2f}e"
    )
    return rates


def _capture_rates():
    """The exchange rates this run scrapes at, or None if nothing live was found.

    No snapshot is better than a wrong one: get_rates ends at constants from a
    past league, and once those are written down as this run's rates nothing
    downstream can tell them from a live reading.
    """
    # The tunnel reports Connected before it reliably passes TLS: the first call
    # after a worker starts fails every source with an SSL EOF, and the very same
    # call succeeds seconds later. Retrying beats recording no rates for a run
    # whose listings are about to be scraped for hours.
    for index, delay in enumerate(_RATE_CAPTURE_DELAYS):
        if delay:
            time.sleep(delay)
        try:
            rates = get_rates(LEAGUE, cache_path=RATES_CACHE_FILE, log=display.log)
        except Exception as exc:  # noqa: BLE001 - a missing snapshot must not end the run
            display.log(f"[Rates] snapshot attempt failed ({exc}).")
            rates = None
        if rates and rates.get("source") != "fallback":
            display.log(
                f"[Rates] snapshot for {rates.get('league')} via {rates.get('source')}: "
                f"1c={rates['chaos']:.2f}e 1d={rates['divine']:.2f}e"
            )
            return rates
        remaining = _RATE_CAPTURE_DELAYS[index + 1:]
        if remaining:
            display.log(f"[Rates] no live rates yet; retrying in {remaining[0]}s.")
    sibling = _sibling_cached_rates()
    if sibling:
        return sibling
    display.log(
        f"[Rates] no live rates after {len(_RATE_CAPTURE_DELAYS)} attempts "
        "and no usable sibling cache; recording no snapshot for this run."
    )
    return None


def main(item_categories, currency_ranges, rarity="rare", reset_progress=RESET_PROGRESS):
    """Run one scrape and return the process exit code defined by the contract."""
    global types_data
    if types_data is None:
        types_data = load_types_data()
    reset_runtime_state()

    if STATE_BACKEND != "v2":
        result = _run(
            item_categories, currency_ranges, rarity, reset_progress, PROGRESS_FILE, LOG_FILE
        )
        if result["interrupted"]:
            return 3
        return 2 if result["counts"]["failed"] else 0

    known = types_data["dirs"].keys()
    if len(item_categories) != 1:
        display.log("The v2 scraper runs exactly one category; use sequential runs for a preset.")
        return 4
    try:
        category = canonical_category(item_categories[0], known)
    except ValueError as exc:
        display.log(str(exc))
        return 4
    # Capture the rates before any work. Listings keep their native currency, so
    # a price's exalt value depends on when it was seen -- and a sweep runs for
    # hours with categories landing far apart, so a single rate applied at
    # training time misprices whatever was scraped across a move. Only the
    # ECONOMY_BANDS path used to fetch rates, which left every `--ranges economy`
    # run with no snapshot at all.
    rates = _capture_rates()
    metadata = new_run(
        category, LEAGUE, currency_ranges, rarity,
        provenance=build_provenance(
            repo_root=os.path.dirname(os.path.abspath(__file__)),
            season_file=SEASON_FILE,
            types_file=_types_file_path(),
            rates_cache=RATES_CACHE_FILE,
            config_values=_config_snapshot(),
            rates=rates,
            dataset_id=DATASET_ID,
        ),
    )
    layout = StateLayout(OUTPUT_DIR, LEAGUE, WORKER_ID, SCRAPER_STATE_DIR)
    category_dir = layout.category(category)
    run_dir = layout.runs(category) / metadata["run_id"]
    progress_path = layout.progress(category)
    log_path = run_dir / "scrape.log"
    run_dir.mkdir(parents=True, exist_ok=True)
    write_run(run_dir, metadata)

    try:
        with CategoryLock(layout.lock(category), metadata["run_id"]):
            # Mark the category running before any work. A run that dies hard
            # never writes a completion, so without this the previous verdict
            # would stand and a killed run would read as finished. "running"
            # plus no live lock is what reconcile_state resolves to interrupted.
            write_json(category_dir / "state.json", {
                "state": "running",
                "since": metadata["started_at"],
                "last_run_id": metadata["run_id"],
                "pid": metadata.get("pid"),
                "gap_count": 0,
            })
            history_store = HistoryStore(
                layout.history_events(category), layout.history_snapshot(category), LEAGUE, category
            )
            history = EventScrapeHistory(
                history_store, metadata["run_id"], metadata["source"]
            )
            result = _run(
                [category], currency_ranges, rarity, reset_progress,
                os.fspath(progress_path), os.fspath(log_path),
                history=history,
                journal_path=run_dir / "progress.jsonl",
                run_id=metadata["run_id"],
            )
            progress = result.pop("progress")
            # Only when this run wrote listings: a no-op run would otherwise
            # relabel untouched data with rates it was never scraped at.
            if rates and result["counts"].get("items_saved"):
                write_rate_snapshot(_dataset_dir(), category, metadata, rates)
            completion = write_completion(run_dir, metadata, progress, result, _dataset_dir())
            state = completion["state"]
            state_record = {
                "state": state,
                "since": completion["completed_at"],
                "last_run_id": metadata["run_id"],
                "last_completion": str(Path("runs") / metadata["run_id"] / "completion.json"),
                "gap_count": len(completion["gaps"]),
            }
            write_json(category_dir / "state.json", state_record)
    except LockHeldError:
        return 5
    except KeyboardInterrupt:
        interrupted_result = {
            "interrupted": True,
            "duration_seconds": 0.0,
            "counts": {
                "planned": 0, "searched": 0, "completed": 0,
                "skipped_empty": 0, "failed": 0, "pending": 0, "items_saved": 0,
            },
        }
        try:
            progress = _load_progress(os.fspath(progress_path), reset=False)
        except Exception:
            progress = {"completed": {}, "failed": {}, "cursor": None}
        completion = write_completion(run_dir, metadata, progress, interrupted_result, _dataset_dir())
        write_json(category_dir / "state.json", {
            "state": "interrupted",
            "since": completion["completed_at"],
            "last_run_id": metadata["run_id"],
            "last_completion": str(Path("runs") / metadata["run_id"] / "completion.json"),
            "gap_count": len(completion["gaps"]),
        })
        return 3
    except Exception as exc:
        display.log(f"Scraper failed: {exc}")
        failed_result = {
            "failed": True,
            "exit_reason": "config_error" if isinstance(exc, ValueError) else "fetch_failure",
            "interrupted": False,
            "duration_seconds": 0.0,
            "counts": {
                "planned": 0, "searched": 0, "completed": 0,
                "skipped_empty": 0, "failed": 0, "pending": 0, "items_saved": 0,
            },
        }
        try:
            progress = _load_progress(os.fspath(progress_path), reset=False)
        except Exception:
            progress = {"completed": {}, "failed": {}, "cursor": None}
        completion = write_completion(run_dir, metadata, progress, failed_result, _dataset_dir())
        write_json(
            category_dir / "state.json",
            {
                "state": "failed",
                "since": completion["completed_at"],
                "last_run_id": metadata["run_id"],
                "last_completion": str(Path("runs") / metadata["run_id"] / "completion.json"),
                "gap_count": len(completion["gaps"]),
            },
        )
        return 4

    if result["interrupted"]:
        return 3
    return 0 if completion["handoff_ready"] else 2

def _expand_requested(requested):
    lowered = {category.lower() for category in requested}
    if not requested:
        return DEFAULT_CATEGORIES or list(types_data["dirs"])
    if lowered & MODEL_CATEGORY_PRESETS:
        if not DEFAULT_CATEGORIES:
            raise ValueError("Model-supported category preset requires categories in season.json.")
        return list(DEFAULT_CATEGORIES)
    if "all" in lowered:
        return list(types_data["dirs"])
    return resolve_categories(requested, types_data["entries"])


def _state_cli(argv):
    commands = {"run", "resume", "run-many", "status", "validate", "override", "history", "locks", "migrate"}
    if not argv or argv[0] not in commands:
        return None
    if STATE_BACKEND != "v2":
        print("State commands require SCRAPER_STATE_BACKEND=v2.", file=sys.stderr)
        return 4

    parser = argparse.ArgumentParser(description="PoE2 category scraper state CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "resume"):
        run_parser = sub.add_parser(name)
        run_parser.add_argument("category")
        run_parser.add_argument("--ranges", default=DEFAULT_RANGE)
        run_parser.add_argument("--rarity", default="rare", choices=["normal", "magic", "rare", "unique"])
        run_parser.add_argument("--fresh", action="store_true")
    many = sub.add_parser("run-many")
    many.add_argument("categories", nargs="+")
    many.add_argument("--ranges", default=DEFAULT_RANGE)
    many.add_argument("--rarity", default="rare", choices=["normal", "magic", "rare", "unique"])
    status_parser = sub.add_parser("status")
    status_parser.add_argument("category", nargs="?")
    status_parser.add_argument("--json", action="store_true")
    validate_parser = sub.add_parser("validate")
    validate_parser.add_argument("category")
    override_parser = sub.add_parser("override")
    override_parser.add_argument("category")
    override_parser.add_argument("--reason", required=True)
    override_parser.add_argument("--operator", default=os.getenv("USERNAME") or os.getenv("USER") or "unknown")
    history = sub.add_parser("history")
    history_sub = history.add_subparsers(dest="history_command", required=True)
    rebuild = history_sub.add_parser("rebuild")
    rebuild.add_argument("category", nargs="?")
    rebuild.add_argument("--all", action="store_true")
    merge = history_sub.add_parser("merge")
    merge.add_argument("category")
    merge.add_argument("paths", nargs="+")
    merge.add_argument("--source", default="manual")
    export = history_sub.add_parser("export")
    export.add_argument("--out", required=True)
    locks = sub.add_parser("locks")
    locks_sub = locks.add_subparsers(dest="locks_command", required=True)
    lock_status = locks_sub.add_parser("status")
    lock_status.add_argument("category")
    release = locks_sub.add_parser("release")
    release.add_argument("category")
    release.add_argument("--break-lock", action="store_true")
    migrate_parser = sub.add_parser("migrate")
    migrate_parser.add_argument("--from", dest="sources", nargs="+", required=True)
    migrate_parser.add_argument(
        "--progress", dest="progress_sources", nargs="+",
        help="v1 .scrape_progress.json files. Defaults to the sibling of each --from path.",
    )
    migrate_parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    layout = StateLayout(OUTPUT_DIR, LEAGUE, WORKER_ID, SCRAPER_STATE_DIR)
    known = list(types_data["dirs"])
    if args.command in {"run", "resume"}:
        category = canonical_category(args.category, known)
        return main([category], args.ranges, args.rarity, reset_progress=args.fresh)
    if args.command == "run-many":
        result = 0
        for category in _expand_requested(args.categories):
            code = main([canonical_category(category, known)], args.ranges, args.rarity)
            if code != 0 and result == 0:
                result = code
        return result
    if args.command == "status":
        categories = [canonical_category(args.category, known)] if args.category else known
        value = state_commands.status(layout, categories)
        print(json.dumps(value, indent=2) if args.json else "\n".join(f"{key}: {record.get('state', 'idle')} ({record.get('gap_count', 0)} gaps)" for key, record in value.items()))
        return 0
    if args.command == "validate":
        ok, checks = state_commands.validate(layout, canonical_category(args.category, known), OUTPUT_DIR)
        print(json.dumps(checks, indent=2))
        return 0 if ok else 2
    if args.command == "override":
        state_commands.override(layout, canonical_category(args.category, known), args.operator, args.reason)
        return 0
    if args.command == "history":
        if args.history_command == "rebuild":
            categories = known if args.all or not args.category else [canonical_category(args.category, known)]
            state_commands.rebuild_history(layout, categories, layout.shared / "history.snapshot.json" if args.all else None)
        elif args.history_command == "merge":
            category = canonical_category(args.category, known)
            HistoryStore(layout.history_events(category), layout.history_snapshot(category), LEAGUE, category).merge(args.paths, args.source)
        else:
            state_commands.export_history(layout, known, args.out)
        return 0
    if args.command == "locks":
        category = canonical_category(args.category, known)
        if args.locks_command == "status":
            print(json.dumps(state_commands.lock_status(layout, category), indent=2))
        else:
            state_commands.release_lock(layout, category, force=args.break_lock)
        return 0
    if args.command == "migrate":
        print(json.dumps(state_commands.migrate(
            layout, args.sources, types_data, LEAGUE, args.dry_run,
            progress_paths=args.progress_sources,
        ), indent=2))
        return 0
    return 4


def _request_shutdown(signum, frame):
    # Reuse the existing in-flight drain and checkpoint path for Docker stop.
    raise KeyboardInterrupt


if __name__ == "__main__":
    import signal
    signal.signal(signal.SIGTERM, _request_shutdown)
    types_data = load_types_data()
    command_result = _state_cli(sys.argv[1:])
    if command_result is not None:
        raise SystemExit(command_result)

    parser = argparse.ArgumentParser(description="Run PoE2 item scraper.")
    parser.add_argument("item_categories", nargs="*", default=[], help="Item categories to scrape. Presets: all, models/model_supported/modeled")
    parser.add_argument("--ranges", nargs="*", type=str, default=[], help="Optional list of currency ranges to fetch.")
    parser.add_argument("--rarity", default=os.getenv("SCRAPER_RARITY", "rare"), choices=["normal", "magic", "rare", "unique"], help="Trade API rarity option to scrape.")
    parser.add_argument("--fresh", action="store_true", help="Clear progress and rescrape requested items.")

    args = parser.parse_args()
    args.item_categories = _expand_requested(args.item_categories)
    currency_ranges = args.ranges if args.ranges else [DEFAULT_RANGE]
    print(args)

    resolved = resolve_categories(args.item_categories, types_data["entries"])
    raise SystemExit(
        main(
            resolved,
            currency_ranges.pop(),
            rarity=args.rarity,
            reset_progress=args.fresh or RESET_PROGRESS,
        )
    )
