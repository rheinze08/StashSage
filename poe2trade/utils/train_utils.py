# File: poe2trade/utils/train_utils.py

from __future__ import annotations
import json
import pickle
import importlib
import re
import os
from pathlib import Path
from threading import Lock, RLock
from concurrent.futures import ThreadPoolExecutor, as_completed
from uuid import uuid4

import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split
from sklearn.metrics import r2_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.ensemble import RandomForestRegressor, GradientBoostingRegressor
from sklearn.base import BaseEstimator, RegressorMixin, clone
import xgboost as xgb

from poe2trade import (
    poe2trade_root, shap_flag, train_super_xgb, train_super_rf, train_super_gbr,
    train_super_log_price,
    use_previous_model_settings, use_cuda,
    jewel_list,
)
from poe2trade.utils.super_artifact_utils import (
    league_super_models_dir,
    league_unsuper_models_dir,
)
from poe2trade.app import config_manager
from poe2trade.pricing import conversion
from poe2trade.utils.parse_utils import DPS_WEAPON_CATEGORIES
from poe2trade.utils.pricing_conversions import publish_model_conversions, matrix_conversion_path, read_conversion_manifest

# -----------------------------------------------------------------------------
# Globals / helpers
# -----------------------------------------------------------------------------
# Read global quiet switch from env; individual functions can also pass quiet=True
QUIET = os.getenv("POE2TRADE_QUIET", "0").lower() in ("1", "true", "yes")

_global_train_lock = RLock()
_SEGMENTS = (
    "ar_only", "ev_only", "es_only",
    "ar_ev_only", "ar_es_only", "ev_es_only",
    "all_three",
)
DEFAULT_MIN_TRAINING_ROWS = 30
MIN_TRAINING_ROWS_ENV = "POE2TRADE_MIN_TRAIN_ROWS"
_LEGACY_ARTIFACT_CATEGORY_ALIASES = {
    "talisman": ("talismans",),
}


def _artifact_category(category: str) -> str:
    """Return the one canonical category key used in artifact names."""
    token = str(category or "").strip().lower().replace(" ", "_")
    return "talisman" if token == "talismans" else token


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid4().hex}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    _atomic_write_bytes(path, text.encode(encoding))


def _atomic_write_json(path: Path, data) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2), encoding="utf-8")


def _atomic_pickle_dump(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid4().hex}")
    try:
        with tmp.open("wb") as fh:
            pickle.dump(data, fh)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _write_model_artifact_with_snapshot(
    path: Path,
    artifact: dict,
    *,
    training_context: dict[str, object],
    matrix_file: str | None = None,
) -> None:
    """Persist one model plus the exact rate context used when it was trained."""
    snapshot = conversion.build_training_snapshot(context=training_context)
    if matrix_file is not None and matrix_conversion_path(matrix_file).is_file():
        rates = read_conversion_manifest(matrix_conversion_path(matrix_file))
        expected = os.environ.get("POE_LEAGUE", "")
        if os.environ.get("POE2TRADE_TRAINING_LEAGUE") and str(rates.get("league", "")).casefold() != expected.casefold():
            raise ValueError("matrix currency snapshot belongs to another league")
        snapshot["conversions"] = {
            "exalted": 1.0, "chaos": rates["chaos_to_exalt"],
            "divine": rates["divine_to_exalt"],
            "league": rates.get("league", ""), "source": rates.get("source", "matrix"),
            "fetched_at": rates.get("refreshed_at"),
        }
    _atomic_pickle_dump(path, {**artifact, "training_conversion_snapshot": snapshot})
    conversion.write_model_snapshot(path, snapshot)


def _parse_positive_int(value, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        try:
            parsed = int(float(value))
        except (TypeError, ValueError):
            return default
    return parsed if parsed > 0 else default


def _resolve_min_training_rows() -> int:
    env_value = os.getenv(MIN_TRAINING_ROWS_ENV)
    if env_value not in (None, ""):
        return _parse_positive_int(env_value, DEFAULT_MIN_TRAINING_ROWS)
    raw = config_manager.load_config().get(
        "min_training_rows",
        config_manager.DEFAULT_CONFIG.get("min_training_rows", DEFAULT_MIN_TRAINING_ROWS),
    )
    return _parse_positive_int(raw, DEFAULT_MIN_TRAINING_ROWS)


def _cleanup_super_artifacts(model_dir: Path, cat_norm: str, segment: str | None = None) -> None:
    result_stem = cat_norm if segment is None else f"{cat_norm}_{segment}"
    for suffix in ("_scoring.json", "_scoring.xlsx", "_price_dists.png"):
        path = model_dir / f"{result_stem}{suffix}"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    for mtype in ("xgb", "rf", "gbr"):
        stem = f"{cat_norm}_{mtype}" if segment is None else f"{cat_norm}_{segment}_{mtype}"
        for suffix in ("_model.pkl", "_model_readme.txt", "_shap.pkl"):
            path = model_dir / f"{stem}{suffix}"
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    manifest = model_dir / "feature_importances_index.json"
    with _FI_MANIFEST_LOCK:
        if manifest.exists():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    cleaned = [
                        e for e in data
                        if not (e.get("category") == cat_norm and e.get("segment") == segment)
                    ]
                    if len(cleaned) != len(data):
                        _atomic_write_json(manifest, cleaned)
            except Exception:
                pass


def _cleanup_unsuper_artifacts(model_dir: Path, cat_norm: str, segment: str | None = None) -> None:
    stem = f"{cat_norm}" if segment is None else f"{cat_norm}_{segment}"
    for suffix in ("_knn_model.pkl", "_knn_model_readme.txt"):
        path = model_dir / f"{stem}{suffix}"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _cleanup_legacy_category_aliases(
    model_dir: Path, cat_norm: str, segment: str | None = None
) -> None:
    """Delete artifacts and manifest rows created with retired alias keys."""
    for alias in _LEGACY_ARTIFACT_CATEGORY_ALIASES.get(cat_norm, ()):
        _cleanup_super_artifacts(model_dir, alias, segment)
        _cleanup_unsuper_artifacts(model_dir, alias, segment)

def _resolve_knn_k() -> int:
    raw = config_manager.load_config().get(
        "knn_filtered_k",
        config_manager.DEFAULT_CONFIG.get("knn_filtered_k", 10),
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        try:
            value = int(float(raw))
        except (TypeError, ValueError):
            return int(config_manager.DEFAULT_CONFIG.get("knn_filtered_k", 10))
    return value if value > 0 else int(config_manager.DEFAULT_CONFIG.get("knn_filtered_k", 10))

# -----------------------------------------------------------------------------
# Branch detectors
# -----------------------------------------------------------------------------
def _is_jewelry_branch(path_str: str) -> bool:
    p = path_str.lower()
    return any(tok in p for tok in ("ring", "amulet"))

def _is_belt_branch(path_str: str) -> bool:
    p = path_str.lower()
    return "belt" in p and not any(tok in p for tok in ("ring", "amulet"))

def _is_ring_branch(path_str: str) -> bool:
    return "ring" in path_str.lower()

def _is_amulet_branch(path_str: str) -> bool:
    return "amulet" in path_str.lower()

def _is_simple_branch(path_str: str) -> bool:
    """True for simple categories: no defence segments.

    Includes Jewellery-like categories and all DPS weapons with global models.
    """
    # A checkout or dataset name containing "trap" must not route armour to a weapon model.
    p = "/".join(Path(path_str).parts[-2:]).lower()
    jewels = [str(j).strip().lower() for j in (jewel_list or []) if str(j).strip()]
    return any(tok in p for tok in (
        "jewel", "sceptre", "scepter", "staff", "staves", "wand", "quiver", "tablet", "waystone",
        *DPS_WEAPON_CATEGORIES, *jewels,
    ))

# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------
def _get_active_model_types() -> list[str]:
    return [
        m for m, flag in {
            "xgb": train_super_xgb,
            "rf":  train_super_rf,
            "gbr": train_super_gbr,
        }.items() if flag
    ]

# -----------------------------------------------------------------------------
# SHAP (optional)
# -----------------------------------------------------------------------------
shap = None
_SHAP = False
if shap_flag:
    try:
        shap = importlib.import_module("shap")
        _SHAP = True
        if not QUIET:
            print("[INFO] SHAP support enabled")
    except ModuleNotFoundError:
        if not QUIET:
            print("[INFO] shap_flag true but `shap` not installed - SHAP disabled")

# -----------------------------------------------------------------------------
# Robust wrapper: winsorize labels at fit-time and clip predictions at inference
# -----------------------------------------------------------------------------
class ClippedRegressor(BaseEstimator, RegressorMixin):
    """
    Wraps a base regressor to (a) winsorize labels during fit and
    (b) clip predictions at inference. Good for outlier-heavy targets.

    Parameters
    ----------
    base_estimator : sklearn-like regressor
    clip_q : float
        Quantile for winsorization on each side. 0.01 -> [1%, 99%].
        Use 0.0 to disable quantile-based clipping (falls back to min/max).
    margin : float
        Extra margin (fraction of span) applied outside [lo, hi] for prediction clipping.
    log_target : bool
        If True, fit the base estimator on log1p(price) and invert predictions with
        expm1. Winsorization bounds are computed/applied in log space. Predictions are
        returned in the original (exalt) units, so all downstream consumers are unaffected.
    """
    def __init__(self, base_estimator, clip_q=0.01, margin=0.05, log_target=False):
        self.base_estimator = base_estimator
        self.clip_q = float(clip_q)
        self.margin = float(margin)
        self.log_target = bool(log_target)

    def fit(self, X, y):
        y = np.asarray(y, dtype=float)
        # Persist basic target stats for later clipping decisions (original units)
        target_min = float(np.nanmin(y)) if y.size else 0.0
        target_max = float(np.nanmax(y)) if y.size else 0.0
        self._target_min_ = target_min
        self._target_max_ = target_max
        self._non_negative_target_ = target_min >= 0.0
        self._log_target_ = bool(self.log_target)

        # Work in log space when requested; winsorization/clipping bounds are derived
        # on the transformed labels so they match what the base estimator sees.
        y_work = np.log1p(y) if self._log_target_ else y

        if self.clip_q > 0:
            lo, hi = np.quantile(y_work, [self.clip_q, 1 - self.clip_q])
        else:
            lo, hi = (float(np.nanmin(y_work)) if y_work.size else 0.0,
                      float(np.nanmax(y_work)) if y_work.size else 0.0)

        span = float(max(hi - lo, 0.0))
        lo_margin = float(lo - self.margin * span)
        hi_margin = float(hi + self.margin * span)

        # In linear space a non-negative target lets us floor the lower bound at 0.
        # In log space the transformed labels can legitimately be < 0 (prices < 1),
        # so only floor when not log-transformed.
        if self._non_negative_target_ and not self._log_target_:
            lo_margin = max(0.0, lo_margin)

        # Ensure stored bounds remain ordered
        self._lo_ = lo_margin
        self._hi_ = hi_margin if hi_margin >= lo_margin else lo_margin

        # Winsorize labels for robustness (in whichever space we train)
        y_train = np.clip(y_work, lo, hi)

        self.base_estimator_ = clone(self.base_estimator)
        self.base_estimator_.fit(X, y_train)
        return self

    def predict(self, X):
        pred = self.base_estimator_.predict(X)
        lo = getattr(self, "_lo_", None)
        hi = getattr(self, "_hi_", None)
        if lo is not None and hi is not None:
            pred = np.clip(pred, lo, hi)

        # Invert the log transform back to original (exalt) units.
        if getattr(self, "_log_target_", False):
            pred = np.expm1(pred)

        enforce_nonneg = getattr(self, "_non_negative_target_", None)
        if enforce_nonneg is None:
            target_min = getattr(self, "_target_min_", None)
            if target_min is not None:
                enforce_nonneg = target_min >= 0.0
            elif hi is not None:
                enforce_nonneg = hi >= 0.0
            else:
                enforce_nonneg = False

        if enforce_nonneg:
            pred = np.maximum(pred, 0.0)
        return pred

    def __setstate__(self, state):
        self.__dict__.update(state)
        if "_log_target_" not in state:
            self._log_target_ = bool(self.__dict__.get("log_target", False))
        if "_non_negative_target_" not in state:
            target_min = self.__dict__.get("_target_min_", None)
            if target_min is not None:
                self._non_negative_target_ = target_min >= 0.0
            else:
                hi = self.__dict__.get("_hi_", None)
                self._non_negative_target_ = hi is not None and hi >= 0.0

# -----------------------------------------------------------------------------
# Pipeline builder
# -----------------------------------------------------------------------------
_SPARSE_MAX_DEPTHS, _SPARSE_MAX_DEPTH_1 = [2, 3, 5], [3]
_SHRINK_MAX_FEATURES = ["sqrt", 0.3]

from sklearn.model_selection import RandomizedSearchCV

def _build_pipeline(
    model_type: str,
    use_scaler: bool,
    *,
    inner_n_jobs: int,
    quiet: bool = False,
    n_iter: int = 20,   # cap number of random samples
    random_state: int = 42
) -> RandomizedSearchCV:
    """
    Build a pipeline with RandomizedSearchCV for more thorough but efficient hyperparameter tuning.
    """

    is_quiet = QUIET or quiet
    steps = [("scaler", StandardScaler())] if use_scaler else []

    if model_type == "rf":
        inner = RandomForestRegressor(random_state=random_state, n_jobs=inner_n_jobs)
        base = ClippedRegressor(inner, clip_q=0.01, margin=0.05, log_target=train_super_log_price)
        param_distributions = {
            "model__base_estimator__n_estimators":     [300, 600],
            "model__base_estimator__max_depth":        [3, 5, None],
            "model__base_estimator__max_features":     ["sqrt", "log2"],
            "model__base_estimator__min_samples_leaf": [1, 2, 5],
            "model__clip_q":                           [0.0, 0.01],
            "model__margin":                           [0.05],
        }

    elif model_type == "xgb":
        inner = xgb.XGBRegressor(
            random_state=random_state,
            objective="reg:squarederror",
            tree_method="hist",
            device="cuda" if use_cuda else "cpu",
            enable_categorical=False,
            n_jobs=inner_n_jobs,
            verbosity=0 if is_quiet else 1
        )
        base = ClippedRegressor(inner, clip_q=0.01, margin=0.05, log_target=train_super_log_price)
        param_distributions = {
            "model__base_estimator__n_estimators":      [300, 600, 900],
            "model__base_estimator__max_depth":         [3, 5, 7],
            "model__base_estimator__learning_rate":     np.logspace(-2, -0.5, 5),  # 0.01–0.3
            "model__base_estimator__subsample":         [0.6, 0.8, 1.0],
            "model__base_estimator__colsample_bytree":  [0.6, 0.8, 1.0],
            "model__base_estimator__reg_lambda":        [0.1, 1.0, 3.0, 10.0],
            "model__base_estimator__reg_alpha":         [0.0, 0.1, 0.5],
            "model__base_estimator__min_child_weight":  [1, 3, 5],
            "model__base_estimator__gamma":             [0.0, 0.1, 0.5],
            "model__clip_q":                            [0.0, 0.01],
            "model__margin":                            [0.05],
        }

    elif model_type == "gbr":
        inner = GradientBoostingRegressor(random_state=random_state)
        base = ClippedRegressor(inner, clip_q=0.01, margin=0.05, log_target=train_super_log_price)
        param_distributions = {
            "model__base_estimator__n_estimators":  [300, 600, 900],
            "model__base_estimator__max_depth":     [2, 3, 5],
            "model__base_estimator__learning_rate": np.logspace(-2, -0.5, 5),
            "model__base_estimator__subsample":     [0.6, 0.8, 1.0],
            "model__clip_q":                        [0.0, 0.01],
            "model__margin":                        [0.05],
        }

    else:
        raise ValueError(f"Unsupported model_type '{model_type}'")

    return RandomizedSearchCV(
        Pipeline(steps + [("model", base)]),
        param_distributions=param_distributions,
        n_iter=n_iter,
        scoring="r2",
        cv=3,
        n_jobs=inner_n_jobs,
        verbose=(0 if is_quiet else 2),
        refit=True,
        random_state=random_state
    )

# -----------------------------------------------------------------------------
# SHAP + README helpers
# -----------------------------------------------------------------------------
_num_re = re.compile(r"[+-]?\d+(?:\.\d+)?")
def _fmt(col: str) -> str:
    return _num_re.sub("#", col)

def _extract_feature_importances(est):
    # Drill into Pipeline -> "model" -> possibly ClippedRegressor -> base_estimator_
    if isinstance(est, Pipeline):
        est = est.named_steps.get("model", est)
    # If wrapped, unwrap
    if hasattr(est, "base_estimator_"):
        est = est.base_estimator_
    if hasattr(est, "base_estimator"):
        est = est.base_estimator
    if hasattr(est, "feature_importances_"):
        return np.asarray(est.feature_importances_, dtype=float)
    if hasattr(est, "coef_"):
        c = np.asarray(est.coef_, dtype=float)
        return np.abs(c).mean(axis=0) if c.ndim > 1 else np.abs(c)
    return None


def _compute_shap_weights(
    Xnum: pd.DataFrame,
    *,
    cat_norm: str,
    seg: str | None,
    is_quiet: bool,
) -> tuple[list[float] | None, str | None]:
    """Return normalized SHAP weights aligned to Xnum columns, if available."""
    if not _SHAP:
        return None, None

    model_dir = league_super_models_dir(root=poe2trade_root)
    mtypes = ["xgb", "rf", "gbr"]
    candidates: list[Path] = []
    for mt in mtypes:
        if seg is None:
            candidates.append(model_dir / f"{cat_norm}_{mt}_shap.pkl")
        else:
            candidates.append(model_dir / f"{cat_norm}_{seg}_{mt}_shap.pkl")

    shap_path = next((p for p in candidates if p.is_file()), None)
    if shap_path is None:
        return None, None

    try:
        shap_art = pickle.load(shap_path.open("rb"))
        expl = shap_art.get("shap_explainer")
        cols_shap = shap_art.get("feature_cols") or list(Xnum.columns)
        if expl is None:
            return None, None

        X_shap = Xnum.reindex(columns=cols_shap, fill_value=0.0)
        if len(X_shap) > 200:
            X_shap = X_shap.sample(200, random_state=42)
        shap_values = expl(X_shap)
        vals = getattr(shap_values, "values", shap_values)
        arr = np.asarray(vals)
        if arr.ndim == 3 and arr.shape[-1] == 1:
            arr = arr[..., 0]
        if arr.ndim != 2 or arr.shape[1] != len(cols_shap):
            return None, None
        importances = np.mean(np.abs(arr), axis=0)

        shap_map = {str(c).lower(): float(v) for c, v in zip(cols_shap, importances)}
        weights = np.array(
            [shap_map.get(str(c).lower(), 0.0) for c in Xnum.columns],
            dtype=float,
        )
        weights = np.where(np.isfinite(weights), weights, 0.0)
        total = float(weights.sum())
        if total <= 0:
            return None, None
        weights = weights / total
        return weights.tolist(), shap_path.name
    except Exception as exc:
        if not is_quiet:
            print(f"[WARN] SHAP weights failed for {cat_norm}/{seg}: {exc!r}")
        return None, None

def _build_and_save_shap(model, X_bg, out_path: Path, meta: dict):
    if not _SHAP:
        return
    if len(X_bg) > 100:
        X_bg = X_bg.sample(100, random_state=42)
    explainer = shap.Explainer(model.predict, X_bg)
    _atomic_pickle_dump(out_path, {"shap_explainer": explainer, **meta})

# Segments train on a ThreadPoolExecutor and every worker appends to this one
# file. _atomic_write_json makes each write atomic, but the read-modify-write
# around it is not: workers that read before another wrote drop that entry on
# their own write. A Forbidden Rites run trained 63 models and persisted one.
_FI_MANIFEST_LOCK = Lock()


def _append_fi_manifest(model_dir: Path, *, category: str, segment: str | None,
                        model_type: str, r2: float, use_scaler: bool,
                        features: list[str], model) -> None:
    """Append feature importances to a manifest JSON under super_models.

    Creates/updates feature_importances_index.json with entries of the form:
      {category, segment, model_type, r2, use_scaler, features:[{name, importance}]}
    Only writes if the estimator exposes importances/coefficients.
    """
    try:
        fi = _extract_feature_importances(model)
        if fi is None or len(fi) != len(features):
            return
        import math
        r2_json = float(r2) if math.isfinite(float(r2)) else None
        category = _artifact_category(category)
        entry = {
            "category": category,
            "segment": segment,
            "model_type": str(model_type).upper(),
            "r2": r2_json,
            "use_scaler": bool(use_scaler),
            "features": [
                {"name": _fmt(col), "importance": float(val)}
                for col, val in zip(features, fi)
            ],
        }
        manifest = model_dir / "feature_importances_index.json"
        with _FI_MANIFEST_LOCK:
            if manifest.exists():
                try:
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                    if not isinstance(data, list):
                        data = []
                except Exception:
                    data = []
            else:
                data = []
            key = (entry["category"], entry["segment"], entry["model_type"])
            data = [
                e for e in data
                if (
                    _artifact_category(e.get("category", "")),
                    e.get("segment"),
                    e.get("model_type"),
                ) != key
            ]
            data.append(entry)
            _atomic_write_json(manifest, data)
    except Exception:
        pass

def _write_readme(path: Path, title: str, r2: float,
                  use_scaler: bool, X: pd.DataFrame,
                  model_type: str, best_params: dict, model):
    lines = [
        f"=== {title} ===",
        "",
        f"Model Type        : {model_type.upper()}",
        f"R^2 on test set   : {r2:.4f}",
        f"Scaler in pipeline: {use_scaler}",
        f"Hyperparameters   : {json.dumps(best_params)}",
        "",
        "Target : price",
        "",
        "Features :",
    ]
    lines.extend(f"  {_fmt(col)}" for col in X.columns)
    lines.append("")
    fi = _extract_feature_importances(model)
    if fi is None or len(fi) != len(X.columns):
        lines.append("No supported importance / coefficients.")
        _atomic_write_text(path, "\n".join(lines) + "\n")
        return
    order = np.argsort(fi)[::-1]
    lines.append("Rank-sorted importances / coefficients:")
    for rk, idx in enumerate(order, 1):
        lines.append(f"{rk:2d}) {_fmt(X.columns[idx]):50s} {fi[idx]:.6f}")
    _atomic_write_text(path, "\n".join(lines) + "\n")

# -----------------------------------------------------------------------------
# Segment logic (armour path)
# -----------------------------------------------------------------------------
def _segment_mask(df: pd.DataFrame, seg: str) -> pd.Series:
    ar = df.get("ar_norm", 0)
    ev = df.get("ev_norm", 0)
    es = df.get("es_norm", 0)
    if not (hasattr(ar, "__len__") and hasattr(ev, "__len__") and hasattr(es, "__len__")):
        return pd.Series(False, index=df.index)
    match seg:
        case "ar_only":    return (ar > 0) & (ev == 0) & (es == 0)
        case "ev_only":    return (ev > 0) & (ar == 0) & (es == 0)
        case "es_only":    return (es > 0) & (ar == 0) & (ev == 0)
        case "ar_ev_only": return (ar > 0) & (ev > 0) & (es == 0)
        case "ar_es_only": return (ar > 0) & (es > 0) & (ev == 0)
        case "ev_es_only": return (ev > 0) & (es > 0) & (ar == 0)
        case "all_three":  return (ar > 0) & (ev > 0) & (es > 0)
    return pd.Series(False, index=df.index)

# -----------------------------------------------------------------------------
# Core per-segment training (armour)
# -----------------------------------------------------------------------------
def _train_one_segment(
    seg: str, seg_df: pd.DataFrame, *,
    cat_norm: str, model_dir: Path, matrix_file: str,
    use_scaler: bool, test_size: float,
    random_state: int, inner_n_jobs: int, quiet: bool,
    min_training_rows: int
) -> bool:
    is_quiet = QUIET or quiet
    if len(seg_df) < min_training_rows:
        _cleanup_super_artifacts(model_dir, cat_norm, seg)
        if not is_quiet:
            print(f"[SEG] {seg} skipped (rows={len(seg_df)} < min_training_rows={min_training_rows})")
        return False

    y = seg_df["price"].astype(float)
    # numeric-only features for safety
    X = seg_df.drop(columns=["price"]).select_dtypes(include=[np.number])
    zero_def = [c for c in ("ar_norm", "ev_norm", "es_norm")
                if c in X and X[c].nunique(dropna=False) <= 1]
    if zero_def:
        X = X.drop(columns=zero_def)
    const_cols = X.columns[X.nunique(dropna=False) <= 1]
    if len(const_cols) > 0:
        X = X.drop(columns=const_cols)
    if X.empty:
        _cleanup_super_artifacts(model_dir, cat_norm, seg)
        if not is_quiet:
            print(f"[SEG] {seg} skipped (no non-constant numeric features)")
        return False

    Xtr, Xte, ytr, yte = train_test_split(
        X, y, test_size=test_size, random_state=random_state
    )

    for mtype in _get_active_model_types():
        if not is_quiet:
            print(f"[{seg.upper()}] -> {mtype.upper()}")

        best_params = {}
        prev_path = model_dir / f"{cat_norm}_{seg}_{mtype}_model.pkl"
        if use_previous_model_settings and prev_path.exists():
            prev = pickle.load(prev_path.open("rb"))
            best_params = prev.get("best_params", {})
            # strip "model__" prefixes
            stripped = {k.replace("model__", ""): v for k, v in best_params.items()}

            # derive clip settings if present; fallback to robust defaults
            clip_q = stripped.get("clip_q", 0.01)
            margin = stripped.get("margin", 0.05)

            # pull base_estimator__* params into kwargs for the inner model
            inner_kwargs = {
                k.replace("base_estimator__", ""): v
                for k, v in stripped.items()
                if k.startswith("base_estimator__")
            }

            if mtype == "rf":
                inner = RandomForestRegressor(random_state=42, **inner_kwargs)
            elif mtype == "xgb":
                inner = xgb.XGBRegressor(
                    random_state=42,
                    objective="reg:squarederror",
                    tree_method="hist",
                    device="cuda" if use_cuda else "cpu",
                    enable_categorical=False,
                    n_jobs=1,
                    verbosity=0,
                    **inner_kwargs
                )
            else:  # gbr
                inner = GradientBoostingRegressor(random_state=42, **inner_kwargs)

            wrapped = ClippedRegressor(inner, clip_q=clip_q, margin=margin, log_target=train_super_log_price)
            pipeline = Pipeline(
                ([("scaler", StandardScaler())] if use_scaler else []) + [("model", wrapped)]
            )
            final = pipeline.fit(Xtr, ytr)

        else:
            gs = _build_pipeline(mtype, use_scaler, inner_n_jobs=inner_n_jobs, quiet=is_quiet)
            gs.fit(Xtr, ytr)
            final = gs.best_estimator_
            best_params = getattr(gs, "best_params_", {})

        r2val = r2_score(yte, final.predict(Xte))
        if not is_quiet:
            print(f"[{seg.upper()}] {mtype.upper()}  R^2={r2val:.4f}")

        meta = {
            "base_features": ["ar_norm", "ev_norm", "es_norm"],
            "feature_cols":  list(X.columns),
            "use_scaler":    use_scaler,
            "model_type":    mtype,
            "best_params":   best_params,
            "segment_name":  seg,
            "log_target":    train_super_log_price,
        }

        with _global_train_lock:
            pkl_path = model_dir / f"{cat_norm}_{seg}_{mtype}_model.pkl"
            _write_model_artifact_with_snapshot(
                pkl_path,
                {"model_pipeline": final, **meta},
                matrix_file=matrix_file,
                training_context={
                    "training_stage": "supervised",
                    "category": cat_norm,
                    "segment": seg,
                    "model_type": mtype,
                },
            )
            publish_model_conversions(matrix_file, pkl_path)
            _build_and_save_shap(
                final, Xtr, model_dir / f"{cat_norm}_{seg}_{mtype}_shap.pkl", meta
            )
            _write_readme(
                model_dir / f"{pkl_path.stem}_readme.txt",
                f"{cat_norm}/{seg} - {mtype.upper()}",
                r2val, use_scaler, X, mtype, best_params, final
            )
            _append_fi_manifest(
                model_dir,
                category=cat_norm,
                segment=seg,
                model_type=mtype,
                r2=r2val,
                use_scaler=use_scaler,
                features=list(X.columns),
                model=final,
            )
    return True

# -----------------------------------------------------------------------------
# PUBLIC: supervised training
# -----------------------------------------------------------------------------
def train_super_model_from_matrix(
    matrix_file: str,
    category: str = "default_model",
    use_scaler: bool = True,
    test_size: float = 0.2,
    random_state: int = 42,
    *,
    model_segment: str | None = None,
    parallel_segments: bool = True,
    max_workers: int | None = None,
    quiet: bool = False
):
    """
    Trains supervised models. In quiet=True mode, suppresses per-iteration logs.
    Does NOT print a final timer line; let the caller handle timing/summary.
    """
    is_quiet = QUIET or quiet
    min_training_rows = _resolve_min_training_rows()
    df = pd.read_parquet(matrix_file).drop(columns=["item"], errors="ignore")
    # force lowercase columns in case upstream changes
    df.columns = [str(c).lower() for c in df.columns]

    if "price" not in df.columns:
        raise KeyError("No 'price' column")
    df["price"] = pd.to_numeric(df["price"], errors="coerce")
    df.dropna(subset=["price"], inplace=True)

    belt_branch   = _is_belt_branch(matrix_file)
    ring_branch   = _is_ring_branch(matrix_file)
    amulet_branch = _is_amulet_branch(matrix_file)
    simple_branch = _is_simple_branch(matrix_file)
    # Artifacts land in the set for the league these conversions belong to, so
    # training a second league cannot overwrite the first. db/super_models is
    # kept in step by the mirror at the end of the train stage: ~18 call sites
    # (scoring, validation, promotion, release, Serve sync) still read it.
    model_dir     = league_super_models_dir(root=poe2trade_root)
    model_dir.mkdir(parents=True, exist_ok=True)
    cat_norm = _artifact_category(category)
    artifact_stem = cat_norm if model_segment is None else f"{cat_norm}_{model_segment}"
    _cleanup_legacy_category_aliases(model_dir, cat_norm, model_segment)
    focus_branch = cat_norm == "focus"

    if len(df) < min_training_rows and (belt_branch or ring_branch or amulet_branch or simple_branch):
        _cleanup_super_artifacts(model_dir, cat_norm, model_segment)
        if not is_quiet:
            print(
                f"[SKIP] {cat_norm} supervised training skipped "
                f"(rows={len(df)} < min_training_rows={min_training_rows})"
            )
        return False

    # --- single-model for belt/ring/amulet and simple (jewel/sceptre/wand) ---
    # Focus is armour-like (segmented); exclude from single-model path
    if belt_branch or ring_branch or amulet_branch or simple_branch:
        kind = ("belt" if belt_branch else ("ring" if ring_branch else ("amulet" if amulet_branch else cat_norm)))
        if not is_quiet:
            print(f"[INFO] {kind.capitalize()} branch detected - training single global model")

        df2 = df.drop(columns=["ar_norm", "ev_norm", "es_norm"], errors="ignore")
        y = df2["price"].astype(float)
        # numeric-only features for safety
        X = df2.drop(columns=["price"]).select_dtypes(include=[np.number])
        const_cols = X.columns[X.nunique(dropna=False) <= 1]
        if len(const_cols) > 0:
            X = X.drop(columns=const_cols)
        if X.empty:
            _cleanup_super_artifacts(model_dir, cat_norm, model_segment)
            if not is_quiet:
                print(f"[SKIP] {cat_norm} supervised training skipped (no non-constant numeric features)")
            return False

        Xtr, Xte, ytr, yte = train_test_split(
            X, y, test_size=test_size, random_state=random_state
        )
        for mtype in _get_active_model_types():
            if not is_quiet:
                print(f"[{kind.upper()}] -> {mtype.upper()}")
            gs = _build_pipeline(mtype, use_scaler, inner_n_jobs=-1, quiet=is_quiet)
            gs.fit(Xtr, ytr)
            final = gs.best_estimator_
            best_params = getattr(gs, "best_params_", {})
            r2val = r2_score(yte, final.predict(Xte))
            if not is_quiet:
                print(f"[{kind.upper()}] {mtype.upper()}  R^2={r2val:.4f}")

            meta = {
                "base_features": [],
                "feature_cols":  list(X.columns),
                "use_scaler":    use_scaler,
                "model_type":    mtype,
                "best_params":   best_params,
                "segment_name":  model_segment or kind,
                "log_target":    train_super_log_price,
            }

            with _global_train_lock:
                pkl_path = model_dir / f"{artifact_stem}_{mtype}_model.pkl"
                _write_model_artifact_with_snapshot(
                    pkl_path,
                    {"model_pipeline": final, **meta},
                    matrix_file=matrix_file,
                    training_context={
                        "training_stage": "supervised",
                        "category": cat_norm,
                        "segment": kind,
                        "model_type": mtype,
                    },
                )
                publish_model_conversions(matrix_file, pkl_path)
                _build_and_save_shap(
                    final, Xtr, model_dir / f"{artifact_stem}_{mtype}_shap.pkl", meta
                )
                _write_readme(
                    model_dir / f"{pkl_path.stem}_readme.txt",
                    f"{cat_norm}/{kind} - {mtype.upper()}",
                    r2val, use_scaler, X, mtype, best_params, final
                )
                _append_fi_manifest(
                    model_dir,
                    category=cat_norm,
                    segment=model_segment,
                    model_type=mtype,
                    r2=r2val,
                    use_scaler=use_scaler,
                    features=list(X.columns),
                    model=final,
                )
        if cat_norm == "waystone" and model_segment is not None:
            _cleanup_super_artifacts(model_dir, cat_norm, None)
        return True

    # --- armour branch: per-segment ---
    if not is_quiet:
        print("[INFO] Armour branch detected - segment-wise training")

    tasks = [(seg, df[_segment_mask(df, seg)].copy()) for seg in _SEGMENTS]
    inner_n_jobs = 1 if parallel_segments else -1

    if not parallel_segments:
        trained_any = False
        for seg, seg_df in tasks:
            trained_any = _train_one_segment(
                seg, seg_df, cat_norm=cat_norm, model_dir=model_dir,
                matrix_file=matrix_file,
                use_scaler=use_scaler, test_size=test_size,
                random_state=random_state, inner_n_jobs=inner_n_jobs, quiet=is_quiet,
                min_training_rows=min_training_rows
            ) or trained_any
        return trained_any
    else:
        max_workers = max_workers or min(os.cpu_count() or 1, len(tasks))
        if not is_quiet:
            print(f"[PAR] training segments in parallel (workers={max_workers})")
        errors: list[Exception] = []
        trained_any = False
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                pool.submit(
                    _train_one_segment, seg, seg_df,
                    cat_norm=cat_norm, model_dir=model_dir,
                    matrix_file=matrix_file,
                    use_scaler=use_scaler, test_size=test_size,
                    random_state=random_state, inner_n_jobs=inner_n_jobs, quiet=is_quiet,
                    min_training_rows=min_training_rows
                )
                for seg, seg_df in tasks
            ]
            for f in as_completed(futs):
                exc = f.exception()
                if exc:
                    if not is_quiet:
                        print(f"[PAR] worker raised: {exc!r}")
                    errors.append(exc)
                else:
                    trained_any = bool(f.result()) or trained_any
        if errors:
            # Raise a summarized error so callers can handle/report once.
            raise RuntimeError(f"{len(errors)} training segment(s) failed; first error: {errors[0]!r}")
        return trained_any

# -----------------------------------------------------------------------------
# PUBLIC: unsupervised (KNN) training
# -----------------------------------------------------------------------------
def train_unsuper_model_from_matrix(
    matrix_file: str,
    category: str,
    quiet: bool = False,
    *,
    model_segment: str | None = None,
) -> list[str]:
    """
    - Armour branch : train one KNN per defence segment
    - Belt/Ring/Amulet : single global KNN
    In quiet=True mode, suppresses per-iteration logs.
    """
    output_paths: list[str] = []
    is_quiet = QUIET or quiet
    knn_val = _resolve_knn_k()
    min_training_rows = _resolve_min_training_rows()
    min_knn_rows = max(min_training_rows, knn_val + 1)

    with _global_train_lock:
        model_path = Path(matrix_file)
        cat_norm = _artifact_category(category)
        artifact_stem = cat_norm if model_segment is None else f"{cat_norm}_{model_segment}"
        focus_branch = cat_norm == "focus"

        overlay_path = model_path.with_name(
            model_path.stem.replace(
                "_feature_matrix_model",
                "_feature_matrix_overlay"
            ) + model_path.suffix
        )

        df_model   = pd.read_parquet(model_path)
        df_overlay = pd.read_parquet(overlay_path)
        # ensure lowercase columns in case of external sources
        df_model.columns   = [str(c).lower() for c in df_model.columns]
        df_overlay.columns = [str(c).lower() for c in df_overlay.columns]

        belt_branch   = _is_belt_branch(matrix_file)
        ring_branch   = _is_ring_branch(matrix_file)
        amulet_branch = _is_amulet_branch(matrix_file)
        simple_branch = _is_simple_branch(matrix_file)

        # Same per-league split as the supervised models above; the train
        # stage mirrors this back into db/unsuper_models for the readers.
        model_dir = league_unsuper_models_dir(root=poe2trade_root)
        model_dir.mkdir(parents=True, exist_ok=True)
        _cleanup_legacy_category_aliases(model_dir, cat_norm, model_segment)

        # --- Single-KNN for belt/ring/amulet/simple ---
        if belt_branch or ring_branch or amulet_branch or simple_branch:
            kind = "belt" if belt_branch else ("ring" if ring_branch else ("amulet" if amulet_branch else cat_norm))
            if not is_quiet:
                print(f"[UNSUP] {kind.capitalize()} branch - single global KNN")

            if len(df_model) < min_knn_rows:
                _cleanup_unsuper_artifacts(model_dir, cat_norm, model_segment)
                if not is_quiet:
                    print(
                        f"[UNSUP] {kind} skipped "
                        f"(rows={len(df_model)} < min_rows={min_knn_rows})"
                    )
                return output_paths

            df_feats = (
                df_model
                .drop(columns=["price"], errors="ignore")
                .drop(columns=["ar_norm", "ev_norm", "es_norm"], errors="ignore")
            )
            Xnum = df_feats.select_dtypes(include=[np.number]).fillna(0.0)
            if Xnum.empty:
                _cleanup_unsuper_artifacts(model_dir, cat_norm, model_segment)
                if not is_quiet:
                    print(f"[UNSUP] {kind} skipped (no numeric features)")
                return output_paths

            scaler = StandardScaler().fit(Xnum)
            Xproc  = scaler.transform(Xnum)

            weights, weight_src = _compute_shap_weights(
                Xnum,
                cat_norm=cat_norm,
                seg=model_segment,
                is_quiet=is_quiet,
            )
            if weights is None:
                weights = [1.0 / max(len(Xnum.columns), 1)] * len(Xnum.columns)
                weight_src = "uniform"

            bundle = {
                "scaler":       scaler,
                "scaler_data":  {"mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist()},
                "feature_cols": list(Xnum.columns),
                "feature_weights": weights,
                "feature_weights_source": weight_src,
                "segment":      model_segment or kind,
                "row_indices":  df_model.index.tolist(),
                "X_all":        Xnum.to_numpy(dtype=np.float32),
                "model_price":  df_model["price"].to_numpy(dtype=np.float32),
                "overlay_df":   df_overlay,
                "n_neighbors":  knn_val,
                "algorithm":    "brute",
            }

            pkl_path = model_dir / f"{artifact_stem}_knn_model.pkl"
            _write_model_artifact_with_snapshot(
                pkl_path,
                bundle,
                matrix_file=matrix_file,
                training_context={
                    "training_stage": "unsupervised_knn",
                    "category": cat_norm,
                    "segment": kind,
                    "knn_k": knn_val,
                },
            )
            output_paths.append(str(pkl_path))

            readme = model_dir / f"{artifact_stem}_knn_model_readme.txt"
            lines = [
                f"Segment: {kind} ({kind.capitalize()})",
                "Model  : Unsupervised (brute distances)",
                f"n_neighbors: {knn_val}",
                "algorithm  : brute",
                "",
                "Features:",
            ]
            lines.extend(f"  {col}" for col in Xnum.columns)
            _atomic_write_text(readme, "\n".join(lines) + "\n")
            output_paths.append(str(readme))

            if cat_norm == "waystone" and model_segment is not None:
                _cleanup_unsuper_artifacts(model_dir, cat_norm, None)

            if not is_quiet:
                print(f"[UNSUP] {kind} -> KNN model saved as {pkl_path.name}")
            return output_paths

        # --- Armour segments: one KNN per defence segment ---
        if not is_quiet:
            print("[UNSUP] Armour branch - segment-wise KNN")
        df_feats = df_model.drop(columns=["price"], errors="ignore")

        for seg in _SEGMENTS:
            mask         = _segment_mask(df_feats, seg)
            seg_feats    = df_feats[mask].copy()
            seg_model_df = df_model[mask].copy()
            seg_overlay  = df_overlay[mask].copy()

            if len(seg_feats) < min_knn_rows:
                _cleanup_unsuper_artifacts(model_dir, cat_norm, seg)
                if not is_quiet:
                    print(f"[UNSUP] {seg} skipped (rows={len(seg_feats)} < min_rows={min_knn_rows})")
                continue

            drop0 = [
                c for c in ("ar_norm", "ev_norm", "es_norm")
                if c in seg_feats and seg_feats[c].nunique(dropna=False) <= 1
            ]
            tmp   = seg_feats.drop(columns=drop0)
            const = [c for c in tmp.columns if tmp[c].nunique(dropna=False) <= 1]
            Xdf   = tmp.drop(columns=const)

            Xnum   = Xdf.select_dtypes(include=[np.number]).fillna(0.0)
            if Xnum.empty:
                _cleanup_unsuper_artifacts(model_dir, cat_norm, seg)
                if not is_quiet:
                    print(f"[UNSUP] {seg} skipped (no numeric features)")
                continue
            scaler = StandardScaler().fit(Xnum)
            Xproc  = scaler.transform(Xnum)

            weights, weight_src = _compute_shap_weights(
                Xnum,
                cat_norm=cat_norm,
                seg=seg,
                is_quiet=is_quiet,
            )
            if weights is None:
                weights = [1.0 / max(len(Xnum.columns), 1)] * len(Xnum.columns)
                weight_src = "uniform"

            bundle = {
                "scaler":       scaler,
                "scaler_data":  {"mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist()},
                "feature_cols": list(Xnum.columns),
                "feature_weights": weights,
                "feature_weights_source": weight_src,
                "segment":      seg,
                "row_indices":  seg_model_df.index.tolist(),
                "X_all":        Xnum.to_numpy(dtype=np.float32),
                "model_price":  seg_model_df["price"].to_numpy(dtype=np.float32),
                "overlay_df":   seg_overlay,
                "n_neighbors":  knn_val,
                "algorithm":    "brute",
            }

            pkl_path = model_dir / f"{cat_norm}_{seg}_knn_model.pkl"
            _write_model_artifact_with_snapshot(
                pkl_path,
                bundle,
                training_context={
                    "matrix_file": matrix_file,
                    "training_stage": "unsupervised_knn",
                    "category": cat_norm,
                    "segment": seg,
                    "knn_k": knn_val,
                },
                matrix_file=matrix_file,
            )
            output_paths.append(str(pkl_path))

            readme = model_dir / f"{cat_norm}_{seg}_knn_model_readme.txt"
            lines = [
                f"Segment: {seg}",
                "Model  : Unsupervised (brute distances)",
                f"n_neighbors: {knn_val}",
                "algorithm  : brute",
                "",
                "Features:",
            ]
            lines.extend(f"  {col}" for col in Xnum.columns)
            _atomic_write_text(readme, "\n".join(lines) + "\n")
            output_paths.append(str(readme))

            if not is_quiet:
                print(f"[UNSUP] {seg} -> KNN model saved as {pkl_path.name}")

    return output_paths
