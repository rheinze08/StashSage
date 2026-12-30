"""Measure the first listed item level using only trade2 search totals.

Run from the repository root with the previous catalog saved separately:
    python -m poe2trade.utils.scraper.audit_item_ilvls --previous-types OLD.json --apply

Reuse the progress path to resume. A separate path starts a new observation.
"""

import argparse
import json
import time
from pathlib import Path
from urllib.parse import quote

import requests

from . import config
from .audit_trade_types import SEARCH_URL_TEMPLATE, _build_broad_search_payload, _utc_now
from .core import fetcher
from .core.file_io import replace_with_retry
from .state.journal import atomic_json, load_json


def entries(catalog):
    # Older snapshots omitted item_categories for Waystones and Tablets.
    for parent in catalog["entries"].values():
        for category, items in parent.items():
            if category != "item_categories":
                for item in items:
                    yield category, item


def search_total(name, upper):
    payload = _build_broad_search_payload(name, "any")
    payload["query"]["filters"] = {
        "misc_filters": {"filters": {"ilvl": {"min": 1, "max": upper}}}
    }
    headers = {"Accept": "application/json", **config.HEADERS}
    # The fetcher manages HTTP throttling and outages. Retry only transport
    # failures here, always going back through the same search limiter.
    for attempt in range(config.MAX_RETRIES + 1):
        try:
            response = fetcher.limited_post(config.SEARCH_URL, payload, headers)
            break
        except (requests.ConnectionError, requests.Timeout):
            if attempt == config.MAX_RETRIES:
                raise
            time.sleep(config.BACKOFF_FACTOR ** attempt)
    total = response.get("total")
    if "error" in response or type(total) is not int or total < 0:
        raise ValueError(f"Invalid search total for {name!r} at 1–{upper}: {total!r}")
    return total


def bounds(probes):
    # 101 is the unlisted sentinel. It can only win after a zero at 1–100.
    low, high = 1, 101
    for probe in probes:
        upper, total = probe["max"], probe["total"]
        if (type(upper) is not int or not low <= upper < high
                or type(total) is not int or total < 0):
            raise ValueError(f"Invalid ilvl checkpoint: {probe!r}")
        if total:
            high = upper
        else:
            low = upper + 1
    return low, high


def measure(names, added, progress, path, budget=None):
    probes = progress["probes"]
    sent = 0
    skipped = {
        name for name in names
        if any(term.casefold() in name.casefold() for term in config.SKIP_BASES)
    }

    def priority(name):
        # Finish interrupted ranges first. Check the season's usual skips
        # early because an empty base costs just one full-range count.
        return name not in added, name not in probes, name not in skipped

    for name in sorted(names, key=priority):
        history = probes.get(name, [])
        low, high = bounds(history)
        while low < high:
            if budget is not None and sent >= budget:
                return
            # Many catalog additions have never traded. Rule these out with
            # one count. For established bases, bisect all 101 outcomes.
            sparse = name in added or name in skipped
            upper = 100 if not history and sparse else (low + high) // 2
            total = search_total(name, upper)
            sent += 1
            history.append({"max": upper, "total": total, "at": _utc_now()})
            probes[name] = history
            atomic_json(path, progress)
            low, high = bounds(history)
            print(f"{sent} {name} 1–{upper} total={total} remaining={low}..{high}", flush=True)


def apply_results(catalog, probes):
    counts = {"numeric": 0, "no_listings_yet": 0, "pending": 0}
    for _, item in entries(catalog):
        low, high = bounds(probes.get(item["type"], []))
        if low != high:
            counts["pending"] += 1
            continue
        if high == 101:
            item.update(min_ilvl=None, ilvl_status="no_listings_yet")
            counts["no_listings_yet"] += 1
        else:
            item["min_ilvl"] = high
            item.pop("ilvl_status", None)
            counts["numeric"] += 1
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-types", type=Path, required=True,
                        help="Previous catalog, used only to prioritize additions.")
    parser.add_argument("--progress", type=Path,
                        default=Path(config.AUDIT_DIR) / ".item_ilvl_progress.json")
    parser.add_argument("--max-probes", type=int, help="Use 0 to replay saved counts offline.")
    parser.add_argument("--apply", action="store_true", help="Add completed observations to the active types file.")
    args = parser.parse_args()
    path = Path(config.DATA_DIR) / config.TYPES_FILE
    if args.progress.resolve() in {path.resolve(), args.previous_types.resolve()}:
        parser.error("The checkpoint must be separate from the catalogs.")
    if args.max_probes is not None and args.max_probes < 0:
        parser.error("--max-probes must be nonnegative.")
    original = path.read_bytes()
    catalog = json.loads(original)
    source = catalog["source"]
    league = source["league"]
    if league != config.LEAGUE or config.SEARCH_URL != SEARCH_URL_TEMPLATE.format(league=quote(league, safe="")):
        parser.error("The active league, search URL and catalog must match.")
    names = list(dict.fromkeys(item["type"] for _, item in entries(catalog)))
    added = set(names) - {item["type"] for _, item in entries(load_json(args.previous_types))}
    progress = load_json(args.progress, default={"source": source, "probes": {}})
    if progress["source"] != source:
        parser.error("Checkpoint belongs to a different catalog or league.")
    measure(names, added, progress, args.progress, args.max_probes)
    print(apply_results(catalog, progress["probes"]))
    if args.apply:
        if path.read_bytes() != original:
            parser.error("Types file changed during audit. Replay counts against the new file.")
        updated = json.dumps(catalog, ensure_ascii=False, indent=2).encode()
        if updated != original:
            temp = path.with_suffix(".json.tmp")
            temp.write_bytes(updated)
            replace_with_retry(temp, path)


if __name__ == "__main__":
    main()
