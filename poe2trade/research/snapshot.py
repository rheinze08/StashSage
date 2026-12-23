"""Freeze completed scrape categories without changing the authoritative tree."""
from __future__ import annotations

from collections import Counter
import gzip
import json
import importlib.metadata
import math
import re
import shutil
import tempfile
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .redaction import POLICY_VERSION, pseudonymous_item_id, redact_records, report as redaction_report
from .common import digest, fs_path, read_json, sha256, token, under, write_json
from poe2trade.utils.scraper.state.identity import output_folder, slug
from poe2trade.utils.scraper.state.layout import StateLayout
from poe2trade.utils.scraper.state.locks import CategoryLock


CATEGORIES = frozenset(("amulets belts body_armour boots bows crossbows daggers foci gloves helmets "
                        "jewels maces quarterstaves quivers rings sceptres shields spears staves "
                        "swords tablets talismans wands waystones").split())
OBSERVATION_SCHEMA = pa.schema([
    ("observation_id", pa.string()), ("item_id", pa.string()), ("category", pa.string()),
    ("base", pa.string()), ("name", pa.string()), ("price_native", pa.float64()),
    ("currency", pa.string()), ("observed_at", pa.string()), ("indexed_at", pa.string()),
    ("source_path", pa.string()), ("source_sha256", pa.string()), ("source_record", pa.int64()),
])


def observation_id(league, dataset, category, source_hash, index):
    return digest([league, dataset, category, source_hash, index])


def _finite(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError):
        return None


def _artifact(root, path, kind, category, **extra):
    result = {"path": Path(path).relative_to(root).as_posix(), "kind": kind,
              "category": category, "bytes": Path(path).stat().st_size,
              "sha256": sha256(path), "access": "restricted" if kind in {"raw", "completion", "source_manifest"} else "research"}
    if Path(path).suffix == ".parquet":
        parquet = pq.ParquetFile(path)
        result.update(rows=parquet.metadata.num_rows,
                      schema=[{"name": f.name, "type": str(f.type)} for f in parquet.schema_arrow])
    result.update(extra)
    return result


def _completion(layout, category, dataset, run_id=None):
    matches = []
    for path in layout.runs(category).glob("*/completion.json"):
        data = read_json(path)
        if data.get("provenance", {}).get("dataset_id") == dataset:
            if run_id is None or data.get("run_id") == run_id:
                matches.append((data.get("completed_at", ""), path, data))
    if not matches:
        raise ValueError(f"No completion for {dataset}/{category}")
    _, path, data = max(matches, key=lambda entry: (entry[0], str(entry[1])))
    return path, data


def _freeze_category(source, stage, league, dataset, category, layout, run_id=None):
    artifacts = []
    with CategoryLock(layout.lock(category), "research-snapshot"):
        completion_path, completion = _completion(layout, category, dataset, run_id)
        if (slug(completion.get("league")) != league or completion.get("category") != category
                or completion.get("state") != "complete" or completion.get("handoff_ready") is not True
                or completion.get("override") or completion.get("gaps")
                or completion.get("counts", {}).get("pending", 0)):
            raise ValueError(f"Completion is not publishable: {category}")
        manifest_path = under(completion_path.parent, completion["outputs"]["manifest"])
        if sha256(manifest_path) != completion["outputs"]["manifest_sha256"]:
            raise ValueError("Completion manifest hash mismatch")
        manifest = read_json(manifest_path)
        folder = output_folder(category)
        rate_path = under(source, folder + "/.currency_conversions")
        expected_rate_hash = completion["outputs"].get("rate_snapshot_sha256")
        if expected_rate_hash and (not rate_path.is_file() or sha256(rate_path) != expected_rate_hash):
            raise ValueError("Category rate snapshot hash mismatch")
        try:
            rates = read_json(rate_path)
            if (slug(rates.get("league")) != league or rates.get("category") != category
                    or not all((_finite(rates["rates"].get(k)) or 0) > 0 for k in ("chaos", "divine"))):
                raise ValueError("Invalid category rate snapshot")
        except (OSError, KeyError, TypeError) as exc:
            raise ValueError("Missing or invalid category rate snapshot") from exc
        seen = set()
        total = 0
        for entry in manifest["files"]:
            rel = entry["path"]
            path = under(source, rel)
            if path.parent != under(source, folder) or path.suffix != ".json" or rel in seen:
                raise ValueError("Unexpected or duplicate manifest artifact")
            seen.add(rel)
            # Copy under the writer's lock, then verify the exact frozen bytes.
            target = stage / "raw" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            if target.stat().st_size != entry["bytes"] or sha256(target) != entry["sha256"]:
                raise ValueError(f"Source artifact hash mismatch: {rel}")
            rows = read_json(target)
            if not isinstance(rows, list) or len(rows) != entry.get("records"):
                raise ValueError(f"Source artifact record count mismatch: {rel}")
            total += len(rows)
        actual = {p.relative_to(source).as_posix() for p in under(source, folder).glob("*.json")}
        if actual != seen:
            raise ValueError("Category files differ from completion manifest")
        for origin, name, kind in ((rate_path, "rates.json", "rates"),
                                   (completion_path, "completion.json", "completion"),
                                   (manifest_path, "source-manifest.json", "source_manifest")):
            target = stage / "provenance" / category / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin, target)
            artifacts.append(_artifact(stage, target, kind, category))
    record = {"category": category, "run_id": completion["run_id"], "records": total,
              "started_at": completion.get("started_at"), "completed_at": completion.get("completed_at"),
              "state": "complete", "timestamp_precision": "collection_time_when_available_else_scrape_window",
              "rate_hash_verified_at_completion": bool(expected_rate_hash),
              "rates": rates, "provenance": completion.get("provenance", {})}
    return record, artifacts


def _model_category(category, path, rows):
    if category == "jewels":
        return token(path.stem)
    if category == "tablets":
        if not path.stem.endswith("_Tablet"):
            raise ValueError(f"Unclassified tablet: {path.name}")
        return token("Tablet_" + path.stem[:-7])
    if category in {"maces", "shields", "swords"}:
        names = {p.get("name") for r in rows for p in r["item"].get("properties", [])}
        mapping = {"[Mace|One Hand Mace]": "Mace_One_Hand_Mace",
                   "[Mace|Two Hand Mace]": "Mace_Two_Hand_Mace",
                   "[Sword|One Hand Sword]": "Sword_One_Hand_Sword",
                   "[Sword|Two Hand Sword]": "Sword_Two_Hand_Sword",
                   "[Shield]": "Shield", "[Buckler]": "Buckler",
                   # Conquerors of Wraeclast split the shield item class into
                   # distinct property tags; training still folds every
                   # non-buckler shield into the single Shield model category.
                   "[TowerShield|Tower Shield]": "Shield",
                   "[CrestShield|Crest Shield]": "Shield",
                   "[Targe]": "Shield"}
        found = {value for key, value in mapping.items() if key in names}
        if len(found) != 1:
            raise ValueError(f"Ambiguous model category: {path.name}")
        return found.pop()
    return output_folder(category)


def _canonical_feature_name(filename):
    """Map a matrix-builder filename to ``(kind, bundle basename)``.

    Builder names repeat the model category already named by the containing
    directory (``Mace_Two_Hand_Mace_agg_parsed_feature_matrix_model...``);
    under a bundle's 64-char build dir those pushed Windows paths past
    MAX_PATH. Bundle consumers resolve artifacts through the manifest, so a
    fixed short name per kind inside the model directory loses nothing.
    """
    rows = filename.endswith(".parquet.rows.parquet")
    if rows:
        filename = filename[: -len(".rows.parquet")]
    if filename.endswith(".pricing.json"):
        pricing, stem = True, filename[: -len(".pricing.json")]
    elif filename.endswith(".parquet"):
        pricing, stem = False, filename[: -len(".parquet")]
    else:
        raise ValueError(f"Unexpected feature artifact: {filename}; disable Excel export")
    tier = re.search(r"_T(\d+)(?:_|$)", stem)
    tier = f"_t{tier.group(1)}" if tier else ""
    if stem.endswith("_feature_matrix_model"):
        core = "model"
    elif stem.endswith("_feature_matrix_overlay"):
        core = "overlay"
    else:
        core = "parsed"
    if pricing:
        return "pricing", f"{core}{tier}.pricing.json"
    if rows:
        return "lineage", f"{core}{tier}.parquet.rows.parquet"
    return core, f"{core}{tier}.parquet"


def _derive_category(stage, record, league, dataset, features):
    import pandas as pd
    from poe2trade.utils.parse_utils import parse_item_json
    from poe2trade.utils.matrix_utils import build_feature_matrix, build_waystone_tier_matrices

    category = record["category"]
    artifacts, groups, rejected = [], {}, []
    removed_total, record_total = Counter(), 0
    for source in sorted((stage / "raw" / output_folder(category)).glob("*.json")):
        rows = read_json(source)
        source_hash = sha256(source)
        rel = source.relative_to(stage / "raw").as_posix()
        observations = []
        for index, row in enumerate(rows):
            item = row.get("item")
            if not isinstance(item, dict) or slug(item.get("league", league)) != league:
                raise ValueError(f"Invalid item or wrong league: {rel} record {index}")
            price = (row.get("listing") or {}).get("price") or {}
            collected = row.get("collection") or {}
            observations.append({"observation_id": observation_id(league, dataset, category, source_hash, index),
                                 "item_id": pseudonymous_item_id(item.get("id")), "category": category,
                                 "base": item.get("baseType"), "name": item.get("name"),
                                 "price_native": _finite(price.get("amount")), "currency": price.get("currency"),
                                 "observed_at": collected.get("observed_at"), "indexed_at": collected.get("indexed_at"),
                                 "source_path": rel, "source_sha256": source_hash, "source_record": index})
        path = stage / "observations" / category / (source.stem + ".parquet")
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(observations, schema=OBSERVATION_SCHEMA), path, compression="zstd")
        artifacts.append(_artifact(stage, path, "observations", category))
        if features and rows:
            model_category = _model_category(category, source, rows)
            if source.name.lower().startswith("runeforged"):
                rejected.append({"source": rel, "reason": "runeforged_filter", "records": len(rows)})
            else:
                frame = parse_item_json(str(source), category=model_category, include_lineage=True)
                indices = frame.attrs["source_records"]
                rejected.extend({"source": rel, **r} for r in frame.attrs["excluded_records"])
                frame.attrs = {}
                group = groups.setdefault(model_category, {"frames": [], "ids": []})
                if not frame.empty:
                    group["frames"].append(frame)
                    group["ids"].extend(observations[i]["observation_id"] for i in indices)
        # Seller-identifying fields never reach the bundle; source_sha256 still names the
        # exact scrape file so lineage survives. gzip with a fixed mtime stays reproducible.
        clean, removed = redact_records(rows)
        removed_total.update(removed)
        compressed = source.with_suffix(".json.gz")
        with compressed.open("wb") as out:
            with gzip.GzipFile(fileobj=out, mode="wb", filename="", mtime=0) as stream:
                stream.write((json.dumps(clean, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
        artifacts.append(_artifact(stage, compressed, "raw", category, source_sha256=source_hash,
                                   source_path=rel, records=len(rows), redaction=POLICY_VERSION))
        source.unlink()
        record_total += len(rows)
    redaction = stage / "provenance" / category / "redaction.json"
    write_json(redaction, redaction_report(removed_total, record_total))
    artifacts.append(_artifact(stage, redaction, "redaction", category))
    if features:
        rates = record["rates"]
        pricing = {"schema_version": 1, "league": rates["league"], "target_currency": "exalted",
                   "chaos_to_exalt": rates["rates"]["chaos"], "divine_to_exalt": rates["rates"]["divine"],
                   "source": rates.get("source"), "scrape_run_id": rates.get("run_id"),
                   "scrape_captured_at": rates.get("captured_at")}
        for name, group in sorted(groups.items()):
            if not group["frames"]:
                continue
            from poe2trade.db.parse_cat import _concat_safely, _cast_canonical_dtypes, _reorder_columns
            frame = _reorder_columns(_cast_canonical_dtypes(_concat_safely(group["frames"])))
            # No "_agg_parsed" infix here: inside a bundle the manifest, not
            # the training pipeline's filename convention, is authoritative,
            # and shorter staged names keep Windows paths under MAX_PATH.
            path = stage / "features" / category / name / (name + ".parquet")
            path.parent.mkdir(parents=True, exist_ok=True)
            frame.to_parquet(path, index=False)
            pd.DataFrame({"observation_id": group["ids"]}).to_parquet(str(path) + ".rows.parquet", index=False)
            if category == "waystones":
                build_waystone_tier_matrices(str(path), observation_ids=group["ids"], pricing=pricing)
            else:
                build_feature_matrix(str(path), observation_ids=group["ids"], pricing=pricing)
            # Rename first, collect second: the lineage cross-check below
            # resolves sidecars by their canonical (renamed) names.
            renamed = []
            for generated in sorted(path.parent.iterdir()):
                kind, canonical = _canonical_feature_name(generated.name)
                target = generated.with_name(canonical)
                if target != generated:
                    generated.replace(target)
                renamed.append((target, kind))
            for generated, kind in renamed:
                extra = {"model_category": name}
                if kind in {"parsed", "model", "overlay"}:
                    lineage = Path(str(generated) + ".rows.parquet")
                    extra["lineage"] = lineage.relative_to(stage).as_posix()
                    if kind == "model":
                        extra["pricing"] = generated.with_suffix(".pricing.json").relative_to(stage).as_posix()
                    if pq.read_metadata(generated).num_rows != pq.read_metadata(lineage).num_rows:
                        raise ValueError("Feature lineage row mismatch")
                artifacts.append(_artifact(stage, generated, kind, category, **extra))
        report = stage / "provenance" / category / "exclusions.json"
        write_json(report, {"parser_exclusions": rejected,
                            "matrix_filters": ["annul currency", "waystone supported tiers and positive finite prices"],
                            "training_stage": "pre-training; numeric selection and constant pruning occur in train_utils"})
        artifacts.append(_artifact(stage, report, "exclusions", category))
    return artifacts


def recipe():
    import poe2trade
    root = Path(__file__).resolve().parents[1]
    names = ["utils/parse_utils.py", "utils/matrix_utils.py", "db/parse_cat.py", "db/categories.py", "__init__.py",
             "db/files/ring_amulet_quality_lookup.xlsx"]
    names.extend("research/" + p.name for p in Path(__file__).parent.glob("*.py"))
    return {"version": 1, "redaction": POLICY_VERSION, "sources": {n: sha256(root / n) for n in sorted(names)},
            "dependencies": {n: importlib.metadata.version(n) for n in ("pandas", "numpy", "pyarrow")},
            "settings": {k: getattr(poe2trade, k, None) for k in ("buyout_only", "item_status_feature_flag", "corrupted_feature_flag")}}


def prepare_dataset(output_root, destination, *, dataset_id, league, categories,
                    state_root=None, run_ids=None, features=False):
    dataset_id, league = token(dataset_id), token(league)
    if not categories or any(c not in CATEGORIES for c in categories) or len(set(categories)) != len(categories):
        raise ValueError("Select distinct known scrape categories")
    output_root, destination = Path(output_root).resolve(), Path(destination).resolve()
    if destination.is_relative_to(output_root) or output_root.is_relative_to(destination):
        raise ValueError("Research destination must be separate from scraper output")
    source = under(output_root, "sweeps/" + dataset_id)
    layout = StateLayout(output_root, league, state_dir=state_root)
    destination.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".preparing-", dir=destination))
    try:
        records, artifacts = [], []
        for category in sorted(categories):
            record, entries = _freeze_category(source, stage, league, dataset_id, category, layout,
                                                (run_ids or {}).get(category))
            records.append(record)
            artifacts.extend(entries)
        for record in records:
            artifacts.extend(_derive_category(stage, record, league, dataset_id, features))
        manifest = {"schema_version": 1, "dataset_id": dataset_id, "league": league,
                    "categories": records, "features": bool(features), "recipe": recipe(),
                    "artifacts": sorted(artifacts, key=lambda a: a["path"]),
                    "research_notes": "Sampled asking prices, not completed sales. Historical per-item timestamps may be unknown."}
        manifest["build_id"] = digest(manifest)
        write_json(stage / "manifest.json", manifest)
        validate_bundle(stage)
        target = destination / manifest["build_id"]
        with CategoryLock(destination / ".locks" / (manifest["build_id"] + ".lock"), "research-finalize"):
            if target.exists():
                validate_bundle(target)
            else:
                stage.rename(target)
        return target
    finally:
        if stage.exists() and stage.parent == destination and stage.name.startswith(".preparing-"):
            shutil.rmtree(stage)


def validate_bundle(bundle):
    bundle = Path(bundle)
    manifest = read_json(bundle / "manifest.json")
    identity = dict(manifest)
    build_id = identity.pop("build_id", None)
    if manifest.get("schema_version") != 1 or build_id != digest(identity):
        raise ValueError("Invalid research manifest identity")
    paths = set()
    for entry in manifest["artifacts"]:
        path = under(bundle, entry["path"])
        if entry["path"] in paths or not fs_path(path).is_file() or fs_path(path).stat().st_size != entry["bytes"] or sha256(path) != entry["sha256"]:
            raise ValueError(f"Invalid research artifact: {entry['path']}")
        paths.add(entry["path"])
    for entry in manifest["artifacts"]:
        for field in ("lineage", "pricing"):
            if field in entry and entry[field] not in paths:
                raise ValueError(f"Missing artifact dependency: {entry[field]}")
    return manifest
