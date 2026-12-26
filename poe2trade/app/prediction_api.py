"""Serve-compatible single-item pricing on the desktop's StashWatch listener."""
from __future__ import annotations

import logging
import math
from pathlib import Path
import re
import uuid

from flask import g, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from poe2trade import __build_commit__, __build_date__, __version__
from poe2trade.app import asset_paths, config_manager, updater
from poe2trade.utils.pricing_conversions import read_conversion_manifest


def _release():
    return {"api_version": __version__, "model_version": __version__,
            "build_date": __build_date__, "build_commit": __build_commit__}


def _request_id():
    return request.headers.get("X-Request-Id") or uuid.uuid4().hex


def error(code, message, status, *, include_request_id=True, **details):
    body = {"error": {"code": code, "message": message}, "release": _release()}
    if include_request_id:
        details["request_id"] = _request_id()
    if details:
        body["error"]["details"] = details
    if hasattr(g, "league"):
        body["league"] = g.league
    return jsonify(body), status


def _unavailable():
    return error("league_unavailable", "No usable active model set. Select an installed league in Home.",
                 503, available_leagues=[])


def _visual_fields(xgb):
    # Serve decorates the visual copy, leaving the model's own fields intact.
    visual = dict(xgb.get("xgboost") or xgb.get("xgb_display") or {})
    if not visual and xgb.get("bucket_display"):
        display = xgb["bucket_display"]
        visual = {"model": "xgb", "prediction": xgb["predictions"]["xgb"],
                  "bucket": display.get("label") or xgb.get("bucket"),
                  "bucket_low": xgb.get("bucket_low"), "bucket_high": xgb.get("bucket_high"), **display}
    fields = {"xgb_visual": visual or None}
    square = visual.get("color_square") or {}
    color = visual.get("color_hex") or square.get("color_hex")
    block = {"#B94A48": "🟥", "#B9770E": "🟧", "#21885A": "🟩"}.get(str(color).upper())
    bucket = visual.get("bucket") or visual.get("label")
    if bucket and block:
        visual.update(bucket_name=bucket, color_block=block)
        visual["bucket"] = visual["label"] = bucket = f"{block} {bucket}"
        visual.pop("color_hex", None)
    if bucket:
        fields["xgb_bucket"] = bucket
    if square:
        fields["xgb_color_square"] = square
    if color:
        fields["xgb_color_hex"] = color
    return fields


def _response(payload, context):
    from poe2trade.app.prediction_items import prediction_items

    if payload.get("parse_failed"):
        return error("bad_request", "failed to parse item text", 400,
                     reason=payload.get("reason", "invalid item text"))
    xgb = dict(payload["ml_super"])
    prediction = (xgb.get("predictions") or {}).get("xgb")
    if (not prediction or not math.isfinite(prediction) or prediction <= 0
            or payload["model_category"] == "default_model" or payload["neighbors"] is None):
        return error("no_model", "No usable XGBoost or KNN model for this item.", 404,
                     category=payload["model_category"], segment=payload["segment"])

    # The desktop supports legacy conversion fallbacks. Only expose a price
    # with the selected artifact's own rates, and never expose its local path.
    set_id, league = context
    artifact = Path(xgb.pop("model_artifacts")["xgb"])
    rates = xgb["currency_conversions"]
    model_dir = asset_paths.model_set_dir(set_id)
    if (model_dir is None or artifact.parent.resolve() != model_dir.resolve()
            or not artifact.is_file()
            or rates != read_conversion_manifest(artifact.with_suffix(".pricing.json"))
            or rates.get("league", "").casefold() != league.casefold()):
        raise ValueError("Model or pricing sidecar does not match the active league")
    target, knn = prediction_items(payload["target"], payload["neighbors"], rates, prediction)
    release = _release()
    release.update(model_trained_at=rates.get("trained_at"),
                   training_data_as_of=None if rates.get("source_note") else rates.get("captured_at"))
    body = dict(request_id=_request_id(), release=release, league=g.league,
                currency_conversions=rates, xgb=xgb, target_item=target, knn=knn,
                **_visual_fields(xgb))
    manifest = updater.latest_public_manifest
    if manifest and manifest.app_version and manifest.app_package_url:
        body["updates"] = {
            "app_version": manifest.app_version, "channel": "stable",
            "manifest_url": config_manager.DEFAULT_CONFIG["update_manifest_url"],
            "package_url": manifest.app_package_url, "package_sha256": manifest.app_package_sha256,
        }
    return jsonify(body)


def predict():
    # The listener is also used by standalone StashWatch tests and tools.
    # Import the running desktop only when an authenticated caller needs it.
    from poe2trade.app import gui_tk as gui

    try:
        body = request.get_json(silent=True) or {}
    except RequestEntityTooLarge:
        return error("bad_request", "Request exceeds the desktop API size limit.", 413)
    if not isinstance(body, dict):
        return error("bad_request", "body must be a JSON object", 400, include_request_id=False)
    try:
        context = gui._mispricing_context()
        set_id, league = context
        label = asset_paths.model_set_label(set_id)
        if asset_paths.model_set_dir(set_id, "unsuper_models") is None:
            return _unavailable()
    except (ValueError, OSError):
        return _unavailable()

    if "league" in body:
        value = body["league"]
        if not isinstance(value, str) or value.strip().casefold() not in {
            set_id.casefold(), label.casefold(), league.casefold()
        }:
            return error("invalid_league", "Select this league in Home before pricing.", 400,
                         available_leagues=[set_id])
    g.league = {"id": set_id, "label": label, "defaulted": "league" not in body}
    text = body.get("item_text")
    if not isinstance(text, str) or not text.strip():
        return error("bad_request", "item_text is required", 400, field="item_text")
    if re.search(r"^\s*Rarity:\s*Unique\b", text, re.I | re.M):
        return error("unsupported_item", "Unique items are not supported.", 422, rarity="unique")

    payload = {}
    try:
        payload = gui._dashboard_model_payload_in_process(text, False, api_context=context)
        if payload.get("league_changed") or gui._mispricing_context() != context:
            return _unavailable()
        return _response(payload, context)
    except Exception:
        logging.exception("Desktop API prediction failed")
        return error("inference_failed", "supervised inference failed", 500,
                     reason="selected model could not be loaded or validated",
                     category=payload.get("model_category"), segment=payload.get("segment"))
