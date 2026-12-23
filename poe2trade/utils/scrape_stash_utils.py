# -*- coding: utf-8 -*-
"""
Clean, robust Path of Exile 2 trade scraper with fixed endpoints, retries,
and safe dataframe assembly.

Public entry: run_stash_scrape(username, save_location, item_categories=None, ...)

Current tweaks:
- Item name = concatenation of 'name' and 'base' (with smart formatting).
- Removed 'adjustment' column from outputs.
- Added search_wait control (default 120s) + printed wait message before next search.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ----- external utilities (contracts assumed unchanged) ----------------------
from poe2trade.utils import parse_utils, ml_unsuper_utils, stash_listing_scoring
from poe2trade import poe2trade_root, chaos_exalt, divine_exalt, buyout_only  # noqa: F401

# =============================================================================
# Configuration & Constants
# =============================================================================

DEFAULT_REALM = "poe2"
# Historical fallback league, used only when no model-set league can be
# resolved (a flat/legacy install, or the config is unreadable). Normal runs
# follow whichever league the user has selected -- see _active_trade_league_name.
DEFAULT_LEAGUE_NAME = "Conquerors of Wraeclast"
DEFAULT_LEAGUE_SLUG = quote(DEFAULT_LEAGUE_NAME, safe="")  # URL-encoded
API_SEARCH_URL = f"https://www.pathofexile.com/api/trade2/search/{DEFAULT_REALM}/{DEFAULT_LEAGUE_SLUG}"
API_FETCH_BASE = "https://www.pathofexile.com/api/trade2/fetch/"
API_FILTERS_URL = "https://www.pathofexile.com/api/trade2/data/filters"

DEFAULT_TIMEOUT = 30  # seconds
FILTER_METADATA_TIMEOUT = 10  # metadata is optional; cached/bundled data is the fallback
MAX_BATCH_SIZE = 10
MAX_CONCURRENCY = 10
FETCH_BATCH_MAX_ATTEMPTS = 3
FETCH_BATCH_RETRY_BASE_DELAY = 1.0
FETCH_BATCH_RETRY_MAX_DELAY = 15.0

RETRY_TOTAL = 5
RETRY_BACKOFF_FACTOR = 0.6
RETRY_STATUSES = (429, 500, 502, 503, 504)

USER_AGENT_TEMPLATE = "poe2trade-app/0.3.1 by {username} i<3ggg"
DEFAULT_CURRENCY = "chaos"

# 👉 Tweak this easily:
SEARCH_WAIT_DEFAULT = 120  # seconds between POST/search requests
_LISTING_TYPE_OPTIONS: dict[str, tuple[str, Optional[str]]] = {
    "all": ("available", "any"),
    # Merchant mode narrows stash/status availability, but must not exclude
    # unpriced records. Sale type is therefore intentionally "any" here too.
    "merchant": ("securable", "any"),
}

# =============================================================================
# Helpers
# =============================================================================

def _ts() -> str:
    return time.strftime("%H:%M:%S")

def _print(*args, **kwargs):
    print(*args, **kwargs)


def _exception_detail(exc: Exception) -> str:
    """Include the useful HTTP response detail in scrape progress logs."""
    response = getattr(exc, "response", None)
    if response is None:
        return str(exc)
    status = getattr(response, "status_code", "?")
    body = str(getattr(response, "text", "") or "").strip().replace("\n", " ")
    if len(body) > 300:
        body = body[:300] + "…"
    return f"HTTP {status}: {body}" if body else f"HTTP {status}: {exc}"


def _is_empty_listing_error(exc: Exception) -> bool:
    """Return True only for an API response that explicitly means no matches."""
    response = getattr(exc, "response", None)
    if response is None:
        return False
    status = getattr(response, "status_code", None)
    body = str(getattr(response, "text", "") or "").lower()
    if status == 404:
        return True
    return any(
        phrase in body
        for phrase in (
            "no results",
            "no matches",
            "no listed items",
            "no items found",
            "empty result",
        )
    )


def _is_cloudflare_block_error(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if response is None or getattr(response, "status_code", None) != 403:
        return False
    body = str(getattr(response, "text", "") or "").lower()
    return "cloudflare" in body or "just a moment" in body

def _temp_sibling(path: Path) -> Path:
    return path.with_name(f"{path.stem}.tmp-{os.getpid()}-{random.randrange(1_000_000_000):09d}{path.suffix}")

def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _temp_sibling(path)
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass

def _atomic_write_csv(df: pd.DataFrame, path: Path, **kwargs) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _temp_sibling(path)
    try:
        df.to_csv(tmp, **kwargs)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass

def _atomic_copy_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = _temp_sibling(dest)
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _trade_filter_cache_path() -> Path:
    """Return a writable per-user location for last-known-good trade filters."""
    try:
        from poe2trade.app import config_manager

        root = config_manager._user_config_dir()
    except Exception:
        root = Path.home() / ".StashSage"
    return root / "trade_filter_metadata.json"


def _active_trade_league_name() -> str:
    """Trade league the currently selected model set was trained for.

    Mirrors the prediction UI's own league resolution
    (asset_paths.active_model_set), so stash scrape searches the same
    official trade league the user is pricing predictions against instead of
    always the historical default. Falls back to DEFAULT_LEAGUE_NAME for a
    flat/legacy install with no named set, or if config/metadata can't be read.
    """
    try:
        from poe2trade.app import asset_paths

        set_id = asset_paths.active_model_set()
        if set_id and set_id != asset_paths.DEFAULT_MODEL_SET:
            meta = asset_paths.model_set_metadata(set_id)
            league = str(meta.get("league") or meta.get("label") or "").strip()
            if league:
                return league
        league = asset_paths.bundled_set_league()
        if league:
            return league
    except Exception:
        pass
    return DEFAULT_LEAGUE_NAME

def _create_run_directory(output_root: Path, now: Optional[datetime] = None) -> Path:
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    base = output_root / f"stash_scrape_{stamp}"
    candidate = base
    counter = 2
    while True:
        try:
            candidate.mkdir(parents=True, exist_ok=False)
            return candidate
        except FileExistsError:
            candidate = output_root / f"{base.name}_{counter}"
            counter += 1

def _load_matrix_utils():
    try:
        from poe2trade.utils import matrix_utils
    except ImportError as exc:
        raise RuntimeError(
            "Feature matrix generation is unavailable because "
            "poe2trade.utils.matrix_utils is missing from this build."
        ) from exc
    return matrix_utils

def _normalize_listing_type(value: object) -> Tuple[str, str, str]:
    key = str(value or "merchant").strip().lower()
    try:
        status_option, sale_type_option = _LISTING_TYPE_OPTIONS[key]
        return key, status_option, sale_type_option
    except KeyError as exc:
        valid = ", ".join(sorted(_LISTING_TYPE_OPTIONS))
        raise ValueError(f"Unsupported listing type {value!r}; expected one of: {valid}") from exc

def _norm_text(v: object) -> str:
    return "" if v is None else str(v).strip().lower()

def _norm_price(v: object) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    try:
        return f"{float(v):.6f}"
    except (TypeError, ValueError):
        t = str(v).strip()
        try:
            return f"{float(t):.6f}"
        except (TypeError, ValueError):
            return t.lower()

_PRICE_FROM_STRING_RE = re.compile(
    r"(?:~\w+\s+)?(?P<amount>\d+(?:\.\d+)?)(?:\s*(?P<currency>[A-Za-z_]+))?",
    re.IGNORECASE,
)

_CURRENCY_TO_EXALT: Dict[str, float] = {
    "exa": 1.0, "exalt": 1.0, "exalted": 1.0, "exalted orb": 1.0, "exalted_orb": 1.0,
    "chaos": chaos_exalt, "chaos orb": chaos_exalt, "chaos_orb": chaos_exalt, "c": chaos_exalt,
    "divine": divine_exalt, "divine orb": divine_exalt, "divine_orb": divine_exalt, "d": divine_exalt,
}

def _price_to_exalt(amount: object, currency: object) -> Optional[float]:
    if amount is None:
        return None
    try:
        numeric = float(amount)
    except (TypeError, ValueError):
        try:
            numeric = float(str(amount).strip())
        except (TypeError, ValueError):
            m = _PRICE_FROM_STRING_RE.search(str(amount or "").strip())
            if not m:
                return None
            numeric = float(m.group("amount"))
            currency = currency or m.group("currency") or ""
    cur_key = str(currency or "").strip().lower()
    if cur_key in {"ex", "exa", "exalt", "exalted", "exalts"}:
        cur_key = "exalt"
    elif cur_key in {"c", "cha", "chaos"}:
        cur_key = "chaos"
    elif cur_key in {"d", "div", "divine"}:
        cur_key = "divine"
    mult = _CURRENCY_TO_EXALT.get(cur_key, 1.0 if not cur_key else None)
    if mult is None:
        cleaned = cur_key.replace("_", " ").replace("orbs", "orb").strip()
        mult = _CURRENCY_TO_EXALT.get(cleaned, 1.0)
    return float(numeric) * float(mult)

def _neighbor_price_stats(neighbors: Optional[pd.DataFrame]) -> Tuple[Optional[float], Optional[float]]:
    if neighbors is None or neighbors.empty:
        return None, None
    if "price_in_exalts" in neighbors.columns:
        exalts = pd.to_numeric(neighbors["price_in_exalts"], errors="coerce").dropna()
        if not exalts.empty:
            return float(exalts.mean()), float(exalts.median())
    prices = neighbors.get("price", [])
    currs = neighbors.get("currency", [""] * len(neighbors))
    exalts = []
    for amt, cur in zip(prices, currs):
        ex = _price_to_exalt(amt, cur)
        if ex is not None and not pd.isna(ex):
            exalts.append(float(ex))
    if not exalts:
        return None, None
    series = pd.Series(exalts)
    return float(series.mean()), float(series.median())

def _round_to_int_or_none(value: object) -> Optional[int]:
    if pd.isna(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        try:
            number = float(str(value).strip())
        except (TypeError, ValueError):
            return None
    if pd.isna(number):
        return None
    return int(round(number))

def _clamp_non_negative_float(value: object) -> float:
    if value is None:
        return float("nan")
    try:
        number = float(value)
    except (TypeError, ValueError):
        try:
            number = float(str(value).strip())
        except (TypeError, ValueError):
            return float("nan")
    if pd.isna(number):
        return float("nan")
    return max(0.0, number)

def _normalize_numeric_sequence(values, n: int, *, fill_value: Optional[float] = None) -> List[float]:
    """
    Coerce a collection (or scalar) to a numeric list of length n.
    When fill_value is provided, missing entries are replaced with it;
    otherwise NaNs are preserved.
    """
    seq = _ensure_len(values, n, default=float("nan"))
    numeric = pd.to_numeric(pd.Series(seq), errors="coerce")
    if fill_value is not None:
        numeric = numeric.fillna(fill_value)
    return numeric.tolist()

def _normalize_str_sequence(values, n: int, *, default: str = "") -> List[str]:
    seq = _ensure_len(values, n, default=default)
    out: List[str] = []
    for val in seq:
        if pd.isna(val):
            out.append(default)
        else:
            out.append(_fix_encoding(val))
    return out

def _ensure_len(value, n: int, default=""):
    """
    Ensure a list-like or scalar becomes a list of length n.
    """
    if isinstance(value, pd.Series):
        value = value.tolist()
    if isinstance(value, (list, tuple)):
        if len(value) == n:
            return list(value)
        if len(value) == 0:
            return [default] * n
        try:
            u = pd.unique(pd.Series(value).astype(str).dropna())
            fill = str(u[0]) if len(u) == 1 else default
        except Exception:
            fill = default
        return [fill] * n
    return [value if value is not None else default] * n

def _segment_from_filename(p: Path, model_cat_norm: str) -> str:
    stem = p.stem.replace("_scoring", "")
    if stem == model_cat_norm:
        return "global"
    pref = f"{model_cat_norm}_"
    return stem[len(pref):] if stem.startswith(pref) else stem

# The display helpers live in stash_listing_scoring so the mobile scrape's
# rows (scored server-side) carry the same item names and stash-search regex.
_fix_encoding = stash_listing_scoring.fix_encoding


_combine_name_base = stash_listing_scoring.combine_name_base
_item_name_regex = stash_listing_scoring.item_name_regex

# =============================================================================
# Selections
# =============================================================================

STASH_SCRAPE_SELECTIONS: List[Dict[str, object]] = [
    {"name": "Chest",  "category_option": "armour.chest", "category_labels": ("Body Armour", "Chest Armour")},
    {"name": "Boots",  "category_option": "armour.boots", "category_labels": ("Boots",)},
    {"name": "Gloves", "category_option": "armour.gloves", "category_labels": ("Gloves",)},
    {"name": "Helmet", "category_option": "armour.helmet", "category_labels": ("Helmet", "Helmets")},
    {"name": "Belt",   "category_option": "accessory.belt", "category_labels": ("Belt", "Belts")},
    {"name": "Ring",   "category_option": "accessory.ring", "category_labels": ("Ring", "Rings")},
    {"name": "Amulet", "category_option": "accessory.amulet", "category_labels": ("Amulet", "Amulets")},
    {"name": "Wand",   "category_option": "weapon.wand", "category_labels": ("Wand", "Wands")},
    {"name": "Sceptre","category_option": "weapon.sceptre", "category_labels": ("Sceptre", "Sceptres")},
    {"name": "Staff",  "category_option": "weapon.staff", "category_labels": ("Staff", "Staves")},
    {"name": "Bow",    "category_option": "weapon.bow", "category_labels": ("Bow", "Bows")},
    {"name": "Crossbow", "category_option": "weapon.crossbow", "category_labels": ("Crossbow", "Crossbows")},
    {
        "name": "Mace_One_Hand_Mace",
        "display_name": "One-Handed Mace",
        "category_option": "weapon.onemace",
        "category_labels": (
            "One-Handed Mace",
            "One Hand Mace",
            "One-Handed Maces",
            "One Hand Maces",
        ),
        "legacy_category_options": ("weapon.one_hand_mace",),
    },
    {
        "name": "Mace_Two_Hand_Mace",
        "display_name": "Two-Handed Mace",
        "category_option": "weapon.twomace",
        "category_labels": (
            "Two-Handed Mace",
            "Two Hand Mace",
            "Two-Handed Maces",
            "Two Hand Maces",
        ),
        "legacy_category_options": ("weapon.two_hand_mace",),
    },
    {
        "name": "Sword_One_Hand_Sword",
        "display_name": "One-Handed Sword",
        "category_option": "weapon.onesword",
        "category_labels": (
            "One-Handed Sword",
            "One Hand Sword",
            "One-Handed Swords",
            "One Hand Swords",
        ),
        "legacy_category_options": ("weapon.one_hand_sword",),
    },
    {
        "name": "Sword_Two_Hand_Sword",
        "display_name": "Two-Handed Sword",
        "category_option": "weapon.twosword",
        "category_labels": (
            "Two-Handed Sword",
            "Two Hand Sword",
            "Two-Handed Swords",
            "Two Hand Swords",
        ),
        "legacy_category_options": ("weapon.two_hand_sword",),
    },
    {"name": "Dagger", "category_option": "weapon.dagger", "category_labels": ("Dagger", "Daggers")},
    {"name": "Trap", "category_option": "weapon.trap", "category_labels": ("Trap", "Traps")},
    {
        "name": "Quarterstaff",
        "category_option": "weapon.warstaff",
        "category_labels": ("Quarterstaff", "Quarterstaves"),
        "legacy_category_options": ("weapon.quarterstaff",),
    },
    {"name": "Spear",  "category_option": "weapon.spear", "category_labels": ("Spear", "Spears")},
    {"name": "Talisman", "category_option": "weapon.talisman", "category_labels": ("Talisman", "Talismans")},
    {"name": "Emerald","type_option": "Emerald"},
    {"name": "Ruby",   "type_option": "Ruby"},
    {"name": "Sapphire","type_option": "Sapphire"},
    {"name": "Quiver", "category_option": "armour.quiver", "category_labels": ("Quiver", "Quivers")},
    {"name": "Tablet_Abyss", "type_option": "Abyss Tablet"},
    {"name": "Tablet_Breach", "type_option": "Breach Tablet"},
    {"name": "Tablet_Delirium", "type_option": "Delirium Tablet"},
    {"name": "Tablet_Expedition", "type_option": "Expedition Tablet"},
    {"name": "Tablet_Irradiated", "type_option": "Irradiated Tablet"},
    {"name": "Tablet_Overseer", "type_option": "Overseer Tablet"},
    {"name": "Tablet_Ritual", "type_option": "Ritual Tablet"},
    {"name": "Tablet_Temple", "type_option": "Temple Tablet"},
    {"name": "Tablet_Ultimatum", "type_option": "Ultimatum Tablet"},
    {"name": "Waystone", "category_option": "map.waystone", "category_labels": ("Waystone", "Waystones")},
    {"name": "Shield", "category_option": "armour.shield", "category_labels": ("Shield", "Shields")},
    {"name": "Buckler","category_option": "armour.buckler", "category_labels": ("Buckler", "Bucklers")},
    {"name": "Focus",  "category_option": "armour.focus", "category_labels": ("Focus", "Foci")},
]
_SELECTION_LOOKUP: Dict[str, Dict[str, object]] = {
    str(e["name"]).lower(): e for e in STASH_SCRAPE_SELECTIONS
}
MODEL_CATEGORY_MAP: Dict[str, str] = {"Chest": "Body Armour"}

# Snapshot of the supported options from the Trade API. This is intentionally
# independent of ``STASH_SCRAPE_SELECTIONS``: otherwise a typo in that list
# would also appear in the fallback and silently validate itself.
_BUNDLED_TRADE_CATEGORY_OPTIONS: Dict[str, str] = {
    "weapon.onemace": "One-Handed Mace",
    "weapon.spear": "Spear",
    "weapon.twomace": "Two-Handed Mace",
    "weapon.onesword": "One-Handed Sword",
    "weapon.twosword": "Two-Handed Sword",
    "weapon.dagger": "Dagger",
    "weapon.trap": "Trap",
    "weapon.warstaff": "Quarterstaff",
    "weapon.talisman": "Talisman",
    "weapon.bow": "Bow",
    "weapon.crossbow": "Crossbow",
    "weapon.wand": "Wand",
    "weapon.sceptre": "Sceptre",
    "weapon.staff": "Staff",
    "armour.helmet": "Helmet",
    "armour.chest": "Body Armour",
    "armour.gloves": "Gloves",
    "armour.boots": "Boots",
    "armour.quiver": "Quiver",
    "armour.shield": "Shield",
    "armour.focus": "Focus",
    "armour.buckler": "Buckler",
    "accessory.amulet": "Amulet",
    "accessory.belt": "Belt",
    "accessory.ring": "Ring",
    "map.waystone": "Waystone",
}


@dataclass(frozen=True)
class TradeCategoryRegistry:
    options: Dict[str, str]
    source: str
    warning: Optional[str] = None


def _normalize_category_label(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _extract_trade_category_options(payload: Mapping[str, object]) -> Dict[str, str]:
    """Extract category option IDs and labels from ``/trade2/data/filters``."""
    for group in payload.get("result", []) or []:
        if not isinstance(group, Mapping) or group.get("id") != "type_filters":
            continue
        for filter_row in group.get("filters", []) or []:
            if not isinstance(filter_row, Mapping) or filter_row.get("id") != "category":
                continue
            option = filter_row.get("option") or {}
            rows = option.get("options", []) if isinstance(option, Mapping) else []
            extracted: Dict[str, str] = {}
            for row in rows or []:
                if not isinstance(row, Mapping) or not row.get("id"):
                    continue
                extracted[str(row["id"])] = str(row.get("text") or row["id"])
            if extracted:
                return extracted
    raise ValueError("Trade filter metadata did not contain type_filters/category options")


def _read_cached_filter_metadata(cache_path: Path) -> Mapping[str, object]:
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    if not isinstance(cached, Mapping):
        raise ValueError("Trade filter cache root must be an object")
    payload = cached.get("payload", cached)
    if not isinstance(payload, Mapping):
        raise ValueError("Trade filter cache payload must be an object")
    return payload


def _load_trade_category_registry(
    *,
    cache_path: Optional[Path] = None,
) -> TradeCategoryRegistry:
    """Load category IDs locally, falling back to the bundled snapshot."""
    cache_path = cache_path or _trade_filter_cache_path()
    try:
        options = _extract_trade_category_options(_read_cached_filter_metadata(cache_path))
        return TradeCategoryRegistry(options=options, source="cache")
    except Exception as exc:
        if cache_path.exists():
            warning = f"cached trade filters unusable: {exc}"
        else:
            warning = "no cached trade filters; using bundled category snapshot"

    return TradeCategoryRegistry(
        options=dict(_BUNDLED_TRADE_CATEGORY_OPTIONS),
        source="bundled",
        warning=warning,
    )


def refresh_trade_category_registry(
    username: Optional[str] = None,
    *,
    client: Optional[object] = None,
    cache_path: Optional[Path] = None,
) -> TradeCategoryRegistry:
    """Refresh the last-known-good registry; never discard a usable fallback."""
    cache_path = cache_path or _trade_filter_cache_path()
    try:
        resolved_client = client or PoETradeClient(username=username)
        payload = resolved_client.fetch_filter_metadata()
        if not isinstance(payload, Mapping):
            raise ValueError("Trade filter response root must be an object")
        options = _extract_trade_category_options(payload)
    except Exception as exc:
        fallback = _load_trade_category_registry(cache_path=cache_path)
        warning_parts = [f"live trade filters unavailable: {_exception_detail(exc)}"]
        if fallback.warning:
            warning_parts.append(fallback.warning)
        return TradeCategoryRegistry(
            options=fallback.options,
            source=fallback.source,
            warning="; ".join(warning_parts),
        )

    try:
        _atomic_write_json(
            cache_path,
            {"fetched_at": time.time(), "payload": payload},
        )
    except OSError as exc:
        return TradeCategoryRegistry(
            options=options,
            source="live",
            warning=f"could not update trade filter cache: {exc}",
        )
    return TradeCategoryRegistry(options=options, source="live")


def _validate_category_selections(
    selections: Sequence[Mapping[str, object]],
    registry: TradeCategoryRegistry,
) -> Tuple[List[Dict[str, object]], List[Dict[str, str]], List[Dict[str, str]]]:
    """Validate and, when possible, label-remap selected API categories."""
    by_label: Dict[str, List[str]] = {}
    for option_id, label in registry.options.items():
        by_label.setdefault(_normalize_category_label(label), []).append(option_id)

    valid: List[Dict[str, object]] = []
    remapped: List[Dict[str, str]] = []
    skipped: List[Dict[str, str]] = []
    for raw_selection in selections:
        selection = dict(raw_selection)
        configured = str(selection.get("category_option") or "")
        if not configured or configured in registry.options:
            valid.append(selection)
            continue

        family = configured.split(".", 1)[0]
        labels = selection.get("category_labels") or (selection.get("name"),)
        if isinstance(labels, str):
            labels = (labels,)
        candidate_ids: List[str] = []
        for label in labels:
            for option_id in by_label.get(_normalize_category_label(label), []):
                if option_id.split(".", 1)[0] == family and option_id not in candidate_ids:
                    candidate_ids.append(option_id)

        name = str(selection.get("name") or configured)
        if len(candidate_ids) == 1:
            selection["category_option"] = candidate_ids[0]
            remapped.append({"selection": name, "from": configured, "to": candidate_ids[0]})
            valid.append(selection)
            continue

        reason = "no matching API category" if not candidate_ids else "ambiguous API category label"
        skipped.append({"selection": name, "category_option": configured, "reason": reason})

    return valid, remapped, skipped


def _resolve_requested_selections(item_categories: Sequence[str]) -> List[Dict[str, object]]:
    resolved: List[Dict[str, object]] = []
    seen: set[str] = set()
    for raw in item_categories:
        key = str(raw or "").strip()
        if not key:
            continue
        lookup = _SELECTION_LOOKUP.get(key.lower())
        if not lookup:
            lowered = key.lower()
            for cand in STASH_SCRAPE_SELECTIONS:
                aliases = {
                    str(cand.get("category_option") or "").lower(),
                    str(cand.get("type_option") or "").lower(),
                    *(str(v).lower() for v in cand.get("legacy_category_options", ()) or ()),
                }
                if lowered in aliases:
                    lookup = cand
                    break
        if not lookup:
            raise ValueError(f"Unsupported stash category selection: {raw!r}")
        name = lookup["name"]
        if name in seen:
            continue
        entry = dict(lookup)
        entry.setdefault("search_label", entry["name"])
        resolved.append(entry)
        seen.add(name)
    if not resolved:
        raise ValueError("No valid stash categories were resolved from the selection")
    return resolved


def _selection_display_name(selection: Mapping[str, object]) -> str:
    """Return the user-facing name while preserving the stable internal key."""
    return str(
        selection.get("display_name")
        or selection.get("name")
        or selection.get("category_option")
        or selection.get("type_option")
        or "Unknown"
    )

# =============================================================================
# HTTP Client
# =============================================================================

@dataclass
class PoETradeClient:
    username: Optional[str] = None
    session: requests.Session = field(default_factory=requests.Session)
    # The trade league to search. "" resolves to DEFAULT_LEAGUE_NAME below;
    # callers normally pass the user's currently selected league instead.
    league: str = ""
    # Explicit override for the search endpoint; leave unset to derive it from
    # `league` (and `realm`) below.
    search_url: Optional[str] = None
    fetch_base: str = API_FETCH_BASE
    realm: str = DEFAULT_REALM

    def __post_init__(self):
        self.league = (self.league or DEFAULT_LEAGUE_NAME).strip() or DEFAULT_LEAGUE_NAME
        league_slug = quote(self.league, safe="")
        if not self.search_url:
            self.search_url = (
                f"https://www.pathofexile.com/api/trade2/search/{self.realm}/{league_slug}"
            )
        ua = USER_AGENT_TEMPLATE.format(username=(self.username or "unknown_user"))
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": ua,
        })
        # Matches whichever league the search URL actually targets -- not
        # always DEFAULT_LEAGUE_SLUG, now that search_url can be per-league.
        self.session.headers.setdefault(
            "Referer",
            f"https://www.pathofexile.com/trade2/search/{self.realm}/{league_slug}"
        )
        adapter = HTTPAdapter(
            max_retries=Retry(
                total=RETRY_TOTAL,
                read=RETRY_TOTAL,
                connect=RETRY_TOTAL,
                status_forcelist=RETRY_STATUSES,
                backoff_factor=RETRY_BACKOFF_FACTOR,
                allowed_methods=frozenset(["GET", "POST"]),
                raise_on_status=False,
            )
        )
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
        t0 = time.perf_counter()
        _print(f"[http] --> {method.upper()} {url}")
        if "json" in kwargs:
            try:
                _print(f"[http]  payload: {json.dumps(kwargs['json'])[:512]}")
            except Exception:
                _print("[http]  payload: <unserializable>")
        resp = self.session.request(method=method.upper(), url=url, **kwargs)
        dt = (time.perf_counter() - t0) * 1000
        _print(f"[http] <-- {resp.status_code} ({dt:.1f} ms)")
        return resp

    def _json_or_error(self, resp: requests.Response) -> dict:
        ct = resp.headers.get("Content-Type", "")
        txt = (resp.text or "")[:1024]
        if "json" not in ct.lower():
            raise ValueError(f"Expected JSON, got Content-Type {ct!r}. Body starts with: {txt[:120]!r}")
        try:
            return resp.json()
        except ValueError as exc:
            raise ValueError(f"JSON decode failed: {exc}; body starts with: {txt[:120]!r}")

    def build_query_payload(
        self,
        selection: Dict[str, str],
        currency: Optional[str],
        min_price: Optional[int],
        max_price: Optional[int] = None,
        *,
        rarity_option: str = "rare",
        identified: str = "true",
        account_username: Optional[str] = None,
        status_option: Optional[str] = "securable",
        sale_type_option: Optional[str] = None,
    ) -> Dict[str, object]:
        trade_filters: Dict[str, object] = {"filters": {}}
        price_filter: Dict[str, object] = {}
        if currency:
            price_filter["option"] = currency
        if min_price is not None:
            price_filter["min"] = min_price
        if max_price is not None:
            price_filter["max"] = max_price
        if price_filter:
            # API expects an option key if a price filter is provided; default to chaos if omitted.
            price_filter.setdefault("option", DEFAULT_CURRENCY)
            trade_filters["filters"]["price"] = price_filter
        if account_username:
            trade_filters["filters"]["account"] = {"input": account_username}
        if sale_type_option:
            trade_filters["filters"]["sale_type"] = {"option": sale_type_option}

        category_option = selection.get("category_option")
        type_option = selection.get("type_option")

        query: Dict[str, object] = {"stats": [{"type": "and", "filters": []}]}
        if status_option:
            query["status"] = {"option": status_option}
        if type_option:
            query["type"] = type_option

        filters_section: Dict[str, object] = {}
        if trade_filters["filters"]:
            filters_section["trade_filters"] = trade_filters
        if identified:
            filters_section["misc_filters"] = {"filters": {"identified": {"option": identified}}}

        if category_option:
            filters_section["type_filters"] = {
                "filters": {
                    "category": {"option": category_option},
                    "rarity": {"option": rarity_option},
                }
            }
        elif not type_option:
            filters_section["type_filters"] = {"filters": {"rarity": {"option": rarity_option}}}

        query["filters"] = filters_section
        return {"query": query, "sort": {"price": "asc"}}

    def search(self, payload: Dict[str, object]) -> dict:
        resp = self._request("POST", self.search_url, json=payload)
        if resp.status_code == 429:
            _print("[warn] 429 rate limited on search")
        resp.raise_for_status()
        return self._json_or_error(resp)

    def fetch_filter_metadata(self) -> dict:
        resp = self._request("GET", API_FILTERS_URL, timeout=FILTER_METADATA_TIMEOUT)
        resp.raise_for_status()
        return self._json_or_error(resp)

    def fetch_batch(self, ids: List[str], query_id: str) -> dict:
        joined = ",".join(ids)
        url = f"{self.fetch_base}{joined}?query={query_id}&realm={self.realm}"
        resp = self._request("GET", url)
        if resp.status_code == 429:
            _print("[warn] 429 rate limited on fetch")
        resp.raise_for_status()
        return self._json_or_error(resp)

# =============================================================================
# Scrape Orchestration
# =============================================================================

@dataclass
class ScrapeState:
    total_items: int = 0
    error_count: int = 0
    stop_flag: bool = False
    stop_reason: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add_error(self) -> None:
        with self.lock:
            self.error_count += 1

    def add_items(self, count: int) -> None:
        with self.lock:
            self.total_items += count

    def mark_stopped(self, reason: str | None = None) -> None:
        """Halt the scrape, optionally recording why.

        Without a reason the summary falls back to "cancelled by user",
        which misreports an abort the operator never asked for: a
        Cloudflare 403 looked identical to pressing Stop.
        """
        with self.lock:
            self.stop_flag = True
            if reason and not self.stop_reason:
                self.stop_reason = reason

    def get_stop_reason(self) -> str | None:
        with self.lock:
            return self.stop_reason

    def is_stopped(self) -> bool:
        with self.lock:
            return self.stop_flag

    def get_error_count(self) -> int:
        with self.lock:
            return self.error_count

    def get_total_items(self) -> int:
        with self.lock:
            return self.total_items


@dataclass
class FetchGroupResult:
    grouped: Dict[str, List[dict]]
    failed_batches: List[Dict[str, object]]


@dataclass
class SelectionResult:
    fetched_count: int
    grouped: Dict[str, List[dict]]
    failed_batches: List[Dict[str, object]]

def _emit_progress(cb: Optional[Callable[[str, Mapping[str, object]], None]], event: str, **payload) -> None:
    if not cb:
        return
    try:
        cb(event, payload)
    except Exception as exc:
        _print(f"[progress] callback error during '{event}': {exc}")

def _fetch_and_group_items(
    client: PoETradeClient,
    selection_name: str,
    item_ids: List[str],
    query_id: str,
    *,
    progress_cb: Optional[Callable[[str, Mapping[str, object]], None]],
    state: ScrapeState,
    stop_event: Optional[threading.Event] = None,
) -> FetchGroupResult:
    def should_stop() -> bool:
        if state.is_stopped():
            return True
        if stop_event is not None and stop_event.is_set():
            state.mark_stopped()
            return True
        return False

    if not item_ids or should_stop():
        return FetchGroupResult(grouped={}, failed_batches=[])
    batches: List[List[str]] = [item_ids[i:i+MAX_BATCH_SIZE] for i in range(0, len(item_ids), MAX_BATCH_SIZE)]
    save_sink: Dict[str, List[dict]] = {}
    failed_batches: List[Dict[str, object]] = []
    sink_lock = threading.Lock()

    def retry_delay(attempt: int) -> float:
        base = min(FETCH_BATCH_RETRY_MAX_DELAY, FETCH_BATCH_RETRY_BASE_DELAY * (2 ** (attempt - 1)))
        return base + random.uniform(0, base * 0.25)

    def wait_or_stop(delay: float) -> bool:
        if delay <= 0:
            return should_stop()
        if stop_event is not None:
            if stop_event.wait(delay):
                state.mark_stopped()
                return True
            return should_stop()
        time.sleep(delay)
        return should_stop()

    def fetch_with_retries(idx: int, batch: List[str]) -> Tuple[Optional[dict], Optional[Dict[str, object]]]:
        last_exc: Optional[Exception] = None
        for attempt in range(1, FETCH_BATCH_MAX_ATTEMPTS + 1):
            if should_stop():
                return None, None
            try:
                return client.fetch_batch(batch, query_id), None
            except Exception as exc:
                last_exc = exc
                if attempt >= FETCH_BATCH_MAX_ATTEMPTS:
                    break
                delay = retry_delay(attempt)
                _print(
                    f"[{_ts()}] [WARN] fetch worker#{idx} attempt "
                    f"{attempt}/{FETCH_BATCH_MAX_ATTEMPTS} failed: {exc}; "
                    f"retrying in {delay:.2f}s"
                )
                if wait_or_stop(delay):
                    return None, None

        state.add_error()
        message = str(last_exc) if last_exc is not None else "unknown fetch error"
        _print(f"[{_ts()}] [ERROR] fetch worker#{idx} failed after {FETCH_BATCH_MAX_ATTEMPTS} attempts: {message}")
        return None, {
            "batch_index": idx,
            "item_ids": list(batch),
            "attempts": FETCH_BATCH_MAX_ATTEMPTS,
            "error": message,
        }

    def worker(idx: int, batch: List[str]):
        if should_stop():
            return
        payload, failure = fetch_with_retries(idx, batch)
        if failure is not None:
            with sink_lock:
                failed_batches.append(failure)
            return
        if payload is None:
            return
        if should_stop():
            return
        results = (payload or {}).get("result", [])
        if not isinstance(results, list):
            _print(f"[{_ts()}] [WARN] fetch worker#{idx}: unexpected payload type {type(results)}")
            return
        local_accum: Dict[str, List[dict]] = {}
        for entry in results:
            item = (entry or {}).get("item") or {}
            listing = (entry or {}).get("listing") or {}
            stash = (listing.get("stash") if isinstance(listing, Mapping) else {}) or {}
            base_type = item.get("baseType") or item.get("typeLine") or "Unknown"
            local_accum.setdefault(base_type, []).append({
                "listing": {
                    "price": listing.get("price", {}),
                    "stash": {
                        "name": stash.get("name", ""),
                        "x": stash.get("x"),
                        "y": stash.get("y"),
                    },
                },
                "item": {
                    "name": item.get("name", ""),
                    "baseType": base_type,
                    "typeLine": item.get("typeLine", ""),
                    "icon": item.get("icon", ""),
                    "properties": item.get("properties") or [],
                    "enchantMods": item.get("enchantMods") or [],
                    "implicitMods": item.get("implicitMods") or [],
                    "explicitMods": item.get("explicitMods") or [],
                    "runeMods": item.get("runeMods") or [],
                    "desecratedMods": item.get("desecratedMods") or [],
                    "fracturedMods": item.get("fracturedMods") or [],
                },
            })
        with sink_lock:
            for k, v in local_accum.items():
                save_sink.setdefault(k, []).extend(v)
        state.add_items(sum(len(v) for v in local_accum.values()))
        _emit_progress(progress_cb, "items_batch", selection=selection_name, batch_index=idx, items=sum(len(v) for v in local_accum.values()))

    idx = 0
    while idx < len(batches):
        threads: List[threading.Thread] = []
        for _ in range(min(MAX_CONCURRENCY, len(batches) - idx)):
            t = threading.Thread(target=worker, args=(idx, batches[idx]), daemon=True)
            threads.append(t)
            t.start()
            idx += 1
        for t in threads:
            t.join()
        if should_stop():
            break
        if idx < len(batches):
            delay = random.uniform(0.05, 0.15)
            if stop_event is not None:
                stop_event.wait(delay)
            else:
                time.sleep(delay)
    failed_batches.sort(key=lambda item: int(item.get("batch_index", 0)))
    return FetchGroupResult(grouped=save_sink, failed_batches=failed_batches)

def _process_selection(
    client: PoETradeClient,
    selection: Dict[str, str],
    *,
    account_username: Optional[str],
    progress_cb: Optional[Callable[[str, Mapping[str, object]], None]],
    state: ScrapeState,
    status_option: Optional[str],
    sale_type_option: Optional[str],
    stop_event: Optional[threading.Event] = None,
) -> SelectionResult:
    def should_stop() -> bool:
        if state.is_stopped():
            return True
        if stop_event is not None and stop_event.is_set():
            state.mark_stopped()
            return True
        return False

    if should_stop():
        return SelectionResult(fetched_count=0, grouped={}, failed_batches=[])

    selection_name = _selection_display_name(selection)
    payload = client.build_query_payload(
        selection=selection,
        currency=None,
        min_price=None,
        max_price=None,
        rarity_option="rare",
        identified="true",
        account_username=account_username,
        status_option=status_option,
        sale_type_option=sale_type_option,
    )

    try:
        search_result = client.search(payload)
    except requests.RequestException as exc:
        detail = _exception_detail(exc)
        blocked = _is_cloudflare_block_error(exc)
        if _is_empty_listing_error(exc):
            _emit_progress(
                progress_cb,
                "empty",
                selection=selection_name,
                message="No listed items matched this category.",
            )
            return SelectionResult(fetched_count=0, grouped={}, failed_batches=[])
        state.add_error()
        if blocked:
            detail = "Trade API access was blocked by Cloudflare (HTTP 403 challenge)."
            state.mark_stopped(detail)
        _print(f"[{_ts()}] [ERROR] Search '{selection_name}': {detail}")
        _emit_progress(
            progress_cb,
            "error",
            selection=selection_name,
            phase="search",
            message=detail,
        )
        return SelectionResult(fetched_count=0, grouped={}, failed_batches=[])
    except Exception as exc:
        detail = _exception_detail(exc)
        blocked = _is_cloudflare_block_error(exc)
        if _is_empty_listing_error(exc):
            _emit_progress(
                progress_cb,
                "empty",
                selection=selection_name,
                message="No listed items matched this category.",
            )
            return SelectionResult(fetched_count=0, grouped={}, failed_batches=[])
        state.add_error()
        if blocked:
            detail = "Trade API access was blocked by Cloudflare (HTTP 403 challenge)."
            state.mark_stopped(detail)
        _print(f"[{_ts()}] [ERROR] Search '{selection_name}': {detail}")
        _emit_progress(
            progress_cb,
            "error",
            selection=selection_name,
            phase="search",
            message=detail,
        )
        return SelectionResult(fetched_count=0, grouped={}, failed_batches=[])

    item_ids = search_result.get("result") or []
    if not item_ids or should_stop():
        return SelectionResult(fetched_count=0, grouped={}, failed_batches=[])

    query_id = search_result.get("id", "")
    fetch_result = _fetch_and_group_items(
        client,
        selection_name,
        item_ids,
        query_id,
        progress_cb=progress_cb,
        state=state,
        stop_event=stop_event,
    )
    save_data = fetch_result.grouped
    if should_stop() and not save_data:
        return SelectionResult(fetched_count=0, grouped={}, failed_batches=fetch_result.failed_batches)
    fetched_count = sum(len(v) for v in save_data.values()) or len(item_ids)
    return SelectionResult(
        fetched_count=fetched_count,
        grouped=save_data,
        failed_batches=fetch_result.failed_batches,
    )

# =============================================================================
# Public API
# =============================================================================

def run_stash_scrape(
    username: Optional[str],
    save_location: os.PathLike[str] | str,
    item_categories: Optional[Sequence[str]] = None,
    *,
    listing_type: str = "merchant",
    prompt_before_clear: bool = True,  # compatibility, unused
    progress_callback: Optional[Callable[[str, Mapping[str, object]], None]] = None,
    search_wait: Optional[int] = None,  # seconds; if None, uses SEARCH_WAIT_DEFAULT
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, object]:
    """
    End-to-end scrape:
      - Iterate selected categories
      - Search via API, fetch results, aggregate by base type
      - Persist raw JSON; call parse/matrix/score utilities if any results
      - Emit progress via callback if provided
      - Sleep 'search_wait' seconds between category searches (with printed message)
    """

    wait_secs = max(0, int(search_wait if search_wait is not None else SEARCH_WAIT_DEFAULT))
    listing_type_key, status_option, sale_type_option = _normalize_listing_type(listing_type)

    save_path = Path(save_location).expanduser().resolve()
    try:
        save_path.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        raise PermissionError(
            f"Cannot write to save location '{save_path}'. Windows blocks writes to "
            "system folders like Program Files. Choose a personal folder such as your "
            "Desktop or Documents."
        ) from exc

    requested = list(item_categories) if item_categories else [e["name"] for e in STASH_SCRAPE_SELECTIONS]
    requested_selections = _resolve_requested_selections(requested)
    category_registry = _load_trade_category_registry()
    selections, category_remaps, skipped_categories = _validate_category_selections(
        requested_selections,
        category_registry,
    )
    if not selections:
        skipped_names = ", ".join(row["selection"] for row in skipped_categories)
        raise ValueError(
            "None of the requested category filters exist in the current Trade API registry"
            + (f": {skipped_names}" if skipped_names else ".")
        )

    try:
        run_path = _create_run_directory(save_path)
    except PermissionError as exc:
        raise PermissionError(
            f"Cannot write to save location '{save_path}'. Windows blocks writes to "
            "system folders like Program Files. Choose a personal folder such as your "
            "Desktop or Documents."
        ) from exc

    league = _active_trade_league_name()
    client = PoETradeClient(username=username, league=league)
    state = ScrapeState()

    def _should_stop() -> bool:
        if state.is_stopped():
            return True
        if stop_event is not None and stop_event.is_set():
            state.mark_stopped()
            return True
        return False

    summary = {
        "league": league,
        "processed_categories": 0,
        "errors": 0,
        "postprocess_errors": 0,
        "items": 0,
        "selections": [s["name"] for s in selections],
        "requested_selections": [s["name"] for s in requested_selections],
        "category_registry_source": category_registry.source,
        "category_registry_warning": category_registry.warning,
        "category_remaps": category_remaps,
        "skipped_categories": skipped_categories,
        "user_agent": client.session.headers.get("User-Agent"),
        "search_wait": wait_secs,
        "cancelled": False,
        "cancel_reason": None,
        "run_directory": str(run_path),
        "failed_fetch_batches": [],
        "failed_fetch_batch_count": 0,
    }

    category_outputs: List[Dict[str, object]] = []
    final_rows: List[pd.DataFrame] = []
    final_summary_path: Optional[Path] = None
    scored_items_total = 0

    def _unscored_aggregate_rows(parsed_lower: pd.DataFrame, display_name: str) -> pd.DataFrame:
        n_rows = len(parsed_lower)
        if n_rows == 0:
            return pd.DataFrame()
        names = _normalize_str_sequence(parsed_lower.get("name", pd.Series([""] * n_rows)), n_rows, default="")
        bases = _normalize_str_sequence(parsed_lower.get("base", pd.Series([""] * n_rows)), n_rows, default="")
        return pd.DataFrame({
            "category": [display_name] * n_rows,
            "segment": [""] * n_rows,
            "item": [_combine_name_base(name, base) for name, base in zip(names, bases)],
            "regex": [_item_name_regex(_combine_name_base(name, base)) for name, base in zip(names, bases)],
            # Unscored rows keep unpriced listings blank for the same reason the
            # scored path does; zero would read as a real asking price.
            "price": _normalize_numeric_sequence(parsed_lower.get("price", pd.Series([None] * n_rows)), n_rows),
            "currency": _normalize_str_sequence(parsed_lower.get("currency", pd.Series([""] * n_rows)), n_rows, default=""),
            "pred_xgb": [None] * n_rows,
            "bucket_label": [""] * n_rows,
            "knn_median": [None] * n_rows,
            "knn_mean": [None] * n_rows,
            "stash_name": _normalize_str_sequence(parsed_lower.get("stash_name", pd.Series([""] * n_rows)), n_rows, default=""),
            "stash_x": _normalize_numeric_sequence(parsed_lower.get("stash_x", pd.Series([float("nan")] * n_rows)), n_rows, fill_value=None),
            "stash_y": _normalize_numeric_sequence(parsed_lower.get("stash_y", pd.Series([float("nan")] * n_rows)), n_rows, fill_value=None),
        })

    def _process_category_payload(
        category_slug: str,
        display_name: str,
        payload: Dict[str, List[dict]],
        *,
        progress_name: Optional[str] = None,
    ) -> None:
        nonlocal scored_items_total
        progress_selection = progress_name or display_name

        category_dir = run_path / category_slug
        category_dir.mkdir(parents=True, exist_ok=True)

        # flatten entries
        entries: List[dict] = []
        for base_entries in payload.values():
            entries.extend(base_entries)

        raw_payload = {
            "category": display_name,
            "generated_at": time.time(),
            "result": entries,
            "by_base": payload,
        }
        raw_path = category_dir / f"{category_slug}_raw.json"
        _atomic_write_json(raw_path, raw_payload)
        _print(f"[stash] wrote raw: {raw_path.name}")

        record: Dict[str, object] = {
            "category": display_name,
            "slug": category_slug,
            "raw_items": len(entries),
            "raw_json": str(raw_path),
        }

        if not entries:
            _emit_progress(progress_callback, "stage", selection=progress_selection, stage="Complete")
            category_outputs.append(record)
            return

        # Parse
        _emit_progress(progress_callback, "stage", selection=progress_selection, stage="Parse")
        parsed_excel = category_dir / f"{category_slug}_agg_parsed.xlsx"
        try:
            parsed_df = parse_utils.parse_item_json(
                item_json_file_path=str(raw_path),
                output_excel_file=str(parsed_excel),
            )
        except Exception as exc:
            record["error"] = f"parse_failed: {exc}"
            summary["postprocess_errors"] += 1
            summary["errors"] += 1
            category_outputs.append(record)
            return

        parsed_parquet = parsed_excel.with_suffix(".parquet")
        record["parsed_excel"] = str(parsed_excel)
        record["parsed_parquet"] = str(parsed_parquet)
        record["parsed_items"] = int(len(parsed_df))

        if parsed_df.empty:
            _emit_progress(progress_callback, "stage", selection=progress_selection, stage="Complete")
            category_outputs.append(record)
            return

        # Lowercased copy for row alignment
        parsed_df_lower = parsed_df.copy()
        parsed_df_lower.columns = [str(c).lower() for c in parsed_df_lower.columns]

        # Feature matrices
        _emit_progress(progress_callback, "stage", selection=progress_selection, stage="Matrix")
        model_category = MODEL_CATEGORY_MAP.get(display_name, display_name)
        model_cat_norm = model_category.lower().replace(" ", "_")
        record["model_category"] = model_category
        try:
            matrix_utils = _load_matrix_utils()
            if model_cat_norm == "waystone":
                tier_outputs = matrix_utils.build_waystone_tier_matrices(str(parsed_parquet))
                matrix_variants = [(f"t{tier}", paths) for tier, paths in tier_outputs.items()]
            else:
                matrix_variants = [(None, matrix_utils.build_feature_matrix(str(parsed_parquet)))]
        except Exception as exc:
            record["error"] = f"matrix_failed: {exc}"
            summary["postprocess_errors"] += 1
            summary["errors"] += 1
            fallback_rows = _unscored_aggregate_rows(parsed_df_lower, display_name)
            if not fallback_rows.empty:
                final_rows.append(fallback_rows)
            category_outputs.append(record)
            return
        model_parquet, model_xlsx, overlay_parquet, overlay_xlsx = matrix_variants[0][1]
        record["feature_matrix_model_parquet"] = model_parquet
        record["feature_matrix_model_xlsx"] = model_xlsx
        record["feature_matrix_overlay_parquet"] = overlay_parquet
        record["feature_matrix_overlay_xlsx"] = overlay_xlsx

        # Scoring (best-effort)
        _emit_progress(progress_callback, "stage", selection=progress_selection, stage="Score")

        from poe2trade.utils import score_super_utils

        try:
            produced_scoring_paths = []
            all_model_sources: Dict[str, object] = {}
            for model_segment, paths in matrix_variants:
                if hasattr(score_super_utils, "clear_last_scoring_model_sources"):
                    score_super_utils.clear_last_scoring_model_sources()
                if model_segment is None:
                    scored_paths = score_super_utils.score_matrix(paths[0], model_category)
                else:
                    scored_paths = score_super_utils.score_matrix(
                        paths[0], model_category, model_segment=model_segment
                    )
                produced_scoring_paths.extend(scored_paths or [])
                if hasattr(score_super_utils, "last_scoring_model_sources"):
                    all_model_sources.update(score_super_utils.last_scoring_model_sources() or {})
            if all_model_sources:
                record["scoring_model_sources"] = all_model_sources
        except Exception as exc:
            record["scoring_warning"] = f"score_issue: {exc}"
            summary["postprocess_errors"] += 1
            summary["errors"] += 1
            fallback_rows = _unscored_aggregate_rows(parsed_df_lower, display_name)
            if not fallback_rows.empty:
                final_rows.append(fallback_rows)
            _emit_progress(progress_callback, "stage", selection=progress_selection, stage="Score Skipped")
            _emit_progress(progress_callback, "stage", selection=progress_selection, stage="Complete")
            category_outputs.append(record)
            return

        # Load overlay + model features for each logical model segment.
        overlay_frames: Dict[Optional[str], pd.DataFrame] = {}
        model_feature_frames: Dict[Optional[str], pd.DataFrame] = {}
        for model_segment, paths in matrix_variants:
            overlay_df = pd.DataFrame()
            for pth in (Path(paths[2]), Path(paths[3])):
                try:
                    if pth.suffix == ".parquet" and pth.exists():
                        overlay_df = pd.read_parquet(pth)
                        break
                    if pth.suffix == ".xlsx" and pth.exists():
                        overlay_df = pd.read_excel(pth)
                        break
                except Exception:
                    pass
            if overlay_df.empty:
                try:
                    csv_fallback = Path(paths[2]).with_suffix(".csv")
                    if csv_fallback.exists():
                        overlay_df = pd.read_csv(csv_fallback)
                except Exception:
                    overlay_df = pd.DataFrame()
            overlay_df.columns = [str(c).lower() for c in overlay_df.columns]
            overlay_frames[model_segment] = overlay_df

            model_features_df = pd.DataFrame()
            try:
                model_features_df = pd.read_parquet(Path(paths[0]))
                model_features_df.columns = [str(c).lower() for c in model_features_df.columns]
            except Exception:
                pass
            model_feature_frames[model_segment] = model_features_df

        scoring_files: List[str] = []
        category_scored_items = 0

        for src_path_raw in produced_scoring_paths:
            src_path = Path(src_path_raw)
            if not src_path.exists():
                continue
            if not src_path.name.startswith(model_cat_norm):
                continue
            if "_scoring" not in src_path.stem:
                continue

            dest_path = (run_path / category_slug) / src_path.name
            try:
                _atomic_copy_file(src_path, dest_path)
                scoring_files.append(str(dest_path))
            except Exception:
                continue
            if dest_path.suffix.lower() != ".json":
                continue

            # ---- load scoring JSON
            try:
                df = pd.read_json(dest_path)
            except Exception:
                continue
            df.columns = [str(c).lower() for c in df.columns]
            scoring_segment = _segment_from_filename(dest_path, model_cat_norm)
            frame_key = scoring_segment if scoring_segment in overlay_frames else None
            overlay_df = overlay_frames.get(frame_key, pd.DataFrame())
            model_features_df = model_feature_frames.get(frame_key, pd.DataFrame())

            # must have row indices; otherwise skip to prevent foreign/blank rows
            if "row_index" in df.columns:
                raw_indices = pd.to_numeric(df["row_index"], errors="coerce")
            elif "_row_index" in df.columns:
                raw_indices = pd.to_numeric(df["_row_index"], errors="coerce")
            else:
                continue  # skip: no mapping back to items

            # Filter the scoring frame and its row indices together. Dropping
            # only bad indices shifts later predictions onto the wrong items.
            alignment_size = len(overlay_df) if model_cat_norm == "waystone" else len(parsed_df_lower)
            valid_rows = raw_indices.notna() & (raw_indices >= 0)
            if alignment_size:
                valid_rows &= raw_indices < alignment_size
            df = df.loc[valid_rows].copy().reset_index(drop=True)
            idx_vals = raw_indices.loc[valid_rows].astype(int).tolist()
            if not idx_vals:
                continue  # skip: nothing to map

            n_rows = len(idx_vals)

            # ---- predictions column
            pred_col = "pred_xgb" if "pred_xgb" in df.columns else ("pred_median" if "pred_median" in df.columns else None)
            if not pred_col:
                continue

            # ---- align base/price/currency to df length (n_rows)
            def _safe_index_extract(idx_vals: List[int], n: int) -> pd.DataFrame:
                """
                Try parsed_df (current run) first, then overlay_df, then model_features_df.
                Always return a DataFrame of length n.
                """
                blank = pd.DataFrame({
                    "name": ["" for _ in range(n)],
                    "base": ["" for _ in range(n)],
                    # An absent price means unpriced, never a real asking price of zero.
                    "price": [None for _ in range(n)],
                    "currency": ["" for _ in range(n)],
                    "stash_name": ["" for _ in range(n)],
                    "stash_x": [None for _ in range(n)],
                    "stash_y": [None for _ in range(n)],
                })
                sources = (
                    [overlay_df, model_features_df]
                    if model_cat_norm == "waystone"
                    else [parsed_df_lower, overlay_df, model_features_df]
                )
                for src in sources:
                    if src.empty:
                        continue
                    try:
                        max_idx = max(idx_vals)
                        if min(idx_vals) >= 0 and max_idx < len(src):
                            chunk = src.iloc[idx_vals].copy().reset_index(drop=True)
                            for col, default_val in (
                                ("name", ""),
                                ("base", ""),
                                ("price", None),
                                ("currency", ""),
                                ("stash_name", ""),
                                ("stash_x", None),
                                ("stash_y", None),
                            ):
                                if col not in chunk.columns:
                                    chunk[col] = default_val
                            # resize to n
                            if len(chunk) < n:
                                pad = pd.DataFrame({
                                    "name": [""]*(n-len(chunk)),
                                    "base": [""]*(n-len(chunk)),
                                    "price": [None]*(n-len(chunk)),
                                    "currency": [""]*(n-len(chunk)),
                                    "stash_name": [""]*(n-len(chunk)),
                                    "stash_x": [None]*(n-len(chunk)),
                                    "stash_y": [None]*(n-len(chunk)),
                                })
                                chunk = pd.concat([chunk, pad], ignore_index=True)
                            elif len(chunk) > n:
                                chunk = chunk.iloc[:n].reset_index(drop=True)
                            return chunk[["name", "base", "price", "currency", "stash_name", "stash_x", "stash_y"]]
                    except Exception:
                        continue
                return blank

            base_subset = _safe_index_extract(idx_vals, n_rows)

            # ---- item/base/price/currency series (length = n_rows)
            item_series = [
                _combine_name_base(n, b) for n, b in zip(base_subset["name"], base_subset["base"])
            ]

            # ---- bucket label & segment aligned to n_rows
            bucket_vals = _ensure_len(df.get("bucket_label", ""), n_rows, default="")
            if "segment" in df.columns and len(df["segment"]) == n_rows:
                segment_vals = df["segment"].astype(str).tolist()
            else:
                segment_vals = [_segment_from_filename(dest_path, model_cat_norm)] * n_rows

            # ---- build result_df with guaranteed-length columns (NO adjustment)
            pred_values = _ensure_len(pd.to_numeric(df[pred_col], errors="coerce"), n_rows, default=float("nan"))
            pred_values = [_clamp_non_negative_float(v) for v in pred_values]

            price_series = base_subset.get("price", pd.Series([float("nan")] * n_rows))
            currency_series = base_subset.get("currency", pd.Series([""] * n_rows))
            stash_name_series = base_subset.get("stash_name", pd.Series([""] * n_rows))
            stash_x_series = base_subset.get("stash_x", pd.Series([float("nan")] * n_rows))
            stash_y_series = base_subset.get("stash_y", pd.Series([float("nan")] * n_rows))

            result_df = pd.DataFrame({
                "item": item_series,
                "regex": [_item_name_regex(item) for item in item_series],
                # Keep unpriced listings blank; zero would look like a real asking price.
                "price": _normalize_numeric_sequence(price_series, n_rows),
                "currency": _normalize_str_sequence(currency_series, n_rows, default=""),
                "pred_xgb": pred_values,
                "bucket_label": bucket_vals,
                "stash_name": _normalize_str_sequence(stash_name_series, n_rows, default=""),
                "stash_x": _normalize_numeric_sequence(stash_x_series, n_rows, fill_value=None),
                "stash_y": _normalize_numeric_sequence(stash_y_series, n_rows, fill_value=None),
            })

            result_df["category"] = [display_name] * n_rows
            result_df["segment"] = segment_vals

            # ---- KNN neighbours (best-effort; length = n_rows)
            nn_means: List[Optional[float]] = [None] * n_rows
            nn_medians: List[Optional[float]] = [None] * n_rows
            positions_by_segment: Dict[Optional[str], List[int]] = {}
            for i in range(n_rows):
                rid = idx_vals[i]
                if rid is None or pd.isna(rid) or model_features_df.empty or not 0 <= rid < len(model_features_df):
                    continue
                seg_label = str(result_df["segment"][i])
                knn_segment = None if seg_label.lower() in {"", "global", "none"} else seg_label
                positions_by_segment.setdefault(knn_segment, []).append(i)

            for knn_segment, positions in positions_by_segment.items():
                try:
                    feature_rows = model_features_df.iloc[[int(idx_vals[pos]) for pos in positions]].copy()
                    neighbor_batches = ml_unsuper_utils.call_ml_batch(
                        MODEL_CATEGORY_MAP.get(display_name, display_name),
                        knn_segment,
                        feature_rows,
                    )
                except Exception:
                    continue

                for pos, neighbors in zip(positions, neighbor_batches):
                    mean_val, median_val = _neighbor_price_stats(neighbors)
                    nn_means[pos] = mean_val
                    nn_medians[pos] = median_val

            result_df["knn_mean"] = nn_means
            result_df["knn_median"] = nn_medians

            # Ensure model outputs export as whole numbers
            for col in ("pred_xgb", "knn_mean", "knn_median"):
                result_df[col] = [_round_to_int_or_none(v) for v in result_df[col]]

            # final selection of columns
            final_rows.append(
                result_df[
                    [
                        "category", "segment", "item",
                        "regex",
                        "price", "currency", "pred_xgb",
                        "bucket_label", "knn_median", "knn_mean",
                        "stash_name", "stash_x", "stash_y",
                    ]
                ]
            )
            category_scored_items += len(result_df)
            scored_items_total += len(result_df)

        if category_scored_items == 0:
            fallback_rows = _unscored_aggregate_rows(parsed_df_lower, display_name)
            if not fallback_rows.empty:
                final_rows.append(fallback_rows)

        record["scoring_files"] = scoring_files
        record["scoring_items"] = category_scored_items
        _emit_progress(progress_callback, "stage", selection=progress_selection, stage="Complete")
        category_outputs.append(record)

    _emit_progress(
        progress_callback,
        "category_registry",
        source=category_registry.source,
        warning=category_registry.warning,
        remapped=category_remaps,
        skipped=skipped_categories,
    )
    _emit_progress(
        progress_callback,
        "start",
        selections=[_selection_display_name(selection) for selection in selections],
        user_agent=summary["user_agent"],
    )

    summary["listing_type"] = listing_type_key

    for idx, sel in enumerate(selections):
        if _should_stop():
            break

        sel_name = sel["name"]
        sel_display_name = _selection_display_name(sel)
        has_more = idx < len(selections) - 1
        _emit_progress(
            progress_callback,
            "selection_start",
            selection=sel_display_name,
            filter=sel.get("category_option") or sel.get("type_option") or "unknown",
        )

        errors_before = state.get_error_count()
        selection_result = _process_selection(
            client,
            sel,
            account_username=username,
            progress_cb=progress_callback,
            state=state,
            status_option=status_option,
            sale_type_option=sale_type_option,
            stop_event=stop_event,
        )
        fetched = selection_result.fetched_count
        grouped = selection_result.grouped
        if selection_result.failed_batches:
            summary["failed_fetch_batches"].extend(
                {
                    "selection": sel_name,
                    **failure,
                }
                for failure in selection_result.failed_batches
            )
            summary["failed_fetch_batch_count"] = len(summary["failed_fetch_batches"])
        summary["processed_categories"] += 1
        summary["items"] += fetched
        summary["errors"] = state.get_error_count()

        if grouped or fetched > 0 or state.get_error_count() == errors_before:
            _process_category_payload(
                sel_name.replace(" ", "_"),
                sel_name,
                grouped,
                progress_name=sel_display_name,
            )

        _emit_progress(
            progress_callback,
            "selection_result",
            selection=sel_display_name,
            items=fetched,
            had_error=state.get_error_count() > errors_before,
            empty=fetched == 0 and state.get_error_count() == errors_before,
            expected_delay=wait_secs if has_more else None,
        )

        if _should_stop():
            break

        if has_more and wait_secs > 0 and not _should_stop():
            _print(f"[stash] Waiting {wait_secs} seconds before next search (category: {sel_display_name})")
            if stop_event is not None:
                triggered = stop_event.wait(wait_secs)
                if triggered:
                    state.mark_stopped()
                    break
            else:
                time.sleep(wait_secs)

    if _should_stop():
        summary["cancelled"] = True
        summary["cancel_reason"] = (
            summary.get("cancel_reason")
            or state.get_stop_reason()
            or "Scrape cancelled by user"
        )

    if final_rows:
        combined = pd.concat(final_rows, ignore_index=True)
        combined = combined[
            [
                "category", "segment", "item",
                "regex",
                "price", "currency", "pred_xgb",
                "bucket_label", "knn_median", "knn_mean",
                "stash_name", "stash_x", "stash_y",
            ]
        ]
        final_summary_path = run_path / "stash_scrape_summary.csv"
        _atomic_write_csv(combined, final_summary_path, index=False, encoding="utf-8-sig")
        _print(f"[stash] summary csv: {final_summary_path.name}")
    else:
        _print("[stash] no scored rows to aggregate; skipping summary csv")

    output_keys = (
        "raw_json",
        "parsed_excel",
        "parsed_parquet",
        "feature_matrix_model_parquet",
        "feature_matrix_model_xlsx",
        "feature_matrix_overlay_parquet",
        "feature_matrix_overlay_xlsx",
    )
    output_files: List[str] = []
    for record in category_outputs:
        for key in output_keys:
            value = record.get(key)
            if isinstance(value, str):
                output_files.append(value)
        scoring_files = record.get("scoring_files")
        if isinstance(scoring_files, list):
            output_files.extend(str(path) for path in scoring_files)
    summary["output_files"] = output_files
    summary["category_outputs"] = category_outputs
    summary["final_csv"] = str(final_summary_path) if final_summary_path else None
    summary["scored_items"] = scored_items_total
    summary["username"] = username
    summary["save_directory"] = str(save_path)
    summary["run_directory"] = str(run_path)
    if summary.get("cancelled"):
        _emit_progress(progress_callback, "stopped", message=summary["cancel_reason"], summary=summary)
        return summary
    _emit_progress(progress_callback, "completed", summary=summary)
    return summary
