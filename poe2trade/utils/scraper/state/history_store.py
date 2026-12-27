import hashlib
import json
import shutil
import threading
from datetime import timedelta
from datetime import datetime, timezone
from pathlib import Path

from .identity import band_key, legacy_key, parse_band_key
from .journal import append_jsonl, atomic_json, load_json, read_jsonl, sha256_file


OBSERVED_OUTCOMES = {"observed", "empty", "capped"}


def _now():
    return datetime.now(timezone.utc).isoformat()


def event_id(run_id, key, attempt):
    payload = f"{run_id}\0{key}\0{attempt}".encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def make_event(run_id, seq, source, category, league, band, outcome, found=0,
               capped=False, attempt=0, observed_at=None, failure=None, checkpoint=None):
    key = band_key(
        league, category, band.get("rarity", "rare"), band["base_type"],
        band["currency"], band["min_price"], band.get("max_price"),
    )
    value = {
        "event_id": event_id(run_id, key, attempt),
        "attempt": attempt,
        "seq": seq,
        "observed_at": observed_at or _now(),
        "run_id": run_id,
        "source": source,
        "band_key": key,
        "band": band,
        "category": category,
        "league": league,
        "outcome": outcome,
        "found": found,
        "capped": bool(capped),
    }
    if failure:
        value["failure"] = failure
    if checkpoint:
        value["checkpoint"] = checkpoint
    return value


def _order(event):
    return (
        event.get("observed_at", ""), event.get("source", ""),
        event.get("run_id", ""), int(event.get("seq", 0)), event["event_id"],
    )


def dedupe(events):
    unique = {}
    for event in events:
        unique.setdefault(event["event_id"], event)
    return sorted(unique.values(), key=_order)


def fold(events, league=None, category=None):
    records = {}
    ordered = dedupe(events)
    for event in ordered:
        key = event["band_key"]
        old = records.get(key, {})
        checkpoint = event.get("checkpoint")
        if checkpoint:
            records[key] = dict(checkpoint)
            records[key].setdefault("first_seen", event["observed_at"])
            records[key].setdefault("updated_at", event["observed_at"])
            continue
        outcome = event["outcome"]
        found = int(event.get("found", 0))
        record = dict(old)
        record.setdefault("first_seen", event["observed_at"])
        if outcome in OBSERVED_OUTCOMES:
            record["empty_streak"] = old.get("empty_streak", 0) + 1 if found == 0 else 0
            record["found"] = found
            record["peak"] = max(found, old.get("peak", 0))
            record["capped"] = bool(event.get("capped"))
            record["runs"] = old.get("runs", 0) + 1
            record["updated_at"] = event["observed_at"]
        elif outcome == "failed":
            record["failures"] = old.get("failures", 0) + 1
            record["last_failure_at"] = event["observed_at"]
            record["last_failure"] = event.get("failure")
        records[key] = record
    through = None
    if ordered:
        last = ordered[-1]
        through = {"seq": last.get("seq"), "run_id": last.get("run_id"), "observed_at": last.get("observed_at")}
    return {"schema_version": 2, "league": league, "category": category,
            "folded_through": through, "records": records}


class HistoryStore:
    def __init__(self, events_dir, snapshot_path, league, category):
        self.events_dir = Path(events_dir)
        self.snapshot_path = Path(snapshot_path)
        self.league = league
        self.category = category

    def event_files(self):
        return sorted(self.events_dir.glob("*.jsonl")) if self.events_dir.is_dir() else []

    def events(self):
        values = []
        for path in self.event_files():
            values.extend(read_jsonl(path))
        return dedupe(values)

    def has_run(self, run_id):
        return (self.events_dir / f"{run_id}.jsonl").exists()

    def append(self, run_id, event):
        append_jsonl(self.events_dir / f"{run_id}.jsonl", event)

    def rebuild(self):
        snapshot = fold(self.events(), self.league, self.category)
        atomic_json(self.snapshot_path, snapshot)
        return snapshot

    def snapshot(self):
        if self.snapshot_path.exists():
            value = load_json(self.snapshot_path, source_of_truth=False, default={})
            if value.get("schema_version") == 2 and isinstance(value.get("records"), dict):
                return value
        return self.rebuild()

    def merge(self, paths, source="import"):
        imported = 0
        for value in paths:
            path = Path(value)
            candidates = sorted(path.glob("*.jsonl")) if path.is_dir() else [path]
            for candidate in candidates:
                digest = sha256_file(candidate)
                target = self.events_dir / f"import-{source}-{digest[:16]}.jsonl"
                if target.exists():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(candidate, target)
                imported += 1
        self.rebuild()
        return imported

    def compact(self, before=None):
        events = self.events()
        selected = [event for event in events if before is None or event.get("observed_at", "") < before]
        if not selected:
            return None
        snapshot = fold(selected, self.league, self.category)
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()[:16]
        path = self.events_dir / f"0000-checkpoint-{digest}.jsonl"
        seq = 0
        for key, record in sorted(snapshot["records"].items()):
            seq += 1
            band = parse_band_key(key)
            event = make_event(
                f"checkpoint-{digest}", seq, "compaction", self.category, self.league,
                {k: band[k] for k in ("base_type", "currency", "min_price", "max_price", "rarity")},
                "checkpoint", observed_at=record.get("updated_at") or _now(), checkpoint=record,
            )
            append_jsonl(path, event)
        return path


class EventScrapeHistory:
    """Planner-compatible view backed by append-only v2 events."""

    def __init__(self, store, run_id, source, stale_per_day=0.25):
        self.store = store
        self.run_id = run_id
        self.source = source
        self.stale_per_day = stale_per_day
        self._lock = threading.Lock()
        self._snapshot = store.snapshot()
        self._seq = 0
        self._dirty = False

    def describe(self):
        return f"{self.store.snapshot_path} (v2 per-category events)"

    def get(self, key):
        with self._lock:
            return self._snapshot.get("records", {}).get(key)

    def predict_found(self, key, default):
        record = self.get(key)
        if record is None:
            return default
        found = record.get("found", default)
        if record.get("capped"):
            return max(found, 100)
        base = max(found, record.get("peak", found) * 0.5)
        try:
            seen = datetime.fromisoformat(record.get("updated_at", ""))
            age = max(0.0, (datetime.now(timezone.utc) - seen).total_seconds() / 86400)
        except ValueError:
            age = 0.0
        return base * min(2.0, 1.0 + age * self.stale_per_day)

    def should_skip_empty(self, key, streak_threshold, recheck_days):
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
        band = parse_band_key(key)
        self._seq += 1
        event = make_event(
            self.run_id, self._seq, self.source, self.store.category, self.store.league,
            {name: band[name] for name in ("base_type", "currency", "min_price", "max_price", "rarity")},
            "capped" if capped else "empty" if found == 0 else "observed",
            found=found, capped=capped,
        )
        self.store.append(self.run_id, event)
        with self._lock:
            self._snapshot = fold([*self.store.events()], self.store.league, self.store.category)
            self._dirty = True

    def record_failure(self, key, failure):
        band = parse_band_key(key)
        self._seq += 1
        event = make_event(
            self.run_id, self._seq, self.source, self.store.category, self.store.league,
            {name: band[name] for name in ("base_type", "currency", "min_price", "max_price", "rarity")},
            "failed", failure=failure,
        )
        self.store.append(self.run_id, event)
        self._dirty = True

    def save(self, force=False, every=25):
        if not self._dirty:
            return False
        self._snapshot = self.store.rebuild()
        self._dirty = False
        return True


def migrate_v1(path, category_for_base, league, stores, source="v1"):
    data = load_json(path)
    records = data.get("records", {})
    counts = {"records": 0, "peak_repaired": 0, "unassigned": 0}
    run_id = f"migration-{sha256_file(path)[:16]}"
    # The run id is derived from the file's content, so re-migrating an
    # already-imported source would append a byte-identical event set. fold()
    # dedupes by event_id so the snapshot stays correct either way, but the
    # events on disk would double every time. Skip sources already present.
    if any(store.has_run(run_id) for store in stores.values()):
        return {"records": 0, "peak_repaired": 0, "unassigned": 0, "skipped_existing": 1}
    per_category_seq = {}
    for old_key, record in sorted(records.items()):
        parts = old_key.split("|")
        if len(parts) < 4:
            continue
        base_type, currency, minimum, maximum = parts[:4]
        rarity = parts[4] if len(parts) > 4 else "rare"
        category = category_for_base.get(base_type, "_unassigned")
        if category == "_unassigned":
            counts["unassigned"] += 1
        found = record.get("found", 0)
        checkpoint = dict(record)
        if "peak" not in checkpoint:
            checkpoint["peak"] = found
            counts["peak_repaired"] += 1
        band = {"base_type": base_type, "currency": currency,
                "min_price": _parse_number(minimum),
                "max_price": None if maximum == "" else _parse_number(maximum),
                "rarity": rarity}
        per_category_seq[category] = per_category_seq.get(category, 0) + 1
        event = make_event(run_id, per_category_seq[category], source, category, league, band,
                           "checkpoint", observed_at=record.get("updated_at") or _now(),
                           checkpoint=checkpoint)
        stores[category].append(run_id, event)
        counts["records"] += 1
    for store in stores.values():
        store.rebuild()
    return counts


def export_v1(snapshot):
    records = {}
    for key, record in snapshot.get("records", {}).items():
        band = parse_band_key(key)
        records[legacy_key(band)] = {k: v for k, v in record.items() if k not in {"first_seen", "failures", "last_failure_at", "last_failure"}}
    return {"version": 1, "records": records}


def _parse_number(value):
    number = float(value)
    return int(number) if number.is_integer() else number
