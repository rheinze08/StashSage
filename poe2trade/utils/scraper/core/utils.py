import json
import os

try:
    from ..config import DATA_DIR, TYPES_FILE
except ImportError:
    from config import DATA_DIR, TYPES_FILE

def load_types_data():
    path = TYPES_FILE
    if not os.path.isabs(path):
        path = os.path.join(DATA_DIR, path)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _load_saved_split(name):
    path = os.path.join(DATA_DIR, "scrape_splits.json")
    if not os.path.exists(path):
        raise ValueError(f"Saved scrape split not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    splits = data.get("splits", {})
    split = splits.get(name)
    if split is None:
        known = ", ".join(sorted(splits)) or "none"
        raise ValueError(f"Unknown scrape split {name!r}. Known splits: {known}")
    categories = split.get("categories")
    if not isinstance(categories, list) or not categories:
        raise ValueError(f"Saved scrape split {name!r} has no categories.")
    return categories


def resolve_categories(requested, entries):
    resolved = []
    for category in requested:
        lc = category.lower()
        if lc == "all":
            for entry in entries.values():
                resolved.extend(entry.get("item_categories", []))
        elif lc.startswith("split:"):
            resolved.extend(_load_saved_split(lc.split(":", 1)[1]))
        elif lc in entries:
            resolved.extend(entries[lc]["item_categories"])
        else:
            lc = lc.replace(" ", "_")
            resolved.append(lc)
    return list(dict.fromkeys(resolved))
