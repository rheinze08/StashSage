import os
import argparse
from poe2trade.db.legacy_scrapers.selenium_legacy import scrape_trade
from poe2trade.db import submodule_path
import pandas as pd

def get_item_list(item_category):
    excel_path = os.path.join(submodule_path, "files", "category_items.xlsx")
    df = pd.read_excel(excel_path)
    # normalize column names
    df.columns = df.columns.str.strip()
    if 'Category' not in df.columns or 'Item Name' not in df.columns:
        raise ValueError("Excel must have 'Category' and 'Item Name' columns")
    # filter rows where Category matches (case-insensitive)
    mask = (
        df['Category'].astype(str)
          .str.strip()
          .str.lower() == item_category.strip().lower()
    )
    items = df.loc[mask, 'Item Name'].dropna().astype(str).tolist()
    if not items:
        print(f"Warning: no items found for category '{item_category}'")
    return items

def main(categories):
    for category in categories:
        print(f"Processing category: {category}")
        try:
            item_list = get_item_list(category)
            if not item_list:
                continue
            # make folder for this category
            category_dir = category.replace(" ", "_")
            out_dir = os.path.join(submodule_path, "files", category_dir)
            os.makedirs(out_dir, exist_ok=True)

            for item in item_list:
                print(f" Scraping for item: {item}")
                sub_filters = {
                    "Item Rarity":   "Rare",
                    "Item Level":    "79",
                    "Listed":        "Up to 2 weeks ago",
                    "Identified":    "Yes",
                    "Item Category": category,
                    "Searched Item": item,
                }
                filename = item.replace(" ", "_") + ".json"
                output_path = os.path.join(out_dir, filename)
                scrape_trade(sub_filters=sub_filters, output_path=output_path)
                print(f"  → saved: {output_path}")
        except Exception as e:
            print(f"Error processing '{category}': {e}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run item scraping workflow for one or more item categories."
    )
    parser.add_argument(
        "categories", nargs="+", type=str,
        help="Categories to process (e.g. 'Body Armour', 'Weapons')."
    )
    args = parser.parse_args()
    main(args.categories)
