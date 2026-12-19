import argparse
import os
import threading
import queue
import time
import requests
import json
from functools import lru_cache
from pathlib import Path
from ratelimit import limits, sleep_and_retry
from typing import Tuple

# --- Global config and state ---
# ``short_types.json`` ships beside this module. Resolve it relative to the
# file (not the process CWD) and load it lazily so importing this module never
# depends on where the interpreter was started or touches the filesystem.
_SHORT_TYPES_PATH = Path(__file__).resolve().parent / "short_types.json"


@lru_cache(maxsize=1)
def _load_short_types() -> dict:
    # ``utf-8-sig`` tolerates the byte-order mark the file ships with (plain
    # ``utf-8`` raises "Unexpected UTF-8 BOM" on it).
    with _SHORT_TYPES_PATH.open("r", encoding="utf-8-sig") as fh:
        return json.load(fh)


search_url = "https://www.pathofexile.com/api/trade2/search/poe2/Dawn%20of%20the%20Hunt"
fetch_base_url = "https://www.pathofexile.com/api/trade2/fetch/"
headers = {
    "Content-Type": "application/json",
    "User-Agent": "poe2trade-app/1.0 by NocKtuRn4L#3721"
}

errors = 0
total_sleeps = 1
critical_errors = 0
stop_flag = False
total_items = 0
total_categories = 0
start_time = 0
total_posts = 0
total_gets = 0

# --- Message queue setup for GET requests ---
get_request_queue = queue.Queue()
fetch_results = {}  # Stores completed fetch responses
GET_REQUEST_DELAY = 0.1  # Stay under 10 requests per second
MAX_RETRIES = 7
BACKOFF_FACTOR = 2

# 8 GET requests per second
@sleep_and_retry
@limits(calls=6, period=1)
def limited_get(url, headers):
    return requests.get(url, headers=headers, timeout=10)

def fetch_worker():
    global total_gets, errors, critical_errors
    while True:
        task = get_request_queue.get()
        if task is None:
            break

        url, ids, query_id, headers, item_type = task
        fetch_url = f"{url}{','.join(ids)}?query={query_id}&realm=poe2"

        retries = 0
        wait_time = 1
        total_gets += 1
        while retries < MAX_RETRIES:
            try:
                response = limited_get(fetch_url, headers=headers)
                if response.status_code == 429:
                    raise requests.HTTPError("429 Too Many Requests")
                response.raise_for_status()
                fetch_results[(item_type, tuple(ids))] = response.json()
                break
            except Exception as e:
                print(f"\n[Worker] Error fetching {item_type}: {e}")
                errors += 1
                retries += 1
                if retries >= MAX_RETRIES:
                    fetch_results[(item_type, tuple(ids))] = None
                    print(f"[Worker] Max retries reached for {ids}")
                    critical_errors += 1
                else:
                    print(f"[Worker] Retrying in {wait_time} seconds...")
                    time.sleep(wait_time)
                    wait_time *= BACKOFF_FACTOR

        get_request_queue.task_done()

def _build_query_payload(base_type, currency, min_price, max_price=None, rarity_option="any", identified="true"):
    price_filter = {
        "option": currency,
        "min": min_price
    }
    if max_price is not None:
        price_filter["max"] = max_price

    return {
        "query": {
            "status": {"option": "online"},
            "type": base_type,
            "stats": [{"type": "and", "filters": []}],
            "filters": {
                "misc_filters": {"filters": {"identified": {"option": identified}}},
                "type_filters": {"filters": {"rarity": {"option": rarity_option}}},
                "trade_filters": {
                    "filters": {
                        "price": price_filter,
                        "indexed": {"option": "2weeks"}
                    }
                }
            }
        },
        "sort": {"price": "asc"}
    }

@sleep_and_retry
@limits(calls=1, period=1)
def _post_search(url, payload, headers):
    global total_posts
    total_posts += 1
    response = requests.post(url, json=payload, headers=headers)
    response.raise_for_status()
    return response.json()

def fetch_and_group_items(item_type, base_url, query_id, item_ids, headers):
    global errors
    save_data = {}

    for i in range(0, len(item_ids), 10):
        curr_ids = item_ids[i:i + 10]
        get_request_queue.put((base_url, curr_ids, query_id, headers, item_type))

    get_request_queue.join()

    for i in range(0, len(item_ids), 10):
        curr_ids = item_ids[i:i + 10]
        result = fetch_results.pop((item_type, tuple(curr_ids)), None)

        if result is None:
            errors += 1
            print(f"\n[ERROR] Failed to fetch data for: {curr_ids}")
            continue

        for r in result.get("result", []):
            base_type = r["item"].get("baseType", "Unknown")
            parsed_result = {
                "listing": {"price": r["listing"]["price"]},
                "item": {
                    "name": r["item"]["name"],
                    "baseType": base_type,
                    "typeLine": r["item"].get("typeLine", ""),
                    "icon": r["item"].get("icon", ""),
                    "properties": r["item"].get("properties", []),
                    "enchantMods": r["item"].get("enchantMods", []),
                    "implicitMods": r["item"].get("implicitMods", []),
                    "explicitMods": r["item"].get("explicitMods", []),
                    "runeMods": r["item"].get("runeMods", [])
                }
            }
            save_data.setdefault(base_type, []).append(parsed_result)
            print("#", end="")
    return save_data

def _save_items_by_base_type(save_data, sub_dir="output"):
    first_key = next(iter(save_data))
    first_item = save_data[first_key][0]
    properties = first_item["item"]["properties"]
    sub_dir = properties[0]["name"].replace(" ", "_")

    print(f"\nOutput sub-directory based on first item: {sub_dir}")
    os.makedirs(os.path.join("output", sub_dir), exist_ok=True)

    for base_type, items in save_data.items():
        file_name = base_type.replace(" ", "_") + ".json"
        file_path = os.path.join("output", sub_dir, file_name)
        existing_items = []
        if os.path.exists(file_path):
            with open(file_path, "r", encoding="utf-8") as f:
                try:
                    existing_items = json.load(f)
                    if not isinstance(existing_items, list):
                        existing_items = []
                except json.JSONDecodeError:
                    existing_items = []
        existing_items.extend(items)
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(existing_items, f, ensure_ascii=False, indent=2)
        print(f"Saved {len(items)} items to {file_name}")

def process_item_type(item_type, price_list, search_url, fetch_base_url, headers, currency, min_price, max_price) -> Tuple[int, int]:
    global stop_flag, errors, total_items, start_time
    if len(item_type) > 1:
        stop_flag = True
        print(f"Stopping script due to unique item type: {item_type['type']}")
        return 0, 0

    query_payload = _build_query_payload(
        base_type=item_type["type"],
        currency=currency,
        min_price=min_price,
        max_price=max_price,
        rarity_option="rare",
        identified="true"
    )

    print(f"\nSearching for: {item_type['type']} | Currency: {currency}, Min: {min_price}, Max: {max_price}")
    wait_time = 15
    while True:
        try:
            search_result = _post_search(search_url, query_payload, headers)
            break
        except requests.RequestException as e:
            errors += 1
            print(f"\nError during search: {e}. Sleeping for {wait_time} seconds...")
            time.sleep(wait_time)
            wait_time *= BACKOFF_FACTOR

    if not search_result.get("result"):
        print(f"No results for {item_type['type']}.")
        return 0, 1
    else:
        print(f"Found {len(search_result['result'])} items for {item_type['type']}.")

    query_id = search_result["id"]
    item_ids = search_result["result"]

    save_data = fetch_and_group_items(item_type["type"], fetch_base_url, query_id, item_ids, headers)
    _save_items_by_base_type(save_data, sub_dir=item_type["type"])

    total_items += len(item_ids)
    return len(item_ids), 1


def resolve_categories(requested_categories: list[str], entries: dict) -> list[str]:
    resolved = []
    for category in requested_categories:
        lc = category.lower()
        if lc in entries:
            resolved.extend(entries[lc]["item_categories"])
        else:
            resolved.append(lc)
    return list(dict.fromkeys(resolved))

def calculate_statistics():
    global total_items, total_categories, errors, total_posts, total_gets
    elapsed_time = time.time() - start_time
    print("\nStatistics:")
    print(f"Total items processed: {total_items}")
    print(f"Total categories processed: {total_categories}")
    print(f"Total errors encountered: {errors}")
    print(f"Total critical errors: {critical_errors}")
    print(f"Total POST requests made: {total_posts}")
    print(f"Total GET requests made: {total_gets}")
    print(f"Elapsed time: {elapsed_time:.2f} seconds")
    print(f"Items per category: {total_items / total_categories if total_categories > 0 else 0:.2f}")
    print(f"Items per second: {total_items / elapsed_time if elapsed_time > 0 else 0:.2f}")
    print(f"POST requests per second: {total_posts / elapsed_time if elapsed_time > 0 else 0:.2f}")
    print(f"GET requests per second: {total_gets / elapsed_time if elapsed_time > 0 else 0:.2f}")

def main(item_categories, price_list_key="default"):
    global start_time, total_items, total_categories, errors, total_posts, total_gets, stop_flag
    types_data = _load_short_types()
    print(f"Processing item categories: {item_categories}")
    replace = input("Replace existing output directory? (y/n): ").strip().lower()
    if replace == 'y' and os.path.exists("output"):
        print("Removing selected output subdirectories...")
        for root, dirs, files in os.walk("output"):
            for category in item_categories:
                cat_dir = types_data["dirs"][category]
                if cat_dir in dirs:
                    dir_path = os.path.join(root, cat_dir)
                    for file in os.listdir(dir_path):
                        os.remove(os.path.join(dir_path, file))
                    os.rmdir(dir_path)

    os.makedirs("output", exist_ok=True)

    start_time = time.time()
    items = types_data["entries"]
    price_list = types_data["price_lists"].get(price_list_key, types_data["price_lists"]["default"])

    worker_thread = threading.Thread(target=fetch_worker, daemon=True)
    worker_thread.start()

    for category in items:
        for currency, ranges in price_list.items():
            for min_price, max_price in ranges:
                calculate_statistics()
                for slot in item_categories:
                    if slot in items[category]:
                        for base_type in items[category][slot]:
                            found, processed = process_item_type(
                                base_type, price_list, search_url, fetch_base_url, headers,
                                currency, min_price, max_price
                            )
                            total_categories += processed
                            if stop_flag:
                                break

    get_request_queue.put(None)
    worker_thread.join()

    print(f"\nDone. Total items: {total_items}, categories: {total_categories}, errors: {errors}")
    print(f"Total POSTs: {total_posts}, GETs: {total_gets}, Time: {time.time() - start_time:.2f}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run item scraping workflow for one or more item categories.")
    parser.add_argument("item_categories", nargs="+", type=str)
    parser.add_argument(
        "--price-list", type=str, default="default",
        choices=list(_load_short_types()["price_lists"].keys()),
        help="Price list set to use (default, early, late)."
    )
    args = parser.parse_args()

    resolved_categories = resolve_categories(args.item_categories, _load_short_types()["entries"])
    try:
        main(resolved_categories, price_list_key=args.price_list)
    except KeyboardInterrupt:
        print("\nInterrupted. Exiting...")
    except Exception as e:
        print(f"Unexpected error: {e}")
    finally:
        calculate_statistics()
        print("Data fetching completed.")
