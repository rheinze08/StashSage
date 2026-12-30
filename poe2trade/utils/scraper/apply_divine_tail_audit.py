"""Review a divine-tail audit and apply it to exactly one season's price limits.

Reviewed apply: by default this only prints the season's current divine limits
next to what its audit recommends and writes nothing. ``--write`` applies them
to ``data/seasons/<id>/price_top_ends.json`` after saving the previous file to
``data/seasons/<id>/history/``. No other season and not the shared
``data/season.json`` is ever written.

    python apply_divine_tail_audit.py --season conquerors-of-wraeclast
    python apply_divine_tail_audit.py --season conquerors-of-wraeclast --write

It refuses (exit 2) when the report is for another league, its audit did not
finish, the report misses any of the season's categories, or the report is
older than the limits already applied -- unless ``--allow-older`` is passed.

Mapping: the audit only probes above ``AUDIT_FLOOR`` divine. ``"open"`` stays
open, a number becomes that ceiling, and "no band above the floor reached the
listing threshold" becomes the floor, which keeps the grid up to 500 divine.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SEASONS_DIR = os.path.join(BASE_DIR, "data", "seasons")
DEFAULT_SEASON_FILE = os.path.join(BASE_DIR, "data", "season.json")
AUDITS_DIR = os.path.join(BASE_DIR, "output", "audits")
PRICE_FILE_NAME = "price_top_ends.json"
AUDIT_FLOOR = 500


class RefusedApply(RuntimeError):
    """The report cannot be trusted for this season."""


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json(path):
    with open(path, "r", encoding="utf-8") as stream:
        return json.load(stream)


def _write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def season_folder(season_id, seasons_dir=SEASONS_DIR):
    value = str(season_id or "").strip().lower()
    if not value or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-" for char in value):
        raise RefusedApply(f"invalid season id: {season_id!r}")
    folder = os.path.join(seasons_dir, value)
    if not os.path.isfile(os.path.join(folder, "season.json")):
        raise RefusedApply(f"{folder} has no season.json; this season has no folder yet")
    return value, folder


def current_limits(folder, baseline_file=DEFAULT_SEASON_FILE):
    """The season's applied limits, falling back to the shared baseline."""
    baseline = _read_json(baseline_file) if os.path.exists(baseline_file) else {}
    limits = {category: dict(ends) for category, ends in (baseline.get("category_price_top_ends") or {}).items()}
    price_file = os.path.join(folder, PRICE_FILE_NAME)
    applied = _read_json(price_file) if os.path.exists(price_file) else None
    for category, ends in ((applied or {}).get("category_price_top_ends") or {}).items():
        limits[category] = {**limits.get(category, {}), **ends}
    return limits, applied


def recommended_divine(report):
    recommended = {}
    for row in (report.get("summary") or {}).get("categories") or []:
        cap = row.get("recommended_cap")
        if cap == "open":
            value = "open"
        elif cap is None:
            value = AUDIT_FLOOR
        else:
            value = int(cap)
        recommended[row["slot"]] = value
    return recommended


def check_report(report, manifest, season, applied, allow_older=False):
    problems = []
    if str(report.get("league") or "") != str(season.get("league") or ""):
        problems.append(f"report is for {report.get('league')!r}, season is {season.get('league')!r}")
    if manifest is None or manifest.get("status") != "complete":
        problems.append(f"audit manifest status is {(manifest or {}).get('status')!r}, not 'complete'")
    reported = {row.get("slot") for row in (report.get("summary") or {}).get("categories") or []}
    missing = sorted(set(season.get("categories") or []) - reported)
    if missing:
        problems.append(f"report has no results for {', '.join(missing)}")
    previous = ((applied or {}).get("source") or {}).get("audit_generated_at")
    if previous and not allow_older and str(report.get("generated_at") or "") <= str(previous):
        problems.append(f"report ({report.get('generated_at')}) is not newer than the applied limits ({previous})")
    if problems:
        raise RefusedApply("; ".join(problems))


def plan(season_id, report_path=None, seasons_dir=SEASONS_DIR, baseline_file=DEFAULT_SEASON_FILE,
         audits_dir=AUDITS_DIR, allow_older=False):
    season_id, folder = season_folder(season_id, seasons_dir)
    report_path = report_path or os.path.join(audits_dir, season_id, "divine_tail_audit.json")
    if not os.path.exists(report_path):
        raise RefusedApply(f"no audit report at {report_path}")
    report = _read_json(report_path)
    manifest_path = os.path.join(os.path.dirname(report_path), "divine_tail_audit_manifest.json")
    manifest = _read_json(manifest_path) if os.path.exists(manifest_path) else None
    baseline = _read_json(baseline_file) if os.path.exists(baseline_file) else {}
    season = {**baseline, **_read_json(os.path.join(folder, "season.json"))}
    limits, applied = current_limits(folder, baseline_file)
    check_report(report, manifest, season, applied, allow_older)

    recommended = recommended_divine(report)
    new_limits = {category: dict(ends) for category, ends in limits.items()}
    rows = []
    for category in sorted(set(limits) | set(recommended)):
        before = (limits.get(category) or {}).get("divine")
        after = recommended.get(category, before)
        if category in recommended:
            new_limits[category] = {**new_limits.get(category, {}), "divine": after}
        rows.append((category, before, after))
    return {
        "season_id": season_id, "folder": folder, "report_path": report_path, "report": report,
        "rows": rows, "limits": new_limits,
    }


def write(result, now=None):
    now = now or _now_iso()
    folder = result["folder"]
    price_file = os.path.join(folder, PRICE_FILE_NAME)
    backup = None
    if os.path.exists(price_file):
        stamp = now.replace("-", "").replace(":", "").replace("+0000", "Z").replace("+00:00", "Z")
        backup = os.path.join(folder, "history", f"price_top_ends-{stamp}.json")
        os.makedirs(os.path.dirname(backup), exist_ok=True)
        shutil.copy2(price_file, backup)
    report = result["report"]
    season = _read_json(os.path.join(folder, "season.json"))
    _write_json(price_file, {
        "season": result["season_id"],
        "league": season.get("league"),
        "updated_at": now,
        "source": {
            "kind": "divine_tail_audit",
            "audit": os.path.relpath(result["report_path"], BASE_DIR).replace(os.sep, "/"),
            "audit_generated_at": report.get("generated_at"),
            "mode": report.get("mode"),
            "min_total": report.get("min_total_for_recommendation"),
            "floor_for_no_active_tail": AUDIT_FLOOR,
        },
        "category_price_top_ends": result["limits"],
    })
    return price_file, backup


def _format(value):
    return "-" if value is None else str(value)


def main(argv=None, seasons_dir=SEASONS_DIR, baseline_file=DEFAULT_SEASON_FILE, audits_dir=AUDITS_DIR):
    parser = argparse.ArgumentParser(description="Review/apply a divine-tail audit to one season.")
    parser.add_argument("--season", required=True, help="Season id, e.g. conquerors-of-wraeclast")
    parser.add_argument("--report", help="Audit report (default: output/audits/<season>/divine_tail_audit.json)")
    parser.add_argument("--write", action="store_true", help="Apply the recommended limits to this season.")
    parser.add_argument("--allow-older", action="store_true", help="Apply even if the report is not newer.")
    args = parser.parse_args(argv)
    try:
        result = plan(args.season, args.report, seasons_dir, baseline_file, audits_dir, args.allow_older)
    except RefusedApply as exc:
        print(f"REFUSED: {exc}")
        return 2
    changed = [row for row in result["rows"] if row[1] != row[2]]
    print(f"Season {result['season_id']} <- {result['report_path']}")
    print(f"{'category':16} {'current':>8} {'audit':>8}")
    for category, before, after in result["rows"]:
        marker = "  *" if before != after else ""
        print(f"{category:16} {_format(before):>8} {_format(after):>8}{marker}")
    print(f"{len(changed)} of {len(result['rows'])} categories change.")
    if not args.write:
        print("Review only: nothing written. Re-run with --write to apply to this season only.")
        return 0
    price_file, backup = write(result)
    print(f"Wrote {price_file}" + (f" (previous saved to {backup})" if backup else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
