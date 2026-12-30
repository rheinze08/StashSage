"""Shared, dependency-free display helpers for Craft Oracle results."""
from __future__ import annotations

from collections.abc import Mapping
import math
import re


_TIER_RE = re.compile(r"^[PS][1-9]\d*$", re.IGNORECASE)


def _value(row: object, key: str, default: object = None) -> object:
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


def _number(value: object) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "-"
    if not math.isfinite(number):
        return "-"
    return str(int(number)) if number.is_integer() else f"{number:g}"


def _integer(value: object, *, minimum: int) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or not number.is_integer() or number < minimum:
        return None
    return int(number)


def _provenance_text(row: object) -> str:
    """Return compact selected-tier provenance when the payload provides it."""
    parts: list[str] = []

    tier = str(_value(row, "winning_tier") or "").strip().upper()
    if _TIER_RE.fullmatch(tier):
        side = "prefix" if tier.startswith("P") else "suffix"
        parts.append(f"{tier} {side}")

    required_level = _integer(_value(row, "required_level"), minimum=0)
    if required_level is not None:
        parts.append(f"ilvl {required_level}")

    tier_observations = _integer(_value(row, "tier_observations"), minimum=1)
    if tier_observations is not None:
        parts.append(f"{tier_observations} obs")
    else:
        pattern_observations = _integer(_value(row, "observations"), minimum=1)
        if pattern_observations is not None:
            parts.append(f"{pattern_observations} pattern obs")

    return f" [{' · '.join(parts)}]" if parts else ""


def craft_delta_text(value: object, percent: object = None) -> str:
    """Format one predicted change with precision matched to its magnitude.

    A fixed whole-exalt format collapses every sub-1e change to ``+0e``, which
    on a cheap item renders an entire ranked list as zeros while still ordering
    it. Precision therefore scales with the value, and all three Craft Oracle
    result routes share this one formatter so they cannot disagree.
    """
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "-"
    if not math.isfinite(number):
        return "-"
    magnitude = abs(number)
    digits = 2 if magnitude < 10 else (1 if magnitude < 100 else 0)
    text = f"{number:+.{digits}f}e"
    try:
        share = float(percent)
    except (TypeError, ValueError, OverflowError):
        return text
    return f"{text} ({share:+.1f}%)" if math.isfinite(share) else text


def craft_roll_text(row: object) -> str:
    """Describe one selected intrinsic/effective roll and its provenance."""
    pattern = str(_value(row, "pattern") or "")
    intrinsic = _value(row, "maximum_roll")
    effective = _value(row, "effective_roll", intrinsic)
    try:
        differs = not math.isclose(
            float(intrinsic), float(effective), rel_tol=1e-9, abs_tol=1e-9
        )
    except (TypeError, ValueError, OverflowError):
        differs = False

    if differs:
        roll = (
            f"{pattern}: intrinsic {_number(intrinsic)}; "
            f"effective {_number(effective)}"
        )
    else:
        roll = f"{pattern}: {_number(intrinsic)}"
    return roll + _provenance_text(row)


def _formatted_amount(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(numeric):
        return None
    rounded = round(numeric, 1)
    if float(rounded).is_integer():
        return f"{int(rounded):,}"
    return f"{rounded:,.1f}"


def craft_potential_cell_text(
    record: object,
    *,
    converted_potential: object = None,
) -> str:
    """Format one structured Stash Scrape Craft Potential record for table cells."""
    if record is None or record == "":
        return ""
    if not isinstance(record, Mapping) and not hasattr(record, "potential_value"):
        return str(record)
    status = str(_value(record, "status") or "").strip().lower()
    available = _value(record, "available", True)
    if status == "unavailable" or available is False:
        return "Unavailable"

    target_value = (
        _value(record, "potential_value")
        if converted_potential is None
        else converted_potential
    )
    amount_text = _formatted_amount(target_value)
    if amount_text is None:
        return ""

    delta_text = craft_delta_text(_value(record, "delta"))
    tier = str(_value(record, "winning_tier") or "").strip().upper()
    if delta_text != "-" and _TIER_RE.fullmatch(tier):
        return f"{amount_text} ({delta_text} · {tier})"
    if delta_text != "-":
        return f"{amount_text} ({delta_text})"
    if _TIER_RE.fullmatch(tier):
        return f"{amount_text} ({tier})"
    return amount_text


def craft_potential_detail_text(record: object) -> str:
    """Format full selected-row Craft Potential provenance for the scrape viewer."""
    if record is None or record == "":
        return ""
    if not isinstance(record, Mapping) and not hasattr(record, "potential_value"):
        return ""
    status = str(_value(record, "status") or "").strip().lower()
    available = _value(record, "available", True)
    if status == "unavailable" or available is False:
        return "Craft Potential: Unavailable"

    amount_text = _formatted_amount(_value(record, "potential_value"))
    if amount_text is None:
        return ""

    delta_text = craft_delta_text(
        _value(record, "delta"),
        _value(record, "delta_percent"),
    )
    roll_text = craft_roll_text(record)
    best_affix = _value(record, "best_affix")
    affix_name = str(
        _value(best_affix, "name")
        if best_affix is not None
        else (_value(record, "affix_name") or "")
    ).strip()
    pattern = str(_value(record, "pattern") or "").strip()

    header = f"Craft Potential: {amount_text}e"
    if delta_text != "-":
        header = f"{header} ({delta_text})"
    if affix_name and affix_name.casefold() != pattern.casefold():
        return f"{header} · {affix_name} — {roll_text}"
    if pattern:
        return f"{header} · {roll_text}"
    return header
