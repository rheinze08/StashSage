"""Is known-empty skipping earning its keep, and is it skipping anything real?

`SKIP_EMPTY_STREAK` drops bands that came back empty N runs in a row, so the
planner never searches them. That trades coverage for throughput, and the trade
is only worth making if two things hold:

  * **Yield** -- enough bands qualify to matter.
  * **Safety** -- skipped bands really are dead, not merely quiet.

Both are measurable from the files a scrape already writes. Progress records
carry ``skipped_empty: true``; history carries ``peak`` (the high-water mark of
listings ever seen) and ``updated_at``. A band that was skipped but whose history
shows ``peak > 0`` was alive at some point, and is the signal that the threshold
is too aggressive.

Skipping never calls ``ScrapeHistory.update()``, so it cannot inflate its own
streak, and the record ages out of ``EMPTY_RECHECK_DAYS`` and is re-probed. This
report also shows how much of the skipped set is approaching that re-probe.

    python audit_skip_effectiveness.py
    python audit_skip_effectiveness.py --history <path> --progress <path>
"""

import argparse
import json
import os
from datetime import datetime, timezone

try:
    from .config import ANALYSIS_HISTORY_FILE, EMPTY_RECHECK_DAYS, OUTPUT_DIR, SKIP_EMPTY_STREAK
except ImportError:
    from config import ANALYSIS_HISTORY_FILE, EMPTY_RECHECK_DAYS, OUTPUT_DIR, SKIP_EMPTY_STREAK


def _load(path, default=None):
    if not path or not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _age_days(record, now):
    try:
        return (now - datetime.fromisoformat(record.get("updated_at", ""))).total_seconds() / 86400.0
    except (TypeError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--history", default=ANALYSIS_HISTORY_FILE)
    ap.add_argument("--progress", default=os.path.join(OUTPUT_DIR, ".scrape_progress.json"))
    ap.add_argument("--recheck-days", type=float, default=EMPTY_RECHECK_DAYS)
    ap.add_argument("--list-suspect", action="store_true",
                    help="Print the band keys that were skipped despite having had listings.")
    args = ap.parse_args()

    records = (_load(args.history, {}) or {}).get("records", {})
    if not records:
        print(f"No history records in {args.history}")
        return 1
    progress = _load(args.progress, {}) or {}
    completed = progress.get("completed", {})
    now = datetime.now(timezone.utc)

    print(f"history  : {args.history}  ({len(records):,} bands)")
    print(f"progress : {args.progress}  ({len(completed):,} completed)")
    print(f"active setting: SKIP_EMPTY_STREAK={SKIP_EMPTY_STREAK}  "
          f"EMPTY_RECHECK_DAYS={args.recheck_days:g}")
    print()

    # --- yield: how many bands each threshold would drop, after the TTL gate ---
    print("Yield -- bands that would be skipped on the next run:")
    print(f"  {'threshold':>9}  {'qualify':>8}  {'still fresh':>11}  {'% of all':>8}")
    for threshold in (1, 2, 3, 4):
        qualify = [r for r in records.values() if (r.get("empty_streak") or 0) >= threshold]
        fresh = [r for r in qualify
                 if (_age_days(r, now) or 1e9) < args.recheck_days]
        mark = "  <- active" if threshold == SKIP_EMPTY_STREAK else ""
        print(f"  {threshold:>9}  {len(qualify):>8,}  {len(fresh):>11,}  "
              f"{100 * len(fresh) / len(records):>7.1f}%{mark}")

    # --- safety: was anything skipped that had ever produced a listing? ---
    skipped_keys = {k for k, rec in completed.items() if rec.get("skipped_empty")}
    print()
    print(f"Safety -- bands the last run actually skipped: {len(skipped_keys):,}")
    if skipped_keys:
        suspect = [k for k in skipped_keys
                   if (records.get(k, {}).get("peak") or 0) > 0]
        no_history = [k for k in skipped_keys if k not in records]
        print(f"  skipped but history shows peak > 0 (was alive) : {len(suspect):,}")
        print(f"  skipped with no history record at all          : {len(no_history):,}")
        if suspect:
            rate = 100 * len(suspect) / len(skipped_keys)
            print(f"  FALSE-SKIP RATE: {rate:.2f}%  -- lower SKIP_EMPTY_STREAK is too aggressive"
                  if rate > 1 else f"  false-skip rate: {rate:.2f}%")
        if args.list_suspect:
            for k in suspect[:40]:
                r = records[k]
                print(f"    {k}  peak={r.get('peak')} streak={r.get('empty_streak')} runs={r.get('runs')}")
    else:
        print("  (none -- either skipping is off, or nothing qualified)")

    # --- how much of the skippable set is about to be re-probed anyway ---
    print()
    qualifying = [r for r in records.values()
                  if (r.get("empty_streak") or 0) >= max(1, SKIP_EMPTY_STREAK)]
    if qualifying:
        ages = [a for a in (_age_days(r, now) for r in qualifying) if a is not None]
        if ages:
            due = sum(1 for a in ages if a >= args.recheck_days)
            soon = sum(1 for a in ages if args.recheck_days - 2 <= a < args.recheck_days)
            print(f"Re-probe pressure at threshold {max(1, SKIP_EMPTY_STREAK)}:")
            print(f"  already past the TTL (will be searched) : {due:,}")
            print(f"  within 2 days of the TTL                : {soon:,}")
            print(f"  median age                              : "
                  f"{sorted(ages)[len(ages) // 2]:.1f} days")

    # --- structural dead weight, for context ---
    never = sum(1 for r in records.values() if (r.get("peak") or 0) == 0)
    twice = sum(1 for r in records.values()
                if (r.get("peak") or 0) == 0 and (r.get("runs") or 0) >= 2)
    print()
    print(f"Context: {never:,} bands ({100 * never / len(records):.1f}%) have never had a listing; "
          f"{twice:,} of those were observed 2+ times.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
