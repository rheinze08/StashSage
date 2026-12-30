import os
from datetime import datetime, timezone
from pathlib import Path

from .completion import apply_override, validate_completion
from .history_store import HistoryStore, export_v1, migrate_v1
from .journal import atomic_json, load_json
from .locks import CategoryLock
from .progress_store import migrate_progress_v1, save_progress


def latest_completion(layout, category, run_id=None):
    paths = sorted(layout.runs(category).glob("*/completion.json"))
    if run_id:
        paths = [p for p in paths if p.parent.name == run_id]
    return paths[-1] if paths else None


def status(layout, categories):
    values = {}
    for category in categories:
        values[category] = reconcile_state(layout, category)
    return values


def reconcile_state(layout, category, persist=True):
    """The category's real state, repairing a record left behind by a dead run.

    A run that dies hard -- kill -9, power loss, a stopped container -- never
    writes a completion, so state.json keeps whatever it said before. That made
    a killed run indistinguishable from a finished one, which is the same class
    of defect as trusting a process exit code (S3).

    "running" is only true while a live lock backs it. Without one the run is
    over, and the completion artifact decides how it ended: present means the
    run got far enough to write its own verdict, absent means interrupted.
    """
    record = load_json(
        layout.state(category), source_of_truth=False,
        default={"state": "idle", "gap_count": 0},
    )
    if record.get("state") != "running":
        return record

    lock = CategoryLock(layout.lock(category), "inspection").inspect()
    if lock and lock.get("run_id") == record.get("last_run_id") and not _lock_is_stale(lock):
        return record

    completion = latest_completion(layout, category, run_id=record.get("last_run_id"))
    if completion is not None:
        payload = load_json(completion, source_of_truth=False, default={})
        record["state"] = payload.get("state", "interrupted")
        record["gap_count"] = len(payload.get("gaps", []))
        record["last_completion"] = str(completion)
    else:
        record["state"] = "interrupted"
        record["reason"] = "run ended without writing a completion artifact"
    record["reconciled_at"] = _now_iso()
    if persist:
        atomic_json(layout.state(category), record)
    return record


def _lock_is_stale(lock, max_age_seconds=150):
    """A heartbeat older than 5 intervals means nothing is refreshing it."""
    stamp = lock.get("heartbeat_at") or lock.get("acquired_at")
    if not stamp:
        return True
    try:
        seen = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return True
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - seen).total_seconds() > max_age_seconds


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def validate(layout, category, output_dir):
    path = latest_completion(layout, category)
    if path is None:
        return False, {"completion_exists": False}
    return validate_completion(path, output_dir)


def override(layout, category, operator, reason):
    path = latest_completion(layout, category)
    if path is None:
        raise ValueError(f"No completion exists for {category}")
    completion = apply_override(path, operator, reason)
    atomic_json(
        layout.state(category),
        {"state": completion["state"], "since": completion["completed_at"],
         "last_run_id": completion["run_id"],
         "last_completion": str(path.relative_to(layout.category(category))),
         "gap_count": len(completion["gaps"])},
    )
    return completion


def rebuild_history(layout, categories, combined_path=None):
    snapshots = {}
    combined = {"schema_version": 2, "records": {}}
    for category in categories:
        store = HistoryStore(
            layout.history_events(category), layout.history_snapshot(category),
            layout.league.name, category,
        )
        snapshots[category] = store.rebuild()
        combined["records"].update(snapshots[category]["records"])
    if combined_path:
        atomic_json(combined_path, combined)
    return snapshots, combined


def migrate(layout, paths, types_data, league, dry_run=False, progress_paths=None):
    category_for_base = {}
    for parent in types_data["entries"].values():
        if not isinstance(parent, dict):
            continue
        for category, bases in parent.items():
            # "item_categories" is a list of slot names, not base-type rows;
            # every other key maps a slot to its bases. Same guard as
            # plan_scrape_splits._load_slot_types.
            if category == "item_categories" or not isinstance(bases, list):
                continue
            for base in bases:
                if isinstance(base, dict) and base.get("type"):
                    category_for_base[base["type"]] = category
    categories = set(category_for_base.values()) | {"_unassigned"}
    stores = {
        category: HistoryStore(
            layout.history_events(category), layout.history_snapshot(category), league, category
        )
        for category in categories
    }
    if dry_run:
        total = sum(len(load_json(path).get("records", {})) for path in paths)
        return {"records": total, "dry_run": True}
    totals = {"records": 0, "peak_repaired": 0, "unassigned": 0, "skipped_existing": 0}
    for path in paths:
        result = migrate_v1(path, category_for_base, league, stores, source=Path(path).stem)
        for key in totals:
            totals[key] += result.get(key, 0)

    # Progress travels with history: a band folded into the history snapshot but
    # missing from progress would be re-planned and re-searched on the next run.
    progress_paths = progress_paths or _sibling_progress(paths)
    if progress_paths:
        existing = {}
        for category in categories:
            snapshot_path = layout.progress(category)
            if os.path.exists(snapshot_path):
                existing[category] = load_json(snapshot_path)
        snapshots, progress_counts = migrate_progress_v1(
            progress_paths, category_for_base, league, existing=existing
        )
        for category, snapshot in snapshots.items():
            save_progress(layout.progress(category), snapshot)
        totals["progress"] = progress_counts
        totals["progress"]["sources"] = [os.fspath(p) for p in progress_paths]
    return totals


def _sibling_progress(history_paths):
    """The .scrape_progress.json sitting beside each v1 history file.

    Every v1 state directory holds the pair, so defaulting to the sibling keeps
    the two halves from drifting apart when only --from is given. Reported in
    the result so the choice is never silent.
    """
    found = []
    for path in history_paths:
        sibling = Path(path).with_name(".scrape_progress.json")
        if sibling.exists():
            found.append(sibling)
    return found


def export_history(layout, categories, output_path):
    _snapshots, combined = rebuild_history(layout, categories)
    atomic_json(output_path, export_v1(combined))
    return output_path


def lock_status(layout, category):
    return CategoryLock(layout.lock(category), "inspection").inspect()


def release_lock(layout, category, force=False):
    return CategoryLock.break_lock(layout.lock(category), force=force)
