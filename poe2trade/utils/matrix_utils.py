# File: poe2trade/utils/matrix_utils.py

"""
Build overlay & model feature matrices from parsed item parquet dumps.

Conventions ensured here:
- All column names are lowercase.
- Armour/evasion/energy-shield helpers: ar_base/ev_base/es_base and ar_norm/ev_norm/es_norm.
- Overlay and model outputs written as .parquet by default. Set
  STASHSAGE_EXPORT_MATRIX_XLSX=1 to also write diagnostic spreadsheets.

Notes
-----
- fractured_* and desecrated_* are handled the same as explicit_* when building features:
  their patterns are normalized and their values are summed into the same feature columns.
- rune_* mods are **not** turned into features and are **not** merged; they are used
  only to compute AR/EV/ES deflation (rune_mod_% helper) in the armour normalization.
"""

import os
import re
import warnings
from pathlib import Path
from typing import Tuple

import numpy as np
import pandas as pd

from poe2trade import poe2trade_root, jewel_list
from poe2trade.utils.pricing_conversions import (
    current_conversion_manifest,
    matrix_conversion_path,
    write_conversion_manifest,
)

# suppress â€œno numeric rollâ€ warnings emitted by parse_rolled_mod
warnings.filterwarnings("ignore", message="no numeric roll")

from poe2trade.utils.parse_utils import (
    BOW_DPS_COLUMNS,
    DPS_WEAPON_OMITTED_MOD_PATTERNS,
    BOW_RAW_STAT_COLUMNS,
    DPS_WEAPON_CATEGORIES,
    ITEM_STATUS_FEATURES,
    SUPPORTED_WAYSTONE_TIERS,
    WAYSTONE_OMITTED_MODEL_FEATURES,
    compute_bow_dps_features,
    compute_displayed_weapon_dps_features,
    extra_socket_count,
    normalize_item_category,
    parse_rolled_mod,
    supports_extra_socket_feature,
)


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _write_matrix_excel() -> bool:
    return _env_flag("STASHSAGE_EXPORT_MATRIX_XLSX", False)


def _is_jewelry_branch(path_str: str) -> bool:
    """True for Belt/Ring/Amulet (by path heuristics)."""
    p = path_str.lower()
    return any(tok in p for tok in ("belt", "ring", "amulet"))

def _is_simple_branch(path_str: str) -> bool:
    """True for simple categories (no defences, no typed-quality)."""
    # A checkout or dataset name containing "trap" must not route armour to a weapon model.
    p = "/".join(Path(path_str).parts[-2:]).lower()
    jewels = [str(j).strip().lower() for j in (jewel_list or []) if str(j).strip()]
    return any(tok in p for tok in (
        "jewel", "sceptre", "scepter", "staff", "staves", "wand", "quiver", "tablet", "waystone",
        *DPS_WEAPON_CATEGORIES, *jewels,
    ))


def build_feature_matrix(src_parquet: str, *, observation_ids=None, pricing=None) -> Tuple[str, str, str, str]:
    """
    Build overlay & model feature matrices from a parsed-items parquet.
    Returns (model_parquet, model_xlsx, overlay_parquet, overlay_xlsx).
    """
    src_path = Path(src_parquet)
    conversion_manifest = pricing if pricing is not None else current_conversion_manifest()
    chaos_to_exalt = conversion_manifest["chaos_to_exalt"]
    divine_to_exalt = conversion_manifest["divine_to_exalt"]
    pstr = str(src_path)
    jewelry_branch = _is_jewelry_branch(pstr)
    simple_branch = _is_simple_branch(pstr)
    weapon_skill_branch = any(tok in pstr.lower() for tok in ("sceptre", "scepter", "staff", "staves", "wand"))
    include_skill_feature = weapon_skill_branch
    belt_branch = jewelry_branch and "belt" in src_path.stem.lower()
    category_token = normalize_item_category(src_path.parent.name)
    dps_weapon_branch = category_token in DPS_WEAPON_CATEGORIES
    focus_branch = category_token == "focus"
    shield_like_branch = category_token in {"shield", "buckler"}

    # 0 â”€â”€â”€ read parsed items, enforce lowercase columns for robustness
    df = pd.read_parquet(src_path)
    lineage = None
    if observation_ids is not None:
        if len(observation_ids) != len(df):
            raise ValueError("Observation lineage does not match parsed rows")
        lineage = pd.Series(list(observation_ids), index=df.index, dtype="string")
    df.columns = [str(c).lower() for c in df.columns]
    # Economy-band scraping no longer plans annul searches and its price has no
    # scrape-time conversion snapshot. A result can still occasionally carry
    # an annul listing price, so reject that row rather than training against
    # the legacy fixed annul fallback.
    if "currency" in df.columns:
        annul_currencies = {
            "a", "ann", "annul", "annulment", "annul orb", "annul_orb",
            "annulment orb", "annulment_orb", "annulment orbs",
        }
        df = df.loc[~df["currency"].astype(str).str.strip().str.lower().isin(annul_currencies)].copy()
    if category_token == "waystone":
        df.drop(columns=list(WAYSTONE_OMITTED_MODEL_FEATURES), inplace=True, errors="ignore")
    if supports_extra_socket_feature(category_token):
        if "extra_sockets" not in df.columns:
            socket_series = pd.to_numeric(df.get("socket_count", pd.Series(0, index=df.index)), errors="coerce").fillna(0)
            df["extra_sockets"] = socket_series.map(lambda count: extra_socket_count(category_token, count))
    else:
        df.drop(columns=["extra_sockets"], inplace=True, errors="ignore")
    df.drop(columns=["socket_count", *ITEM_STATUS_FEATURES], inplace=True, errors="ignore")

    # 0.5 â”€â”€ compute raw charm slots (two columns) for belts only (harmless if missing)
    if belt_branch:
        has_slot = df.get("has # charm slot", pd.Series(0, index=df.index)).fillna(0).astype(int)
        has_slots = df.get("has # charm slots", pd.Series(0, index=df.index)).fillna(0).astype(int)
        df["has # charm slots"] = pd.concat([has_slot, has_slots], axis=1).max(axis=1).clip(lower=1)

    # 1 â”€â”€â”€ convenience column
    df["item"] = df.get("name", "").astype(str) + " " + df.get("base", "").astype(str)

    # 2 â”€â”€â”€ quality info (plain vs typed)
    qual_series = pd.to_numeric(df.get("quality", pd.Series(np.nan, index=df.index)), errors="coerce")
    qtype_series = df.get("quality_type", pd.Series(np.nan, index=df.index))
    df["_plain_quality"] = qual_series.where(qtype_series.isna(), np.nan)
    df["_qtype"] = qtype_series
    df["_qtype_pct"] = qual_series.where(qtype_series.notna(), np.nan)

    # 3 â”€â”€â”€ drop raw property_* columns (legacy)
    prop_cols = [c for c in df.columns if re.match(r"property_\d+_", c)]
    df.drop(columns=prop_cols, inplace=True, errors="ignore")

    # 4 â”€â”€â”€ gather all rolled-mod patterns to define the feature set
    #      EXCLUDE rune_mod_*_pattern so rune patterns never become feature columns
    pattern_cols = [
        c for c in df.columns
        if re.match(r".+_mod_\d+_pattern$", c) and not c.startswith("rune_")
    ]
    all_patterns: list[str] = []
    for c in pattern_cols:
        all_patterns.extend(df[c].dropna().astype(str).tolist())
    feature_set = sorted({parse_rolled_mod(p)[0] for p in all_patterns})

    # 5 â”€â”€â”€ initialize base_df (data without the mod slot columns) + zeroed feature columns
    mod_cols = [c for c in df.columns if "_mod_" in c]
    base_df = df.drop(columns=mod_cols, errors="ignore").copy()
    for feat in feature_set:
        base_df[feat] = 0.0

    # 6 — fill in feature columns by summing values for matched patterns
    #      (treat fractured_* and desecrated_* exactly like explicit_*), exclude rune values
    for i in range(1, 51):
        for pref in ("explicit", "fractured", "desecrated", "implicit", "enchant"):
            pcol = f"{pref}_mod_{i}_pattern"
            vcol = f"{pref}_mod_{i}_value"
            if pcol in df.columns and vcol in df.columns:
                # parse and normalize patterns; strip leading 'grants skill:' prefix for consistency
                pats = df[pcol].dropna().astype(str).map(
                    lambda s: re.sub(r"^\s*grants\s+skills?\s*:\s*", "", parse_rolled_mod(s)[0], flags=re.I)
                )
                vals = pd.to_numeric(df[vcol], errors="coerce").fillna(0.0)
                for idx, pat in pats.items():
                    if pat in base_df.columns:
                        base_df.at[idx, pat] += vals.loc[idx]


    # 6.5 - include skill feature when present (skip for simple-branch except weapon casters)
    if ("skill_pattern" in df.columns and "skill_value" in df.columns) and ((not simple_branch and not dps_weapon_branch) or include_skill_feature):
        sp = df["skill_pattern"].dropna().astype(str)
        # normalize: strip leading 'grants skill:' if present
        sp = sp.str.replace(r"(?i)^\s*grants\s+skills?\s*:\s*", "", regex=True)
        sv = pd.to_numeric(df["skill_value"], errors="coerce").fillna(0.0)
        for pat in sorted(set(sp.tolist())):
            if pat and pat not in base_df.columns:
                base_df[pat] = 0.0
        for idx, pat in sp.items():
            if pat in base_df.columns:
                base_df.at[idx, pat] += sv.loc[idx]
    # 7 â”€â”€â”€ collapse any charm-slot pattern columns into final 'has # charm slots' for belts only
    if belt_branch:
        charm_feats = [c for c in base_df.columns if re.fullmatch(r"has # charm slots?", c)]
        if charm_feats:
            base_df["has # charm slots"] = base_df[charm_feats].max(axis=1).clip(lower=1)
        # drop leftover charm variants
        for c in ["has # charm slot", "# charm slots", "# charm slot"]:
            base_df.drop(columns=[c], inplace=True, errors="ignore")

    # 8 â”€â”€â”€ armour branch: compute normalized defences
    if dps_weapon_branch:
        if not df.empty:
            bow_features = df.apply(lambda row: compute_bow_dps_features(row.to_dict()), axis=1)
            displayed_features = df.apply(
                lambda row: compute_displayed_weapon_dps_features(row.to_dict()), axis=1
            )
            for col in BOW_DPS_COLUMNS:
                base_df[col] = [float(features.get(col, 0.0) or 0.0) for features in bow_features]
                base_df[f"_display_{col}"] = [
                    float(features.get(col, 0.0) or 0.0) for features in displayed_features
                ]
        base_df.drop(columns=[col for col in DPS_WEAPON_OMITTED_MOD_PATTERNS if col in base_df.columns], inplace=True)

    # 8 â”€â”€â”€ armour branch: compute normalized defences
    if not jewelry_branch and not simple_branch and not dps_weapon_branch:
        pct_cols = [
            "#% increased armour",
            "#% increased armour and energy shield",
            "#% increased armour and evasion",
            "#% increased energy shield",
            "#% increased evasion and energy shield",
            "#% increased evasion rating",
            "#% increased armour, evasion and energy shield",
        ]
        # Back-compat: include variants that retained a leading '+' in older builds.
        pct_cols_all = pct_cols + ["+" + c for c in pct_cols]
        for col in pct_cols_all:
            if col not in base_df:
                base_df[col] = 0.0

        # Note: This uses the summed feature columns (fractured/desecrated/implicit/enchant sources only).
        avail = [c for c in pct_cols_all if c in base_df.columns]
        base_df["explicit_mod_%"] = base_df[avail].max(axis=1) if avail else 0.0

        target = "#% increased armour, evasion and energy shield"
        rune_pct = []
        for _, r in df.iterrows():
            val = 0.0
            for j in range(1, 7):
                if r.get(f"rune_mod_{j}_pattern") == target:
                    val = float(r.get(f"rune_mod_{j}_value") or 0)
                    break
            rune_pct.append(val)
        base_df["rune_mod_%"] = rune_pct

        # ensure flat defence columns exist and are numeric (from parse_utils: 'ar','ev','es')
        for col in ("ar", "ev", "es"):
            if col not in base_df.columns:
                base_df[col] = 0.0
            else:
                base_df[col] = (
                    pd.to_numeric(
                        base_df[col].astype(str).str.extract(r"([+-]?\d+(?:\.\d+)?)")[0],
                        errors="coerce"
                    ).fillna(0.0)
                )

        # shields/bucklers: coerce 'block' feature to numeric if present
        if "block" in base_df.columns:
            base_df["block"] = (
                pd.to_numeric(
                    base_df["block"].astype(str).str.extract(r"([+-]?\d+(?:\.\d+)?)")[0],
                    errors="coerce"
                ).fillna(0.0)
            )

        block_pct = pd.Series(0.0, index=df.index)
        if shield_like_branch:
            block_pct = pd.to_numeric(
                base_df.get("#% increased block chance", pd.Series(0.0, index=df.index)),
                errors="coerce"
            ).fillna(0.0)

        Q  = base_df["_plain_quality"].fillna(0.0)
        EM = base_df["explicit_mod_%"]
        RM = base_df["rune_mod_%"]
        A  = base_df.get("ar", 0.0)
        E  = base_df.get("ev", 0.0)
        S  = base_df.get("es", 0.0)
        fA = base_df.get("# to armour", 0.0)
        fE = base_df.get("# to evasion rating", 0.0)
        fS = base_df.get("# to maximum energy shield", 0.0)

        denom = (1 + Q / 100.0) * (1 + (EM + RM) / 100.0)
        denom = denom.replace(0, 1)

        # Pandas warns about fragmentation after many prior column inserts in this
        # branch; a shallow copy re-packs blocks before we add several derived cols.
        base_df = base_df.copy()

        # base values (pre-quality/pre-%)
        base_df["ar_base"] = A.div(denom).sub(fA)
        base_df["ev_base"] = E.div(denom).sub(fE)
        base_df["es_base"] = S.div(denom).sub(fS)

        # normalized values (apply explicits only to compare across runes/quality)
        base_df["ar_norm"] = (base_df["ar_base"] + fA) * (1 + EM / 100.0)
        base_df["ev_norm"] = (base_df["ev_base"] + fE) * (1 + EM / 100.0)
        base_df["es_norm"] = (base_df["es_base"] + fS) * (1 + EM / 100.0)

        if shield_like_branch:
            block_series = base_df.get("block", pd.Series(0.0, index=df.index))
            denom_block = (1 + block_pct / 100.0).replace(0, 1)
            base_df["block_base"] = block_series.div(denom_block)
            base_df["block_norm"] = base_df["block_base"] * (1 + block_pct / 100.0)

    # 9 â”€â”€â”€ jewelry branch: deflate typed-quality patterns using lookup
    elif jewelry_branch:
        q_lookup = os.path.join(poe2trade_root, "db", "files", "ring_amulet_quality_lookup.xlsx")
        lut = pd.read_excel(q_lookup)
        # normalize LUT headers to lowercase so we can depend on "quality"
        lut.columns = [str(c).strip().lower() for c in lut.columns]
        key_col = "quality" if "quality" in lut.columns else lut.columns[0]
        patt_cols = [c for c in lut.columns if c != key_col]
        norm_map = {c: parse_rolled_mod(str(c))[0] for c in patt_cols}
        lut.rename(columns=norm_map, inplace=True)
        patterns = [pat for pat in norm_map.values() if pat in base_df.columns]
        type_to_pats = {
            str(r[key_col]).strip().title(): [p for p in patterns if bool(r.get(p, 0))]
            for _, r in lut.iterrows()
        }
        for idx, (qtype, qpct) in base_df[["_qtype", "_qtype_pct"]].iterrows():
            if pd.notna(qtype) and pd.notna(qpct):
                factor = 1 + qpct / 100.0
                if factor and factor != 0:
                    for pat in type_to_pats.get(str(qtype).title(), []):
                        base_df.at[idx, pat] /= factor


    # 10 â”€â”€â”€ drop helpers & raw cols, round
    base_df.drop(
        columns=[
            "_plain_quality", "_qtype", "_qtype_pct",
            "name", "base", "category",
            "quality", "quality_type",
            *BOW_RAW_STAT_COLUMNS,
        ],
        inplace=True, errors="ignore"
    )
    # Drop raw skill columns for weapon casters since features were materialized
    if weapon_skill_branch or shield_like_branch or dps_weapon_branch:
        base_df.drop(columns=["skill_pattern", "skill_value"], inplace=True, errors="ignore")
    else:
        # Normalize skill_value NaN → 0.0 to match query-time reindex(fill_value=0.0) behaviour
        if "skill_value" in base_df.columns:
            base_df["skill_value"] = pd.to_numeric(base_df["skill_value"], errors="coerce").fillna(0.0)
    base_df = base_df.round(4)

    # 10.5 â”€â”€ standardize ALL column names to lowercase (idempotent)
    base_df.rename(columns=lambda c: str(c).lower(), inplace=True)

    # 11 â”€â”€â”€ write overlay (lowercase, and drop *_base + % helpers; keep ar/ev/es)
    overlay_drop = ["explicit_mod_%", "rune_mod_%", "ar_base", "ev_base", "es_base", "block_base"]
    if not shield_like_branch:
        overlay_drop.extend(["block", "block_norm"])
    overlay_df = base_df.drop(columns=overlay_drop, inplace=False, errors="ignore")
    if dps_weapon_branch:
        for col in BOW_DPS_COLUMNS:
            display_col = f"_display_{col}"
            if display_col in overlay_df.columns:
                overlay_df[col] = overlay_df.pop(display_col)
    # Jewellery overlay does not use raw ar/ev/es as features; drop them
    if jewelry_branch or simple_branch or dps_weapon_branch:
        overlay_df.drop(columns=["ar", "ev", "es"], inplace=True, errors="ignore")

    overlay_xlsx = src_path.with_name(f"{src_path.stem}_feature_matrix_overlay.xlsx")
    overlay_parquet = src_path.with_name(f"{src_path.stem}_feature_matrix_overlay.parquet")
    overlay_df.to_parquet(overlay_parquet, index=False)
    if _write_matrix_excel():
        overlay_df.to_excel(overlay_xlsx, index=False)

    # 12 â”€â”€â”€ convert price â†’ exalts for the MODEL dataframe
    def _to_exalt(row):
        amt = row.get("price", 0)
        cur = str(row.get("currency", "")).strip().lower()
        try:
            val = float(amt)
        except Exception:
            return 0.0
        if not cur or cur in {"exalt", "exalts", "exalted"}:
            return val
        if cur in {"chaos", "c", "chaos orb", "chaos_orb"}:
            return val * chaos_to_exalt
        if cur in {"divine", "d", "divine orb", "divine_orb"}:
            return val * divine_to_exalt
        return 0.0

    base_df["price"] = df.apply(_to_exalt, axis=1)
    base_df.drop(columns=["currency"], inplace=True, errors="ignore")

    # 13 â”€â”€â”€ prune for model file:
    #       â€¢ original pruning rules
    #       â€¢ plus drop: ar, ev, es, explicit_mod_%, rune_mod_%, ar_base, ev_base, es_base
    drop_model_common = ["item"]
    if jewelry_branch or simple_branch or dps_weapon_branch:
        drop_model = drop_model_common
    else:
        base_drop = [
            "# to armour", "# to evasion rating", "# to maximum energy shield",
            "#% increased armour", "#% increased armour and energy shield",
            "#% increased armour and evasion", "#% increased energy shield",
            "#% increased evasion and energy shield", "#% increased evasion rating",
            "#% increased armour, evasion and energy shield",
        ]
        # Back-compat: drop variants that retained a leading '+' in older builds.
        plus_drop = ["+" + x if x.startswith("#") else x for x in base_drop]
        drop_model = drop_model_common + base_drop + plus_drop
    drop_model += ["ar", "ev", "es", "block", "explicit_mod_%", "rune_mod_%", "ar_base", "ev_base", "es_base", "block_base"]
    drop_model += [f"_display_{col}" for col in BOW_DPS_COLUMNS]
    # For shield-like items, do not expose the explicit '% increased block chance'
    # as a separate model feature since it is already encoded via 'block_norm'.
    if shield_like_branch:
        drop_model.append("#% increased block chance")

    model_df = base_df.drop(columns=[c for c in drop_model if c in base_df.columns], errors="ignore")

    # 14 â”€â”€â”€ write model (all-lowercase)
    model_xlsx = src_path.with_name(f"{src_path.stem}_feature_matrix_model.xlsx")
    model_parquet = src_path.with_name(f"{src_path.stem}_feature_matrix_model.parquet")
    model_df.to_parquet(model_parquet, index=False)
    if lineage is not None:
        rows = pd.DataFrame({"observation_id": lineage.loc[df.index].tolist()})
        for path in (model_parquet, overlay_parquet):
            rows.to_parquet(str(path) + ".rows.parquet", index=False)
    write_conversion_manifest(
        matrix_conversion_path(model_parquet),
        conversion_manifest,
    )
    if _write_matrix_excel():
        model_df.to_excel(model_xlsx, index=False)

    return (
        str(model_parquet),
        str(model_xlsx),
        str(overlay_parquet),
        str(overlay_xlsx),
    )


def build_waystone_tier_matrices(src_parquet: str, *, observation_ids=None, pricing=None) -> dict[int, Tuple[str, str, str, str]]:
    """Build paired model/overlay matrices for supported waystone tiers.

    ``waystone_tier`` is routing metadata: it remains in overlays but is
    deliberately excluded from every model matrix.
    """
    src_path = Path(src_parquet)
    model_path_s, _, overlay_path_s, _ = build_feature_matrix(
        src_parquet, observation_ids=observation_ids, pricing=pricing,
    )
    model_all = pd.read_parquet(model_path_s)
    overlay_all = pd.read_parquet(overlay_path_s)
    model_all.columns = [str(c).lower() for c in model_all.columns]
    overlay_all.columns = [str(c).lower() for c in overlay_all.columns]

    if "waystone_tier" not in model_all.columns or "waystone_tier" not in overlay_all.columns:
        raise KeyError("Waystone matrices require a 'waystone_tier' column")
    if len(model_all) != len(overlay_all):
        raise ValueError("Waystone model and overlay matrices are not row-aligned")

    tiers = pd.to_numeric(model_all["waystone_tier"], errors="coerce")
    prices = pd.to_numeric(model_all.get("price"), errors="coerce")
    valid_price = prices.notna() & np.isfinite(prices) & (prices > 0)
    lineage = pd.read_parquet(model_path_s + ".rows.parquet") if observation_ids is not None else None
    # Each tier carries the same captured rates as the combined matrix.
    import json
    tier_pricing = json.loads(Path(model_path_s).with_suffix(".pricing.json").read_text(encoding="utf-8"))
    outputs: dict[int, Tuple[str, str, str, str]] = {}
    accepted = 0

    for tier in SUPPORTED_WAYSTONE_TIERS:
        mask = (tiers == tier) & valid_price
        model_df = model_all.loc[mask].drop(columns=["waystone_tier"]).reset_index(drop=True)
        overlay_df = overlay_all.loc[mask].reset_index(drop=True)
        accepted += len(model_df)
        stem = f"Waystone_T{tier}_agg_parsed"
        model_parquet = src_path.with_name(f"{stem}_feature_matrix_model.parquet")
        model_xlsx = src_path.with_name(f"{stem}_feature_matrix_model.xlsx")
        overlay_parquet = src_path.with_name(f"{stem}_feature_matrix_overlay.parquet")
        overlay_xlsx = src_path.with_name(f"{stem}_feature_matrix_overlay.xlsx")
        model_df.to_parquet(model_parquet, index=False)
        overlay_df.to_parquet(overlay_parquet, index=False)
        write_conversion_manifest(matrix_conversion_path(model_parquet), tier_pricing)
        if lineage is not None:
            for path in (model_parquet, overlay_parquet):
                lineage.loc[mask].reset_index(drop=True).to_parquet(str(path) + ".rows.parquet", index=False)
        if _write_matrix_excel():
            model_df.to_excel(model_xlsx, index=False)
            overlay_df.to_excel(overlay_xlsx, index=False)
        outputs[tier] = (
            str(model_parquet), str(model_xlsx), str(overlay_parquet), str(overlay_xlsx)
        )

    print(
        f"[WAYSTONE] tier matrices: input={len(model_all)} accepted={accepted} "
        f"rejected={len(model_all) - accepted}"
    )
    return outputs









