import os
from pathlib import Path

from .identity import band_key
from .journal import append_jsonl, atomic_json, load_json, read_jsonl

EMPTY_PROGRESS = {"schema_version": 2, "completed": {}, "failed": {}, "cursor": None}


def load_progress(path, fresh=False, journals=None):
    path = os.fspath(path)
    if fresh:
        return {**EMPTY_PROGRESS, "completed": {}, "failed": {}}
    progress = load_json(path) if os.path.exists(path) else {**EMPTY_PROGRESS, "completed": {}, "failed": {}}
    progress.setdefault("schema_version", 2)
    progress.setdefault("completed", {})
    progress.setdefault("failed", {})
    progress.setdefault("cursor", None)
    applied = progress.setdefault("applied", {"run_id": None, "seq": 0})
    for journal in journals or ():
        for event in read_jsonl(journal):
            if event.get("run_id") == applied.get("run_id") and event.get("seq", 0) <= applied.get("seq", 0):
                continue
            apply_event(progress, event)
    return progress


def save_progress(path, progress):
    atomic_json(path, progress)


def apply_event(progress, event):
    key = event["band_key"]
    state = event["state"]
    if state in {"completed", "skipped_empty"}:
        progress["completed"][key] = event.get("record", {})
        progress["failed"].pop(key, None)
    elif state == "failed":
        old = progress["failed"].get(key, {})
        record = dict(event.get("record", {}))
        record["attempts"] = old.get("attempts", 0) + 1
        progress["failed"][key] = record
    progress["cursor"] = event.get("cursor")
    progress["applied"] = {"run_id": event.get("run_id"), "seq": event.get("seq", 0)}


class ProgressStore:
    def __init__(self, snapshot_path, journal_path, run_id):
        self.snapshot_path = Path(snapshot_path)
        self.journal_path = Path(journal_path)
        self.run_id = run_id
        self.progress = self._recover()
        self.seq = int(self.progress.get("applied", {}).get("seq", 0)) if self.progress.get("applied", {}).get("run_id") == run_id else 0

    def _recover(self):
        progress = load_progress(self.snapshot_path)
        metadata_path = self.journal_path.parent / "run.json"
        if not metadata_path.exists():
            return load_progress(self.snapshot_path, journals=[self.journal_path] if self.journal_path.exists() else [])
        current = load_json(metadata_path)
        if not current.get("dataset_id"):
            return load_progress(self.snapshot_path, journals=[self.journal_path] if self.journal_path.exists() else [])
        runs = self.journal_path.parent.parent
        applied = dict(progress.get("applied") or {})
        previous_id = applied.get("run_id")
        keys = ("dataset_id", "league", "category", "range_set", "rarity",
                "season_file_sha256", "types_file_sha256", "policy_version")
        def compatible(metadata):
            return all(metadata.get(key) == current.get(key) for key in keys)
        if previous_id:
            previous = load_json(runs / previous_id / "run.json")
            if not compatible(previous):
                raise ValueError("Cannot resume progress from a different dataset or scrape configuration")
        attempts = []
        for path in runs.glob("*/run.json"):
            metadata = load_json(path)
            if compatible(metadata):
                attempts.append((metadata.get("started_at", path.parent.name), path.parent))
        attempts.sort(key=lambda item: (item[0], str(item[1])))
        reached = not previous_id
        recovered = False
        for _, directory in attempts:
            if directory.name == previous_id:
                reached = True
            if not reached or not (directory / "progress.jsonl").exists():
                continue
            for event in read_jsonl(directory / "progress.jsonl"):
                if event.get("run_id") != directory.name:
                    raise ValueError("Journal run identity mismatch")
                if directory.name == previous_id and event["seq"] <= applied.get("seq", 0):
                    continue
                apply_event(progress, event)
                recovered = True
        if recovered:
            save_progress(self.snapshot_path, progress)
        return progress

    def fresh(self):
        self.progress = load_progress(self.snapshot_path, fresh=True)
        self.seq = 0
        return self.progress

    def record(self, band_key, state, record=None, cursor=None):
        self.seq += 1
        event = {"run_id": self.run_id, "seq": self.seq, "band_key": band_key,
                 "state": state, "record": record or {}, "cursor": cursor}
        append_jsonl(self.journal_path, event)
        apply_event(self.progress, event)
        return event

    def checkpoint(self):
        save_progress(self.snapshot_path, self.progress)


def split_pending(planned_tasks, progress):
    pending = []
    done_counts = {}
    for index, task in enumerate(planned_tasks):
        if task["key"] in progress["completed"]:
            done_counts[task["slot"]] = done_counts.get(task["slot"], 0) + 1
        else:
            pending.append((index, task))
    return pending, done_counts


def _v1_band(old_key):
    """Split a v1 progress/history key into its band parts, or None."""
    parts = old_key.split("|")
    if len(parts) < 4:
        return None
    base_type, currency, minimum, maximum = parts[:4]
    rarity = parts[4] if len(parts) > 4 else "rare"
    return base_type, currency, minimum, maximum, rarity


def migrate_progress_v1(paths, category_for_base, league, existing=None):
    """Fold v1 .scrape_progress.json files into per-category v2 progress.

    Progress is a set of finished bands, not a sequence of counters, so the
    merge is a union rather than a replay:

    * ``completed`` wins over ``failed`` for the same band, matching
      apply_event -- a band completed anywhere is done, whoever failed it.
    * Two completed records for one band resolve to the newer ``updated_at``,
      so a refresh supersedes the baseline it started from.
    * ``failed`` records carry over as failed, which leaves them *pending*:
      split_pending consults only ``completed``. That is deliberate -- the v1
      reader treated failures as finished unless SCRAPER_RETRY_FAILED was set,
      which is how a category could report complete with unresolved gaps.
    """
    from .history_store import _parse_number

    out = {}
    counts = {"completed": 0, "failed": 0, "unassigned": 0, "skipped_malformed": 0}
    for category, snapshot in (existing or {}).items():
        out[category] = {
            "completed": dict(snapshot.get("completed", {})),
            "failed": dict(snapshot.get("failed", {})),
        }

    for path in paths:
        data = load_json(path)
        for state in ("completed", "failed"):
            for old_key, record in (data.get(state) or {}).items():
                band = _v1_band(old_key)
                if band is None:
                    counts["skipped_malformed"] += 1
                    continue
                base_type, currency, minimum, maximum, rarity = band
                category = category_for_base.get(base_type, "_unassigned")
                if category == "_unassigned":
                    counts["unassigned"] += 1
                key = band_key(
                    league, category, rarity, base_type, currency,
                    _parse_number(minimum),
                    None if maximum == "" else _parse_number(maximum),
                )
                bucket = out.setdefault(category, {"completed": {}, "failed": {}})
                if state == "completed":
                    prior = bucket["completed"].get(key)
                    if prior is None or str(record.get("updated_at", "")) >= str(prior.get("updated_at", "")):
                        bucket["completed"][key] = dict(record)
                    bucket["failed"].pop(key, None)
                    counts["completed"] += 1
                elif key not in bucket["completed"]:
                    prior = bucket["failed"].get(key, {})
                    merged = dict(record)
                    merged["attempts"] = prior.get("attempts", 0) + 1
                    bucket["failed"][key] = merged
                    counts["failed"] += 1

    snapshots = {}
    for category, bucket in out.items():
        snapshots[category] = {
            "schema_version": 2,
            "completed": bucket["completed"],
            "failed": bucket["failed"],
            "cursor": None,
            "applied": {"run_id": None, "seq": 0},
        }
    counts["categories"] = len(snapshots)
    counts["bands"] = sum(len(s["completed"]) + len(s["failed"]) for s in snapshots.values())
    return snapshots, counts
