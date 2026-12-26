import argparse
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

try:
    from .config import AUDIT_DIR, BACKOFF_FACTOR, HEADERS, MAX_RETRIES
    from .core.fetcher import limited_get, limited_post
except ImportError:
    try:
        from config import AUDIT_DIR, BACKOFF_FACTOR, HEADERS, MAX_RETRIES
        from core.fetcher import limited_get, limited_post
    except ImportError:
        BACKOFF_FACTOR = 2.0
        AUDIT_DIR = str(Path(__file__).resolve().parent / "output" / "audits" / "unknown")
        HEADERS = {}
        MAX_RETRIES = 6
        limited_get = None
        limited_post = None


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_TYPES_FILE = BASE_DIR / "data" / "short_types.json"
TRADE_ITEMS_URL = "https://www.pathofexile.com/api/trade2/data/items"
TRADE_LEAGUES_URL = "https://www.pathofexile.com/api/trade2/data/leagues"
SEARCH_URL_TEMPLATE = "https://www.pathofexile.com/api/trade2/search/poe2/{league}"


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def _request_json(url, method="GET", payload=None, headers=None, timeout=30):
    request_headers = {
        "Accept": "application/json",
        "User-Agent": os.getenv("POE_USER_AGENT", "poe2trade-type-audit/1.0"),
        **HEADERS,
    }
    if headers:
        request_headers.update(headers)

    if method == "GET" and limited_get is not None:
        response = limited_get(url, request_headers)
        response.raise_for_status()
        return response.json()

    if method == "POST" and limited_post is not None:
        return limited_post(url, payload or {}, request_headers)

    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"

    req = Request(url, data=body, headers=request_headers, method=method)
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_with_retry(url, method="GET", payload=None, retries=MAX_RETRIES, delay=2.0):
    wait = delay
    for attempt in range(1, retries + 1):
        try:
            return _request_json(url, method=method, payload=payload)
        except HTTPError as exc:
            retryable = exc.code in {429, 500, 502, 503, 504}
            if not retryable or attempt == retries:
                raise
            print(f"HTTP {exc.code}; sleeping {wait:.1f}s before retry...", file=sys.stderr)
            time.sleep(wait)
            wait *= BACKOFF_FACTOR
        except URLError:
            if attempt == retries:
                raise
            print(f"Network error; sleeping {wait:.1f}s before retry...", file=sys.stderr)
            time.sleep(wait)
            wait *= BACKOFF_FACTOR
        except Exception as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            retryable = status_code in {429, 500, 502, 503, 504}
            if not retryable or attempt == retries:
                raise
            print(
                f"HTTP {status_code}; sleeping {wait:.1f}s before retry...",
                file=sys.stderr,
            )
            time.sleep(wait)
            wait *= BACKOFF_FACTOR


def _official_trade_types(data=None):
    if data is None:
        data = _fetch_with_retry(TRADE_ITEMS_URL)
    grouped = {}
    all_types = set()
    for group in data.get("result", []):
        group_id = group.get("id")
        entries = []
        for entry in group.get("entries", []):
            item_type = entry.get("type")
            if item_type:
                entries.append(item_type)
                all_types.add(item_type)
        grouped[group_id] = sorted(set(entries))
    return grouped, all_types


def _official_leagues(data=None):
    if data is None:
        data = _fetch_with_retry(TRADE_LEAGUES_URL)
    return [
        row["id"]
        for row in data.get("result", [])
        if row.get("realm") == "poe2" and row.get("id")
    ]


def _pick_default_league(leagues):
    for league in leagues:
        if league not in {"Standard", "Hardcore"} and not league.startswith("HC "):
            return league
    return leagues[0] if leagues else "Standard"


def _local_type_rows(types_data):
    rows = []
    entries = types_data.get("entries", {})
    for parent_name, parent in entries.items():
        for category in parent.get("item_categories", []):
            for entry in parent.get(category, []):
                item_type = entry.get("type")
                if item_type:
                    rows.append(
                        {
                            "parent": parent_name,
                            "category": category,
                            "type": item_type,
                        }
                    )
    return rows


def _build_search_payload(item_type, rarity, status, indexed, identified):
    filters = {
        "type_filters": {"filters": {"rarity": {"option": rarity}}},
        "trade_filters": {"filters": {"indexed": {"option": indexed}}},
    }
    if identified != "any":
        filters["misc_filters"] = {"filters": {"identified": {"option": identified}}}

    return {
        "query": {
            "status": {"option": status},
            "type": item_type,
            "stats": [{"type": "and", "filters": []}],
            "filters": filters,
        },
        "sort": {"price": "asc"},
    }


def _build_broad_search_payload(item_type, status):
    return {
        "query": {
            "status": {"option": status},
            "type": item_type,
            "stats": [{"type": "and", "filters": []}],
        },
        "sort": {"price": "asc"},
    }


def _search_count(league, item_type, rarity, status, indexed, identified):
    url = SEARCH_URL_TEMPLATE.format(league=quote(league, safe=""))
    payload = _build_search_payload(item_type, rarity, status, indexed, identified)
    data = _fetch_with_retry(url, method="POST", payload=payload)
    return len(data.get("result", []))


def _broad_search_count(league, item_type, status):
    url = SEARCH_URL_TEMPLATE.format(league=quote(league, safe=""))
    payload = _build_broad_search_payload(item_type, status)
    data = _fetch_with_retry(url, method="POST", payload=payload)
    return len(data.get("result", []))


def _summarize(rows, official_types, live_counts):
    by_category = defaultdict(lambda: {"local": 0, "trade_filter": 0, "missing": 0})
    missing = []
    present = []
    live_zero = []
    live_errors = []
    live_nonzero = []
    seen = set()

    for row in rows:
        key = (row["category"], row["type"])
        if key in seen:
            continue
        seen.add(key)

        category = row["category"]
        item_type = row["type"]
        by_category[category]["local"] += 1

        if item_type in official_types:
            by_category[category]["trade_filter"] += 1
            present.append(row)
        else:
            by_category[category]["missing"] += 1
            missing.append(row)

        if live_counts is not None and item_type in live_counts:
            count = live_counts[item_type]
            if isinstance(count, int) and count > 0:
                live_nonzero.append({**row, "count": count})
            elif isinstance(count, int):
                live_zero.append({**row, "count": 0})
            else:
                live_errors.append({**row, "error": str(count)})

    return {
        "by_category": dict(sorted(by_category.items())),
        "present_on_trade_filter": sorted(present, key=lambda r: (r["category"], r["type"])),
        "missing_from_trade_filter": sorted(missing, key=lambda r: (r["category"], r["type"])),
        "live_nonzero": sorted(live_nonzero, key=lambda r: (r["category"], r["type"])),
        "live_zero": sorted(live_zero, key=lambda r: (r["category"], r["type"])),
        "live_errors": sorted(live_errors, key=lambda r: (r["category"], r["type"])),
    }


def _category_sample_rows(rows, official_types, sample_size, categories=None):
    by_category = defaultdict(list)
    requested = set(categories or [])
    seen = set()

    for row in rows:
        if requested and row["category"] not in requested:
            continue
        item_type = row["type"]
        if item_type not in official_types:
            continue
        key = (row["category"], item_type)
        if key in seen:
            continue
        seen.add(key)
        by_category[row["category"]].append(row)

    samples = {}
    for category, category_rows in sorted(by_category.items()):
        if len(category_rows) <= sample_size:
            samples[category] = category_rows
            continue
        first = category_rows[: sample_size // 2]
        last = category_rows[-(sample_size - len(first)) :]
        samples[category] = first + last
    return samples


def _probe_category_viability(rows, official_types, args):
    samples = _category_sample_rows(
        rows,
        official_types,
        args.category_sample_size,
        categories=args.categories,
    )
    report = {}
    total = sum(len(sample_rows) for sample_rows in samples.values())
    done = 0

    for category, sample_rows in samples.items():
        checks = []
        positive = 0
        zero = 0
        errors = 0
        for row in sample_rows:
            item_type = row["type"]
            try:
                count = _broad_search_count(args.league, item_type, args.category_status)
                if count > 0:
                    positive += 1
                else:
                    zero += 1
                checks.append({"type": item_type, "count": count})
            except Exception as exc:
                errors += 1
                checks.append({"type": item_type, "error": str(exc)})
            done += 1
            if args.verbose or done % 10 == 0 or done == total:
                print(
                    f"category probe {done}/{total}: {category} / {item_type}",
                    file=sys.stderr,
                )
            time.sleep(args.delay)

        report[category] = {
            "active": positive >= args.category_min_positive,
            "sampled": len(sample_rows),
            "positive": positive,
            "zero": zero,
            "errors": errors,
            "checks": checks,
        }
    return report


def _progress_key(row):
    return f"{row['parent']}|{row['category']}|{row['type']}"


def _load_type_probe_progress(path):
    if not path or not Path(path).exists():
        return {}
    data = _read_json(Path(path))
    if not isinstance(data, dict):
        return {}
    return data


def _save_type_probe_progress(path, progress):
    if path:
        _write_json(Path(path), progress)


def _probe_broad_type_counts(rows, official_types, args):
    progress = _load_type_probe_progress(args.type_probe_progress)
    counts = {}
    unique_rows = []
    seen = set()
    categories = set(args.categories or [])

    for row in rows:
        if categories and row["category"] not in categories:
            continue
        item_type = row["type"]
        if item_type not in official_types:
            continue
        key = _progress_key(row)
        if key in seen:
            continue
        seen.add(key)
        unique_rows.append(row)

    total = len(unique_rows)
    for idx, row in enumerate(unique_rows, start=1):
        key = _progress_key(row)
        item_type = row["type"]

        if key in progress:
            counts[item_type] = progress[key].get("count", progress[key])
            if args.verbose:
                print(f"broad type probe {idx}/{total}: cached {item_type}", file=sys.stderr)
            continue

        try:
            count = _broad_search_count(args.league, item_type, args.type_probe_status)
            result = {
                "parent": row["parent"],
                "category": row["category"],
                "type": item_type,
                "count": count,
            }
            counts[item_type] = count
        except Exception as exc:
            result = {
                "parent": row["parent"],
                "category": row["category"],
                "type": item_type,
                "error": str(exc),
            }
            counts[item_type] = {"error": str(exc)}

        progress[key] = result
        if idx % args.type_probe_save_every == 0 or idx == total:
            _save_type_probe_progress(args.type_probe_progress, progress)
        if args.verbose or idx % 25 == 0 or idx == total:
            print(f"broad type probe {idx}/{total}: {item_type}", file=sys.stderr)
        time.sleep(args.delay)

    _save_type_probe_progress(args.type_probe_progress, progress)
    return counts


def _probe_live_counts(rows, official_types, args):
    counts = {}
    unique_rows = []
    seen = set()
    categories = set(args.categories or [])

    for row in rows:
        if categories and row["category"] not in categories:
            continue
        item_type = row["type"]
        if item_type not in official_types or item_type in seen:
            continue
        seen.add(item_type)
        unique_rows.append(row)

    total = len(unique_rows)
    for idx, row in enumerate(unique_rows, start=1):
        item_type = row["type"]
        try:
            counts[item_type] = _search_count(
                args.league,
                item_type,
                args.rarity,
                args.status,
                args.indexed,
                args.identified,
            )
        except Exception as exc:
            counts[item_type] = {"error": str(exc)}
        if args.verbose or idx % 25 == 0 or idx == total:
            print(f"probed {idx}/{total}: {item_type}", file=sys.stderr)
        time.sleep(args.delay)

    return counts


def _recommended_types(rows, official_types, live_counts, category_probe=None):
    by_parent = defaultdict(lambda: defaultdict(list))
    seen = set()
    for row in rows:
        item_type = row["type"]
        if item_type not in official_types:
            continue
        if category_probe is not None:
            category_result = category_probe.get(row["category"])
            if category_result and not category_result.get("active"):
                continue
        if live_counts is not None:
            count = live_counts.get(item_type)
            if not isinstance(count, int) or count <= 0:
                continue
        key = (row["parent"], row["category"], item_type)
        if key in seen:
            continue
        seen.add(key)
        by_parent[row["parent"]][row["category"]].append({"type": item_type})

    return {
        parent: {
            "item_categories": sorted(categories),
            **{
                category: sorted(items, key=lambda item: item["type"])
                for category, items in categories.items()
            },
        }
        for parent, categories in sorted(by_parent.items())
    }


def _recommended_types_file(types_data, recommended_entries):
    used_categories = {
        category
        for parent in recommended_entries.values()
        for category in parent.get("item_categories", [])
    }
    return {
        "price_lists": types_data.get("price_lists", {}),
        "dirs": {
            category: output_dir
            for category, output_dir in types_data.get("dirs", {}).items()
            if category in used_categories
        },
        "entries": recommended_entries,
    }


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "Audit local PoE2 scraper item types against the official trade site. "
            "Use this at each league start before deciding what to scrape."
        )
    )
    parser.add_argument("--types-file", default=str(DEFAULT_TYPES_FILE))
    parser.add_argument("--output", default=str(Path(AUDIT_DIR) / "type_audit.json"))
    parser.add_argument("--recommended-output", help="Write a scraper-ready types JSON from recommended entries.")
    parser.add_argument("--trade-items-file", help="Use a saved api/trade2/data/items JSON response.")
    parser.add_argument("--leagues-file", help="Use a saved api/trade2/data/leagues JSON response.")
    parser.add_argument("--save-raw-dir", help="Save raw official trade data responses for reuse.")
    parser.add_argument("--league", help="PoE2 league to probe. Defaults to current softcore league.")
    parser.add_argument("--probe-live", action="store_true", help="Search the league for recent rare listings.")
    parser.add_argument(
        "--probe-categories",
        action="store_true",
        help="Broad-search several bases per category and mark empty categories inactive.",
    )
    parser.add_argument(
        "--probe-types-broad",
        action="store_true",
        help="Broad-search every local base type and exclude zero-result types.",
    )
    parser.add_argument("--categories", nargs="*", help="Limit live probing to local categories, e.g. rings boots.")
    parser.add_argument("--delay", type=float, default=1.5, help="Delay between live search requests.")
    parser.add_argument("--category-sample-size", type=int, default=5)
    parser.add_argument("--category-min-positive", type=int, default=1)
    parser.add_argument("--category-status", default="any")
    parser.add_argument("--type-probe-status", default="any")
    parser.add_argument(
        "--type-probe-progress",
        default=str(Path(AUDIT_DIR) / ".type_probe_progress.json"),
    )
    parser.add_argument("--type-probe-save-every", type=int, default=10)
    parser.add_argument("--rarity", default="rare")
    parser.add_argument("--status", default="securable")
    parser.add_argument("--indexed", default="2weeks")
    parser.add_argument("--identified", default="true", choices=["true", "false", "any"])
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    types_file = Path(args.types_file)
    types_data = _read_json(types_file)
    local_rows = _local_type_rows(types_data)

    trade_items_data = _read_json(Path(args.trade_items_file)) if args.trade_items_file else None
    leagues_data = _read_json(Path(args.leagues_file)) if args.leagues_file else None

    if trade_items_data is None:
        trade_items_data = _fetch_with_retry(TRADE_ITEMS_URL)
    if leagues_data is None:
        leagues_data = _fetch_with_retry(TRADE_LEAGUES_URL)
    if args.save_raw_dir:
        raw_dir = Path(args.save_raw_dir)
        _write_json(raw_dir / "trade_items.json", trade_items_data)
        _write_json(raw_dir / "trade_leagues.json", leagues_data)

    official_grouped, official_types = _official_trade_types(trade_items_data)
    leagues = _official_leagues(leagues_data)
    if not args.league:
        args.league = _pick_default_league(leagues)

    live_counts = None
    if args.probe_live:
        live_counts = _probe_live_counts(local_rows, official_types, args)
    broad_type_counts = None
    if args.probe_types_broad:
        broad_type_counts = _probe_broad_type_counts(local_rows, official_types, args)
    category_probe = None
    if args.probe_categories:
        category_probe = _probe_category_viability(local_rows, official_types, args)

    counts_for_recommendations = live_counts
    if broad_type_counts is not None:
        counts_for_recommendations = broad_type_counts

    summary = _summarize(local_rows, official_types, counts_for_recommendations)
    recommended_entries = _recommended_types(
        local_rows,
        official_types,
        counts_for_recommendations,
        category_probe=category_probe,
    )
    report = {
        "generated_at": _utc_now(),
        "types_file": str(types_file),
        "league": args.league,
        "available_poe2_leagues": leagues,
        "official_trade_group_counts": {
            key: len(value) for key, value in sorted(official_grouped.items())
        },
        "live_probe": {
            "enabled": args.probe_live,
            "rarity": args.rarity,
            "status": args.status,
            "indexed": args.indexed,
            "identified": args.identified,
            "delay_seconds": args.delay,
        },
        "category_probe": {
            "enabled": args.probe_categories,
            "status": args.category_status,
            "sample_size": args.category_sample_size,
            "min_positive": args.category_min_positive,
            "results": category_probe or {},
        },
        "broad_type_probe": {
            "enabled": args.probe_types_broad,
            "status": args.type_probe_status,
            "progress_file": args.type_probe_progress,
        },
        "summary": summary,
        "recommended_entries": recommended_entries,
    }

    _write_json(Path(args.output), report)
    if args.recommended_output:
        _write_json(
            Path(args.recommended_output),
            _recommended_types_file(types_data, recommended_entries),
        )
    print(f"Wrote {args.output}")
    if args.recommended_output:
        print(f"Wrote {args.recommended_output}")
    print(f"League: {args.league}")
    print(f"Missing from official trade filter: {len(summary['missing_from_trade_filter'])}")
    if live_counts is not None:
        errors = sum(1 for value in live_counts.values() if not isinstance(value, int))
        print(f"Live nonzero: {len(summary['live_nonzero'])}")
        print(f"Live zero: {len(summary['live_zero'])}")
        print(f"Live errors: {errors}")
    if category_probe is not None:
        inactive = [
            category
            for category, result in category_probe.items()
            if not result.get("active")
        ]
        print(f"Category probe inactive: {len(inactive)}")
        if inactive:
            print("Inactive categories: " + ", ".join(sorted(inactive)))


if __name__ == "__main__":
    main()
