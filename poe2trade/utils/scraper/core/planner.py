"""Adaptive scrape planning from per-band history.

The trade API caps searches per hour, so coverage scales with how many price
bands one search can cover. `ScrapeHistory` persists what each band returned
in previous runs (found count, truncation, empty streak); `build_search_groups`
uses it to merge adjacent bands up to a predicted-result budget. The history
survives `--fresh` (which only clears the progress file), so every run plans
itself from the most recent scrape data and keeps improving over time.
"""

import json
import os
import threading
from datetime import datetime, timedelta, timezone

from .file_io import replace_with_retry


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


class ScrapeHistory:
    """Per-task-key observations from previous runs. Thread-safe."""

    def __init__(self, path, stale_per_day=0.25):
        self.path = path
        # Markets drift: each day since a band was observed inflates its
        # predicted count by this fraction (capped at 2x), nudging stale
        # bands toward solo searches instead of risky merges.
        self.stale_per_day = stale_per_day
        self._lock = threading.Lock()
        self._dirty = 0
        self._records = {}
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("records"), dict):
                    self._records = data["records"]
            except (OSError, json.JSONDecodeError):
                self._records = {}

    def describe(self):
        return f"{self.path} (v1 shared snapshot)"

    def get(self, key):
        with self._lock:
            return self._records.get(key)

    def predict_found(self, key, default):
        """Expected result count for a band, from the most recent observation,
        biased upward for volatility (peak) and staleness (age)."""
        record = self.get(key)
        if record is None:
            return default
        found = record.get("found", default)
        # A truncated band's true count is unknown; assume it is still dense.
        if record.get("capped"):
            return max(found, 100)
        # A band that was ever dense stays cautious even after a sparse reading.
        base = max(found, record.get("peak", found) * 0.5)
        try:
            seen = datetime.fromisoformat(record.get("updated_at", ""))
            age_days = max(0.0, (datetime.now(timezone.utc) - seen).total_seconds() / 86400.0)
        except ValueError:
            age_days = 0.0
        return base * min(2.0, 1.0 + age_days * self.stale_per_day)

    def should_skip_empty(self, key, streak_threshold, recheck_days):
        """True when a band has been empty for `streak_threshold` runs and the
        observation is still fresh enough to trust."""
        if streak_threshold <= 0:
            return False
        record = self.get(key)
        if record is None or record.get("empty_streak", 0) < streak_threshold:
            return False
        try:
            seen = datetime.fromisoformat(record.get("updated_at", ""))
        except ValueError:
            return False
        return datetime.now(timezone.utc) - seen < timedelta(days=recheck_days)

    def update(self, key, found, capped=False):
        with self._lock:
            record = self._records.get(key) or {}
            if found > 0:
                record["empty_streak"] = 0
            else:
                record["empty_streak"] = record.get("empty_streak", 0) + 1
            record["found"] = found
            record["peak"] = max(found, record.get("peak", 0))
            record["capped"] = bool(capped)
            record["runs"] = record.get("runs", 0) + 1
            record["updated_at"] = _now_iso()
            self._records[key] = record
            self._dirty += 1

    def save(self, force=False, every=25):
        """Persist if there are enough unsaved updates (or force)."""
        with self._lock:
            if not self.path or (not force and self._dirty < every) or self._dirty == 0:
                return False
            records = dict(self._records)
            self._dirty = 0
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp_path = f"{self.path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "records": records}, f)
        replace_with_retry(tmp_path, self.path)
        return True


class SearchGroup:
    """One search covering one or more adjacent price bands of a base type."""

    __slots__ = ("members", "min_price", "max_price")

    def __init__(self, members):
        # members: list of (planned_index, task) in band order
        self.members = members
        self.min_price = members[0][1]["min_price"]
        self.max_price = members[-1][1]["max_price"]

    @property
    def task(self):
        return self.members[0][1]

    def describe_detail(self):
        task = self.task
        hi = "+" if self.max_price is None else self.max_price
        detail = f"{task['rarity']} {task['currency']} {self.min_price}-{hi}"
        if len(self.members) > 1:
            detail += f" (x{len(self.members)} bands)"
        return detail

    def solo_groups(self):
        return [SearchGroup([member]) for member in self.members]

    def suffix_from(self, member_position):
        return SearchGroup(self.members[member_position:])


def _adjacent(prev_task, next_task):
    """Bands can merge when they belong to the same search dimensions and the
    price ranges are contiguous (e.g. 1-1 followed by 2-2)."""
    if prev_task["max_price"] is None:
        return False
    return (
        prev_task["base_type"] == next_task["base_type"]
        and prev_task["currency"] == next_task["currency"]
        and prev_task["rarity"] == next_task["rarity"]
        and prev_task["slot"] == next_task["slot"]
        and next_task["min_price"] == prev_task["max_price"] + 1
    )


def build_search_groups(
    pending,
    history,
    merge=True,
    budget=80,
    max_bands=4,
    default_guess=40,
    broad_first=True,
):
    """Turn (index, task) pairs (planned order, uncompleted only) into groups.

    Broad-first mode starts with the widest contiguous unfinished sequence for
    each base/currency/rarity/slot. Recursive narrowing happens after capped
    searches, when the writer requeues only the unresolved suffix.

    Legacy mode keeps the older history-budget merger behind a feature flag.
    """
    if broad_first:
        return build_broad_search_groups(pending, merge=merge)
    return build_budgeted_search_groups(
        pending,
        history,
        merge=merge,
        budget=budget,
        max_bands=max_bands,
        default_guess=default_guess,
    )


def build_broad_search_groups(pending, merge=True):
    """Group each contiguous unfinished sequence into one broad search."""
    groups = []
    pending = list(pending)

    if not merge:
        return [SearchGroup([member]) for member in pending]

    current = []
    for member in pending:
        if current and not _adjacent(current[-1][1], member[1]):
            groups.append(SearchGroup(current))
            current = []
        current.append(member)
    if current:
        groups.append(SearchGroup(current))
    return groups


def build_budgeted_search_groups(
    pending,
    history,
    merge=True,
    budget=80,
    max_bands=4,
    default_guess=40,
):
    """Legacy history-budget grouping retained as a temporary fallback."""
    groups = []
    pending = list(pending)

    if not merge:
        return [SearchGroup([member]) for member in pending]

    def band_info(member):
        _index, task = member
        record = history.get(task["key"])
        return record is not None, history.predict_found(task["key"], default_guess)

    i = 0
    while i < len(pending):
        _known, predicted = band_info(pending[i])
        if predicted >= 100:
            groups.append(SearchGroup([pending[i]]))
            i += 1
            continue

        end = i + 1
        while end < len(pending) and end - i < max_bands:
            prev_task = pending[end - 1][1]
            next_task = pending[end][1]
            _next_known, next_predicted = band_info(pending[end])
            if not _adjacent(prev_task, next_task) or next_predicted >= 100:
                break
            end += 1

        members = pending[i:end]
        info = [band_info(member) for member in members]
        while (
            len(members) > 1
            and all(member_known for member_known, _member_load in info)
            and sum(member_load for _member_known, member_load in info) > budget
        ):
            members = members[:-1]
            info = info[:-1]

        groups.append(SearchGroup(members))
        i += len(members)
    return groups


def attribute_by_price(items_with_amounts, group):
    """Split a merged search's per-item price amounts across member bands.

    Returns {member_position: count}. Amounts that fall between bands (e.g.
    fractional prices) are attributed to the nearest band above, which only
    affects prediction granularity, not the saved data.
    """
    counts = {i: 0 for i in range(len(group.members))}
    bands = [(m[1]["min_price"], m[1]["max_price"]) for m in group.members]
    for amount in items_with_amounts:
        pos = len(bands) - 1
        for i, (lo, hi) in enumerate(bands):
            if amount <= (float("inf") if hi is None else hi):
                pos = i
                break
        counts[pos] += 1
    return counts
