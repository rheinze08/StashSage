"""Plan balanced category splits for parallel scraper runs.

The planner reads the current season categories, active types file, and
per-band scrape history. It writes a small JSON file with category groups and
ready-to-run commands so two developers can repeat the same half scrapes later.

Example:

    python plan_scrape_splits.py
    python main.py split:half_1 --ranges market_adjusted
    python main.py split:half_2 --ranges market_adjusted
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone

try:
    from .config import ANALYSIS_HISTORY_FILE, CATEGORY_PRICE_TOP_ENDS, DATA_DIR, SEASON, TYPES_FILE
except ImportError:
    from config import ANALYSIS_HISTORY_FILE, CATEGORY_PRICE_TOP_ENDS, DATA_DIR, SEASON, TYPES_FILE


DEFAULT_OUTPUT = os.path.join(DATA_DIR, "scrape_splits.json")


def _read_json(path, default=None):
    if not path or not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_json(path, payload):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _types_path():
    if os.path.isabs(TYPES_FILE):
        return TYPES_FILE
    return os.path.join(DATA_DIR, TYPES_FILE)


def _task_key(base_type, currency, min_price, max_price, rarity):
    parts = [
        base_type,
        currency,
        str(min_price),
        "" if max_price is None else str(max_price),
    ]
    if rarity != "rare":
        parts.append(rarity)
    return "|".join(parts)


def _base_type_name(row):
    if isinstance(row, dict):
        return row.get("type") or row.get("text") or row.get("name")
    return str(row)


def _load_slot_types(types_data, skip_terms):
    slot_types = {}
    for parent_slots in types_data.get("entries", {}).values():
        if not isinstance(parent_slots, dict):
            continue
        for slot, rows in parent_slots.items():
            if slot == "item_categories" or not isinstance(rows, list):
                continue
            names = []
            for row in rows:
                name = _base_type_name(row)
                if not name:
                    continue
                if skip_terms and any(term in name.lower() for term in skip_terms):
                    continue
                names.append(name)
            slot_types[slot] = names
    return slot_types


def _history_weight(record, default_guess):
    if record is None:
        return default_guess
    found = record.get("found", 0) or 0
    peak = record.get("peak", found) or 0
    if record.get("capped"):
        return 100.0
    if found == 0:
        return 1.0
    return float(max(found, peak * 0.5))


def _ranges_for_slot(ranges, slot):
    top_ends = CATEGORY_PRICE_TOP_ENDS.get(slot, {})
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


def _category_weights(categories, slot_types, ranges, history, rarity, default_guess):
    rows = []
    for slot in categories:
        bases = slot_types.get(slot, [])
        slot_ranges = _ranges_for_slot(ranges, slot)
        planned = 0
        missing = 0
        capped = 0
        empty = 0
        found_total = 0
        weight = 0.0
        for base_type in bases:
            for currency, bands in slot_ranges.items():
                if not isinstance(bands, list):
                    continue
                for min_price, max_price in bands:
                    planned += 1
                    record = history.get(_task_key(base_type, currency, min_price, max_price, rarity))
                    if record is None:
                        missing += 1
                    else:
                        found = record.get("found", 0) or 0
                        found_total += found
                        if found == 0:
                            empty += 1
                        if record.get("capped"):
                            capped += 1
                    weight += _history_weight(record, default_guess)
        rows.append(
            {
                "slot": slot,
                "bases": len(bases),
                "planned_tasks": planned,
                "weight": round(weight, 2),
                "capped_bands": capped,
                "empty_bands": empty,
                "missing_history": missing,
                "found_total": found_total,
            }
        )
    return rows


def _best_two_way_split(rows):
    total = sum(row["weight"] for row in rows)
    best = None
    for mask in range(1 << len(rows)):
        group = [rows[index] for index in range(len(rows)) if mask >> index & 1]
        weight = sum(row["weight"] for row in group)
        diff = abs(total - 2 * weight)
        if best is None or diff < best[0]:
            best = (diff, group)
    group_a = best[1]
    group_b = [row for row in rows if row not in group_a]
    return [group_a, group_b]


def _greedy_split(rows, parts):
    groups = [[] for _ in range(parts)]
    weights = [0.0 for _ in range(parts)]
    for row in sorted(rows, key=lambda item: item["weight"], reverse=True):
        index = min(range(parts), key=lambda i: weights[i])
        groups[index].append(row)
        weights[index] += row["weight"]
    return groups


def build_splits(args):
    types_data = _read_json(_types_path(), {})
    history = (_read_json(args.history, {}) or {}).get("records", {})
    categories = args.categories or SEASON.get("categories", [])
    ranges_name = args.ranges or SEASON.get("range", "default")
    ranges = types_data.get("price_lists", {}).get(ranges_name)
    if ranges is None:
        raise ValueError(f"Unknown range set: {ranges_name}")

    skip_terms = [term.lower() for term in SEASON.get("skip_bases", []) if term]
    slot_types = _load_slot_types(types_data, skip_terms)
    rows = _category_weights(categories, slot_types, ranges, history, args.rarity, args.default_guess)

    if args.parts == 2:
        groups = _best_two_way_split(rows)
    else:
        groups = _greedy_split(rows, args.parts)

    splits = {}
    for index, group in enumerate(groups, start=1):
        name = f"half_{index}" if args.parts == 2 else f"part_{index}"
        cats = [row["slot"] for row in group]
        weight = round(sum(row["weight"] for row in group), 2)
        splits[name] = {
            "categories": cats,
            "weight": weight,
            "planned_tasks": sum(row["planned_tasks"] for row in group),
            "base_types": sum(row["bases"] for row in group),
            "command": f"python main.py split:{name} --ranges {ranges_name}",
        }

    weights = [split["weight"] for split in splits.values()]
    total_weight = round(sum(weights), 2)
    diff = round(max(weights) - min(weights), 2) if weights else 0.0
    diff_pct = round((diff / total_weight) * 100, 4) if total_weight else 0.0
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "types_file": TYPES_FILE,
            "history_file": args.history,
            "range": ranges_name,
            "rarity": args.rarity,
            "default_guess": args.default_guess,
            "parts": args.parts,
        },
        "summary": {
            "total_weight": total_weight,
            "max_min_diff": diff,
            "max_min_diff_pct": diff_pct,
        },
        "splits": splits,
        "categories": sorted(rows, key=lambda row: row["weight"], reverse=True),
    }


def parse_args():
    parser = argparse.ArgumentParser(description="Build saved balanced scrape splits.")
    parser.add_argument("--parts", type=int, default=2, help="Number of parallel splits to plan.")
    parser.add_argument("--ranges", help="Price range set to plan, defaults to season.json range.")
    parser.add_argument("--rarity", default="rare")
    parser.add_argument("--history", default=ANALYSIS_HISTORY_FILE,
                        help="Scrape history used to weight categories "
                             "(SCRAPER_ANALYSIS_HISTORY_FILE). A single-machine history "
                             "only covers that machine's categories, which skews the balance.")
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument("--default-guess", type=float, default=40.0, help="Weight for bands with no history.")
    parser.add_argument("--categories", nargs="*", help="Override categories; defaults to season.json categories.")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.parts < 2:
        raise ValueError("--parts must be at least 2")
    payload = build_splits(args)
    _write_json(args.output, payload)
    print(f"Wrote {args.output}")
    for name, split in payload["splits"].items():
        print(f"{name}: weight={split['weight']} categories={' '.join(split['categories'])}")
        print(f"  {split['command']}")


if __name__ == "__main__":
    main()
