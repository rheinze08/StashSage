#!/usr/bin/env python
import os
import argparse
import shutil
from pathlib import Path

from poe2trade import jewel_list
from poe2trade.db import submodule_path
from poe2trade.db.categories import model_category_name, resolve_category_folder
from poe2trade.db.league_paths import files_root
from poe2trade.utils.score_super_utils import score_matrix, get_scoring_output_dir
from poe2trade.utils.parse_utils import SUPPORTED_WAYSTONE_TIERS
from poe2trade.utils.super_artifact_utils import (
    league_super_models_dir,
    promote_super_scoring_artifacts,
    training_league,
)
from poe2trade.utils.report_utils import generate_score_super_report


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _delete_transient_scoring_xlsx(output_dir: Path) -> int:
    """Remove temporary scoring spreadsheets after the PDF report is built."""
    if _env_flag("STASHSAGE_KEEP_SCORING_XLSX", False):
        return 0

    deleted = 0
    for path in output_dir.glob("*_scoring.xlsx"):
        if not path.is_file():
            continue
        try:
            path.unlink()
            deleted += 1
        except OSError as exc:
            print(f"[WARN] could not delete transient XLSX {path.name}: {exc}")
    return deleted


def _migrate_jewel_jsons() -> None:
    """Copy raw jewel JSONs into their per-base model folders."""
    files_dir = files_root(db_root=submodule_path)
    jewel_dir = next(
        (path for path in (files_dir / "jewels", files_dir / "Jewel") if path.is_dir()),
        None,
    )
    if jewel_dir is None:
        return
    for src in jewel_dir.glob("*.json"):
        base = src.stem.strip()
        if not base:
            continue
        dst_dir = files_dir / base
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / src.name
        try:
            shutil.copy2(src, dst)
        except Exception:
            # non-fatal; skip this file
            continue


def _expand_categories(categories: list[str]) -> list[str]:
    """Expand special tokens (e.g., 'Jewel') into concrete categories.

    'Jewel' expands to subtype names from poe2trade.__init__.jewel_list.
    """
    out: list[str] = []
    for c in categories:
        if str(c).strip().lower() in {"jewel", "jewels"}:
            out.extend([str(s).strip() for s in (jewel_list or []) if str(s).strip()])
        else:
            out.append(c)
    return out

def main(item_categories):
    """
    For each category it looks for the parquet feature-matrix under:
        <repo_root>/files/<Category_Name>/<Category_Name>_agg_parsed_feature_matrix.parquet
    then calls score_matrix (which loads the models).
    """
    # If caller passed 'Jewel', migrate JSONs and expand to subtype list
    if any(str(c).strip().lower() in {"jewel", "jewels"} for c in item_categories):
        _migrate_jewel_jsons()
    item_categories = _expand_categories(item_categories)

    for item_category in item_categories:
        category_dir = resolve_category_folder(
            item_category,
            files_root(db_root=submodule_path),
        )
        model_category = model_category_name(category_dir)
        print(f"Scoring category: {model_category} (folder: {category_dir})")
        folder = str(files_root(db_root=submodule_path) / category_dir)
        if not os.path.isdir(folder):
            print(f"Category folder not found: {folder}. Skipping.")
            continue

        variants = (
            [(f"Waystone_T{tier}_agg_parsed_feature_matrix_model.parquet", f"t{tier}") for tier in SUPPORTED_WAYSTONE_TIERS]
            if category_dir.lower() == "waystone"
            else [(f"{category_dir}_agg_parsed_feature_matrix_model.parquet", None)]
        )
        for matrix_name, model_segment in variants:
            matrix_file = os.path.join(folder, matrix_name)
            if not os.path.isfile(matrix_file):
                print(f"Matrix parquet not found: {matrix_file}. Skipping.")
                continue
            score_matrix(matrix_file, model_category, model_segment=model_segment)

    output_dir = get_scoring_output_dir()
    generate_score_super_report(output_dir)
    deleted_xlsx = _delete_transient_scoring_xlsx(output_dir)
    if deleted_xlsx:
        print(f"Deleted {deleted_xlsx} transient scoring spreadsheet(s) after report generation")
    package_root = str(Path(submodule_path).parent)
    selected = os.environ.get("POE2TRADE_TRAINING_LEAGUE", "").strip()
    destination = (
        league_super_models_dir(training_league(), root=package_root)
        if selected else None
    )
    promoted = promote_super_scoring_artifacts(output_dir, destination)
    print(f"Promoted {len(promoted)} supervised scoring artifact(s)")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Score items for each category with trained super-models."
    )
    parser.add_argument(
        "item_categories", nargs="+", type=str,
        help="Categories to score (e.g. 'Body_Armour')."
    )
    args = parser.parse_args()
    main(args.item_categories)
