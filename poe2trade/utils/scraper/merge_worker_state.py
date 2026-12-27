"""Fold per-worker scrape state back into the shared root state.

Concurrent workers (SCRAPER_WORKER_ID) keep their own progress and history under
``<output>/.state/<id>/`` so they cannot overwrite each other mid-run. Listings
already land in the shared ``<output>/<Slot>/`` tree and need no merging; this
script reconciles the two bookkeeping files.

The two halves are handled differently, and the difference matters:

**Progress** is a set of finished band keys. Workers hold disjoint categories, so
the key sets are disjoint and the merge is a plain union. The script *verifies*
that rather than assuming it, and refuses if any key appears twice with
conflicting records.

**History** is not a set — ``runs`` and ``empty_streak`` are sequence-dependent
counters. Taking max, sum, or newest-wins over two arbitrary snapshots each give
a different, wrong answer (see ARCHITECTURE_PLAN_CATEGORY_PIPELINE.md, S8). It is
only safe here because the sources are *time-disjoint*: the root records predate
every worker record, so each shared key is exactly two ordered observations and
the counters can be replayed. The script checks that precondition per key and
refuses to merge any key where it does not hold.

Dry run by default; ``--write`` backs up each target before an atomic replace.

    python merge_worker_state.py                       # report only
    python merge_worker_state.py --write               # apply
    python merge_worker_state.py --workers a b --write # subset
"""

import argparse
import json
import os
import shutil
from datetime import datetime

try:
    from .config import OUTPUT_DIR
except ImportError:
    from config import OUTPUT_DIR


def _load(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_atomic(path, payload):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _stamp(rec):
    try:
        return datetime.fromisoformat(rec.get("updated_at", ""))
    except (TypeError, ValueError):
        return None


def merge_history_record(older, newer):
    """Replay `newer` on top of `older`, matching ScrapeHistory.update().

    Caller must have established that `older` genuinely precedes `newer`; the
    counters below are only meaningful for ordered observations.
    """
    found = newer.get("found", 0) or 0
    old_peak = older.get("peak", older.get("found", 0)) or 0
    new_peak = newer.get("peak", found) or 0
    return {
        # A band with listings breaks its empty streak; an empty one extends it.
        "empty_streak": 0 if found > 0 else (older.get("empty_streak", 0) or 0) + 1,
        "found": found,
        "peak": max(old_peak, new_peak),
        "capped": bool(newer.get("capped")),
        "runs": (older.get("runs", 0) or 0) + (newer.get("runs", 0) or 0),
        "updated_at": newer.get("updated_at"),
    }


def discover_workers(state_dir):
    if not os.path.isdir(state_dir):
        return []
    return sorted(
        name for name in os.listdir(state_dir)
        if os.path.isfile(os.path.join(state_dir, name, ".scrape_progress.json"))
    )


def merge(output_dir, workers, apply_changes):
    state_dir = os.path.join(output_dir, ".state")
    root_progress_path = os.path.join(output_dir, ".scrape_progress.json")
    root_history_path = os.path.join(output_dir, ".scrape_history.json")

    progress = _load(root_progress_path, {"completed": {}, "failed": {}, "cursor": None})
    history_doc = _load(root_history_path, {"version": 1, "records": {}})
    history = history_doc.setdefault("records", {})

    before = (len(progress.get("completed", {})), len(progress.get("failed", {})), len(history))
    added_done = added_fail = new_records = replayed = 0
    conflicts, out_of_order = [], []

    for worker in workers:
        wdir = os.path.join(state_dir, worker)
        wprog = _load(os.path.join(wdir, ".scrape_progress.json"), {}) or {}
        whist = (_load(os.path.join(wdir, ".scrape_history.json"), {}) or {}).get("records", {})

        for bucket, counter in (("completed", "done"), ("failed", "fail")):
            for key, record in (wprog.get(bucket) or {}).items():
                existing = progress.setdefault(bucket, {}).get(key)
                if existing is not None and existing != record:
                    conflicts.append((worker, bucket, key))
                    continue
                if existing is None:
                    if counter == "done":
                        added_done += 1
                    else:
                        added_fail += 1
                progress[bucket][key] = record

        for key, record in whist.items():
            current = history.get(key)
            if current is None:
                history[key] = record
                new_records += 1
                continue
            a, b = _stamp(current), _stamp(record)
            if a is None or b is None or b <= a:
                # Cannot prove the ordering, so cannot replay the counters.
                out_of_order.append((worker, key))
                continue
            history[key] = merge_history_record(current, record)
            replayed += 1

    after = (len(progress.get("completed", {})), len(progress.get("failed", {})), len(history))
    runs_hist = {}
    for rec in history.values():
        runs_hist[rec.get("runs")] = runs_hist.get(rec.get("runs"), 0) + 1

    print(f"workers merged        : {', '.join(workers) or '(none)'}")
    print(f"progress completed    : {before[0]:,} -> {after[0]:,}  (+{added_done:,})")
    print(f"progress failed       : {before[1]:,} -> {after[1]:,}  (+{added_fail:,})")
    print(f"history records       : {before[2]:,} -> {after[2]:,}  (+{new_records:,} new, {replayed:,} replayed)")
    print(f"history runs spread   : {dict(sorted((k, v) for k, v in runs_hist.items() if k is not None))}")
    if conflicts:
        print(f"\nCONFLICT: {len(conflicts):,} progress keys differ between sources; left untouched.")
        for w, b, k in conflicts[:5]:
            print(f"   worker {w} {b} {k}")
    if out_of_order:
        print(f"\nSKIPPED: {len(out_of_order):,} history keys whose ordering could not be established.")
        for w, k in out_of_order[:5]:
            print(f"   worker {w} {k}")

    if not apply_changes:
        print("\nDRY RUN -- nothing written. Re-run with --write to apply.")
        return 0

    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    for path, payload in ((root_progress_path, progress), (root_history_path, history_doc)):
        if os.path.exists(path):
            backup = f"{path}.bak-{stamp}"
            shutil.copy2(path, backup)
            print(f"backed up {os.path.basename(path)} -> {os.path.basename(backup)}")
        _write_atomic(path, payload)
    print("merged state written.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--output-dir", default=OUTPUT_DIR)
    ap.add_argument("--workers", nargs="*", help="Worker ids; default is every id under .state/")
    ap.add_argument("--write", action="store_true", help="Apply the merge (default is a dry run).")
    args = ap.parse_args()

    workers = args.workers or discover_workers(os.path.join(args.output_dir, ".state"))
    if not workers:
        print(f"No worker state found under {os.path.join(args.output_dir, '.state')}")
        return 1
    return merge(args.output_dir, workers, args.write)


if __name__ == "__main__":
    raise SystemExit(main())
