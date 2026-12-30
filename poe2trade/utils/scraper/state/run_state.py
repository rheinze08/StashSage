import hashlib
import json
import os
import secrets
import socket
import subprocess
from datetime import datetime, timezone

from .completion import write_json
from .journal import sha256_file


def _git_revision(repo_root):
    """(sha, dirty) for the working tree, or (None, None) outside a checkout.

    Recorded so a completion artifact can be traced back to the code that
    produced it. `dirty` matters as much as the sha: a run from an edited tree
    is not reproducible from the sha alone.
    """
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True,
            text=True, timeout=10,
        )
        if sha.returncode != 0:
            return None, None
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=repo_root, capture_output=True,
            text=True, timeout=10,
        )
        return sha.stdout.strip() or None, bool(status.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return None, None


def _safe_sha256_file(path):
    try:
        return sha256_file(path) if path and os.path.exists(path) else None
    except OSError:
        return None


def _config_digest(values):
    """Stable hash of the resolved SCRAPER_*/POE_* settings for this run.

    Secrets are excluded by name rather than by value so a new one cannot leak
    in unnoticed when the config grows.
    """
    redact = ("KEY", "TOKEN", "SECRET", "PASSWORD", "COOKIE", "AUTH")
    safe = {
        k: v for k, v in sorted(values.items())
        if not any(word in k.upper() for word in redact)
    }
    blob = json.dumps(safe, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _snapshot_fields(rates):
    """The rate values worth carrying forward, plus a short digest to cite them by.

    `fetched_at` rides along because a snapshot sourced from the cache can be up
    to RATES_TTL old, and training has no other way to tell that from a live one.
    """
    keep = {
        k: rates.get(k)
        for k in ("exalted", "chaos", "divine", "league", "source", "fetched_at")
        if k in rates
    }
    keep["id"] = _config_digest(keep)[:8]
    return keep


def _rate_snapshot(rates_cache_path):
    """Short digest of the rate cache the run planned against, plus its values."""
    if not rates_cache_path or not os.path.exists(rates_cache_path):
        return None
    try:
        with open(rates_cache_path, "r", encoding="utf-8") as stream:
            rates = json.load(stream)
    except (OSError, ValueError):
        return None
    return _snapshot_fields(rates)


def build_provenance(repo_root, season_file, types_file, rates_cache, config_values,
                     policy_version=3, rates=None, dataset_id=""):
    sha, dirty = _git_revision(repo_root)
    # Prefer the rates the run actually read over whatever sits in the cache
    # file. A run whose sources all fail returns hardcoded constants without
    # writing the cache, and the stale cache beside it would otherwise be
    # recorded as this run's rates.
    snapshot = _snapshot_fields(rates) if rates else _rate_snapshot(rates_cache)
    return {
        "code_revision": {"git_sha": sha, "dirty": dirty},
        "config_sha256": _config_digest(config_values),
        "season_file_sha256": _safe_sha256_file(season_file),
        "types_file_sha256": _safe_sha256_file(types_file),
        "rate_snapshot": snapshot,
        "dataset_id": dataset_id,
        "policy_version": policy_version,
    }


def new_run(category, league, range_set, rarity, provenance=None):
    now = datetime.now(timezone.utc)
    run_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{category}-{secrets.token_hex(3)}"
    metadata = {
        "run_id": run_id,
        "category": category,
        "league": league,
        "started_at": now.isoformat(),
        "range_set": range_set,
        "rarity": rarity,
        "source": socket.gethostname(),
        "pid": os.getpid(),
    }
    metadata.update(provenance or {})
    return metadata


def write_run(run_dir, metadata):
    write_json(run_dir / "run.json", {"schema_version": 1, **metadata})
