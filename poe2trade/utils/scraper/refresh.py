"""Economy refresh CLI — rebuild rate-driven artifacts from live poe2scout rates.

Run at season start and on economy refreshes (e.g. 0.5), when hardcoded band
numbers and conversion factors go stale. Writes two things (unless --dry-run):

  1. poe2trade/data/rates.json  — divine_exalt / chaos_exalt for the model's
     price->exalt conversion. poe2trade/__init__.py loads this at import and
     falls back to its static constants when the file is absent.

  2. price_lists["economy"] in the scraper types file — the band set to scrape,
     built on a fixed native-unit grid with a rate-selected active window
     (history-safe: edges never move, only the window slides). Scrape it with
     `python main.py <cats> --ranges economy`.

    python refresh.py --dry-run     # preview rates + conversion + bands, write nothing
    python refresh.py               # write rates.json and the economy price_list

The conversion factors change model outputs, so a refresh should be followed by
a retrain (do it at the season/economy boundary, not mid-league).
"""

import argparse
import json
import os
from datetime import datetime, timezone

try:
    from .config import LEAGUE, DATA_DIR, TYPES_FILE, RATES_CACHE_FILE
    from .core.rates import band_window, generate_bands, get_rates
except ImportError:
    from config import LEAGUE, DATA_DIR, TYPES_FILE, RATES_CACHE_FILE
    from core.rates import band_window, generate_bands, get_rates

_SCRAPER_DIR = os.path.dirname(os.path.abspath(__file__))
POE2TRADE_ROOT = os.path.abspath(os.path.join(_SCRAPER_DIR, "..", ".."))
RATES_JSON = os.path.join(POE2TRADE_ROOT, "data", "rates.json")
RATES_CACHE = RATES_CACHE_FILE


def _types_path():
    path = TYPES_FILE
    if not os.path.isabs(path):
        path = os.path.join(DATA_DIR, path)
    return path


def _write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, path)


def _print_plan(rates, bands):
    print(f"League: {rates['league']}   (rates source: {rates['source']})")
    print(f"Rates (exalted-equiv):  1 chaos = {rates['chaos']:.2f}   1 divine = {rates['divine']:.2f}")
    print()
    print("Conversion factors -> poe2trade/data/rates.json:")
    print(f"  divine_exalt = {rates['divine']:.2f}   chaos_exalt = {rates['chaos']:.2f}")
    print()
    print("Planned economy bands (fixed grid, rate-selected window):")
    total = 0
    for cur in ("exalted", "chaos", "divine"):
        b = bands.get(cur, [])
        total += len(b)
        lo, hi = band_window(rates, cur)
        span = f"{b[0][0] * rates[cur]:.0f}-{b[-1][1] * rates[cur]:.0f} ex" if b else "-"
        print(f"  {cur:8s} window [{lo},{hi}] units -> {len(b):>2} bands  ({span})")
        print(f"           {b}")
    print(f"  TOTAL: {total} bands/base")


def main():
    parser = argparse.ArgumentParser(description="Refresh economy-driven rates and bands from poe2scout.")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan without writing any file.")
    parser.add_argument("--league", default=LEAGUE, help=f"League to fetch rates for (default: {LEAGUE!r}).")
    args = parser.parse_args()

    rates = get_rates(args.league, cache_path=RATES_CACHE)
    if rates["source"] == "fallback" and not args.dry_run:
        raise SystemExit(f"No current rate snapshot for {args.league}. Economy refresh withheld.")
    bands = generate_bands(rates)
    _print_plan(rates, bands)
    print()

    if rates["source"] == "fallback":
        print("Preview uses fallback rates because neither provider nor the league cache has usable rates.")
        print()

    if args.dry_run:
        print("--dry-run: no files written.")
        return

    # 1) conversion factors for the model
    _write_json(RATES_JSON, {
        "divine_exalt": round(rates["divine"], 4),
        "chaos_exalt": round(rates["chaos"], 4),
        "league": rates["league"],
        "source": rates["source"],
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
    })
    print(f"Wrote {RATES_JSON}")

    # 2) economy price_list in the types file
    types_path = _types_path()
    with open(types_path, "r", encoding="utf-8") as f:
        types_data = json.load(f)
    price_lists = types_data.setdefault("price_lists", {})
    price_lists["economy"] = bands
    price_lists["economy_meta"] = {
        "league": rates["league"],
        "rates": {"chaos_exalt": round(rates["chaos"], 4), "divine_exalt": round(rates["divine"], 4)},
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_json(types_path, types_data)
    print(f"Updated price_lists['economy'] in {types_path}")
    print("\nScrape it with:  python main.py <categories> --ranges economy")
    print("Reminder: conversion factors changed — retrain the model to pick them up.")


if __name__ == "__main__":
    main()
