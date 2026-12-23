"""Audit high-divine listing density with the scraper's rate-limited trade API.

This does not fetch item details or write training data. It only runs trade
search POSTs for base type + divine price bands, records result totals, and
summarizes which category/base tails justify extending the divine range.

Example:

    python audit_divine_tail.py modeled --delay 2 --output output/divine_tail_audit.json
    python audit_divine_tail.py rings amulets jewels --mode all --delay 2

Every probe is live trade-API quota, so its result must survive anything that
can happen to the process running it:

* Inside a container, every report and progress path must resolve under the
  mounted output root (``SCRAPER_PERSISTENT_ROOT``). A path outside it lands in
  the container's disposable filesystem and dies with ``--rm``; that is refused
  before the first search. Git Bash turning ``/app/output`` into
  ``C:/Program Files/Git/app/output`` produced exactly such a path.
* Progress is saved after every probe, one file per slot, under a short lock
  and merged with what is already on disk, so concurrent writers (a GUI and a
  CLI worker, or an orphaned container and its rerun) cannot erase each other.
  Slot files also make results independent of which worker probed them.
* A search that cannot reach the trade API (tunnel down, connection refused,
  timeouts, 429/5xx/soft-ban after the fetcher's own waits) is never recorded:
  the worker waits, asks its VPN to reconnect, and retries the same search.
  Only a request the API rejects outright is recorded, as a failure -- never
  as a result -- so a resumed run retries it instead of skipping it forever.
* SIGTERM/SIGINT (``docker stop``) stop at the next wait and still write the
  partial report; at most the one in-flight search is lost.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone

import requests

try:
    from .config import AUDIT_DIR, DEFAULT_CATEGORIES, HEADERS, LEAGUE, SEARCH_URL, WORKER_ID
    from .core import fetcher
    from .core.fetcher import RequestCancelled, limited_post
    from .core.progress import display
    from .core.query_builder import build_query_payload
    from .core.utils import load_types_data, resolve_categories
except ImportError:
    from config import AUDIT_DIR, DEFAULT_CATEGORIES, HEADERS, LEAGUE, SEARCH_URL, WORKER_ID
    from core import fetcher
    from core.fetcher import RequestCancelled, limited_post
    from core.progress import display
    from core.query_builder import build_query_payload
    from core.utils import load_types_data, resolve_categories


DEFAULT_BANDS = [
    (501, 1000),
    (1001, 1500),
    (1501, 2000),
    (2001, 3000),
    (3001, 5000),
    (5001, 10000),
    (10001, None),
]

# Set in the image. Unset (a run on the host) means there is no disposable
# filesystem to protect against, so the check is skipped.
PERSISTENT_ROOT_ENV = "SCRAPER_PERSISTENT_ROOT"
REQUIRE_MOUNTED_ROOT_ENV = "SCRAPER_REQUIRE_MOUNTED_ROOT"

WORKER_REPORT_DIR = "divine-tail-workers"
PROGRESS_DIR_NAME = "divine-tail-progress"
LEGACY_PROGRESS_NAME = ".divine_tail_audit_progress.json"

# A progress write holds its lock for milliseconds, so a lock this old belongs
# to a process that died mid-write.
LOCK_STALE_SECONDS = 30.0
LOCK_TIMEOUT_SECONDS = 300.0

# An unreachable API is retried in place, never recorded. On 2026-09-15 a
# dropped tunnel marked 675 searches failed in about an hour because each
# error was recorded and the loop moved straight on.
RECONNECT_BACKOFF_BASE = 5.0
RECONNECT_BACKOFF_MAX = 120.0
RECONNECT_EVERY_ATTEMPTS = 3
# Rejections that retrying cannot fix; everything else is treated as transient.
PERMANENT_HTTP_STATUSES = {400, 404, 413, 414, 422}
_JSON_ERRORS = tuple(
    cls for cls in (getattr(requests.exceptions, "JSONDecodeError", None),) if cls is not None
)
_sleep = time.sleep


class UnsafeAuditPath(RuntimeError):
    """An audit path would not survive the container that writes it."""


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


_REPLACE_ATTEMPTS = 50


def _read_json(path, default):
    if not path or not os.path.exists(path):
        return default
    # Deliberately not tolerant of corrupt JSON: every write is atomic, so a
    # file that does not parse needs a human, not a silent overwrite. Only a
    # Windows sharing violation (another process mid-replace) is retried.
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.02)


def _write_json(path, payload):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        # Windows refuses to replace a file another process has open for
        # reading (a concurrent load); that clears in milliseconds.
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(0.02)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _safe_name(value):
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(value)) or "_"


def require_persistent_paths(paths):
    """Refuse to start when any audit path would die with its container."""
    root = os.getenv(PERSISTENT_ROOT_ENV, "").strip()
    if not root:
        return
    if not os.path.isabs(root):
        raise UnsafeAuditPath(f"{PERSISTENT_ROOT_ENV}={root!r} is not an absolute path")
    real_root = os.path.realpath(root)
    if os.getenv(REQUIRE_MOUNTED_ROOT_ENV, "").strip().lower() in {"1", "true", "yes"}:
        if not os.path.ismount(real_root):
            raise UnsafeAuditPath(
                f"{root} is not a mounted host directory; everything written there "
                "would be deleted with the container"
            )
    for path in paths:
        if not path:
            continue
        if not os.path.isabs(path):
            raise UnsafeAuditPath(
                f"audit path {path!r} is relative, so it resolves inside the container's "
                f"disposable filesystem, not {root}. A host shell rewriting /app/output "
                "(e.g. Git Bash without MSYS_NO_PATHCONV=1) produces paths like this."
            )
        real = os.path.realpath(path)
        if os.path.commonpath([real_root, real]) != real_root:
            raise UnsafeAuditPath(f"audit path {path!r} is outside the mounted output root {root}")


class _FileLock:
    """Cross-process mutex for one progress file, valid across bind mounts."""

    def __init__(self, target, timeout=LOCK_TIMEOUT_SECONDS):
        self.path = f"{target}.lock"
        self.timeout = timeout

    def __enter__(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except (FileExistsError, PermissionError):
                # PermissionError: on Windows, creating a file whose previous
                # holder is mid-delete fails with access denied, not "exists".
                # It means the same thing here -- the lock is busy -- and was
                # previously raised out of record(), losing that probe's write.
                self._break_if_stale()
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"progress lock {self.path} held for over {self.timeout:.0f}s")
                time.sleep(0.05)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(f"{socket.gethostname()} {os.getpid()} {_now_iso()}\n")
            return self

    def _break_if_stale(self):
        try:
            age = time.time() - os.path.getmtime(self.path)
        except OSError:
            return
        if age < LOCK_STALE_SECONDS:
            return
        # Rename first: only one contender can win it, so two processes that
        # both judge the lock stale cannot delete a lock the other just took.
        graveyard = f"{self.path}.stale-{uuid.uuid4().hex}"
        try:
            os.rename(self.path, graveyard)
            os.remove(graveyard)
        except OSError:
            pass

    def __exit__(self, *_exc):
        try:
            os.remove(self.path)
        except OSError:
            pass


def _split_progress(payload):
    """Separate completed results from failures, including legacy error rows."""
    results, failures = {}, dict((payload or {}).get("failures") or {})
    for key, row in ((payload or {}).get("results") or {}).items():
        if isinstance(row, dict) and "error" in row:
            failures[key] = row
        else:
            results[key] = row
    for key in results:
        failures.pop(key, None)
    return results, failures


class ProgressStore:
    """Resumable probe results, merged on every write so no writer drops rows.

    ``progress_dir`` keeps one file per slot, shared by every worker and the GUI;
    ``progress_file`` is the older single-file layout. A legacy single file next
    to a progress directory is read so earlier results are not re-probed, but it
    is never written.
    """

    def __init__(self, progress_file=None, progress_dir=None, legacy_files=()):
        if bool(progress_file) == bool(progress_dir):
            raise ValueError("exactly one of progress_file or progress_dir is required")
        self.progress_file = progress_file
        self.progress_dir = progress_dir
        self.legacy_files = [path for path in legacy_files if path]

    def path_for(self, slot):
        return self.progress_file or os.path.join(self.progress_dir, f"{_safe_name(slot)}.json")

    def guard_paths(self):
        return [self.progress_file or self.progress_dir]

    def preflight_path(self):
        if self.progress_file:
            return f"{self.progress_file}.preflight"
        return os.path.join(self.progress_dir, ".preflight")

    def _files(self):
        files = list(self.legacy_files)
        if self.progress_file:
            files.append(self.progress_file)
        elif os.path.isdir(self.progress_dir):
            files.extend(
                os.path.join(self.progress_dir, name)
                for name in sorted(os.listdir(self.progress_dir))
                if name.endswith(".json") and not name.startswith(".")
            )
        return files

    def load(self):
        results, failures = {}, {}
        for path in self._files():
            file_results, file_failures = _split_progress(_read_json(path, {}))
            for key, row in file_results.items():
                current = results.get(key)
                if current is None or str(row.get("updated_at", "")) >= str(current.get("updated_at", "")):
                    results[key] = row
            failures.update(file_failures)
        for key in results:
            failures.pop(key, None)
        return results, failures

    def record(self, key, row, league, failure=False):
        path = self.path_for(row["slot"])
        with _FileLock(path):
            results, failures = _split_progress(_read_json(path, {}))
            if failure:
                if key not in results:
                    failures[key] = row
            else:
                results[key] = row
                failures.pop(key, None)
            _write_json(
                path,
                {"generated_at": _now_iso(), "league": league, "results": results, "failures": failures},
            )


def default_paths(worker_id=None, audit_dir=None):
    """Where a report and its progress live; one report per worker when set."""
    worker_id = WORKER_ID if worker_id is None else worker_id
    audit_dir = audit_dir or AUDIT_DIR
    if worker_id:
        output = os.path.join(audit_dir, WORKER_REPORT_DIR, f"{_safe_name(worker_id)}.json")
    else:
        output = os.path.join(audit_dir, "divine_tail_audit.json")
    return {"output": output, "progress_dir": os.path.join(audit_dir, PROGRESS_DIR_NAME)}


def _store_for(args):
    progress_file = getattr(args, "progress", None)
    if progress_file:
        return ProgressStore(progress_file=progress_file)
    progress_dir = getattr(args, "progress_dir", None) or default_paths()["progress_dir"]
    legacy = os.path.join(os.path.dirname(os.path.abspath(progress_dir)), LEGACY_PROGRESS_NAME)
    return ProgressStore(progress_dir=progress_dir, legacy_files=[legacy])


def _parse_bands(raw_bands):
    if not raw_bands:
        return list(DEFAULT_BANDS)
    bands = []
    for raw in raw_bands:
        if ":" not in raw:
            raise ValueError(f"Band must be MIN:MAX or MIN:, got {raw!r}")
        lo_raw, hi_raw = raw.split(":", 1)
        lo = int(lo_raw)
        hi = int(hi_raw) if hi_raw else None
        bands.append((lo, hi))
    return bands


def _band_label(lo, hi):
    return f"{lo}-{'+' if hi is None else hi}"


def _task_key(base_type, rarity, lo, hi):
    return "|".join([base_type["slot"], base_type["type"], rarity, "divine", str(lo), str(hi)])


def _select_categories(requested, types_data):
    presets = {"modeled", "models", "model_supported"}
    lowered = {c.lower() for c in requested}
    if not requested or lowered & presets:
        if DEFAULT_CATEGORIES:
            return list(DEFAULT_CATEGORIES)
        return list(types_data["dirs"].keys())
    if "all" in lowered:
        return list(types_data["dirs"].keys())
    return requested


def _base_rows(categories, types_data, mode, sample_size):
    rows = []
    resolved_categories = resolve_categories(categories, types_data["entries"])
    for parent, parent_entries in types_data["entries"].items():
        for slot in resolved_categories:
            for entry in parent_entries.get(slot, []):
                item_type = entry.get("type") if isinstance(entry, dict) else None
                if item_type:
                    rows.append({"parent": parent, "slot": slot, "type": item_type})

    rows.sort(key=lambda row: (row.get("slot", ""), row.get("type", "")))
    if mode == "all":
        return rows

    by_slot = defaultdict(list)
    for row in rows:
        by_slot[row.get("slot", "")].append(row)

    sampled = []
    for slot_rows in by_slot.values():
        if len(slot_rows) <= sample_size:
            sampled.extend(slot_rows)
            continue
        first_count = sample_size // 2
        sampled.extend(slot_rows[:first_count])
        sampled.extend(slot_rows[-(sample_size - first_count):])
    return sampled


def _search_count(base_type, rarity, lo, hi):
    payload = build_query_payload(
        base_type=base_type["type"],
        currency="divine",
        min_price=lo,
        max_price=hi,
        rarity_option=rarity,
        identified="true",
    )
    data = limited_post(SEARCH_URL, payload, HEADERS)
    return {
        "total": data.get("total"),
        "result_count": len(data.get("result") or []),
        "query_id": data.get("id"),
    }


def _is_transient(exc):
    """True when retrying the same search can succeed once the network recovers."""
    if isinstance(exc, requests.HTTPError):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return status not in PERMANENT_HTTP_STATUSES
    if isinstance(exc, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)):
        return True
    return bool(_JSON_ERRORS) and isinstance(exc, _JSON_ERRORS)


def _request_reconnect(log):
    vpn = getattr(fetcher, "vpn", None)
    reconnect = getattr(vpn, "force_reconnect", None)
    if reconnect is None or not getattr(vpn, "enabled", False):
        return False
    try:
        return bool(reconnect("trade API unreachable from this worker"))
    except Exception as exc:
        log(f"VPN reconnect request failed: {exc}")
        return False


def _wait(seconds, should_stop):
    """Sleep in short slices; False if a stop was requested meanwhile."""
    remaining = seconds
    while remaining > 0:
        if should_stop():
            return False
        step = min(1.0, remaining)
        _sleep(step)
        remaining -= step
    return not should_stop()


def _search_with_reconnect(base_type, rarity, lo, hi, log, should_stop):
    attempt = 0
    while True:
        try:
            return _search_count(base_type, rarity, lo, hi)
        except RequestCancelled:
            raise
        except Exception as exc:
            if not _is_transient(exc):
                raise
            attempt += 1
            wait = min(RECONNECT_BACKOFF_BASE * (2 ** min(attempt - 1, 6)), RECONNECT_BACKOFF_MAX)
            log(
                f"trade API unreachable ({str(exc)[:160]}); search NOT recorded, "
                f"retrying in {wait:.0f}s (attempt {attempt})"
            )
            if attempt % RECONNECT_EVERY_ATTEMPTS == 0 and _request_reconnect(log):
                log("VPN reconnected; retrying the search now")
                continue
            if not _wait(wait, should_stop):
                raise RequestCancelled("stop requested while waiting for the trade API")


def _recommend_cap(band_results, min_total):
    cap = None
    open_tail = False
    for result in band_results:
        total = result.get("total")
        if not isinstance(total, int) or total < min_total:
            continue
        hi = result.get("max")
        if hi is None:
            open_tail = True
        else:
            cap = max(cap or 0, hi)
    if open_tail:
        return "open"
    return cap


def _summarize(results, min_total):
    by_category = defaultdict(list)
    by_base = defaultdict(list)
    for result in results:
        by_category[result["slot"]].append(result)
        by_base[(result["slot"], result["base_type"])].append(result)

    base_summary = []
    for (slot, base_type), band_results in sorted(by_base.items()):
        max_total = max((r.get("total") or 0 for r in band_results if isinstance(r.get("total"), int)), default=0)
        base_summary.append(
            {
                "slot": slot,
                "base_type": base_type,
                "max_total": max_total,
                "recommended_cap": _recommend_cap(band_results, min_total),
                "bands": sorted(band_results, key=lambda r: r["min"]),
            }
        )

    category_summary = []
    for slot, band_results in sorted(by_category.items()):
        max_total = max((r.get("total") or 0 for r in band_results if isinstance(r.get("total"), int)), default=0)
        active_bases = {
            r["base_type"]
            for r in band_results
            if isinstance(r.get("total"), int) and r["total"] >= min_total
        }
        category_summary.append(
            {
                "slot": slot,
                "sampled_bases": len({r["base_type"] for r in band_results}),
                "active_high_tail_bases": len(active_bases),
                "max_total": max_total,
                "recommended_cap": _recommend_cap(band_results, min_total),
            }
        )

    return {
        "categories": category_summary,
        "bases": base_summary,
    }


def parse_args(argv=None):
    defaults = default_paths()
    parser = argparse.ArgumentParser(description="Audit high-divine POE2 trade search tails.")
    parser.add_argument(
        "categories",
        nargs="*",
        help="Categories to audit. Use modeled/default, all, or names like rings amulets jewels.",
    )
    parser.add_argument("--mode", choices=["sample", "all"], default="sample")
    parser.add_argument("--sample-size", type=int, default=8, help="Per-category base sample size in sample mode.")
    parser.add_argument("--bands", nargs="*", help="Divine bands as MIN:MAX or MIN:, e.g. 501:1000 1001:2000 2001:")
    parser.add_argument("--rarity", default="rare")
    parser.add_argument("--delay", type=float, default=2.0, help="Extra sleep between probes; limiter still applies.")
    parser.add_argument("--min-total", type=int, default=10, help="Minimum listings for a band to count toward caps.")
    parser.add_argument("--output", default=defaults["output"], help="Audit output JSON.")
    parser.add_argument(
        "--progress-dir",
        default=defaults["progress_dir"],
        help="Resume cache: one file per slot, shared by every worker, written after every probe.",
    )
    parser.add_argument(
        "--progress",
        default=None,
        help="Single-file resume cache instead of --progress-dir (older layout).",
    )
    parser.add_argument("--fresh", action="store_true", help="Re-probe everything instead of reusing saved results.")
    parser.add_argument(
        "--preflight-token",
        default=None,
        help="Write this token through the report and progress paths, then exit without searching.",
    )
    return parser.parse_args(argv)


def _preflight(args, store, log):
    token = args.preflight_token
    written = []
    for path in (f"{args.output}.preflight", store.preflight_path()):
        _write_json(path, {"token": token, "written_at": _now_iso(), "host": socket.gethostname()})
        written.append(path)
    log(f"Preflight token written to {', '.join(written)}")
    return {"preflight": True, "token": token, "paths": written}


def run_audit(args, log=print, should_stop=None):
    should_stop = should_stop or (lambda: False)
    store = _store_for(args)
    require_persistent_paths([args.output, *store.guard_paths()])
    if getattr(args, "preflight_token", None):
        return _preflight(args, store, log)

    bands = _parse_bands(args.bands)
    types_data = load_types_data()
    categories = _select_categories(args.categories, types_data)
    bases = _base_rows(categories, types_data, args.mode, args.sample_size)

    saved = {} if args.fresh else store.load()[0]
    wanted = [(base_type, lo, hi) for base_type in bases for lo, hi in bands]
    wanted_keys = {_task_key(base_type, args.rarity, lo, hi) for base_type, lo, hi in wanted}
    # Only this run's keys: a slot file also holds other workers' categories.
    results_by_key = {key: row for key, row in saved.items() if key in wanted_keys}
    failed = {}
    stopped = False
    total = len(wanted)
    category_totals = defaultdict(int)
    for base_type in bases:
        category_totals[base_type["slot"]] += len(bands)
    done = 0

    display.configure(total, dict(category_totals))
    display.start()
    log(
        f"Auditing {len(bases)} base types x {len(bands)} divine bands "
        f"({total} searches) in {LEAGUE}."
    )
    log(f"Mode: {args.mode}; output: {args.output}; progress: {store.progress_file or store.progress_dir}")

    for base_type, lo, hi in wanted:
        if should_stop():
            stopped = True
            log("Audit stop requested; writing partial output.")
            break
        key = _task_key(base_type, args.rarity, lo, hi)
        done += 1
        display.set_current(base_type["slot"], base_type["type"], _band_label(lo, hi))
        if key in results_by_key:
            log(f"[{done}/{total}] cached {base_type['slot']} / {base_type['type']} / {_band_label(lo, hi)}")
            display.advance(base_type["slot"], found=0, skipped=True)
            continue

        log(f"[{done}/{total}] probing {base_type['slot']} / {base_type['type']} / {_band_label(lo, hi)}")
        row = {
            "slot": base_type["slot"],
            "base_type": base_type["type"],
            "rarity": args.rarity,
            "currency": "divine",
            "min": lo,
            "max": hi,
            "band": _band_label(lo, hi),
            "updated_at": _now_iso(),
        }
        try:
            row.update(_search_with_reconnect(base_type, args.rarity, lo, hi, log, should_stop))
        except RequestCancelled:
            # The search never completed; nothing to save, and it stays pending.
            stopped = True
            log("Audit stop requested mid-search; writing partial output.")
            break
        except Exception as exc:
            row["error"] = str(exc)
            failed[key] = row
            store.record(key, row, LEAGUE, failure=True)
            display.advance(base_type["slot"], found=0)
            log(f"[{done}/{total}] search failed and will be retried on resume: {exc}")
        else:
            results_by_key[key] = row
            store.record(key, row, LEAGUE)
            display.advance(base_type["slot"], found=row.get("total") or 0)
        if args.delay > 0 and not should_stop():
            time.sleep(args.delay)

    results = list(results_by_key.values())
    complete = not stopped and not failed and len(results_by_key) == total
    report = {
        "generated_at": _now_iso(),
        "league": LEAGUE,
        "search_url": SEARCH_URL,
        "mode": args.mode,
        "categories": categories,
        "bands": [{"min": lo, "max": hi, "label": _band_label(lo, hi)} for lo, hi in bands],
        "min_total_for_recommendation": args.min_total,
        "complete": complete,
        "stopped": stopped,
        "expected_searches": total,
        "completed_searches": len(results_by_key),
        "failures": sorted(failed.values(), key=lambda r: (r["slot"], r["base_type"], r["min"])),
        "summary": _summarize(results, args.min_total),
        "results": sorted(results, key=lambda r: (r["slot"], r["base_type"], r["min"])),
    }
    _write_json(args.output, report)
    log(
        f"Wrote {args.output} ({len(results_by_key)}/{total} searches"
        f"{'' if complete else f', INCOMPLETE: {len(failed)} failed' + (', stopped' if stopped else '')})"
    )
    display.finish()
    return report


def _install_stop_signals(log=print):
    """Turn ``docker stop``/Ctrl+C into a graceful stop that still saves."""
    def request_stop(signum, _frame):
        log(f"Received signal {signum}; stopping after saving progress.")
        fetcher.stop_event.set()
        for limiter in (getattr(fetcher, "search_limiter", None), getattr(fetcher, "fetch_limiter", None)):
            if limiter is not None:
                limiter.wake()

    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, request_stop)


def main(argv=None):
    args = parse_args(argv)
    _install_stop_signals()
    try:
        report = run_audit(args, should_stop=fetcher.stop_event.is_set)
    except UnsafeAuditPath as exc:
        print(f"REFUSING TO RUN: {exc}", flush=True)
        return 2
    if report.get("preflight"):
        return 0
    # Non-zero lets the coordinator refuse to publish a merged report built
    # from a worker that stopped early or still has failed searches.
    return 0 if report.get("complete") else 1


if __name__ == "__main__":
    raise SystemExit(main())
