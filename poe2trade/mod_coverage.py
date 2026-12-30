"""Audit which item-mod patterns a trained model set actually prices.

Every rolled mod is turned into a pattern by
``poe2trade.utils.parse_utils.parse_rolled_mod`` (numbers become ``#``) and
the pricing models learn one effect per pattern, per category. A pattern can
silently count for nothing in three ways, and this module classifies every
pattern found in a category's item universe into exactly one outcome:

``PARSE_ERROR``
    ``parse_rolled_mod`` raised on the mod text. In ``parse_item_json`` this
    only surfaces as a debug print and the whole item is skipped, so this
    reason is only visible when the audit parses raw trade-API JSON itself
    (the ``json`` universe) instead of reading parsed outputs.

``NO_NUMERIC_VALUE``
    The mod text contains no numbers, so ``parse_rolled_mod`` returns no
    roll value (``avg is None``). One nuance the parser's callers add:
    ``parse_item_json`` substitutes a presence value of ``1.0`` for
    implicit/explicit/fractured/desecrated slots, so a text-only pattern in
    those slots *can* become a presence feature (for example ``forgemark``
    is a live feature in the Conquerors of Wraeclast set). A text-only
    pattern that did become a feature is therefore reported as covered
    with ``presence_only: true``; ``NO_NUMERIC_VALUE`` is reserved for
    text-only patterns that never reached the model.

``NOT_A_FEATURE``
    The pattern parses and carries a numeric roll, but it is absent from
    the category's trained feature set, so it has no learned price effect
    in that category. (Rune-mod patterns land here by design:
    ``matrix_utils`` never turns them into feature columns; the report's
    per-pattern ``slots`` field identifies rune-only patterns.)

Deliberate encodings are not silent gaps, so an uncovered pattern also
carries ``represented_via`` when ``matrix_utils`` folds it into a derived
feature instead of a column of its own: DPS-weapon damage patterns into
``dps_*``/``crit_chance`` (``DPS_WEAPON_OMITTED_MOD_PATTERNS``), flat and
percent defence patterns into ``ar_norm``/``ev_norm``/``es_norm`` (the
armour branch), ``#% increased block chance`` into ``block_norm``, and
belt charm-slot variants into ``has # charm slots``. A pattern is only
marked represented when the derived feature it names is actually in the
category's feature set. ``--strict`` ignores represented patterns.

Feature sets come from the model set's
``super_models/feature_importances_index.json`` -- the per-model feature
list training writes beside the pickles (``tools/rebuild_fi_index.py`` can
rebuild it from the artifacts' ``feature_cols``, so the two agree by
construction). A category's live set is the union over its segments and
model types.

Three item-universe sources are supported, in ``auto`` preference order:

``parquet``
    The parse_cat outputs training consumes:
    ``<files-root>/<raw-folder>/<raw-folder>_agg_parsed.parquet``. Patterns
    and per-item incidence come from the ``*_mod_*_pattern`` columns; a
    pattern counts as numeric when it contains ``#`` (the marker
    ``parse_rolled_mod`` substituted for a number). Category alignment is
    by raw folder through ``normalize_item_category``, so categories the db
    pipeline splits later (subtypes) may not match a feature set exactly;
    those are reported with ``feature_set_missing: true`` rather than
    guessed at.

``json``
    Raw trade-API JSON dumps, one subfolder per category. Mods are cleaned
    and expanded exactly like ``parse_item_json`` does, then parsed with
    ``parse_rolled_mod`` directly so ``PARSE_ERROR`` is observable.

``catalog``
    The model set's own ``super_models/craft_oracle_affix_catalog.json``,
    collected by ``parse_cat`` from the same items training parsed. It
    covers ordinary explicit affixes with structured contributor metadata
    only (no implicit/enchant/rune/fractured slots, patterns below the
    catalog's observation floor are absent), and its per-pattern
    ``observations`` count stands in for item frequency. It is the only
    universe a bare model set carries with it, which is why the
    ``validate_model_sets.py --coverage`` mode uses it by default.

The audit is read-only against model artifacts: it never retrains and never
writes inside a model set (``tools/fetch_model_sets.py`` refuses a set that
holds files the release manifest does not list, so reports are written
beside the set, never in it).
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

COVERED = "COVERED"
NO_NUMERIC_VALUE = "NO_NUMERIC_VALUE"
NOT_A_FEATURE = "NOT_A_FEATURE"
PARSE_ERROR = "PARSE_ERROR"
UNCOVERED_REASONS = (NO_NUMERIC_VALUE, NOT_A_FEATURE, PARSE_ERROR)

FEATURE_INDEX_NAME = "feature_importances_index.json"
CATALOG_NAME = "craft_oracle_affix_catalog.json"
REPORT_SCHEMA_VERSION = 1

_MOD_FIELDS = (
    ("enchant", "enchantMods"),
    ("implicit", "implicitMods"),
    ("explicit", "explicitMods"),
    ("fractured", "fracturedMods"),
    ("desecrated", "desecratedMods"),
    ("rune", "runeMods"),
)


def _normalize_category(category: Any) -> str:
    from poe2trade.utils.parse_utils import normalize_item_category

    return normalize_item_category(category)


def _norm_pattern(pattern: Any) -> str:
    return str(pattern or "").strip().lower()


@dataclass
class PatternStats:
    """Per-pattern tallies within one category's item universe."""

    pattern: str
    item_count: int = 0
    has_numeric: bool = False
    parse_error: str | None = None
    slots: set[str] = field(default_factory=set)
    example_text: str | None = None


def classify(stats: PatternStats, feature_set: set[str]) -> tuple[bool, str | None]:
    """Return ``(covered, reason)``; reason is ``None`` when covered.

    Precedence: ``PARSE_ERROR`` first (the parser never produced a
    pattern), then coverage -- a text-only pattern that is a live
    presence feature counts as covered -- then ``NO_NUMERIC_VALUE`` for
    remaining text-only patterns and ``NOT_A_FEATURE`` for numeric
    patterns the category's models never learned.
    """
    if stats.parse_error is not None:
        return False, PARSE_ERROR
    if stats.pattern in feature_set:
        return True, None
    if not stats.has_numeric:
        return False, NO_NUMERIC_VALUE
    return False, NOT_A_FEATURE


def classify_mod_text(
    mod_text: str,
    feature_set: set[str],
    parse_fn: Callable[[str], tuple] | None = None,
) -> dict[str, Any]:
    """Classify one raw mod string against a category feature set.

    This is the small, directly testable core: parse with
    ``parse_rolled_mod`` (or an injected ``parse_fn``), then apply
    :func:`classify`. Returns a JSON-ready dict.
    """
    if parse_fn is None:
        from poe2trade.utils.parse_utils import parse_rolled_mod as parse_fn  # type: ignore[assignment]
    try:
        pattern, avg, *_ = parse_fn(mod_text)  # type: ignore[misc]
    except Exception as exc:  # the taxonomy's whole point: surface, don't hide
        return {
            "pattern": _norm_pattern(mod_text),
            "covered": False,
            "reason": PARSE_ERROR,
            "has_numeric": False,
            "in_feature_set": False,
            "presence_only": False,
            "parse_error": f"{type(exc).__name__}: {exc}",
            "example_text": mod_text,
        }
    stats = PatternStats(
        pattern=_norm_pattern(pattern),
        item_count=1,
        has_numeric=avg is not None,
        example_text=mod_text,
    )
    covered, reason = classify(stats, {_norm_pattern(f) for f in feature_set})
    return {
        "pattern": stats.pattern,
        "covered": covered,
        "reason": reason,
        "has_numeric": stats.has_numeric,
        "in_feature_set": stats.pattern in {_norm_pattern(f) for f in feature_set},
        "presence_only": covered and not stats.has_numeric,
        "parse_error": None,
        "example_text": mod_text,
    }


def tally_mod_texts(
    items: Iterable[Iterable[tuple[str, str]]],
    parse_fn: Callable[[str], tuple] | None = None,
) -> tuple[int, dict[str, PatternStats]]:
    """Tally distinct patterns per item from ``(slot, mod_text)`` pairs.

    ``items`` yields one iterable of pairs per item. A pattern's
    ``item_count`` counts items containing it, never raw occurrences, so
    a doubled affix on one item still counts once.
    """
    if parse_fn is None:
        from poe2trade.utils.parse_utils import parse_rolled_mod as parse_fn  # type: ignore[assignment]
    stats: dict[str, PatternStats] = {}
    items_scanned = 0
    for mods in items:
        items_scanned += 1
        seen: set[str] = set()
        for slot, text in mods:
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                pattern, avg, *_ = parse_fn(text)  # type: ignore[misc]
                key = _norm_pattern(pattern)
                entry = stats.setdefault(key, PatternStats(pattern=key))
                entry.has_numeric = entry.has_numeric or avg is not None
            except Exception as exc:
                key = _norm_pattern(text)
                entry = stats.setdefault(
                    key,
                    PatternStats(
                        pattern=key,
                        parse_error=f"{type(exc).__name__}: {exc}",
                    ),
                )
            entry.slots.add(slot)
            if entry.example_text is None:
                entry.example_text = text
            if key not in seen:
                entry.item_count += 1
                seen.add(key)
    return items_scanned, stats


# --------------------------------------------------------------------------
# Feature sets: the model set's feature_importances_index.json
# --------------------------------------------------------------------------


def super_models_dir(model_set: str | Path) -> Path:
    """Accept a model-set root or its ``super_models`` directory."""
    path = Path(model_set)
    if (path / FEATURE_INDEX_NAME).is_file():
        return path
    return path / "super_models"


def load_feature_sets(model_set: str | Path) -> tuple[dict[str, set[str]], Path]:
    """Return ``({normalized_category: {feature names}}, index_path)``.

    The live set per category is the union over every index entry for
    that category (all segments, all model types): a pattern priced by
    any of the category's models is covered somewhere a user can hit it.
    Legacy object-shaped indexes (``{category: [feature, ...]}``) are
    accepted alongside the current list-of-entries shape.
    """
    index_path = super_models_dir(model_set) / FEATURE_INDEX_NAME
    payload = json.loads(index_path.read_text(encoding="utf-8-sig"))
    features: dict[str, set[str]] = defaultdict(set)
    if isinstance(payload, dict):
        entries: Iterable[tuple[Any, Any]] = payload.items()
        for category, names in entries:
            for name in names or []:
                if isinstance(name, Mapping):
                    name = name.get("name")
                if name:
                    features[_normalize_category(category)].add(_norm_pattern(name))
    else:
        for entry in payload or []:
            if not isinstance(entry, Mapping):
                continue
            category = _normalize_category(entry.get("category"))
            for feature in entry.get("features") or []:
                name = feature.get("name") if isinstance(feature, Mapping) else feature
                if name:
                    features[category].add(_norm_pattern(name))
    return dict(features), index_path


# --------------------------------------------------------------------------
# Item universes
# --------------------------------------------------------------------------

# A universe is {normalized_category: (items_scanned, {pattern: stats})}
# plus a human-readable description of what was read.
Universe = dict[str, tuple[int, dict[str, PatternStats]]]


def universe_from_catalog(catalog_path: str | Path) -> tuple[Universe, str]:
    """Build a universe from ``craft_oracle_affix_catalog.json``.

    ``items_scanned`` is the catalog's own ``items_seen`` per category
    and a pattern's ``item_count`` is its recorded ``observations``.
    """
    payload = json.loads(Path(catalog_path).read_text(encoding="utf-8-sig"))
    categories = payload.get("categories", payload) if isinstance(payload, Mapping) else {}
    universe: Universe = {}
    for category, entry in categories.items():
        if not isinstance(entry, Mapping):
            continue
        statistics = entry.get("statistics") or {}
        items = int(statistics.get("items_seen") or 0)
        stats: dict[str, PatternStats] = {}
        for pattern, info in (entry.get("patterns") or {}).items():
            key = _norm_pattern(pattern)
            observations = info.get("observations") if isinstance(info, Mapping) else None
            stats[key] = PatternStats(
                pattern=key,
                item_count=int(observations or 0),
                has_numeric="#" in key,
                slots={"explicit"},
            )
        universe[_normalize_category(category)] = (items, stats)
    return universe, (
        f"craft affix catalog {catalog_path} (ordinary explicit affixes "
        "collected during parse_cat; observations stand in for item counts)"
    )


def universe_from_parsed_frame(frame: Any) -> tuple[int, dict[str, PatternStats]]:
    """Tally one parsed DataFrame (a ``parse_item_json``/parse_cat output).

    Patterns come from the ``*_mod_*_pattern`` columns; a row is one
    item. ``has_numeric`` is "the pattern contains ``#``" -- the value
    columns cannot say it, because presence-only mods carry ``1.0``.
    """
    pattern_cols = [
        column
        for column in frame.columns
        if re.match(r".+_mod_\d+_pattern$", str(column))
    ]
    stats: dict[str, PatternStats] = {}
    for _, row in frame.iterrows():
        seen: set[str] = set()
        for column in pattern_cols:
            value = row.get(column)
            if value is None or (isinstance(value, float) and math.isnan(value)):
                continue
            key = _norm_pattern(value)
            if not key:
                continue
            entry = stats.setdefault(
                key, PatternStats(pattern=key, has_numeric="#" in key)
            )
            entry.slots.add(str(column).split("_mod_")[0])
            if key not in seen:
                entry.item_count += 1
                seen.add(key)
    return len(frame), stats


def universe_from_parquet_root(files_root: str | Path) -> tuple[Universe, str]:
    """Build a universe from parse_cat's ``*_agg_parsed.parquet`` outputs.

    Expects ``<files_root>/<raw-folder>/<raw-folder>_agg_parsed.parquet``
    (the layout under ``poe2trade/db/files/<league>/``).
    """
    import pandas as pd

    root = Path(files_root)
    universe: Universe = {}
    read: list[str] = []
    for parquet in sorted(root.glob("*/*_agg_parsed.parquet")):
        frame = pd.read_parquet(parquet)
        items, stats = universe_from_parsed_frame(frame)
        category = _normalize_category(parquet.parent.name)
        prior_items, prior_stats = universe.get(category, (0, {}))
        for key, entry in stats.items():
            merged = prior_stats.setdefault(key, PatternStats(pattern=key))
            merged.item_count += entry.item_count
            merged.has_numeric = merged.has_numeric or entry.has_numeric
            merged.slots |= entry.slots
        universe[category] = (prior_items + items, prior_stats)
        read.append(str(parquet))
    if not read:
        raise FileNotFoundError(f"no *_agg_parsed.parquet under {root}")
    return universe, f"parse_cat parquet under {root} ({len(read)} file(s))"


def _item_mod_texts(item: Mapping[str, Any]) -> list[tuple[str, str]]:
    """``(slot, cleaned mod text)`` for one trade-API item, as parsed.

    Mirrors ``parse_item_json``: the same six mod lists, cleaned and
    composite-expanded by ``_expand_and_clean_mod_list``. Parsing itself
    is left to the caller so ``PARSE_ERROR`` stays observable.
    """
    from poe2trade.utils.parse_utils import _expand_and_clean_mod_list

    pairs: list[tuple[str, str]] = []
    for slot, field_name in _MOD_FIELDS:
        for text in _expand_and_clean_mod_list(item.get(field_name) or []):
            pairs.append((slot, text))
    return pairs


def universe_from_json_root(json_root: str | Path) -> tuple[Universe, str]:
    """Build a universe from raw trade-API JSON, one subfolder per category.

    Each ``*.json`` may be an API dump (``{"result": [...]}``) or a bare
    list of listing entries -- the shapes ``parse_item_json`` accepts.
    """
    root = Path(json_root)
    universe: Universe = {}
    read = 0
    for folder in sorted(path for path in root.iterdir() if path.is_dir()):
        per_item: list[list[tuple[str, str]]] = []
        for dump in sorted(folder.glob("*.json")):
            raw = json.loads(dump.read_text(encoding="utf-8-sig"))
            entries = raw.get("result", []) if isinstance(raw, Mapping) else raw
            if not isinstance(entries, list):
                continue
            read += 1
            for entry in entries:
                item = entry.get("item", entry) if isinstance(entry, Mapping) else {}
                if isinstance(item, Mapping):
                    per_item.append(_item_mod_texts(item))
        if per_item:
            universe[_normalize_category(folder.name)] = tally_mod_texts(per_item)
    if not read:
        raise FileNotFoundError(f"no category JSON dumps under {root}")
    return universe, f"raw trade-API JSON under {root} ({read} file(s), parsed live)"


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


# Patterns matrix_utils drops from the armour branch's model matrix after
# folding them into ar_norm/ev_norm/es_norm (see build_feature_matrix).
DEFENCE_ENCODED_PATTERNS = frozenset({
    "# to armour",
    "# to evasion rating",
    "# to maximum energy shield",
    "#% increased armour",
    "#% increased armour and energy shield",
    "#% increased armour and evasion",
    "#% increased energy shield",
    "#% increased evasion and energy shield",
    "#% increased evasion rating",
    "#% increased armour, evasion and energy shield",
})
_JEWELRY_CATEGORIES = frozenset({"belt", "ring", "amulet"})
# Categories matrix_utils routes away from the armour branch, by token:
# jewelry, the simple branch (jewels and their subtypes, sceptre/staff/
# wand, quiver, tablets, waystones) and every DPS weapon.
def _armour_branch(category: str) -> bool:
    from poe2trade.utils.parse_utils import DPS_WEAPON_CATEGORIES

    if category in _JEWELRY_CATEGORIES or category in DPS_WEAPON_CATEGORIES:
        return False
    if category in {"sceptre", "staff", "wand", "quiver", "waystone", "jewel"}:
        return False
    return not category.startswith(("tablet", "time_lost", "time-lost"))


def represented_via(pattern: str, category: str, feature_set: set[str]) -> str | None:
    """The derived feature pricing this pattern, if ``matrix_utils`` folds
    it into one and that feature is live in this category; else ``None``."""
    from poe2trade.utils.parse_utils import (
        DPS_WEAPON_CATEGORIES,
        DPS_WEAPON_OMITTED_MOD_PATTERNS,
    )

    if category in DPS_WEAPON_CATEGORIES and pattern in DPS_WEAPON_OMITTED_MOD_PATTERNS:
        return "dps_*/crit_chance" if "dps_total" in feature_set else None
    if _armour_branch(category) and pattern in DEFENCE_ENCODED_PATTERNS:
        norms = {"ar_norm", "ev_norm", "es_norm"} & feature_set
        return "/".join(sorted(norms)) if norms else None
    if category in {"shield", "buckler"} and pattern == "#% increased block chance":
        return "block_norm" if "block_norm" in feature_set else None
    if category == "belt" and pattern in {"has # charm slot", "# charm slots", "# charm slot"}:
        return "has # charm slots" if "has # charm slots" in feature_set else None
    return None


def _pattern_row(
    stats: PatternStats, feature_set: set[str], category: str = ""
) -> dict[str, Any]:
    covered, reason = classify(stats, feature_set)
    via = None if covered else represented_via(stats.pattern, category, feature_set)
    return {
        "pattern": stats.pattern,
        "item_count": stats.item_count,
        "covered": covered,
        "reason": reason,
        "represented_via": via,
        "has_numeric": stats.has_numeric,
        "in_feature_set": stats.pattern in feature_set,
        "presence_only": covered and not stats.has_numeric,
        "slots": sorted(stats.slots),
        "parse_error": stats.parse_error,
        "example_text": stats.example_text,
    }


def build_report(
    universe: Universe,
    feature_sets: Mapping[str, set[str]],
    *,
    model_set: str,
    feature_source: str,
    universe_source: str,
) -> dict[str, Any]:
    """Assemble the JSON-ready coverage report for one model set."""
    categories: dict[str, Any] = {}
    for category in sorted(universe):
        items, stats = universe[category]
        feature_set = feature_sets.get(category, set())
        rows = [
            _pattern_row(entry, feature_set, category) for entry in stats.values()
        ]
        rows.sort(key=lambda row: (-row["item_count"], row["pattern"]))
        covered_rows = [row for row in rows if row["covered"]]
        uncovered = [row for row in rows if not row["covered"]]
        incidence = sum(row["item_count"] for row in rows)
        covered_incidence = sum(row["item_count"] for row in covered_rows)
        by_reason = Counter(row["reason"] for row in uncovered)
        categories[category] = {
            "items_scanned": items,
            "distinct_patterns": len(rows),
            "feature_set_missing": category not in feature_sets,
            "feature_count": len(feature_set),
            "covered_patterns": len(covered_rows),
            "covered_pct": (100.0 * len(covered_rows) / len(rows)) if rows else 100.0,
            "covered_item_pct": (
                100.0 * covered_incidence / incidence if incidence else 100.0
            ),
            "uncovered_by_reason": {
                reason: by_reason.get(reason, 0) for reason in UNCOVERED_REASONS
            },
            "uncovered_represented": sum(
                1 for row in uncovered if row["represented_via"]
            ),
            "uncovered_unrepresented": sum(
                1 for row in uncovered if not row["represented_via"]
            ),
            "uncovered": uncovered,
            "patterns": rows,
        }
    total_patterns = sum(c["distinct_patterns"] for c in categories.values())
    total_covered = sum(c["covered_patterns"] for c in categories.values())
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "model_set": model_set,
        "feature_source": feature_source,
        "universe_source": universe_source,
        "categories": categories,
        "totals": {
            "categories": len(categories),
            "items_scanned": sum(c["items_scanned"] for c in categories.values()),
            "distinct_patterns": total_patterns,
            "covered_patterns": total_covered,
            "covered_pct": (
                100.0 * total_covered / total_patterns if total_patterns else 100.0
            ),
            "uncovered_represented": sum(
                c["uncovered_represented"] for c in categories.values()
            ),
            "uncovered_unrepresented": sum(
                c["uncovered_unrepresented"] for c in categories.values()
            ),
            "categories_without_feature_set": sorted(
                name for name, c in categories.items() if c["feature_set_missing"]
            ),
            "feature_categories_without_universe": sorted(
                set(feature_sets) - set(categories)
            ),
        },
    }


def audit_model_set(
    model_set: str | Path,
    universe_kind: str = "catalog",
    data_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run the audit for one model set against one universe source.

    ``universe_kind`` is ``catalog`` (the set's own craft affix catalog),
    ``parquet`` (parse_cat outputs under ``data_root``) or ``json`` (raw
    trade-API dumps under ``data_root``, one subfolder per category).
    """
    feature_sets, index_path = load_feature_sets(model_set)
    if universe_kind == "catalog":
        universe, source = universe_from_catalog(
            super_models_dir(model_set) / CATALOG_NAME
        )
    elif universe_kind == "parquet":
        if data_root is None:
            raise ValueError("parquet universe needs a data root")
        universe, source = universe_from_parquet_root(data_root)
    elif universe_kind == "json":
        if data_root is None:
            raise ValueError("json universe needs a data root")
        universe, source = universe_from_json_root(data_root)
    else:
        raise ValueError(f"unknown universe kind: {universe_kind!r}")
    return build_report(
        universe,
        feature_sets,
        model_set=Path(model_set).name,
        feature_source=str(index_path),
        universe_source=source,
    )


def strict_failures(
    report: Mapping[str, Any], threshold: int
) -> list[tuple[str, str, int, str]]:
    """Uncovered patterns whose item count *exceeds* ``threshold``.

    Returns ``(category, pattern, item_count, reason)`` tuples, most
    frequent first. This is what ``--strict`` fails on; warn-only runs
    ignore it. Patterns priced through a derived feature
    (``represented_via``) never fail: they are not silent gaps.
    """
    failures: list[tuple[str, str, int, str]] = []
    for category, entry in report.get("categories", {}).items():
        for row in entry.get("uncovered", []):
            if row["item_count"] > threshold and not row.get("represented_via"):
                failures.append(
                    (category, row["pattern"], row["item_count"], row["reason"])
                )
    failures.sort(key=lambda failure: (-failure[2], failure[0], failure[1]))
    return failures


def summarize(report: Mapping[str, Any], top: int | None = None) -> str:
    """The short human summary: per-category coverage, uncovered first.

    ``top`` caps the uncovered patterns listed per category (the JSON
    report always carries all of them); ``None`` lists every one.
    """
    lines = [
        f"Mod coverage for model set {report.get('model_set')!r}",
        f"  features: {report.get('feature_source')}",
        f"  universe: {report.get('universe_source')}",
    ]
    totals = report.get("totals", {})
    lines.append(
        f"  total: {totals.get('categories', 0)} categories, "
        f"{totals.get('items_scanned', 0)} items, "
        f"{totals.get('distinct_patterns', 0)} distinct patterns, "
        f"{totals.get('covered_pct', 0.0):.1f}% covered"
    )
    for category in sorted(report.get("categories", {})):
        entry = report["categories"][category]
        missing = " [no feature set]" if entry["feature_set_missing"] else ""
        lines.append(
            f"{category}: items={entry['items_scanned']} "
            f"patterns={entry['distinct_patterns']} "
            f"covered={entry['covered_pct']:.1f}% "
            f"(items {entry['covered_item_pct']:.1f}%) "
            f"uncovered={len(entry['uncovered'])} "
            f"{entry['uncovered_by_reason']}{missing}"
        )
        shown = entry["uncovered"] if top is None else entry["uncovered"][:top]
        for row in shown:
            via = f" (via {row['represented_via']})" if row.get("represented_via") else ""
            lines.append(
                f"  [{row['reason']}] {row['item_count']}x {row['pattern']!r}{via}"
            )
        hidden = len(entry["uncovered"]) - len(shown)
        if hidden:
            lines.append(f"  ... and {hidden} more uncovered pattern(s) in the JSON report")
    without_universe = totals.get("feature_categories_without_universe") or []
    if without_universe:
        lines.append(
            "feature categories with no universe data: "
            + ", ".join(without_universe)
        )
    return "\n".join(lines)
