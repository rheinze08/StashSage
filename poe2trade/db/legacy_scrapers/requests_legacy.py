import argparse
import os
import random
import time
from functools import lru_cache
from pathlib import Path
from typing import Tuple
import requests
import json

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


# Define global URLs and query parameters
search_url = "https://www.pathofexile.com/api/trade2/search/poe2/Dawn%20of%20the%20Hunt"
fetch_base_url = "https://www.pathofexile.com/api/trade2/fetch/"
query_payload = {}
headers = {
    "Content-Type": "application/json",
    "User-Agent": "poe2trade-app/1.0 by NocKtuRn4L#3721"
}
error_count = 0  # Global variable to track errors
stop_flag = False  # Global flag to stop the script gracefully
total_items = 0  # Global variable to track total items found
total_categories = 0  # Global variable to track total categories processed
start_time = 0  # Global variable to track start time of the script
total_posts = 0  # Global variable to track total POST requests made
total_gets = 0  # Global variable to track total GET requests made

def _build_query_payload(base_type, currency, min_price, max_price=None, rarity_option="any", identified="true"): 
    """Build a query payload for searching items."""
    price_filter = {
        "option": currency,
        "min": min_price
    }

    if max_price is not None:
        price_filter["max"] = max_price

    query_payload = {
    "query": {
        "status": {
            "option": "online"
        },
        "type": base_type,
        "stats": [
            {
                "type": "and",
                "filters": []
            }
        ],
        "filters": {
            "misc_filters": {
                "filters": {
                    "identified": {
                        "option": identified
                    },
                }
            },
            "type_filters": {
                "filters": {
                    "rarity": {
                        "option": rarity_option
                    }
                }
            },
            "trade_filters": {
                "filters": {
                    "price": price_filter,
                    "indexed": {
                        "option": "2weeks"
                    }
                    
                }
            }
        }
    },
    "sort": {
        "price": "asc"
    }
    }
    return query_payload

def _post_search(url, payload, headers):
    """Send a POST request to defined search_url and return the JSON response."""
    global total_posts
    total_posts += 1
    response = requests.post(url, json=payload, headers=headers)
    response.raise_for_status()  # Raises an error for bad status codes
    return response.json()

def _get_items(url, ids, query_id, headers):
    """Send a GET request to fetch items by IDs and return the JSON response."""
    global total_gets
    total_gets += 1
    fetch_url = f"{url}{','.join(ids)}?query={query_id}&realm=poe2"
    response = requests.get(fetch_url, headers=headers)
    response.raise_for_status()  # Raises an error for bad status codes
    return response.json()

def fetch_and_group_items(item_type, base_url, query_id, item_ids, headers):
    global error_count, stop_flag
    save_data = {}
    for i in range(0, len(item_ids), 10):
        curr_ids = item_ids[i:i + 10]
        try:
            response = _get_items(base_url, curr_ids, query_id, headers)
        except Exception as e:
            print(f"\nError fetching items for {item_type}: {e}")
            print("Sleeping for 15 seconds before retrying...")
            error_count += 1
            time.sleep(15)  # Wait before retrying
            print(f"Retrying with the same IDs: {curr_ids}\n")
            continue

        for result in response.get("result", []):
            base_type = result["item"].get("baseType", "Unknown")
            parsed_result = {
                "listing": {
                    "price": result["listing"]["price"],
                },
                "item": {
                    "name": result["item"]["name"],
                    "baseType": base_type,
                    "typeLine": result["item"].get("typeLine", ""),
                    "icon": result["item"].get("icon", ""),
                    "properties": result["item"].get("properties", []),
                    "enchantMods": result["item"].get("enchantMods", []),
                    "implicitMods": result["item"].get("implicitMods", []),
                    "explicitMods": result["item"].get("explicitMods", []),
                    "runeMods": result["item"].get("runeMods", [])
                }
            }
            save_data.setdefault(base_type, []).append(parsed_result)
            print("#", end="")  # Print a separator for each item

            # print(base_type, result["item"]["name"],
            #       result["listing"]["price"]["amount"],
            #       result["listing"]["price"]["currency"])
        time.sleep(random.uniform(0.02, 0.05))  # Random delay to reduce rate-limit risk
    return save_data


def _save_items_by_base_type(save_data, sub_dir="output"):
    first_key = next(iter(save_data))                       # Get the first key from the dictionary
    first_item = save_data[first_key][0]                    # Get the first item from the first base type
    properties = first_item["item"]["properties"]           # Extract properties from the first item
    sub_dir = properties[0]["name"].replace(" ", "_")       # Use the first property name (armor slot) as the output directory   
    
    print(f"\nOutput sub-directory based on first item: {sub_dir}")
    print(f"Saving items to directory: {sub_dir}")
    os.makedirs(os.path.join("output", sub_dir), exist_ok=True)

    for base_type, items in save_data.items():
        file_name = base_type.replace(" ", "_") + ".json"
        file_path = os.path.join("output", sub_dir, file_name)
        # Try to load existing data
        if os.path.exists(file_path):
            with open(file_path, "r", encoding="utf-8") as f:
                try:
                    existing_items = json.load(f)
                    if not isinstance(existing_items, list):
                        existing_items = []
                except json.JSONDecodeError:
                    existing_items = []
        else:
            existing_items = []
        existing_items.extend(items)  # Append new items to existing ones
        with open(os.path.join("output", sub_dir, file_name), "w", encoding="utf-8") as f:
            json.dump(existing_items, f, ensure_ascii=False, indent=2)
        print(f"Saved {len(items)} items to {file_name}")


def process_item_type(item_type, price_list, search_url, fetch_base_url, headers, currency, min_price, max_price) -> Tuple[int, int]:
    """Process a single item type across all currency/range combos."""
    global stop_flag, error_count, total_items, start_time
    if item_type.__len__() > 1:
        stop_flag = True
        print(f"Stopping script due to unique item type: {item_type['type']}")
        return 0, 0

    found = 0
    total_processed = 0
    ranges_processed = 0

    query_payload = _build_query_payload(
        base_type=item_type["type"],
        currency=currency,
        min_price=min_price,
        max_price=max_price if max_price is not None else None,
        rarity_option="rare",
        identified="true"
    )

    print(f"\nSearching for: {item_type['type']}")
    print(f"Currency: {currency}, Min price: {min_price}, Max price: {max_price}")

    while True:
        try:
            search_result = _post_search(search_url, query_payload, headers)
            break
        except requests.RequestException as e:
            error_count += 1
            print(f"Error during search for {item_type['type']}: {e}")
            print(f"Total items found so far: {total_items}, time elapsed: {time.time() - start_time:.2f} seconds")
            print("Sleeping for 15 seconds before retrying...")
            time.sleep(15)  # Wait before retrying
            if error_count > 10:
                print("Too many errors, exiting...")
                exit(1)
            continue  # retry next price range

    if not search_result.get("result"):
        print(f"No results for {item_type['type']}. Skipping...")
        total_processed += 1
        return

    query_id = search_result["id"]
    item_ids = search_result["result"]
    print(f"Search completed for {item_type['type']}, fetching items...")

    save_data = fetch_and_group_items(item_type["type"], fetch_base_url, query_id, item_ids, headers)
    _save_items_by_base_type(save_data, sub_dir=item_type["type"])

    total_items += len(item_ids)
    found += len(item_ids)
    total_processed += 1
    ranges_processed += 1

    if ranges_processed % 10 == 0:
        print(f"\n[INFO] Processed {ranges_processed} price ranges, sleeping to avoid rate limits...")
        print(f"Items found this range: {found}")
        print(f"Total items found: {total_items}")
        print(f"Total errors: {error_count}")
        print(f"Elapsed time: {time.time() - start_time:.2f} seconds\n")
        time.sleep(random.uniform(20, 25))

    return total_processed


def main(item_categories, price_list_key="default"):
    """Main function to run the item scraping workflow."""
    global search_url, fetch_base_url, headers, error_count, start_time, stop_flag, total_items, total_categories

    item_categories = [cat.strip() # Remove leading/trailing whitespace
        .strip("\n") # Remove newline characters
        .lower() # Convert to lowercase
        .replace(" ", "_") # Replace spaces with underscores
    for cat in item_categories] # Normalize item categories
    
    print(f"Processing item categories: {item_categories}")
    replace = input("Replace existing output directory? (y/n): ").strip().lower()
    if replace == 'y':
        print("Replacing existing output directory...")
        if os.path.exists("output"):
            for root, dirs, files in os.walk("output", topdown=False):
                for name in files:
                    os.remove(os.path.join(root, name))
                for name in dirs:
                    os.rmdir(os.path.join(root, name))
    os.makedirs("output", exist_ok=True)
    start_time = time.time()
    types_data = _load_short_types()
    items = types_data["entries"]
    price_list = types_data["price_lists"].get(price_list_key, types_data["price_lists"]["default"])
    print(f"Price list: {price_list}")
    total_items = 0
    total_categories = 0
    ranges_processed = 0

    #print("Available item types:", [e["type"] for e in armours])
    
    for category in items:
        print(f"\nProcessing category: {category}")
        
        for currency, ranges in price_list.items():
            print(f"\nProcessing currency: {currency}")
            print(f"Price ranges for {currency}: \n{ranges}")

            for min_price, max_price in ranges:
                for slot in item_categories:
                    current_base_type = 0
                    if slot in items[category]:
                        print(f"Processing base type: {slot}")
                        for i, base_type in enumerate(items[category][slot][current_base_type:], 1):

                            processed = process_item_type(
                                base_type, price_list, search_url, fetch_base_url, headers,
                                currency, min_price, max_price
                            )

                            if stop_flag:
                                print("Stopping script due to unique item type.")
                                break

                            current_base_type += processed
                            total_categories += processed
                            # print(f"\n[INFO] Sleeping between categories to avoid rate limits...")
                            # print(f"Total items found so far: {total_items}, total categories processed: {total_categories}, total errors: {error_count}")
                            # print(f"Elapsed time: {time.time() - start_time:.2f} seconds")
                            # time.sleep(random.uniform(70, 80))  # Sleep to avoid hitting rate limits


    print(f"\nAll done. Total items: {total_items}, total categories: {total_categories}, total errors: {error_count}\n" +
        f"Elapsed time: {time.time() - start_time:.2f} seconds")

def resolve_categories(requested_categories: list[str], entries: dict) -> list[str]:
    resolved = []

    for category in requested_categories:
        lc = category.lower()

        if lc in entries:
            print(f"[+] Expanding top-level category '{category}' -> {entries[lc]['item_categories']}")
            resolved.extend(entries[lc]["item_categories"])

        else:
            print(f"[•] Using subcategory as-is: '{lc}'")
            resolved.append(lc)
            
    return list(dict.fromkeys(resolved))  # Removes duplicates while preserving order


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run item scraping workflow for one or more item categories."
    )
    parser.add_argument(
        "item_categories", nargs="+", type=str,
        help="The categories of items to process (e.g., 'Body Armour', 'Weapons')."
    )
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
        print("\nScript interrupted by user. Exiting gracefully...")
    except Exception as e:
        print(f"An unexpected error occurred: {e}")
    finally:
        print(f"Total items found: {total_items}, total categories processed: {total_categories}, total errors: {error_count}")
        print(f"Total POST requests made: {total_posts}, total GET requests made: {total_gets}")
        print(f"Elapsed time: {time.time() - start_time:.2f} seconds")
        print("Data fetching completed.")
