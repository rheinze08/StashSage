import argparse
import json
from collections import defaultdict
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SOURCE = BASE_DIR / "output" / "trade_api_cache" / "trade_items.json"
DEFAULT_TEMPLATE = BASE_DIR.parent / "short_types.json"
DEFAULT_OUTPUT = BASE_DIR / "data" / "trade_api_types.json"

PARENT_BY_TRADE_GROUP = {
    "accessory": "accessory",
    "armour": "armour",
    "weapon": "weapons",
    "jewel": "jewels",
    "map": "special",
}

DIRS = {
    "amulets": "Amulet",
    "belts": "Belt",
    "rings": "Ring",
    "body_armour": "Body_Armour",
    "boots": "Boots",
    "foci": "Focus",
    "gloves": "Gloves",
    "helmets": "Helmet",
    "quivers": "Quiver",
    "shields": "Shield",
    "jewels": "Jewel",
    "axes": "Axe",
    "bows": "Bow",
    "crossbows": "Crossbow",
    "daggers": "Dagger",
    "flails": "Flail",
    "maces": "Mace",
    "quarterstaves": "Quarterstaff",
    "sceptres": "Sceptre",
    "spears": "Spear",
    "staves": "Staff",
    "swords": "Sword",
    "talismans": "Talisman",
    "traps": "Trap",
    "wands": "Wand",
    "waystones": "Waystone",
    "tablets": "Tablet",
    "uncategorized_accessory": "Accessory",
    "uncategorized_armour": "Armour",
    "uncategorized_weapons": "Weapon",
    "uncategorized_jewels": "Jewels",
}

BODY_ARMOUR_SUFFIXES = (
    "Armour",
    "Coat",
    "Cuirass",
    "Garb",
    "Garment",
    "Jacket",
    "Mail",
    "Mantle",
    "Markings",
    "Plate",
    "Raiment",
    "Regalia",
    "Ringmail",
    "Robe",
    "Vest",
    "Vestments",
)
BOOT_SUFFIXES = (
    "Boots",
    "Caligae",
    "Cuisses",
    "Greaves",
    "Leggings",
    "Sabatons",
    "Sandals",
    "Shoes",
    "Slippers",
)
GLOVE_SUFFIXES = (
    "Bracers",
    "Cuffs",
    "Gauntlets",
    "Gloves",
    "Manchettes",
    "Mitts",
    "Wraps",
)
HELMET_SUFFIXES = (
    "Cap",
    "Circlet",
    "Crown",
    "Greathelm",
    "Helm",
    "Hood",
    "Mask",
    "Tiara",
    "Visor",
    "Visage",
    "Wreath",
)
SHIELD_SUFFIXES = ("Buckler", "Defender", "Fortress", "Shield", "Targe")
WEAPON_SUFFIX_CATEGORY = {
    "Axe": "axes",
    "Blade": "swords",
    "Bow": "bows",
    "Breaker": "daggers",
    "Broadsword": "swords",
    "Cannon": "crossbows",
    "Cinquedea": "daggers",
    "Claymore": "swords",
    "Cleaver": "axes",
    "Club": "maces",
    "Crossbow": "crossbows",
    "Cutlass": "swords",
    "Dagger": "daggers",
    "Dirk": "daggers",
    "Falchion": "swords",
    "Flamberge": "swords",
    "Flail": "flails",
    "Forgehammer": "maces",
    "Fork": "spears",
    "Glaive": "spears",
    "Greataxe": "axes",
    "Greatblade": "swords",
    "Greatclub": "maces",
    "Greatmace": "maces",
    "Greathammer": "maces",
    "Halberd": "spears",
    "Hammer": "maces",
    "Hatchet": "axes",
    "Knife": "daggers",
    "Kopis": "swords",
    "Kris": "daggers",
    "Mace": "maces",
    "Maul": "maces",
    "Messer": "swords",
    "Montante": "swords",
    "Pick": "axes",
    "Shank": "daggers",
    "Shortbow": "bows",
    "Shortsword": "swords",
    "Sabre": "swords",
    "Scimitar": "swords",
    "Sledge": "maces",
    "Staff": "staves",
    "Star": "maces",
    "Talisman": "talismans",
    "Trap": "traps",
    "Quarterstaff": "quarterstaves",
    "Sceptre": "sceptres",
    "Spear": "spears",
    "Greatsword": "swords",
    "Longsword": "swords",
    "Sword": "swords",
    "Wand": "wands",
    "Warpick": "axes",
}


def read_json(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def endswith_any(value, suffixes):
    return any(value.endswith(suffix) for suffix in suffixes)


def classify(group_id, item_type):
    if group_id == "accessory":
        if item_type.endswith("Amulet"):
            return "amulets"
        if item_type.endswith("Chain"):
            return "amulets"
        if item_type.endswith("Belt") or item_type.endswith("Obi"):
            return "belts"
        if item_type.endswith("Ring") or item_type.endswith("Signet") or item_type.endswith("Hoop"):
            return "rings"
        return "uncategorized_accessory"

    if group_id == "armour":
        if item_type.endswith("Focus"):
            return "foci"
        if item_type.endswith("Quiver"):
            return "quivers"
        if endswith_any(item_type, SHIELD_SUFFIXES):
            return "shields"
        if endswith_any(item_type, BOOT_SUFFIXES):
            return "boots"
        if endswith_any(item_type, GLOVE_SUFFIXES) or item_type in {"Fists of Stone", "Tethering Bands"}:
            return "gloves"
        if endswith_any(item_type, HELMET_SUFFIXES):
            return "helmets"
        if endswith_any(item_type, BODY_ARMOUR_SUFFIXES):
            return "body_armour"
        return "uncategorized_armour"

    if group_id == "weapon":
        for suffix, category in WEAPON_SUFFIX_CATEGORY.items():
            if item_type.endswith(suffix):
                return category
        return "uncategorized_weapons"

    if group_id == "map":
        if item_type.startswith("Waystone (Tier "):
            return "waystones"
        if item_type.endswith(" Tablet"):
            return "tablets"
        return None

    if group_id == "jewel":
        return "jewels"

    return f"uncategorized_{group_id}"


def trade_base_types(trade_items):
    for group in trade_items.get("result", []):
        group_id = group.get("id")
        parent = PARENT_BY_TRADE_GROUP.get(group_id)
        if not parent:
            continue
        for entry in group.get("entries", []):
            if entry.get("flags", {}).get("unique"):
                continue
            item_type = entry.get("type")
            if not item_type:
                continue
            yield parent, group_id, item_type


def build_types(source, template):
    trade_items = read_json(source)
    template_data = read_json(template) if template and Path(template).exists() else {}

    entries = defaultdict(lambda: defaultdict(list))
    seen = set()
    for parent, group_id, item_type in trade_base_types(trade_items):
        category = classify(group_id, item_type)
        if category is None:
            continue
        key = (parent, category, item_type)
        if key in seen:
            continue
        seen.add(key)
        entries[parent][category].append({"type": item_type})

    formatted_entries = {}
    for parent in sorted(entries):
        categories = sorted(entries[parent])
        formatted_entries[parent] = {"item_categories": categories}
        for category in categories:
            formatted_entries[parent][category] = sorted(
                entries[parent][category],
                key=lambda row: row["type"],
            )

    used_categories = {
        category
        for parent in formatted_entries.values()
        for category in parent["item_categories"]
    }

    return {
        "price_lists": template_data.get("price_lists", {}),
        "dirs": {category: DIRS.get(category, category) for category in sorted(used_categories)},
        "entries": formatted_entries,
        "source": {
            "trade_items_file": str(source),
            "template_file": str(template) if template else None,
            "unique_entries_excluded": True,
            "included_trade_groups": sorted(PARENT_BY_TRADE_GROUP),
        },
    }


def parse_args():
    parser = argparse.ArgumentParser(
        description="Build scraper types from a saved official PoE2 trade data/items response."
    )
    parser.add_argument("--source", default=str(DEFAULT_SOURCE))
    parser.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    return parser.parse_args()


def main():
    args = parse_args()
    data = build_types(Path(args.source), Path(args.template))
    write_json(Path(args.output), data)
    print(f"Wrote {args.output}")
    for parent, parent_data in data["entries"].items():
        print(f"[{parent}]")
        for category in parent_data["item_categories"]:
            print(f"  {category}: {len(parent_data[category])}")


if __name__ == "__main__":
    main()
