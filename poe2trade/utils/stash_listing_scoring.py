"""Score a user's own trade-API listings for the mobile stash scrape.

The Android companion (``mobile/android``) searches the public trade API for
the user's listings on the phone's own connection and posts the fetch results
here verbatim, one stash-scrape selection at a time. See
``docs/MOBILE_STASH_SCRAPE.md`` for the endpoint contract.

Why this does not reuse the desktop stash scrape path: ``scrape_stash_utils``
and ``score_super_utils`` are file-based, write scoring output into one shared
directory (unsafe for concurrent server requests), bucket against the scraped
batch itself, and neither is synced to ``StashSage_Serve``. Instead each
listing is rendered to the advanced-copy item text (Ctrl+Alt+C) that the
hotkey overlay and ``/predict`` already parse, and scored through that same
per-item path. A phone row therefore reads what the overlay or the Discord bot
would say for the same item.

This module must stay importable without the model stack: the desktop scrape
imports its name/regex helpers, and ``gui_utils`` is only loaded by
``default_predictor``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from poe2trade.utils.parse_utils import _mod_entry_text, clean_mod_text

# One request carries one fetch-and-score chunk from the phone. The trade API
# fetches ten listings per call, so this is ten fetch batches.
MAX_LISTINGS_PER_REQUEST = 100

DIVIDER = "--------"

# Stash-scrape selection name -> the "Item Class:" line a game copy of that
# item carries. Keys mirror ``scrape_stash_utils.STASH_SCRAPE_SELECTIONS``
# (``tests/test_stash_listing_scoring.py`` fails if they drift) and the
# Kotlin copy in ``mobile/android/core``. Values only need to normalise to
# the right model category in ``gui_utils.parse_copied_item_text``; jewel and
# tablet subtypes are then inferred from the base-type line.
ITEM_CLASS_BY_SELECTION: Dict[str, str] = {
    "Chest": "Body Armours",
    "Boots": "Boots",
    "Gloves": "Gloves",
    "Helmet": "Helmets",
    "Belt": "Belts",
    "Ring": "Rings",
    "Amulet": "Amulets",
    "Wand": "Wands",
    "Sceptre": "Sceptres",
    "Staff": "Staves",
    "Bow": "Bows",
    "Crossbow": "Crossbows",
    "Mace_One_Hand_Mace": "One Hand Maces",
    "Mace_Two_Hand_Mace": "Two Hand Maces",
    "Sword_One_Hand_Sword": "One Hand Swords",
    "Sword_Two_Hand_Sword": "Two Hand Swords",
    "Dagger": "Daggers",
    "Trap": "Traps",
    "Quarterstaff": "Quarterstaves",
    "Spear": "Spears",
    "Talisman": "Talismans",
    "Emerald": "Jewels",
    "Ruby": "Jewels",
    "Sapphire": "Jewels",
    "Quiver": "Quivers",
    "Tablet_Abyss": "Tablets",
    "Tablet_Breach": "Tablets",
    "Tablet_Delirium": "Tablets",
    "Tablet_Expedition": "Tablets",
    "Tablet_Irradiated": "Tablets",
    "Tablet_Overseer": "Tablets",
    "Tablet_Ritual": "Tablets",
    "Tablet_Temple": "Tablets",
    "Tablet_Ultimatum": "Tablets",
    "Waystone": "Waystones",
    "Shield": "Shields",
    "Buckler": "Bucklers",
    "Focus": "Foci",
}

# Desktop ``stash_scrape_summary.csv`` columns, in order, followed by the
# fields only the mobile response carries.
SUMMARY_COLUMNS = (
    "category", "segment", "item",
    "regex",
    "price", "currency", "pred_xgb",
    "bucket_label", "knn_median", "knn_mean",
    "stash_name", "stash_x", "stash_y",
)
RESPONSE_ROW_COLUMNS = ("listing_id", *SUMMARY_COLUMNS, "price_exalts", "error")

_RARITY_BY_FRAME_TYPE = {0: "Normal", 1: "Magic", 2: "Rare", 3: "Unique"}
_ELEMENT_BY_VALUE_TYPE = {4: "fire", 5: "cold", 6: "lightning"}
_AUGMENTED_VALUE_TYPE = 1
_RX_TIER = re.compile(r"^\s*([PS])(\d+)\s*$", re.I)

# Explicit-affix groups in the order a game copy prints them. The header kind
# routes each line to the explicit slot in ``parse_copied_item_text``.
_EXPLICIT_GROUPS = (
    ("fracturedMods", "fractured", "Fractured "),
    ("explicitMods", "explicit", ""),
    ("desecratedMods", "desecrated", "Desecrated "),
)


# =============================================================================
# Display helpers shared with the desktop stash scrape
# =============================================================================

def fix_encoding(value: object) -> str:
    """Repair one or more rounds of UTF-8 text decoded as Windows-1252."""
    if value is None:
        return ""
    s = str(value)
    if not s:
        return ""
    markers = ("Ã", "Â", "â", "ð", "�")

    def corruption_score(text: str) -> int:
        return sum(text.count(marker) for marker in markers)

    current = s
    for _ in range(3):
        try:
            candidate = current.encode("cp1252").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            break
        if corruption_score(candidate) >= corruption_score(current):
            break
        current = candidate
    return current


def combine_name_base(name: object, base: object) -> str:
    """Concatenate 'name' and 'base' for display; avoid duplicates."""
    n = fix_encoding(name).strip()
    b = fix_encoding(base).strip()
    if n and b and n.lower() != b.lower():
        return f"{n} — {b}"
    return n or b


def item_name_regex(item_name: object) -> str:
    """Build a case-insensitive-friendly stash search regex from an item name.

    The exported pattern is lowercase and preserves the words before the
    name/base separator, e.g. ``Honour Clutches -- Knightly Mitts`` becomes
    ``^(honour.*clutches).*``.
    """
    text = fix_encoding(item_name).strip().lower()
    # The base type follows the name/base separator in aggregate item displays.
    text = re.split(r"(?:--+|[\u2013\u2014])", text, maxsplit=1)[0]
    # The display name may contain either a normal dash separator or the
    # mojibake form used by older exported summaries; neither is item text.
    text = re.sub(r"(?:--+|[\u2013\u2014]|â€“|â€”)", " ", text)
    words = re.findall(r"[\w]+", text, flags=re.UNICODE)
    if not words:
        return ""
    return "^(" + ".*".join(words) + ").*"


# =============================================================================
# Trade-API item -> advanced-copy item text
# =============================================================================

def _clean(text: object) -> str:
    """Clean mod text exactly as the training parser does."""
    return re.sub(r"\s+", " ", clean_mod_text(str(text or ""))).strip()


def _clean_label(text: object) -> str:
    """Strip ``[tag|Display]`` markup from a property name, keeping its case.

    ``clean_mod_text`` rewrites some tags to lowercase phrases, which is right
    for mods (patterns are case-folded) but not for a property label.
    """
    out = re.sub(r"\[([^\[\]\|]+)\|([^\[\]\|]+)\]", r"\2", str(text or ""))
    out = re.sub(r"\[([^\[\]\|]+)\]", r"\1", out)
    return re.sub(r"\s+", " ", out).strip()


def _mod_lines(mods: object) -> List[List[str]]:
    """Return one list of cleaned display lines per mod entry."""
    out: List[List[str]] = []
    for mod in mods or []:
        text = _mod_entry_text(mod)
        if not text:
            out.append([])
            continue
        out.append([_clean(line) for line in str(text).splitlines() if _clean(line)])
    return out


def _value_type(pair: Sequence[Any]) -> Optional[int]:
    try:
        return int(pair[1])
    except (IndexError, TypeError, ValueError):
        return None


def _property_lines(item: Mapping[str, Any]) -> List[str]:
    lines: List[str] = []
    for prop in item.get("properties") or []:
        if not isinstance(prop, Mapping):
            continue
        name = _clean_label(prop.get("name"))
        values = [v for v in (prop.get("values") or []) if isinstance(v, (list, tuple)) and v]
        if not name or not values:
            # Valueless properties are class labels ("One Hand Mace"), not stats.
            continue
        if name.lower() == "elemental damage":
            parts = []
            for pair in values:
                element = _ELEMENT_BY_VALUE_TYPE.get(_value_type(pair) or -1)
                parts.append(f"{pair[0]} ({element})" if element else str(pair[0]))
            lines.append(f"{name}: {', '.join(parts)}")
            continue
        if "{0}" in name:
            text = name
            for idx, pair in enumerate(values):
                text = text.replace(f"{{{idx}}}", str(pair[0]))
            lines.append(text)
            continue
        rendered = [
            f"{pair[0]} (augmented)" if _value_type(pair) == _AUGMENTED_VALUE_TYPE else str(pair[0])
            for pair in values
        ]
        lines.append(f"{name}: {', '.join(rendered)}")
    return lines


def _affix_meta(
    extended: Mapping[str, Any],
    hash_key: str,
    line_count: int,
) -> List[tuple[Optional[int], Optional[Mapping[str, Any]]]]:
    """Map each mod line of one group to its ``extended.mods`` entry, if known.

    ``extended.hashes.<group>`` holds one ``[stat_hash, [mod indices]]`` pair
    per mod line; lines of a hybrid affix share a mod index. Anything
    malformed or misaligned yields ``(None, None)`` for every line, and the
    renderer falls back to a side-neutral header per line.
    """
    unknown: List[tuple[Optional[int], Optional[Mapping[str, Any]]]] = [(None, None)] * line_count
    hashes_by_group = extended.get("hashes") if isinstance(extended, Mapping) else None
    hashes = hashes_by_group.get(hash_key) if isinstance(hashes_by_group, Mapping) else None
    mods_by_group = extended.get("mods") if isinstance(extended, Mapping) else None
    if not isinstance(hashes, list) or len(hashes) != line_count or not isinstance(mods_by_group, Mapping):
        return unknown
    metas = mods_by_group.get(hash_key)
    if not isinstance(metas, list):
        metas = mods_by_group.get("explicit")
    if not isinstance(metas, list):
        return unknown
    out: List[tuple[Optional[int], Optional[Mapping[str, Any]]]] = []
    for entry in hashes:
        try:
            idx = int(entry[1][0])
            meta = metas[idx]
        except (IndexError, KeyError, TypeError, ValueError):
            return unknown
        out.append((idx, meta if isinstance(meta, Mapping) else None))
    return out


def _explicit_header(prefix_word: str, meta: Optional[Mapping[str, Any]]) -> str:
    tier = _RX_TIER.match(str((meta or {}).get("tier") or ""))
    if not tier:
        if prefix_word:
            return "{ " + prefix_word + "Modifier }"
        return "{ Explicit Modifier }"
    side = "Prefix" if tier.group(1).upper() == "P" else "Suffix"
    name = _clean((meta or {}).get("name"))
    named = f' "{name}"' if name else ""
    return "{ " + f"{prefix_word}{side} Modifier{named} (Tier: {int(tier.group(2))})" + " }"


def _explicit_section(item: Mapping[str, Any]) -> List[str]:
    extended = item.get("extended") if isinstance(item.get("extended"), Mapping) else {}
    lines: List[str] = []
    for list_key, hash_key, prefix_word in _EXPLICIT_GROUPS:
        per_mod = _mod_lines(item.get(list_key))
        previous: Optional[int] = None
        for mod_lines, (idx, meta) in zip(per_mod, _affix_meta(extended, hash_key, len(per_mod))):
            if not mod_lines:
                continue
            # A hybrid affix prints several lines under one header.
            if idx is None or idx != previous:
                lines.append(_explicit_header(prefix_word, meta))
            previous = idx
            lines.extend(mod_lines)
    return lines


def _tagged_section(mods: object, tag: str) -> List[str]:
    return [f"{line} ({tag})" for lines in _mod_lines(mods) for line in lines]


def _granted_skill_lines(item: Mapping[str, Any]) -> List[str]:
    lines: List[str] = []
    for skill in item.get("grantedSkills") or []:
        if not isinstance(skill, Mapping):
            continue
        values = skill.get("values") or []
        label = values[0][0] if values and isinstance(values[0], (list, tuple)) and values[0] else None
        text = _clean(label)
        if not text:
            continue
        if not text.lower().startswith("grants skill"):
            text = f"Grants Skill: {text}"
        lines.append(text)
    return lines


def render_item_text(item: Mapping[str, Any], item_class: str) -> str:
    """Render one trade-API ``item`` object as advanced-copy item text.

    The layout mirrors what the game puts on the clipboard: class and rarity,
    name lines, properties, sockets, ``Item Level`` (the parser's meta/mod
    split, so it is always written), then rune/enchant, implicit, and
    explicit sections, and the status footers.
    """
    rarity = str(item.get("rarity") or "").strip().title()
    if not rarity:
        try:
            rarity = _RARITY_BY_FRAME_TYPE.get(int(item.get("frameType")), "Rare")
        except (TypeError, ValueError):
            rarity = "Rare"
    name = fix_encoding(item.get("name")).strip()
    base = fix_encoding(item.get("baseType") or item.get("typeLine")).strip()

    sections: List[List[str]] = [[f"Item Class: {item_class}", f"Rarity: {rarity}"]]
    sections[0].extend(line for line in (name, base) if line)

    props = _property_lines(item)
    if props:
        sections.append(props)
    sockets = item.get("sockets") or []
    if isinstance(sockets, list) and sockets:
        sections.append(["Sockets: " + " ".join("S" for _ in sockets)])
    try:
        ilvl = int(item.get("ilvl") or item.get("itemLevel") or 0)
    except (TypeError, ValueError):
        ilvl = 0
    sections.append([f"Item Level: {ilvl}"])

    for block in (
        _tagged_section(item.get("enchantMods"), "enchant"),
        _tagged_section(item.get("runeMods"), "rune"),
        _granted_skill_lines(item),
    ):
        if block:
            sections.append(block)
    implicit = [line for lines in _mod_lines(item.get("implicitMods")) for line in lines]
    if implicit:
        sections.append(["{ Implicit Modifier }", *implicit])
    explicit = _explicit_section(item)
    if explicit:
        sections.append(explicit)

    footer = [
        label
        for flag, label in (("corrupted", "Corrupted"), ("sanctified", "Sanctified"), ("fractured", "Fractured Item"))
        if item.get(flag)
    ]
    if footer:
        sections.append(footer)
    return f"\n{DIVIDER}\n".join("\n".join(block) for block in sections) + "\n"


# =============================================================================
# Scoring
# =============================================================================

@dataclass(frozen=True)
class ItemPrediction:
    """What one item's pricing returns; every price is in exalts."""

    pred_xgb: Optional[float]
    bucket_label: str = ""
    knn_median: Optional[float] = None
    knn_mean: Optional[float] = None
    segment: str = "global"
    currency_conversions: Optional[Mapping[str, Any]] = None


Predictor = Callable[[str], ItemPrediction]


def _finite(value: object) -> Optional[float]:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _neighbor_stats(neighbors: Any) -> tuple[Optional[float], Optional[float]]:
    """Return (median, mean) of the neighbours' exalt prices."""
    column = getattr(neighbors, "get", lambda *_: None)("price_in_exalts")
    if column is None:
        return None, None
    values = sorted(v for v in (_finite(x) for x in list(column)) if v is not None)
    if not values:
        return None, None
    mid = len(values) // 2
    median = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0
    return median, sum(values) / len(values)


def default_predictor(text: str) -> ItemPrediction:
    """Price one item through the overlay's own path with the default models.

    ``StashSage_Serve`` passes its own predictor instead, bound to the model
    set of the requested league, exactly as its ``/predict`` route does.
    """
    from poe2trade.utils import gui_utils

    prepared = gui_utils.prepare_item_features(text)
    if not prepared.model_supported:
        raise ValueError(prepared.unsupported_reason or "No model supports this item.")
    segment = prepared.segment or "global"
    result = gui_utils.call_super_prepared(prepared) or {}
    xgb = result.get("xgboost") if isinstance(result.get("xgboost"), Mapping) else {}
    pred = _finite((result.get("predictions") or {}).get("xgb"))
    knn_median = knn_mean = None
    try:
        _features, neighbors = gui_utils.call_unsuper_prepared(prepared)
        knn_median, knn_mean = _neighbor_stats(neighbors)
    except FileNotFoundError:
        pass
    return ItemPrediction(
        pred_xgb=pred,
        bucket_label=str(xgb.get("bucket") or result.get("bucket") or ""),
        knn_median=knn_median,
        knn_mean=knn_mean,
        segment=str(result.get("segment") or segment),
        currency_conversions=result.get("currency_conversions"),
    )


def price_in_exalts(
    amount: object,
    currency: object,
    conversions: Optional[Mapping[str, Any]],
) -> Optional[float]:
    """Convert a listed price with the rates the answering model was trained at."""
    value = _finite(amount)
    if value is None:
        return None
    cur = str(currency or "").strip().lower()
    if cur in {"exalted", "exalt", "exalts", "ex", "exalted orb"}:
        return value
    key = {
        "divine": "divine_to_exalt", "div": "divine_to_exalt", "divine orb": "divine_to_exalt",
        "chaos": "chaos_to_exalt", "chaos orb": "chaos_to_exalt",
    }.get(cur)
    rate = _finite((conversions or {}).get(key)) if key else None
    return value * rate if rate is not None else None


def _round(value: Optional[float]) -> Optional[int]:
    return None if value is None else int(round(max(0.0, value)))


def resolve_selection(selection: object) -> str:
    """Return the canonical selection key for ``selection`` (case-insensitive)."""
    wanted = str(selection or "").strip().lower()
    for key in ITEM_CLASS_BY_SELECTION:
        if key.lower() == wanted:
            return key
    raise ValueError(f"Unknown stash scrape selection: {selection!r}")


def _listing_row(entry: Mapping[str, Any], selection_key: str) -> Dict[str, Any]:
    item = entry.get("item") if isinstance(entry.get("item"), Mapping) else {}
    listing = entry.get("listing") if isinstance(entry.get("listing"), Mapping) else {}
    price = listing.get("price") if isinstance(listing.get("price"), Mapping) else {}
    stash = listing.get("stash") if isinstance(listing.get("stash"), Mapping) else {}
    display = combine_name_base(item.get("name"), item.get("baseType") or item.get("typeLine"))
    return {
        "listing_id": str(entry.get("id") or ""),
        # The desktop summary writes the selection key here, not its display
        # name: run_stash_scrape hands ``sel_name`` to the category writer.
        # Matching it keeps a phone run's Category filter in the desktop
        # viewer identical to a desktop run's.
        "category": selection_key,
        "segment": "",
        "item": display,
        "regex": item_name_regex(display),
        # Keep unpriced listings blank; zero would read as a real asking price.
        "price": _finite(price.get("amount")),
        "currency": str(price.get("currency") or ""),
        "pred_xgb": None,
        "bucket_label": "",
        "knn_median": None,
        "knn_mean": None,
        "stash_name": fix_encoding(stash.get("name")),
        "stash_x": stash.get("x"),
        "stash_y": stash.get("y"),
        "price_exalts": None,
        "error": None,
    }


def score_listings(
    selection: object,
    listings: object,
    *,
    predictor: Optional[Predictor] = None,
    max_listings: int = MAX_LISTINGS_PER_REQUEST,
) -> Dict[str, Any]:
    """Score one selection's trade-API fetch results.

    ``listings`` are the ``result`` entries of trade fetch responses, passed
    through unmodified. Returns ``{"selection", "rows", "scored", "unscored"}``;
    every row has ``RESPONSE_ROW_COLUMNS``. A listing that cannot be priced
    is kept with blank model columns and an ``error``, as the desktop keeps
    unscored rows. Raises ``ValueError`` for a request the caller should
    reject outright (HTTP 400).
    """
    key = resolve_selection(selection)
    if not isinstance(listings, list):
        raise ValueError("listings must be a list of trade fetch results")
    if len(listings) > max_listings:
        raise ValueError(f"at most {max_listings} listings per request (got {len(listings)})")
    predict = predictor or default_predictor
    item_class = ITEM_CLASS_BY_SELECTION[key]

    rows: List[Dict[str, Any]] = []
    scored = 0
    for entry in listings:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("item"), Mapping):
            raise ValueError("each listing must be a trade fetch result with an 'item' object")
        row = _listing_row(entry, key)
        try:
            result = predict(render_item_text(entry["item"], item_class))
        except Exception as exc:  # one bad item never sinks the batch
            row["error"] = str(exc) or type(exc).__name__
            rows.append(row)
            continue
        # Text columns are always strings: a null here fails the phone's
        # decoding of the whole response, not just this row.
        row["segment"] = str(result.segment or "")
        row["pred_xgb"] = _round(_finite(result.pred_xgb))
        row["bucket_label"] = str(result.bucket_label or "")
        row["knn_median"] = _round(_finite(result.knn_median))
        row["knn_mean"] = _round(_finite(result.knn_mean))
        exalts = price_in_exalts(row["price"], row["currency"], result.currency_conversions)
        row["price_exalts"] = None if exalts is None else round(exalts, 2)
        if row["pred_xgb"] is None:
            row["error"] = "No supervised model answered for this item."
        else:
            scored += 1
        rows.append(row)
    return {
        "selection": key,
        "rows": rows,
        "scored": scored,
        "unscored": len(rows) - scored,
    }
