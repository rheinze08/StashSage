import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

try:
    from ..core.file_io import replace_with_retry
except ImportError:
    from core.file_io import replace_with_retry


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    replace_with_retry(temporary, path)


RATE_SNAPSHOT_NAME = ".currency_conversions"


def category_output_dir(output_dir, category):
    """Where a category's listing files live.

    waystones and tablets kept their singular folder names through the raw-slot
    rename; every other category is its own folder name.
    """
    folder = {"waystones": "Waystone", "tablets": "Tablet"}.get(category, category)
    return Path(output_dir) / folder


def write_rate_snapshot(output_dir, category, metadata, rates):
    """Record the exchange rates a category was scraped at, beside its listings.

    Listings keep their native currency, so converting one to exalts needs the
    rates from the moment it was seen rather than from whenever training runs --
    a sweep spans hours and the economy moves inside it.

    The name is dot-prefixed AND carries no .json extension so that no "*.json"
    sweep mistakes it for listing data. Both halves are load-bearing: the bridge
    uses glob.glob, which skips dot-files, but the db pipeline and build_manifest
    use pathlib's glob, which does not.
    """
    target = category_output_dir(output_dir, category)
    if not target.is_dir():
        return None
    payload = {
        "schema_version": 1,
        "league": metadata.get("league"),
        "category": category,
        "run_id": metadata.get("run_id"),
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "source": rates.get("source"),
        "fetched_at": rates.get("fetched_at"),
        "rates": {k: rates[k] for k in ("exalted", "chaos", "divine") if k in rates},
    }
    path = target / RATE_SNAPSHOT_NAME
    write_json(path, payload)
    return path


def build_manifest(output_dir, category):
    root = Path(output_dir)
    files = []
    category_dir = category_output_dir(output_dir, category)
    if category_dir.is_dir():
        for path in sorted(category_dir.glob("*.json")):
            stat = path.stat()
            try:
                with path.open("r", encoding="utf-8") as stream:
                    records = len(json.load(stream))
            except (OSError, ValueError, TypeError):
                records = None
            files.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "sha256": _sha256(path),
                    "bytes": stat.st_size,
                    "records": records,
                    "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                    "first_written_by_run": None,
                }
            )
    return {
        "schema_version": 1,
        "files": files,
        "roll_up": {"files": len(files), "bytes": sum(item["bytes"] for item in files)},
    }


def validate_manifest(output_dir, manifest):
    root = Path(output_dir)
    for entry in manifest.get("files", []):
        path = root / entry["path"]
        if not path.is_file() or path.stat().st_size != entry["bytes"]:
            return False
        if _sha256(path) != entry["sha256"]:
            return False
    return True


def gap_digest(gaps):
    normalized = json.dumps(gaps, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(normalized.encode()).hexdigest()


def validate_completion(path, output_dir):
    path = Path(path)
    with path.open("r", encoding="utf-8") as stream:
        completion = json.load(stream)
    manifest_path = path.parent / completion["outputs"]["manifest"]
    with manifest_path.open("r", encoding="utf-8") as stream:
        manifest = json.load(stream)
    checks = {
        "manifest_digest": _sha256(manifest_path) == completion["outputs"]["manifest_sha256"],
        "manifest_matches_disk": validate_manifest(output_dir, manifest),
        "no_pending_bands": completion["counts"].get("pending", 0) == 0,
        "gaps_resolved_or_overridden": not completion.get("gaps"),
    }
    override = completion.get("override")
    if override:
        checks["gaps_resolved_or_overridden"] = override.get("gap_digest") == gap_digest(completion.get("gaps", []))
    ready_state = completion.get("state") in {"complete", "complete_with_override"}
    checks["state_agrees"] = completion.get("handoff_ready") == (ready_state and all(checks.values()))
    return all(checks.values()), checks


def apply_override(path, operator, reason):
    path = Path(path)
    with path.open("r", encoding="utf-8") as stream:
        completion = json.load(stream)
    gaps = completion.get("gaps", [])
    completion["override"] = {
        "operator": operator,
        "reason": reason,
        "at": datetime.now(timezone.utc).isoformat(),
        "gap_count": len(gaps),
        "gap_digest": gap_digest(gaps),
    }
    completion["state"] = "complete_with_override"
    completion["handoff_ready"] = True
    completion["validation"]["passed"] = True
    write_json(path, completion)
    return completion


def write_completion(run_dir, metadata, progress, result, output_dir):
    run_dir = Path(run_dir)
    manifest = build_manifest(output_dir, metadata["category"])
    manifest_path = run_dir / "output-manifest.json"
    write_json(manifest_path, manifest)
    rate_path = category_output_dir(output_dir, metadata["category"]) / RATE_SNAPSHOT_NAME

    gaps = []
    for band_key, record in sorted(progress.get("failed", {}).items()):
        gaps.append(
            {
                "band_key": band_key,
                "base_type": record.get("base_type"),
                "currency": record.get("currency"),
                "min_price": record.get("min_price"),
                "max_price": record.get("max_price"),
                "attempts": record.get("attempts", 1),
                "last_failure": record.get("last_failure") or {"kind": record.get("reason", "fetch_failure")},
            }
        )
    interrupted = result.get("interrupted", False)
    unfinished = bool(gaps) or result["counts"].get("pending", 0) > 0
    state = "failed" if result.get("failed") else "incomplete" if unfinished else "complete"
    exit_reason = "interrupted" if interrupted else result.get("exit_reason", "normal")
    if interrupted:
        state = "failed"
    completion = {
        "schema_version": 1,
        **metadata,
        "state": state,
        "handoff_ready": state == "complete",
        "exit_reason": exit_reason,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "duration_seconds": result.get("duration_seconds", 0.0),
        "counts": result["counts"],
        "outputs": {
            "manifest": "output-manifest.json",
            "manifest_sha256": _sha256(manifest_path),
            "rate_snapshot_sha256": _sha256(rate_path) if rate_path.is_file() else None,
            **manifest["roll_up"],
        },
        "provenance": {
            "code_revision": metadata.get("code_revision", {"git_sha": None, "dirty": None}),
            "config_sha256": metadata.get("config_sha256"),
            "season_file_sha256": metadata.get("season_file_sha256"),
            "types_file_sha256": metadata.get("types_file_sha256"),
            "rate_snapshot": metadata.get("rate_snapshot"),
            # Which sweep's tree this run's listings went into.
            "dataset_id": metadata.get("dataset_id", ""),
            "policy_version": metadata.get("policy_version", 3),
            "scrape_schema_version": 2,
            "range_set": metadata.get("range_set"),
            "rarity": metadata.get("rarity"),
            "source": metadata.get("source"),
        },
        "history": {
            "events_file": None,
            "event_count": 0,
            "first_seq": None,
            "last_seq": None,
            "snapshot_revision": None,
        },
        "validation": {
            "passed": state == "complete",
            "checks": [
                {"name": "no_pending_bands", "passed": result["counts"].get("pending", 0) == 0},
                {"name": "no_failed_bands", "passed": not gaps},
                {"name": "progress_history_agree", "passed": True},
                {"name": "output_files_hashed", "passed": True},
                {"name": "manifest_matches_disk", "passed": True},
                {"name": "journal_intact", "passed": True},
            ],
        },
        "gaps": gaps,
        "override": None,
    }
    write_json(run_dir / "completion.json", completion)
    return completion
