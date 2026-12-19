# File: parse_cat.py

import os
import glob
import argparse
from typing import List

import pandas as pd

from poe2trade import poe2trade_root
from poe2trade.db.categories import resolve_category_folder
from poe2trade.db.league_paths import files_root
from poe2trade.utils.craft_affix_catalog import (
    CATALOG_FILENAME,
    MIN_PATTERN_OBSERVATIONS,
    AffixCatalogCollector,
    catalog_category_key,
    category_audit_summary,
    update_catalog_categories,
)
from poe2trade.utils.parse_utils import (
    BOW_RAW_STAT_COLUMNS,
    ITEM_STATUS_FEATURES,
    _item_status_features_enabled,
    parse_item_json,
    supports_extra_socket_feature,
)


# ──────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────
_ALWAYS_KEEP = [
    "price", "currency", "base", "name",
    "quality", "quality_type", "extra_sockets", "ar", "ev", "es", "block",
]
if _item_status_features_enabled():
    _ALWAYS_KEEP.extend(ITEM_STATUS_FEATURES)


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _write_parse_excel() -> bool:
    return _env_flag("STASHSAGE_EXPORT_PARSE_XLSX", False)


def _concat_safely(dfs: List[pd.DataFrame]) -> pd.DataFrame:
    """
    Concatenate parsed DataFrames while avoiding the FutureWarning about
    empty/all-NA entries, and preserving canonical columns even if all-NA.
    """
    frames: list[pd.DataFrame] = []
    for df in dfs:
        if not isinstance(df, pd.DataFrame):
            continue
        if df.empty:
            continue
        if df.isna().all(axis=None):  # entire frame all-NA
            continue

        # Drop all-NA cols, but make a copy so we can safely assign
        df2 = df.dropna(axis=1, how="all").copy()
        if df2.empty:
            continue
        frames.append(df2)

    if not frames:
        return pd.DataFrame()

    result = pd.concat(frames, ignore_index=True, sort=False, copy=False)

    # Re-add canonical columns after concat so all-NA columns do not
    # participate in pandas' dtype inference.
    for col in _ALWAYS_KEEP:
        if col not in result.columns:
            result[col] = pd.NA

    return result

def _cast_canonical_dtypes(df: pd.DataFrame) -> pd.DataFrame:
    """Coerce common columns into stable dtypes (when present)."""
    cast_map = {
        "price": "float64",
        "quality": "float64",
        "extra_sockets": "float64",
        **{col: "float64" for col in ITEM_STATUS_FEATURES},
        "ar": "float64",
        "ev": "float64",
        "es": "float64",
        "block": "float64",
        **{col: "float64" for col in BOW_RAW_STAT_COLUMNS},
        "crit_chance": "float64",
        "currency": "string",
        "base": "string",
        "name": "string",
        "quality_type": "string",
    }
    for col, target in cast_map.items():
        if col not in df.columns:
            continue
        if target.startswith("float"):
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df[col] = df[col].astype(target)
    return df


def _order_mod_columns(cols: list[str]) -> list[str]:
    """
    Stable order for mod columns:
      enchant → implicit → explicit → rune,
      by mod index (1..N),
      then field: text, pattern, value.
    """
    import re
    pref_order = {"enchant": 0, "implicit": 1, "explicit": 2, "rune": 3}
    field_order = {"": 0, "pattern": 1, "value": 2}
    rx = re.compile(r"^(enchant|implicit|explicit|rune)_mod_(\d+)(?:_(pattern|value))?$")

    def key(c: str):
        m = rx.match(c)
        if not m:
            return (999, 9999, 9, c)
        pref, idx, fld = m.group(1), int(m.group(2)), m.group(3) or ""
        return (pref_order[pref], idx, field_order[fld], c)

    mod_cols = [c for c in cols if rx.match(c)]
    mod_cols.sort(key=key)
    return mod_cols


def _reorder_columns(df: pd.DataFrame) -> pd.DataFrame:
    """
    price, currency, base, name, quality, quality_type, extra_sockets, item status flags, ar, ev, es, block,
    then mods (ordered), then any remaining columns.
    """
    front = ["price", "currency", "base", "name",
             "quality", "quality_type", "extra_sockets"]
    if _item_status_features_enabled():
        front.extend(ITEM_STATUS_FEATURES)
    front.extend(["ar", "ev", "es", "block"])
    front.extend([*BOW_RAW_STAT_COLUMNS, "crit_chance"])
    existing_front = [c for c in front if c in df.columns]

    mod_cols = _order_mod_columns(list(df.columns))
    rest = [c for c in df.columns if c not in existing_front and c not in mod_cols and c != "Category"]

    new_order = existing_front + mod_cols + rest
    return df.reindex(columns=new_order)


# ──────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────
def _is_runeforged_json(path: str) -> bool:
    return os.path.basename(path).lower().startswith("runeforged")


def _remove_aggregate_outputs(folder: str, dir_name: str) -> None:
    for suffix in (".xlsx", ".parquet"):
        path = os.path.join(folder, f"{dir_name}_agg_parsed{suffix}")
        if os.path.exists(path):
            try:
                os.remove(path)
                print(f"  -> Removed stale aggregate output: {path}")
            except Exception as e:
                print(f"  [ERROR] Failed removing stale aggregate output '{path}': {e}")


def _print_catalog_audit(
    replacements: dict[str, AffixCatalogCollector | None],
) -> None:
    """Surface catalog evidence and exclusions in the captured parse report."""
    print("  -> Craft Oracle affix catalog audit:")
    for category in sorted(replacements):
        collector = replacements[category]
        if collector is None:
            print(f"     [NOT READY] {category}: no parsed category data; catalog entry removed")
            continue
        summary = category_audit_summary(
            category,
            collector.category_payload(
                min_pattern_observations=MIN_PATTERN_OBSERVATIONS,
            ),
        )
        stats = summary["statistics"]
        status = "READY" if summary["ready"] else "NOT READY"
        print(
            f"     [{status}] {category}: items={stats['items_seen']}, "
            f"patterns={summary['patterns']}, tiers={summary['tiers']}, "
            f"identities={summary['affix_identities']}, "
            f"accepted={stats['accepted_contributors']}, "
            f"usable={summary['usable_evidence_rate']:.1%}"
        )
        print(
            "       skipped: "
            f"legacy={stats['skipped_legacy_entries']}, "
            f"missing_contributors={stats['skipped_missing_contributors']}, "
            f"missing_magnitudes={stats['skipped_missing_magnitudes']}, "
            f"invalid_tiers={stats['skipped_nonordinary_tiers']}, "
            f"special_domains={stats['skipped_special_domains']}"
        )
        for issue in summary["issues"]:
            print(f"       [WARN] {issue}")


def main(categories: list[str], skip_runeforged: bool = True):
    """
    Parse all JSON exports for each category folder, aggregate, reorder, write files.
    """
    input_root = files_root(package_root=poe2trade_root)
    catalog_replacements: dict[str, AffixCatalogCollector | None] = {}
    for category in categories:
        print(f"Processing category: {category}")

        dir_name = resolve_category_folder(
            category,
            input_root,
        )
        folder = str(input_root / dir_name)
        catalog_key = catalog_category_key(dir_name)

        if not os.path.isdir(folder):
            print(f"  -> Category folder not found: {folder}. Skipping.")
            continue

        json_files = glob.glob(os.path.join(folder, "*.json"))
        if skip_runeforged:
            runeforged_files = [path for path in json_files if _is_runeforged_json(path)]
            json_files = [path for path in json_files if not _is_runeforged_json(path)]
            if runeforged_files:
                print(f"  -> Skipping {len(runeforged_files)} Runeforged JSON file(s).")

        if not json_files:
            print(f"  -> No JSON files to parse in '{category}'.")
            _remove_aggregate_outputs(folder, dir_name)
            catalog_replacements[catalog_key] = None
            continue

        dfs: list[pd.DataFrame] = []
        collector = AffixCatalogCollector(catalog_key)
        for json_file in json_files:
            try:
                df = parse_item_json(
                    item_json_file_path=json_file,
                    category=category,
                    affix_observer=collector.observe_item,
                )
                df.drop(columns=["Category"], inplace=True, errors="ignore")
                dfs.append(df)
                print(f"  [OK] Parsed: {os.path.basename(json_file)}")
            except Exception as e:
                print(f"  [ERROR] Error parsing '{json_file}': {e}")

        if not dfs:
            print(f"  -> No data parsed for '{category}'.")
            _remove_aggregate_outputs(folder, dir_name)
            catalog_replacements[catalog_key] = None
            continue

        agg_df = _concat_safely(dfs)
        if agg_df.empty:
            print(f"  -> No rows to aggregate for '{category}' (all inputs empty/all-NA). Skipping writes.")
            _remove_aggregate_outputs(folder, dir_name)
            catalog_replacements[catalog_key] = None
            continue

        agg_df.drop(columns=["Category"], inplace=True, errors="ignore")
        if not supports_extra_socket_feature(category):
            agg_df.drop(columns=["extra_sockets"], inplace=True, errors="ignore")
        agg_df = _cast_canonical_dtypes(agg_df)
        agg_df = _reorder_columns(agg_df)

        excel_path = os.path.join(folder, f"{dir_name}_agg_parsed.xlsx")
        parquet_path = os.path.splitext(excel_path)[0] + ".parquet"
        try:
            agg_df.to_parquet(parquet_path, index=False)
            print(f"  -> Aggregated Parquet written to: {parquet_path}")
            catalog_replacements[catalog_key] = collector
        except Exception as e:
            print(f"  [ERROR] Failed writing Parquet for '{category}': {e}")

        if _write_parse_excel():
            try:
                agg_df.to_excel(excel_path, index=False)
                print(f"  -> Aggregated Excel written to: {excel_path}")
            except Exception as e:
                print(f"  [ERROR] Failed writing Excel for '{category}': {e}")

    if catalog_replacements:
        _print_catalog_audit(catalog_replacements)
        from poe2trade.utils.super_artifact_utils import league_super_models_dir
        catalog_path = update_catalog_categories(
            catalog_replacements,
            league_super_models_dir(root=poe2trade_root) / CATALOG_FILENAME,
        )
        print(f"  -> Craft Oracle affix catalog written to: {catalog_path}")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Parse and aggregate PoE2 item JSON exports by category."
    )
    parser.add_argument(
        "categories", nargs="+",
        help="One or more category names (e.g. 'Body Armour', 'Weapons')."
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    main(args.categories)
