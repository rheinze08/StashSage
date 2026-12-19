# File: poe2trade/db/train_unsuper_cat.py · v2.5
#
# Fits k-nearest-neighbour reference bundles (unsupervised) for each supplied
# category, using the config default k (knn_filtered_k). Requires that
# for each category, a file named either
#   <Category_With_Underscores>_agg_parsed_feature_matrix.parquet
# or
#   <Category_With_Underscores>_agg_parsed_feature_matrix.xlsx
# already exists under db/files/<Category_With_Underscores>.
#
# Usage examples:
#   python -m poe2trade.db.train_unsuper_cat Body_Armour Boots
#
# Reads (per category):
#   poe2trade/db/files/<Category_With_Underscores>/
#     <Category_With_Underscores>_agg_parsed_feature_matrix.parquet
#   (falls back to .xlsx if no .parquet)
#
# Writes (to poe2trade/db/knn_models/):
#   <category>_<segment>_knn_model.pkl    (one model per defence-segment)
#   <category>_<segment>_knn_model_readme.txt

from __future__ import annotations

import argparse
from pathlib import Path
from poe2trade.app import config_manager
from poe2trade.db import submodule_path
from poe2trade.db.categories import model_category_name, resolve_category_folder
from poe2trade.db.league_paths import files_root
from poe2trade.pricing import conversion
from poe2trade.utils.train_utils import train_unsuper_model_from_matrix
from poe2trade.utils.parse_utils import SUPPORTED_WAYSTONE_TIERS
from poe2trade.utils.super_artifact_utils import (
    training_league,
    write_model_set_metadata,
)


def _resolve_knn_k() -> int:
    raw = config_manager.load_config().get(
        "knn_filtered_k",
        config_manager.DEFAULT_CONFIG.get("knn_filtered_k", 10),
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        try:
            value = int(float(raw))
        except (TypeError, ValueError):
            return int(config_manager.DEFAULT_CONFIG.get("knn_filtered_k", 10))
    return value if value > 0 else int(config_manager.DEFAULT_CONFIG.get("knn_filtered_k", 10))


def main(categories: list[str]) -> None:
    """
    Train unsupervised k-NN models for each specified category.

    Parameters
    ----------
    categories : list[str]
        Category folder names (e.g. ['Body_Armour', 'Boots']). Each category
        corresponds to a subfolder under db/files/.

    Behavior
    --------
    - Always uses the config k from knn_filtered_k.
    - For each category:
        1) Look for:
           db/files/<Category_With_Underscores>/
             <Category_With_Underscores>_agg_parsed_feature_matrix_model.parquet
           (if not found, falls back to the .xlsx version)
        2) If found, call train_unsuper_model_from_matrix(path, category).
        3) Print each generated model and README path.
        4) If missing, emit a warning and skip.
    """
    knn_val = _resolve_knn_k()
    print(f"[INFO] Using k = {knn_val} for all neighbour models\n")
    trained_categories: list[str] = []

    for category in categories:
        # Normalize spaces to underscores
        input_root = files_root(db_root=submodule_path)
        cd = resolve_category_folder(category, input_root)
        model_category = model_category_name(cd)
        folder = input_root / cd

        variants = (
            [(folder / f"Waystone_T{tier}_agg_parsed_feature_matrix_model.parquet", f"t{tier}") for tier in SUPPORTED_WAYSTONE_TIERS]
            if cd.lower() == "waystone"
            else [(folder / f"{cd}_agg_parsed_feature_matrix_model.parquet", None)]
        )
        for matrix_path, model_segment in variants:
            if not matrix_path.is_file():
                print(f"[WARN] Matrix file missing for '{category}':")
                print(f"       looked for {matrix_path}")
                continue

            print(f">>> {category} - training unsupervised k-NN models using:")
            print(f"       {matrix_path.name}")
            model_paths = train_unsuper_model_from_matrix(
                str(matrix_path), model_category, model_segment=model_segment
            )
            if not model_paths:
                print("  skipped (not enough rows for a k-NN model)\n")
                continue
            for p in model_paths:
                print(f"  - {p}")
            trained_categories.append(
                f"{category}/{model_segment}" if model_segment else category
            )
            print("[OK] Done\n")

    if trained_categories:
        snapshot_path = conversion.write_training_snapshot(
            context={
                "training_stage": "unsupervised_knn",
                "categories": list(categories),
                "trained_categories": trained_categories,
                "knn_k": knn_val,
            }
        )
        print(f"[INFO] Saved training conversion snapshot: {snapshot_path}")
        league = training_league()
        package_root = str(Path(submodule_path).parent)
        write_model_set_metadata(league, root=package_root)



if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=(
            "Train unsupervised k-NN models for one or more categories.\n"
            "Uses config k from knn_filtered_k."
        )
    )
    parser.add_argument(
        "categories",
        nargs="+",
        help="Category folder names, e.g. 'Body_Armour', 'Boots'."
    )
    args = parser.parse_args()
    main(args.categories)
