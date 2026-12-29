import json
import os

def _load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SEASON_FILE = os.path.join(BASE_DIR, "data", "season.json")
SEASONS_DIR = os.path.join(BASE_DIR, "data", "seasons")
SEASON_FILE_NAME = "season.json"
PRICE_TOP_ENDS_NAME = "price_top_ends.json"


def resolve_season(seasons_dir, default_season_file, season_id="", season_file_override=None):
    """Load the baseline plus one season's own files.

    A season lives in ``data/seasons/<id>/``: ``season.json`` (league, URLs,
    types file), an optional ``price_top_ends.json`` written only by the
    reviewed audit apply step, and optionally its own item-type file. A flat
    ``data/seasons/<id>.json`` from before folders is still read.

    The historical ``data/season.json`` stays the common planner baseline, so
    a season only carries what differs. Price limits merge per category: a
    season's file replaces the categories it names and leaves the rest alone,
    so updating one league can never change another league's limits.

    Returns ``(season, season_file, season_dir, price_top_ends_file)``.
    """
    season_id = (season_id or "").strip().lower()
    season_dir = None
    if season_id:
        if any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-" for char in season_id):
            raise ValueError(f"invalid SCRAPER_SEASON: {season_id!r}")
        folder = os.path.join(seasons_dir, season_id)
        if os.path.isdir(folder):
            season_dir = folder
            season_file = os.path.join(folder, SEASON_FILE_NAME)
        else:
            season_file = os.path.join(seasons_dir, f"{season_id}.json")
    else:
        season_file = season_file_override or default_season_file

    if season_id and not os.path.isfile(season_file):
        raise ValueError(f"season is not configured: {season_id}")

    season = _load_json(default_season_file) if os.path.exists(default_season_file) else {}
    if season_file != default_season_file and os.path.exists(season_file):
        season.update(_load_json(season_file))

    price_file = os.path.join(season_dir, PRICE_TOP_ENDS_NAME) if season_dir else None
    if price_file and os.path.exists(price_file):
        merged = {
            category: dict(ends)
            for category, ends in (season.get("category_price_top_ends") or {}).items()
        }
        for category, ends in (_load_json(price_file).get("category_price_top_ends") or {}).items():
            merged[category] = {**merged.get(category, {}), **ends}
        season["category_price_top_ends"] = merged
    return season, season_file, season_dir, price_file


def resolve_types_file(types_file, season_dir):
    """Prefer a season's own item-type file; otherwise keep the shared one.

    Seasons share the same item types until a new league changes them, so a
    season folder does not need a copy. Dropping one into the folder is enough
    for that season alone to use it.
    """
    if types_file and not os.path.isabs(types_file) and season_dir:
        candidate = os.path.join(season_dir, types_file)
        if os.path.isfile(candidate):
            return candidate
    return types_file


SEASON_ID = os.getenv("SCRAPER_SEASON", "").strip().lower()
SEASON, SEASON_FILE, SEASON_DIR, PRICE_TOP_ENDS_FILE = resolve_season(
    SEASONS_DIR, DEFAULT_SEASON_FILE, SEASON_ID, os.getenv("SCRAPER_SEASON_FILE"),
)

# --- API Configuration ---
LEAGUE = os.getenv("POE_LEAGUE", SEASON.get("league", "Standard"))
SEARCH_URL = os.getenv(
    "POE_SEARCH_URL",
    SEASON.get(
        "search_url",
        f"https://www.pathofexile.com/api/trade2/search/poe2/{LEAGUE.replace(' ', '%20')}",
    ),
)
FETCH_URL = os.getenv("POE_FETCH_URL", SEASON.get("fetch_url", "https://www.pathofexile.com/api/trade2/fetch/"))
HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": os.getenv("POE_USER_AGENT", SEASON.get("user_agent", "poe2trade-app/1.0"))
}

# --- Paths ---
DATA_DIR = os.getenv("SCRAPER_DATA_DIR", os.path.join(BASE_DIR, "data"))
# Types file resolution: env override -> season.json "types_file" -> legacy
# default. Relative paths are resolved against DATA_DIR. An empty env var
# counts as unset so compose can pass it through optionally.
TYPES_FILE = resolve_types_file(
    os.getenv("SCRAPER_TYPES_FILE") or SEASON.get("types_file") or "short_types.json",
    SEASON_DIR,
)
_season_output_dir = SEASON.get("output_dir", os.path.join(BASE_DIR, "output"))
if not os.path.isabs(_season_output_dir):
    _season_output_dir = os.path.join(BASE_DIR, _season_output_dir)
OUTPUT_DIR = os.getenv("SCRAPER_OUTPUT_DIR", _season_output_dir)
# Audits query the live league independently of a listing sweep.  Keep their
# reports and resumable probe state beside the shared league state rather than
# under sweeps/<id>, whose contents are an immutable training dataset.
_audit_season_id = SEASON.get("id") or SEASON_ID or LEAGUE.lower().replace(" ", "-")
AUDIT_DIR = os.getenv("SCRAPER_AUDIT_DIR") or os.path.join(
    OUTPUT_DIR, "audits", _audit_season_id
)
# Concurrent workers share one output root on purpose: scraped listings land in
# <root>/<Slot>/<BaseType>.json, so workers holding *disjoint* categories write
# disjoint files and the result is merged by construction. Mutable state is the
# opposite -- progress and history are whole-file rewrites, so two writers
# silently drop each other's work. Setting SCRAPER_WORKER_ID moves every
# per-worker file into its own namespace under the shared root.
# One sweep = one dataset. The orchestrator stamps an id per sweep and every
# worker in it writes under <root>/sweeps/<id>/, so a sweep's listings are all
# scraped inside one economy and can be trained on with the rates recorded
# beside them. Unset (a bare run-scrape.sh) keeps the legacy flat layout, where
# re-scrapes accumulate into the same files across economies.
DATASET_ID = os.getenv("SCRAPER_DATASET_ID", "").strip()
WORKER_ID = os.getenv("SCRAPER_WORKER_ID", "").strip()
STATE_DIR = os.path.join(OUTPUT_DIR, ".state", WORKER_ID) if WORKER_ID else OUTPUT_DIR
STATE_BACKEND = os.getenv("SCRAPER_STATE_BACKEND", "v1").strip().lower()
SCRAPER_STATE_DIR = os.getenv("SCRAPER_STATE_DIR") or os.path.join(OUTPUT_DIR, ".state")
# `or` rather than a getenv default: compose passes these through as empty
# strings when unset, which would otherwise resolve to an empty path.
PROGRESS_FILE = os.getenv("SCRAPER_PROGRESS_FILE") or os.path.join(STATE_DIR, ".scrape_progress.json")
LOG_FILE = os.getenv("SCRAPER_LOG_FILE") or os.path.join(STATE_DIR, ".scrape.log")
LOG_MAX_BYTES = int(os.getenv("SCRAPER_LOG_MAX_BYTES", str(20 * 1024 * 1024)))
LOG_BACKUP_COUNT = int(os.getenv("SCRAPER_LOG_BACKUP_COUNT", "5"))
DEFAULT_CATEGORIES = SEASON.get("categories", [])
# Empty counts as unset: compose passes SCRAPER_RANGE through as "" when the
# operator did not choose one, and a getenv default would not catch that.
DEFAULT_RANGE = os.getenv("SCRAPER_RANGE") or SEASON.get("range", "default")
# Optional per-category currency ceilings.  A numeric value includes bands up
# to that maximum; "open" permits an open-ended final band.  This lets sparse
# equipment categories stop early without preventing genuinely active tails
# (for example jewels) from using the same named range set.
CATEGORY_PRICE_TOP_ENDS = SEASON.get("category_price_top_ends", {})
# --- Structural base-type skip list ---
# Base types whose name contains any of these terms (case-insensitive) are
# dropped from the scrape plan entirely: never searched, never counted. This is
# the coarse companion to the empty-streak skip (SKIP_EMPTY_STREAK): that one
# handles VOLATILE emptiness (a band with no listings this week, auto-rechecked),
# while this handles STRUCTURAL dead weight — whole tiers that never trade as
# rares (e.g. "Runemastered"). Reversible: remove the term and those bases return
# to the plan on the next run, so revival just needs a list edit (reviewed each
# league). Sourced from season.json "skip_bases"; override with the env var
# (comma-separated; set it empty to disable all skips for a run).
_env_skip_bases = os.getenv("SCRAPER_SKIP_BASES")
if _env_skip_bases is not None:
    SKIP_BASES = [term.strip() for term in _env_skip_bases.split(",") if term.strip()]
else:
    SKIP_BASES = [str(term).strip() for term in SEASON.get("skip_bases", []) if str(term).strip()]
RESET_PROGRESS = os.getenv("SCRAPER_RESET_PROGRESS", "0").lower() in {"1", "true", "yes"}

# --- Rate & Retry Settings ---
MAX_RETRIES = int(os.getenv("SCRAPER_MAX_RETRIES", "7"))
BACKOFF_FACTOR = float(os.getenv("SCRAPER_BACKOFF_FACTOR", "2"))
GET_REQUEST_DELAY = float(os.getenv("SCRAPER_GET_REQUEST_DELAY", "0.1"))
STARTUP_DELAY_SECONDS = float(os.getenv("SCRAPER_STARTUP_DELAY_SECONDS", "0"))
REQUEST_TIMEOUT = float(os.getenv("SCRAPER_REQUEST_TIMEOUT", "10"))
# 502/503/504 indicate a temporarily unhealthy trade service. Coordinate one
# shared probe instead of letting every worker run its own retry storm.
TRANSIENT_HTTP_STATUSES = {
    int(s) for s in os.getenv("SCRAPER_TRANSIENT_HTTP_STATUSES", "502,503,504").split(",")
    if s.strip().isdigit()
}
TRANSIENT_BACKOFF_BASE = float(os.getenv("SCRAPER_TRANSIENT_BACKOFF_BASE", "5"))
TRANSIENT_BACKOFF_MAX = float(os.getenv("SCRAPER_TRANSIENT_BACKOFF_MAX", "300"))
# Requests held back below the server-advertised window maximum.
RATE_SAFETY_MARGIN = int(os.getenv("SCRAPER_RATE_SAFETY_MARGIN", "1"))
# 429 responses are absorbed by the limiter (they wait out Retry-After instead
# of consuming retries); this caps how many a single request will sit through.
MAX_429_WAITS = int(os.getenv("SCRAPER_MAX_429_WAITS", "20"))

# --- Soft-ban (Cloudflare / anti-bot) backoff ---
# A 403/405 on the trade endpoints is a soft ban, not a rate limit. Instead of
# dropping the band, all request threads pause together and retry with escalating
# backoff, so a transient ban self-heals instead of silently losing data.
SOFTBAN_STATUSES = {
    int(s) for s in os.getenv("SCRAPER_SOFTBAN_STATUSES", "403,405").split(",") if s.strip().isdigit()
}
# Escalating cooldowns (base, base*2, base*4 ... capped) before giving up a request.
MAX_SOFTBAN_WAITS = int(os.getenv("SCRAPER_MAX_SOFTBAN_WAITS", "6"))
SOFTBAN_BACKOFF_BASE = float(os.getenv("SCRAPER_SOFTBAN_BACKOFF_BASE", "30"))
SOFTBAN_BACKOFF_MAX = float(os.getenv("SCRAPER_SOFTBAN_BACKOFF_MAX", "300"))

# --- Pipeline ---
FETCH_WORKERS = int(os.getenv("SCRAPER_FETCH_WORKERS", "4"))
# How many searched-but-not-yet-saved tasks may be in flight at once.
PIPELINE_DEPTH = int(os.getenv("SCRAPER_PIPELINE_DEPTH", "4"))
# Full progress JSON is several MB on a mature scrape. Checkpoint in batches;
# output writes are idempotent, so an abrupt exit only causes a few searches to
# be repeated on resume rather than losing their saved listings.
PROGRESS_SAVE_EVERY = int(os.getenv("SCRAPER_PROGRESS_SAVE_EVERY", "25"))
PROGRESS_SAVE_SECONDS = float(os.getenv("SCRAPER_PROGRESS_SAVE_SECONDS", "30"))

# --- Adaptive planning (band merging + scrape history) ---
# Searches/hour is capped by the server, so coverage/hour comes from covering
# several adjacent price bands with one search. The planner uses per-band
# result counts from previous runs (SCRAPER_HISTORY_FILE) to decide how many
# bands fit under the 100-result cap; merged searches that still truncate are
# split back into single bands automatically.
MERGE_BANDS = os.getenv("SCRAPER_MERGE_BANDS", "1").lower() in {"1", "true", "yes"}
# Broad-first is the intended planner: search the widest unfinished contiguous
# region, then recursively narrow only the unresolved suffix after capped
# results. Disable temporarily to use the legacy history-budget merger.
BROAD_FIRST_SEARCH = os.getenv("SCRAPER_BROAD_FIRST_SEARCH", "1").lower() in {"1", "true", "yes"}
# Predicted results allowed per merged search (headroom below the 100 cap).
MERGE_BUDGET = int(os.getenv("SCRAPER_MERGE_BUDGET", "80"))
MERGE_MAX_BANDS = int(os.getenv("SCRAPER_MERGE_MAX_BANDS", "4"))
# Predicted results for a band never seen before.
MERGE_DEFAULT_GUESS = int(os.getenv("SCRAPER_MERGE_DEFAULT_GUESS", "40"))
HISTORY_FILE = os.getenv("SCRAPER_HISTORY_FILE") or os.path.join(STATE_DIR, ".scrape_history.json")
# History for offline *analysis* (audit_dead_bases, plan_scrape_splits) rather
# than for a live scrape. A running scrape's history only covers the categories
# that machine scraped, and resume means each band is observed once -- every
# record stays `runs == 1`, which silently starves any tool that needs repeated
# observations. Point this at the merged authoritative history instead. It is
# only ever read; nothing writes to it.
ANALYSIS_HISTORY_FILE = os.getenv("SCRAPER_ANALYSIS_HISTORY_FILE") or HISTORY_FILE
# Skip bands that were empty this many runs in a row (0 disables). Skipped
# bands are re-probed once their history entry is older than the recheck TTL.
SKIP_EMPTY_STREAK = int(os.getenv("SCRAPER_SKIP_EMPTY_STREAK", "3"))
EMPTY_RECHECK_DAYS = float(os.getenv("SCRAPER_EMPTY_RECHECK_DAYS", "7"))
# Also re-attempt tasks recorded as failed in the progress file.
RETRY_FAILED = os.getenv("SCRAPER_RETRY_FAILED", "0").lower() in {"1", "true", "yes"}

# --- Fetch depth cap (per solo search) ---
# A dense band truncates at the 100-result cap; fetching all 100 is the run's
# main cost. Search results are price-ascending, so on a NARROW band (a single
# price point) the cheapest N listings already capture the price signal and the
# rest are near-duplicate prices. We fetch only that many and skip the redundant
# tail. WIDE bands span a real price range, so truncating them would censor the
# upper prices; they are always fetched in full. Only applies to solo searches
# (a merged group's per-band attribution needs its full result set). 0 disables.
FETCH_DEPTH_NARROW = int(os.getenv("SCRAPER_FETCH_DEPTH_NARROW", "30"))
# A band counts as narrow when (max_price - min_price + 1) <= this. Open-ended
# top bands (no max_price) are always treated as wide.
FETCH_WIDTH_THRESHOLD = int(os.getenv("SCRAPER_FETCH_WIDTH_THRESHOLD", "2"))

# --- Economy-driven bands (live poe2scout rates) ---
# When on, the scraper rebuilds price bands each run from live exchange rates
# (core.rates.generate_bands) instead of a static price_list, so ranges track a
# ballooning early-season economy automatically. Bands use a fixed native-unit
# grid, so history keys stay stable across rate shifts. Overrides --ranges.
ECONOMY_BANDS = os.getenv("SCRAPER_ECONOMY_BANDS", "0").lower() in {"1", "true", "yes"}
# Shared rates cache (used by both the live planner and the refresh CLI).
RATES_CACHE_FILE = os.getenv("SCRAPER_RATES_CACHE_FILE") or os.path.join(STATE_DIR, ".rates_cache.json")

# --- Output Format ---
# "json" keeps the legacy array-per-file format. "jsonl" appends one item per
# line (O(1) per task) and is consolidated back into .json at the end of a run
# unless SCRAPER_JSONL_CONSOLIDATE is disabled.
OUTPUT_FORMAT = os.getenv("SCRAPER_OUTPUT_FORMAT", "json").lower()
JSONL_CONSOLIDATE = os.getenv("SCRAPER_JSONL_CONSOLIDATE", "1").lower() in {"1", "true", "yes"}

# --- VPN Rotation ---
VPN_ROTATE_ENABLED = os.getenv("SCRAPER_VPN_ROTATE", "0").lower() in {"1", "true", "yes"}
VPN_FLAG_FILE = os.getenv("SCRAPER_VPN_FLAG_FILE") or os.path.join(STATE_DIR, ".rotate_vpn")
VPN_ROTATE_TIMEOUT = float(os.getenv("SCRAPER_VPN_ROTATE_TIMEOUT", "180"))
VPN_ROTATE_COOLDOWN = float(os.getenv("SCRAPER_VPN_ROTATE_COOLDOWN", "120"))
# A server-advertised IP-window pause this long is more usefully handled by
# checking for a manually changed IP or requesting a VPN rotation. Keep this
# under the routine pause from the API's five-minute fetch window (~264s), or
# the check only ever runs once a multi-hour window has already jammed -- which
# is far too late to be worth anything.
VPN_ROTATE_PACING_THRESHOLD = float(os.getenv("SCRAPER_VPN_ROTATE_PACING_THRESHOLD", "240"))
# Addresses the scrape must never egress from (comma separated) -- normally
# the host's own public IP. A tunnel that drops without killing its container
# silently re-routes over the host, and the IP-change path would read that as
# a fresh quota and speed up. Matching one aborts the run instead.
VPN_FORBIDDEN_EGRESS_IPS = [
    ip.strip() for ip in os.getenv("SCRAPER_FORBIDDEN_EGRESS_IP", "").split(",") if ip.strip()
]
VPN_VERIFY_URL = os.getenv("SCRAPER_VPN_VERIFY_URL", "https://www.pathofexile.com")
VPN_IP_CHECK_URL = os.getenv("SCRAPER_VPN_IP_CHECK_URL", "https://api.ipify.org")
# Rotate when a single Retry-After reaches this (soft ban)...
ROTATE_RETRY_AFTER_THRESHOLD = float(os.getenv("SCRAPER_ROTATE_RETRY_AFTER", "120"))
# ...or when this many 429s land within the window despite honoring headers.
ROTATE_429_COUNT = int(os.getenv("SCRAPER_ROTATE_429_COUNT", "5"))
ROTATE_429_WINDOW = float(os.getenv("SCRAPER_ROTATE_429_WINDOW", "300"))
