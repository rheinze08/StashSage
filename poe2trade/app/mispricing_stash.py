"""Read the saved trade items needed for a fresh desktop prediction."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from poe2trade.utils.stash_listing_scoring import (
    ITEM_CLASS_BY_SELECTION,
    combine_name_base,
    render_item_text,
    resolve_selection,
)


@dataclass(frozen=True)
class StashSnapshot:
    run_dir: Path
    files: tuple[tuple[Path, int, int], ...]


@dataclass(frozen=True)
class StashItem:
    name: str
    category: str
    text: str
    listed: float | None
    currency: str
    error: str = ""
    listing_error: str = ""


def stash_snapshot(save_dir: str | Path | None) -> StashSnapshot | None:
    """Find the latest scrape, including ones where CSV scoring failed."""
    if not save_dir:
        return None
    root = Path(save_dir).expanduser()
    if not root.is_dir():
        return None
    runs = []
    for child in root.iterdir():
        match = re.fullmatch(r"stash_scrape_(\d{8}_\d{6})(?:_(\d+))?", child.name)
        if match and child.is_dir():
            runs.append((match[1], int(match[2] or 1), child))
    for _, _, run in sorted(runs, reverse=True):
        files = []
        for path in sorted(run.glob("*/*_raw.json")):
            stat = path.stat()
            files.append((path, stat.st_mtime_ns, stat.st_size))
        if files:
            return StashSnapshot(run, tuple(files))
        if (run / "stash_scrape_summary.csv").is_file():
            raise ValueError("This StashScrape has only a summary. Run StashScrape again for item details.")
    return None


def _stash_item(entry: object, category: str) -> StashItem:
    entry = entry if isinstance(entry, dict) else {}
    item = entry.get("item")
    item = item if isinstance(item, dict) else {}
    base = str(item.get("baseType") or item.get("typeLine") or "").strip()
    name = combine_name_base(item.get("name"), base) or "Unknown item"
    listing = entry.get("listing")
    price = listing.get("price") if isinstance(listing, dict) else None
    listed = None
    currency = ""
    listing_error = ""
    if ((listing is not None and not isinstance(listing, dict))
            or (price is not None and not isinstance(price, dict))):
        listing_error = "Invalid listing price"
    elif price and price.get("amount") not in (None, ""):
        try:
            currency = str(price.get("currency") or "").strip().lower()
            amount = float(price.get("amount"))
            if not math.isfinite(amount) or amount <= 0:
                raise ValueError
            listed = amount
        except (TypeError, ValueError, OverflowError):
            listing_error = "Invalid listing price"
    try:
        if not base or base.casefold() == "unknown":
            raise ValueError("Unknown base")
        item_class = ITEM_CLASS_BY_SELECTION[resolve_selection(category)]
        text = render_item_text(item, item_class)
    except (TypeError, ValueError, KeyError, IndexError, AttributeError) as exc:
        return StashItem(name, category, "", listed, currency, str(exc), listing_error)
    return StashItem(name, category, text, listed, currency, listing_error=listing_error)


def load_items(snapshot: StashSnapshot) -> list[StashItem]:
    """Use result once. by_base is a second copy of those same listings."""
    items = []
    for path, _, _ in snapshot.files:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot read StashScrape file {path.name}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("result"), list):
            raise ValueError(f"Missing StashScrape results in {path.name}")
        category = str(data.get("category") or path.parent.name)
        items.extend(_stash_item(entry, category) for entry in data["result"])
    return items
