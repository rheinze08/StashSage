"""Format the desktop worker's target and nearest listings for the prediction API."""

from collections import Counter
from functools import cache
import json
import math
from statistics import mean, median

from poe2trade.app import asset_paths
from poe2trade.utils.parse_utils import (
    BOW_DPS_COLUMNS,
    BOW_DPS_ENCODED_PATTERNS,
    DPS_WEAPON_CATEGORIES,
    WAYSTONE_MODEL_PROPERTY_LABELS,
    normalize_item_category,
)


def _key(text):
    return " ".join(text.casefold().split())


@cache
def _icons():
    try:
        path = asset_paths.resolve_asset_file("files", "base_images.json")
        records = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(records, list):
        return {}
    return {_key(row["baseType"]): row for row in records
            if isinstance(row, dict) and isinstance(row.get("baseType"), str)}


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _mod(pattern, value):
    text = str(round(value)) if abs(value - round(value)) < 1e-6 else f"{value:.4g}"
    return {"pattern": pattern, "value": value, "display": pattern.replace("#", text)}


def _item(row, *, target=False):
    name = str(row.get("item") or row.get("item_name") or row.get("Item Name") or row.get("name") or "").strip()
    dps = {field[4:]: value for field in BOW_DPS_COLUMNS
           if field.startswith("dps_") and (value := _number(row.get(field))) is not None}
    weapon = bool(dps) or any(
        normalize_item_category(row.get(field)) in DPS_WEAPON_CATEGORIES
        for field in ("Item Category", "item_category", "category", "base_category", "Item Class", "item_class")
    )
    # The target preserves individual rolls. KNN rows already sum matching rolls.
    if target:
        pairs = ((pattern, row.get(field.removesuffix("pattern") + "value"))
                 for field, pattern in row.items() if "_mod_" in field and field.endswith("_pattern"))
    else:
        pairs = ((field, value) for field, value in row.items() if "#" in field)
    mods = []
    for pattern, raw in pairs:
        value = _number(raw)
        if not value or not pattern or (weapon and _key(pattern) in BOW_DPS_ENCODED_PATTERNS):
            continue
        mods.append(_mod(pattern, value))
    if not target:
        mods.sort(key=lambda mod: (-abs(mod["value"]), mod["pattern"].casefold()))
    mods.extend(_mod(f"{label}: +#%", value) for field, label in WAYSTONE_MODEL_PROPERTY_LABELS.items()
                if (value := _number(row.get(field))) is not None)
    item = dict(item_name=name, mods=mods, price_simple=None, price_display=None, price_exalts=None)
    if target:
        item["source"] = "target"
    elif "stash_name" in row:
        item["stash_name"] = row["stash_name"]
    if dps:
        item["dps"] = dps
    # Several bases have the same last two words, e.g. different Tower Shields.
    words = name.casefold().split()
    for start in range(len(words)):
        icon = _icons().get(" ".join(words[start:]))
        if icon:
            item.update(base_type=icon["baseType"], icon_url=icon.get("icon"), base_category=icon.get("category"))
            break
    return item


def _price(item, row, rates):
    chaos, divine = rates["chaos_to_exalt"], rates["divine_to_exalt"]
    amount = _number(row.get("Price", row.get("price")))
    currency = str(row.get("Currency") or row.get("currency") or "").strip().lower().replace("_", " ")
    exalts = _number(row.get("price_in_exalts", row.get("Price_in_Exalts")))
    if amount is not None and currency:
        item["price_simple"] = f"{round(amount)}{currency[0]}"
        if exalts is None:
            unit = currency.split()[0]
            if unit in {"c", "chaos"}:
                exalts = amount * chaos
            elif unit in {"d", "div", "divine"}:
                exalts = amount * divine
            elif unit in {"e", "ex", "exa", "exalt", "exalts", "exalted"}:
                exalts = amount
    elif exalts is not None:
        item["price_simple"] = f"{round(exalts)}e"
    if exalts is not None:
        item["price_exalts"] = exalts
        item["price_display"] = f"{round(exalts)}e/{round(exalts / chaos)}c/{round(exalts / divine)}d"


def _compare(value, base):
    if base is None:
        return {"status": "missing"}
    delta = value - base
    if abs(delta) <= 1e-6:
        delta = 0.0
    return dict(target_value=base, delta=delta, status="equal" if not delta else "over" if delta > 0 else "under")


def _annotate(item, rolls, target):
    absent = set(rolls)
    stronger = weaker = 0
    for mod in item["mods"]:
        key = _key(mod["pattern"])
        absent.discard(key)
        comparison = mod["comparison"] = _compare(mod["value"], rolls.get(key))
        stronger += comparison["status"] in {"over", "missing"}
        weaker += comparison["status"] == "under"
    if rolls:
        weaker += len(absent)
        relation = "similar" if stronger == weaker else "stronger" if stronger > weaker else "weaker"
        item["relation_to_target"] = dict(relation=relation, stronger_mods=stronger, weaker_mods=weaker)
    for stat, value in item.get("dps", {}).items():
        if stat in target.get("dps", {}):
            item["dps"][stat] = dict(value=value, comparison=_compare(value, target["dps"][stat]))


def _summary(neighbors, prediction):
    summary = {"count": len(neighbors)}
    prices = [item["price_exalts"] for item in neighbors if item["price_exalts"] is not None]
    if not prices:
        return summary
    middle = median(prices)
    summary.update(median=middle, mean=mean(prices))
    if middle <= 0 or prediction <= 0:
        return summary
    relations = Counter(stronger=0, weaker=0, similar=0)
    similar = []
    for item in neighbors:
        if "relation_to_target" in item:
            relation = item["relation_to_target"]["relation"]
            relations[relation] += 1
            if relation == "similar" and item["price_exalts"] is not None:
                similar.append(item["price_exalts"])
    ratio = middle / prediction
    summary.update(prediction_exalts=prediction, median_to_prediction=round(ratio, 2),
                   agrees_with_prediction=1 / 3 <= ratio <= 3, relations=dict(relations))
    if similar:
        summary["similar_median"] = median(similar)
    if not summary["agrees_with_prediction"]:
        value = f"{middle:,.0f}e" if middle >= 100 else f"{middle:,.2f}e"
        gap = f"{ratio:,.0f}x" if ratio > 1 else "well under"
        note = f"The comps' median ({value}) is {gap} this estimate."
        direction = "stronger" if ratio > 1 else "weaker"
        if relations[direction]:
            note += f" {relations[direction]} of {relations.total()} roll {direction} mods than this item."
        summary["note"] = note
    return summary


def prediction_items(target: dict, rows: list[dict], rates: dict, prediction: float) -> tuple[dict, dict]:
    """Use the selected model's rates for every comparable in the response."""
    target_item = _item(target, target=True)
    rolls = Counter()
    for mod in target_item["mods"]:
        rolls[_key(mod["pattern"])] += mod["value"]
    neighbors = []
    for row in rows[:3]:
        item = _item(row)
        _price(item, row, rates)
        _annotate(item, rolls, target_item)
        neighbors.append(item)
    return target_item, {"summary": _summary(neighbors, prediction), "neighbors": neighbors}
