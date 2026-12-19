"""Report base types that have never returned a listing, to curate skip_bases.

Reads the scrape history (per-band found/peak/runs) and rolls it up per base
type. A base is "dead" when no band of it has ever had a listing (peak == 0)
across at least --min-runs observed runs (one empty run is weak evidence; a
whole tier empty over two-plus runs is structural). It then suggests skip_bases
terms: leading words of the base name where EVERY base carrying that word is
dead — the safe substrings to drop a whole tier in one entry (e.g. "Runemastered").

Run this each league after a couple of full runs, before trusting a skip term::

    python audit_dead_bases.py                 # default min-runs=2
    python audit_dead_bases.py --min-runs 3    # stricter evidence
    python audit_dead_bases.py --list          # also print every dead base
"""

import argparse
import collections
import json

try:
    from .config import ANALYSIS_HISTORY_FILE
except ImportError:
    from config import ANALYSIS_HISTORY_FILE


def _key_base(key):
    return key.split("|", 1)[0]


def rollup(records):
    """Aggregate per-band history into per-base-type stats."""
    by_base = collections.defaultdict(lambda: {"bands": 0, "peak": 0, "found": 0, "runs": 0})
    for key, record in records.items():
        base = by_base[_key_base(key)]
        base["bands"] += 1
        base["peak"] = max(base["peak"], record.get("peak", 0))
        base["found"] += record.get("found", 0)
        base["runs"] = max(base["runs"], record.get("runs", 0))
    return by_base


def suggest_terms(by_base, min_runs, min_bases):
    """Leading words where every base with that word is dead (peak 0, enough
    runs) and at least `min_bases` such bases exist — safe skip_bases terms."""
    by_word_total = collections.Counter()
    by_word_dead = collections.Counter()
    for base, stat in by_base.items():
        word = base.split()[0] if base.split() else base
        by_word_total[word] += 1
        if stat["peak"] == 0 and stat["runs"] >= min_runs:
            by_word_dead[word] += 1
    suggestions = []
    for word, dead in by_word_dead.items():
        if dead == by_word_total[word] and dead >= min_bases:
            suggestions.append((word, dead))
    return sorted(suggestions, key=lambda x: -x[1])


def main():
    ap = argparse.ArgumentParser(description="Find always-empty base types (skip_bases candidates).")
    ap.add_argument("--history", default=ANALYSIS_HISTORY_FILE,
                    help="Path to .scrape_history.json (SCRAPER_ANALYSIS_HISTORY_FILE)")
    ap.add_argument("--min-runs", type=int, default=2, help="Minimum observed runs to trust a base as dead.")
    ap.add_argument("--min-bases", type=int, default=5, help="Minimum dead bases before suggesting a term.")
    ap.add_argument("--list", action="store_true", help="Print every dead base type, not just the summary.")
    args = ap.parse_args()

    with open(args.history, "r", encoding="utf-8") as f:
        records = json.load(f).get("records", {})

    by_base = rollup(records)
    dead = {b: s for b, s in by_base.items() if s["peak"] == 0 and s["runs"] >= args.min_runs}
    weak = {b: s for b, s in by_base.items() if s["peak"] == 0 and s["runs"] < args.min_runs}
    dead_bands = sum(s["bands"] for s in dead.values())
    all_bands = sum(s["bands"] for s in by_base.values()) or 1

    # A live scrape's history records each band once (resume never re-searches a
    # completed band), so every record stays runs == 1 and nothing can clear
    # --min-runs. Without this the report is a confident, empty, wrong answer.
    observed_runs = max((s["runs"] for s in by_base.values()), default=0)
    if by_base and observed_runs < args.min_runs:
        print(f"WARNING: {args.history}")
        print(f"  has at most {observed_runs} observed run(s) per band, but --min-runs is "
              f"{args.min_runs}, so NO base can qualify as dead.")
        print("  This is what a single-pass scrape history looks like. Point --history (or")
        print("  SCRAPER_ANALYSIS_HISTORY_FILE) at a merged history covering repeated runs,")
        print(f"  or lower --min-runs to {observed_runs} to accept weaker evidence.")
        print()

    print(f"History: {len(by_base)} base types, {all_bands} bands (>= {args.min_runs} runs to qualify)")
    print(f"Dead bases (never a listing): {len(dead)}  |  {dead_bands} bands "
          f"({100 * dead_bands / all_bands:.0f}% of all bands)")
    print(f"Empty-but-under-min-runs (not yet trusted): {len(weak)} bases")
    print()

    suggestions = suggest_terms(by_base, args.min_runs, args.min_bases)
    if suggestions:
        print("Suggested skip_bases terms (every base with this word is dead):")
        for word, dead_count in suggestions:
            print(f'  "{word}"  -> {dead_count} dead bases')
        print()
        print("  season.json snippet:")
        print('  "skip_bases": [' + ", ".join(f'"{w}"' for w, _ in suggestions) + "]")
    else:
        print("No whole-word tiers are uniformly dead at these thresholds.")

    if args.list:
        print()
        print("All dead base types (by wasted bands):")
        for base, stat in sorted(dead.items(), key=lambda x: -x[1]["bands"]):
            print(f'  {stat["bands"]:3} bands (runs~{stat["runs"]})  {base}')


if __name__ == "__main__":
    main()
