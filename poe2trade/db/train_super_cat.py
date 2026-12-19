# File: train_super_cat.py

import os
import argparse
import time
from pathlib import Path
from poe2trade.db import submodule_path
from poe2trade.db.categories import model_category_name, resolve_category_folder
from poe2trade.db.league_paths import files_root
from poe2trade.pricing import conversion
from poe2trade.utils.train_utils import train_super_model_from_matrix
from poe2trade.utils.parse_utils import SUPPORTED_WAYSTONE_TIERS

from poe2trade.utils.super_artifact_utils import (
    training_league,
    write_model_set_metadata,
)

def _prompt_for_currency_check() -> None:
    snapshot = conversion.snapshot()
    print(
        "[INFO] Current conversion ratios:"
        f" league={snapshot.league or 'unknown'},"
        f" divine_exalt={snapshot.divine}, chaos_exalt={snapshot.chaos},"
    )
    print(
        "\n[WARNING] Please ensure to update currency conversions. "
        "Press Enter to continue...",
        flush=True,
    )
    input()


def main(categories, prompt_for_currency_check: bool = True):
    """
    For each item_category this script:
      1) Builds a path to:
           poe2trade/db/files/<category>/<category>_agg_parsed_feature_matrix_model.parquet
      2) Calls train_super_model_from_matrix(...) which trains all enabled models
         (XGB, RF, GBR) into the selected league's model-set directory.

    Prints a single summary line with total elapsed time.
    """
    # Force quiet mode in underlying training code
    os.environ["POE2TRADE_QUIET"] = "1"

    if prompt_for_currency_check:
        _prompt_for_currency_check()

    t0 = time.perf_counter()
    trained = 0
    skipped = 0
    failed  = 0

    for category in categories:
        input_root = files_root(db_root=submodule_path)
        category_dir = resolve_category_folder(category, input_root)
        model_category = model_category_name(category_dir)
        category_folder = str(input_root / category_dir)
        if not os.path.exists(category_folder):
            skipped += 1
            continue

        variants = (
            [(f"Waystone_T{tier}_agg_parsed_feature_matrix_model.parquet", f"t{tier}") for tier in SUPPORTED_WAYSTONE_TIERS]
            if category_dir.lower() == "waystone"
            else [(f"{category_dir}_agg_parsed_feature_matrix_model.parquet", None)]
        )
        for file_name, model_segment in variants:
            file_path = os.path.join(category_folder, file_name)
            if not os.path.isfile(file_path):
                skipped += 1
                continue

            try:
                did_train = train_super_model_from_matrix(
                    file_path,
                    model_category,
                    quiet=True,
                    parallel_segments=True,
                    model_segment=model_segment,
                )
                if did_train:
                    trained += 1
                else:
                    skipped += 1
            except Exception:
                failed += 1

    dt = time.perf_counter() - t0
    if trained:
        snapshot_path = conversion.write_training_snapshot(
            context={
                "training_stage": "supervised",
                "categories": list(categories),
                "trained_categories": trained,
            }
        )
        print(f"[INFO] Saved training conversion snapshot: {snapshot_path}")
        # Record the named set; flat artifacts are no longer refreshed.
        try:
            league = training_league()
            package_root = str(Path(submodule_path).parent)
            write_model_set_metadata(league, root=package_root)
        except Exception as exc:
            print(f"[WARN] Could not record the league model set: {exc!r}")
    print(f"[DONE] Supervised training - trained={trained} skipped={skipped} failed={failed} elapsed={dt:.2f}s")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Train ML models for categories on their *_agg_parsed_feature_matrix_model.parquet (quiet summary only)."
    )
    parser.add_argument(
        "item_categories", nargs="+", type=str,
        help="Categories to train models for (e.g. 'Body_Armour')."
    )
    args = parser.parse_args()
    main(args.item_categories)
