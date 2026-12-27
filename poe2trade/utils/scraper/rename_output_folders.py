"""Bring an existing scrape's slot folders onto the ``types_data["dirs"]`` names.

The scraper wrote ``output/<slot>/`` (``rings``, ``body_armour``) while the
training pipeline expects the canonical names in the types file (``Ring``,
``Body_Armour``) -- ``homeserver/post_scrape.py`` bridges ``output/<folder>`` to
``db/files/<folder>`` verbatim, and ``poe2trade/db/__main__.py`` hardcodes
``db/files/Jewel`` and ``db/files/Tablet``. This renames an already-scraped tree
so the bridge resolves.

Windows is case-insensitive, so ``boots -> Boots`` cannot be a single rename;
those go via a temporary name. Nothing is copied and no file contents move --
these are directory renames, so an 8 GB tree costs the same as an empty one.

    python rename_output_folders.py                 # show the plan
    python rename_output_folders.py --write         # apply
    python rename_output_folders.py --output-dir X  # a different scrape
"""

import argparse
import os

try:
    from .config import OUTPUT_DIR
    from .core.utils import load_types_data
except ImportError:
    from config import OUTPUT_DIR
    from core.utils import load_types_data

SKIP = {".state"}


def build_plan(output_dir, dirs):
    """Classify every folder on disk against its canonical name."""
    same, case_only, renames, unknown = [], [], [], []
    by_category = {c.lower(): target for c, target in dirs.items()}
    by_target = {target.lower(): target for target in dirs.values()}

    for folder in sorted(os.listdir(output_dir)):
        path = os.path.join(output_dir, folder)
        if not os.path.isdir(path) or folder in SKIP:
            continue
        # A folder may already carry a canonical name, or still carry the slot.
        target = by_category.get(folder.lower()) or by_target.get(folder.lower())
        n = len([f for f in os.listdir(path) if f.endswith(".json")])
        if target is None:
            unknown.append((folder, n))
        elif folder == target:
            same.append((folder, n))
        elif folder.lower() == target.lower():
            case_only.append((folder, target, n))
        else:
            renames.append((folder, target, n))
    return same, case_only, renames, unknown


def _count_json(output_dir):
    total = 0
    for root, dirs_, files in os.walk(output_dir):
        if ".state" in root:
            continue
        total += sum(1 for f in files if f.endswith(".json"))
    return total


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--output-dir", default=OUTPUT_DIR)
    ap.add_argument("--write", action="store_true", help="Apply (default is a dry run).")
    args = ap.parse_args()

    out = args.output_dir
    if not os.path.isdir(out):
        print(f"No such output directory: {out}")
        return 1
    dirs = load_types_data().get("dirs", {})
    if not dirs:
        print("The types file has no 'dirs' mapping; nothing to rename against.")
        return 1

    same, case_only, renames, unknown = build_plan(out, dirs)
    print(f"output dir : {out}")
    print(f"canonical  : types_data['dirs'] ({len(dirs)} categories)\n")

    if same:
        print(f"already canonical ({len(same)}):")
        for f, n in same:
            print(f"    {f:18s} {n:5d} files")
    if case_only:
        print(f"\ncase-only, via a temp name ({len(case_only)}):")
        for f, t, n in case_only:
            print(f"    {f:18s} -> {t:18s} {n:5d} files")
    if renames:
        print(f"\nrename ({len(renames)}):")
        for f, t, n in renames:
            print(f"    {f:18s} -> {t:18s} {n:5d} files")
    if unknown:
        print(f"\nNOT in dirs -- left alone ({len(unknown)}):")
        for f, n in unknown:
            print(f"    {f:18s} {n:5d} files")

    # Refuse rather than merge two folders into one.
    existing = {d.lower() for d in os.listdir(out)
                if os.path.isdir(os.path.join(out, d))}
    blocked = [(f, t) for f, t, _ in renames if t.lower() in existing]
    if blocked:
        print("\nREFUSING: target already exists, renaming would merge two folders:")
        for f, t in blocked:
            print(f"    {f} -> {t}")
        return 1

    if not (case_only or renames):
        print("\nNothing to do.")
        return 0
    if not args.write:
        print("\nDRY RUN -- nothing moved. Re-run with --write to apply.")
        return 0

    before = _count_json(out)
    for folder, target, _ in case_only:
        tmp = os.path.join(out, f"{folder}.__rename__")
        os.rename(os.path.join(out, folder), tmp)
        os.rename(tmp, os.path.join(out, target))
        print(f"renamed {folder} -> {target} (via temp)")
    for folder, target, _ in renames:
        os.rename(os.path.join(out, folder), os.path.join(out, target))
        print(f"renamed {folder} -> {target}")
    after = _count_json(out)

    print(f"\njson files before={before:,} after={after:,}")
    if before != after:
        print("*** FILE COUNT CHANGED -- investigate before trusting this tree ***")
        return 1
    print("file count unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
