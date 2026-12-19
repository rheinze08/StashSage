"""Seed .scrape_history.json density from already-scraped output prices.

A cold economy-band run has no matching per-band history, so the planner merges
dense low bands that then truncate at the 100-cap and re-search solo (salvage
churn) — wasting requests and risking a soft ban. This tool bootstraps the
density up front: it buckets every listing already in output/** into the current
economy bands and writes the resulting per-band found counts into the history,
so the very first economy run branches correctly (dense->solo, sparse->merge,
empty->skip).

Additive and standalone. It ONLY fills band keys that have no real history yet
(runs>0) unless --force, so it never clobbers a fresher live observation. Run it
before a fresh economy scrape:

    python seed_history.py --dry-run     # report what it would seed, write nothing
    python seed_history.py               # seed the history
"""

import argparse
import collections
import glob
import json
import os

try:
    from .config import HISTORY_FILE, LEAGUE, OUTPUT_DIR, RATES_CACHE_FILE
    from .core.planner import ScrapeHistory
    from .core.rates import generate_bands, get_rates
except ImportError:
    from config import HISTORY_FILE, LEAGUE, OUTPUT_DIR, RATES_CACHE_FILE
    from core.planner import ScrapeHistory
    from core.rates import generate_bands, get_rates

RESULT_CAP = 100


def _band_for(amount, bands):
    """First band whose upper edge covers `amount` (fractional/between-band prices
    round up to the next band). None when above the top band."""
    for lo, hi in bands:
        if amount <= hi:
            return (lo, hi)
    return None


def count_from_output(output_dir, econ_bands):
    """{(base, currency, lo, hi): listing_count} bucketed into the economy bands."""
    counts = collections.Counter()
    bases = set()
    files = glob.glob(os.path.join(output_dir, "**", "*.json"), recursive=True)
    for f in files:
        if os.path.basename(f).startswith("."):
            continue
        try:
            with open(f, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        items = data if isinstance(data, list) else next(
            (v for v in data.values() if isinstance(v, list)), [])
        base = os.path.splitext(os.path.basename(f))[0].replace("_", " ")
        for it in items:
            listing = it.get("listing") if isinstance(it, dict) else None
            price = listing.get("price") if isinstance(listing, dict) else None
            if not isinstance(price, dict):
                continue
            cur, amt = price.get("currency"), price.get("amount")
            if cur not in econ_bands or not isinstance(amt, (int, float)):
                continue
            band = _band_for(amt, econ_bands[cur])
            if band is None:
                continue
            counts[(base, cur, band[0], band[1])] += 1
            bases.add(base)
    return counts, bases


def main():
    ap = argparse.ArgumentParser(description="Seed scrape history density from scraped output prices.")
    ap.add_argument("--output-dir", default=OUTPUT_DIR)
    ap.add_argument("--dry-run", action="store_true", help="Report only; write nothing.")
    ap.add_argument("--force", action="store_true", help="Overwrite existing history keys too.")
    args = ap.parse_args()

    rates = get_rates(LEAGUE, cache_path=RATES_CACHE_FILE)
    econ = generate_bands(rates)
    print(f"Economy bands for {rates['league']} (source {rates['source']}): "
          f"{sum(len(v) for v in econ.values())} bands/base")

    counts, bases = count_from_output(args.output_dir, econ)
    print(f"Scanned output: {len(bases)} base types, {len(counts)} populated band-keys")

    hist = ScrapeHistory(HISTORY_FILE)
    seeded = skipped = 0
    dist = collections.Counter()
    for (base, cur, lo, hi), cnt in counts.items():
        key = f"{base}|{cur}|{lo}|{hi}"
        existing = hist.get(key)
        if existing and existing.get("runs", 0) > 0 and not args.force:
            skipped += 1
            continue
        if not args.dry_run:
            hist.update(key, cnt, capped=cnt >= RESULT_CAP)
        seeded += 1
        dist["dense (>=100)" if cnt >= RESULT_CAP else ("empty (0)" if cnt == 0 else "sparse")] += 1

    print(f"Would seed: {seeded}  (skipped, already have live history: {skipped})")
    print(f"  seeded band mix: {dict(dist)}")
    if args.dry_run:
        print("(dry-run: history not written)")
    else:
        hist.save(force=True)
        print(f"Seeded history written: {HISTORY_FILE}")


if __name__ == "__main__":
    main()
