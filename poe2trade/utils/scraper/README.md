# PoE2 modular scraper container

This directory can run the scraper directly or through Docker Compose with
scraper traffic routed through an ExpressVPN container.

## Stash scrape requirement

Stash scraping uses Path of Exile's public stash-tab API. Only publicly exposed
tabs—typically public **Premium** tabs and **Merchant** tabs—can be scraped.
Private or otherwise non-public tabs are not visible to the scraper, regardless
of the local GUI settings. Before starting a stash scrape, configure the
relevant Premium/Merchant tabs as public. An empty result can mean the tab is
not publicly exposed, rather than that it contains no items.

## Local run

Use the `modeled` preset (aliases: `models`, `model_supported`) to scrape only
the currently model-supported categories from `data/season.json`:

```powershell
python main.py modeled --ranges default
```

Explicit categories still work for narrower runs, e.g. `python main.py Rings`.

The durable category pipeline is available behind
`SCRAPER_STATE_BACKEND=v2`. It adds category-scoped progress, locks,
append-only history, completion manifests, validation, and operator commands.
See `SCRAPER_OPERATIONS.md`. Under v2, `python main.py run <category> --fresh`
resets only that category and preserves history.

## Parallel half scrapes

Use `plan_scrape_splits.py` to save balanced category groups for two machines or
two developers. It reads the current `season.json`, active types file, and
`.scrape_history.json`, then balances the split by historical per-range workload
rather than raw category count:

```powershell
python plan_scrape_splits.py
```

This writes `data\scrape_splits.json` with the category lists and commands.
After that, run one saved split per machine:

```powershell
python main.py split:half_1 --ranges market_adjusted
python main.py split:half_2 --ranges market_adjusted
```

Regenerate the split after major range changes, a new active types file, or a
large completed scrape that materially changes `.scrape_history.json`.

### Which history the analysis scripts read

`plan_scrape_splits.py` and `audit_dead_bases.py` analyse history *across* runs,
so they default to `SCRAPER_ANALYSIS_HISTORY_FILE` rather than the running
scrape's `SCRAPER_HISTORY_FILE`. The distinction matters:

- A live history covers only the categories **that machine** scraped, so it
  skews split balancing toward the half it already knows.
- Resume never re-searches a completed band, so within one pass every record
  stays `runs == 1`. `audit_dead_bases.py` needs `--min-runs 2` by default and
  therefore reports **nothing** against such a file — it now warns instead of
  printing an empty result.

Point it at the merged authoritative history once, in `.env`:

```
SCRAPER_ANALYSIS_HISTORY_FILE=.../correct_output/.scrape_history.json
```

Both scripts still accept `--history <path>` to override per invocation. Neither
ever writes to it.

## Live monitor GUI

`gui.py` is a CustomTkinter window that launches and watches a scrape (a dev
tool, not shipped to end users). It runs the scraper in a background thread and
renders live progress: an overall bar with ETA and throughput, per-category
bars, API-health counters (429s, soft-bans, errors, learned rate limits), the
current item, and a scrolling log. Controls: category box (same values as the
CLI — blank/`modeled`/`all`/a list), rarity, **Fresh**, **Economy bands**, and
**Start**/**Stop** (Stop is graceful — in-flight fetches finish and persist).

```powershell
python -m poe2trade.utils.scraper.gui
```

It reads the same `.scrape_progress.json`/`.scrape_history.json` as the CLI and
honors `season.json` `skip_bases`, so a monitored run resumes and skips exactly
like a terminal run. Don't run it alongside a terminal scrape — both write the
same progress/output files. The Docker GUI image installs `customtkinter`; a
local launch still needs the project environment/venv with that dependency.

## Self-tuning scrape plan

Searches per hour are capped by the trade API, so the planner maximizes
coverage per search. It keeps a per-band history of every run in
`.scrape_history.json` (next to the output; it survives `--fresh`) and uses
the most recent scrape to plan the next one:

- **Band merging**: adjacent price bands whose predicted combined results fit
  under the 100-listing cap are covered by one search (e.g. `chaos 1-4`
  instead of four searches). A merged search that truncates is *salvaged*:
  results are price-ascending, so bands fully below the most expensive
  returned listing are kept as complete and only the uncovered tail is
  re-searched (per-listing-id dedupe makes the overlap harmless). Bands known
  to truncate are always searched solo. Predictions bias toward solo as they
  age (~25%/day) and remember each band's historical peak, so a volatile or
  stale band is never optimistically merged.
- **Known-empty skipping**: a band that returned zero listings
  `SCRAPER_SKIP_EMPTY_STREAK` runs in a row (default 3) is skipped and marked
  complete without a search, until its observation is older than
  `SCRAPER_EMPTY_RECHECK_DAYS` (default 7) — then it is probed again in case
  the market moved. This handles *volatile* emptiness (a band with no listings
  this week).
- **Structural base skipping (`skip_bases`)**: whole base-type tiers that never
  trade as rares (e.g. `Runemastered`) are dropped from the plan entirely — not
  searched, not counted. List the terms in `season.json` `"skip_bases"` (matched
  case-insensitively as substrings) or override with `SCRAPER_SKIP_BASES` (a
  comma-separated list; set it empty to disable). Unlike known-empty skipping
  this never auto-rechecks: removing a term restores those bases on the next run,
  so review the list each league. Regenerate the candidate list from history with
  `python audit_dead_bases.py` (reports base types that have never returned a
  listing over `--min-runs` runs and suggests safe whole-tier terms).
- **Category price ceilings**: `season.json` `category_price_top_ends` trims a
  shared range set per category and currency. Numeric ceilings include bands
  through that maximum; `"open"` permits the open-ended final band. The scrape
  and split planners apply the same limits, preventing sparse categories from
  paying for high-divine probes justified only by active categories.
- **Fetch-depth cap**: fetching (not searching) is the run's bottleneck. On a
  solo *narrow* band — one spanning at most `SCRAPER_FETCH_WIDTH_THRESHOLD`
  price units (default 2), i.e. a single price point — the price-ascending
  results past the first few are near-duplicate prices, so only the cheapest
  `SCRAPER_FETCH_DEPTH_NARROW` listings (default 30) are fetched and the tail is
  skipped. Wide bands (which span a real price range) and merged groups (whose
  per-band attribution needs the full result set) are always fetched in full.
  This cuts fetch-bound run time ~30% with negligible effect on the price data.
  Set `SCRAPER_FETCH_DEPTH_NARROW=0` to disable.
- On first run after upgrading, the history is seeded from the found counts
  already in the progress file.

Tuning: `SCRAPER_MERGE_BANDS=0` disables merging, `SCRAPER_MERGE_BUDGET=80`
sets the predicted-result headroom, `SCRAPER_MERGE_MAX_BANDS=4` caps bands per
search, and `SCRAPER_MERGE_DEFAULT_GUESS=40` is the prediction for never-seen
bands. Failed bands remain pending and are retried automatically.

## Economy-driven bands

Hardcoded price bands go stale as the economy moves — badly so early in a season
or on an economy refresh (e.g. 0.5), when currency values balloon. The scraper
can instead build bands from **live exchange rates** ([poe2scout](https://poe2scout.com)):
`core/rates.py` pulls `1 chaos` and `1 divine` in exalted (cached, with a static
fallback if the API is down) and lays each currency's bands over a **fixed
native-unit grid**, activating only the window the rates say is worth scraping.
The endpoint map and currency ids are documented in `POE2SCOUT_API.md`.

Because the grid edges never move — the live rate only slides the *window* — band
keys stay stable across rate shifts, so `.scrape_history.json` (merging, empty-skip,
depth-cap) keeps working run-to-run even while the economy balloons. Each currency
covers its natural value range with no cross-currency redundancy: exalt the low
end, chaos the exalt→divine gap, divine the high end (the redundant low chaos
bands are simply never generated). annul/mirror are out of range and ignored.

Two ways to use it:

- **Per run (fully automatic):** `SCRAPER_ECONOMY_BANDS=1` rebuilds bands from
  live rates at the start of every scrape, overriding `--ranges`. Ranges track
  the economy with no manual step.
- **Per season / on an economy refresh:** run the refresh CLI once to snapshot
  rates into version-controlled artifacts, then scrape the written set:

  ```sh
  python refresh.py --dry-run   # preview rates, conversion factors, and bands
  python refresh.py             # write data/rates.json + price_lists["economy"]
  python main.py <categories> --ranges economy
  ```

  `refresh.py` writes two things: `poe2trade/data/rates.json` (the model's
  `price -> exalt` conversion factors, loaded by `poe2trade/__init__.py`; absent
  file keeps the static fallbacks) and `price_lists["economy"]` in the types
  file. Because the conversion factors change, **retrain the model after a
  refresh** — do it at the season/economy boundary, not mid-league.

## How requests are paced

The scraper reads the trade API's `X-Rate-Limit-*` headers on every response
and adjusts its own budget to match, so it runs at the server-advertised
ceiling instead of a hardcoded guess. On a 429 it waits out `Retry-After`
exactly (without burning retries). Searches and item fetches are pipelined:
while fetch workers drain one task's listings, the next searches are already
being posted. Tuning knobs (env vars, defaults shown):

- `SCRAPER_FETCH_WORKERS=4` - parallel fetch threads sharing the rate budget.
- `SCRAPER_PIPELINE_DEPTH=4` - searched-but-unsaved tasks allowed in flight.
- `SCRAPER_RATE_SAFETY_MARGIN=1` - requests held back below each window max.
- `SCRAPER_OUTPUT_FORMAT=json` - `jsonl` appends one item per line during the
  run (much less file I/O) and consolidates back into the legacy `.json`
  arrays at the end (`SCRAPER_JSONL_CONSOLIDATE=0` to keep raw `.jsonl`).

## Automatic VPN rotation

With `SCRAPER_VPN_ROTATE=1` (Docker only), the scraper escapes soft bans by
rotating the ExpressVPN region instead of waiting them out. When a single
`Retry-After` reaches `SCRAPER_ROTATE_RETRY_AFTER` (default 120s) or
`SCRAPER_ROTATE_429_COUNT` 429s land within `SCRAPER_ROTATE_429_WINDOW`
seconds despite honoring the headers, all request threads pause and the
scraper writes a flag file to the shared output volume. The `vpn-rotator.sh`
watcher inside the expressvpn container (started by `run-scrape.sh`) sees the
flag, reconnects - cycling through `EXPRESSVPN_REGIONS` if set, e.g.
`switzerland,switzerland-2,france-strasbourg` - and removes the flag only after
verifying that the public IP changed. An unchanged IP triggers another attempt;
failed rotation leaves the request pending until the scraper's timeout.
For live configuration, write the comma-separated pool to
`output/.state/<worker>/.rotate_vpn.regions` (beside that worker's flag).
This file overrides `EXPRESSVPN_REGIONS` and is reread for each request.
Use explicit locations and disjoint pools across workers. Without a pool the
watcher retries the configured region, which may keep returning the same IP.
The scraper then verifies connectivity,
resets its rate-limit state for the fresh IP, and resumes. If no rotator is
running the flag times out and the scraper falls back to waiting out
`Retry-After`. Rotation is deliberately a recovery mechanism with a cooldown
(`SCRAPER_VPN_ROTATE_COOLDOWN`, 120s), not a way to exceed the API's limits.

## Docker + ExpressVPN

Create a local `.env` file from `scraper.env.example` and set your ExpressVPN
activation code:

```powershell
Copy-Item scraper.env.example .env
```

The runtime file must still be named `.env` because Docker Compose loads that
file automatically. The example file avoids a leading dot so it is easier to
find in Windows Explorer.

If ExpressVPN reports that it cannot find a region, change
`EXPRESSVPN_REGION` in `.env`. The default sample uses `smart`.

Then run:

```powershell
docker compose build poe_scraper
bash run-scrape.sh modeled default
```

### Docker GUI

The Docker GUI runs the existing `gui.py` monitor in a virtual display and
shows it through a local browser connection. It starts idle; choose categories
and press **Start** in the GUI when ready to scrape.

On Windows, double-click `start-gui.cmd` in this folder. It starts Docker,
connects ExpressVPN, starts the GUI container, waits for it to be ready, and
opens the browser automatically. You can also run it from PowerShell:

```powershell
.\start-gui.ps1
```

The Bash launcher remains available for macOS/Linux:

```bash
bash run-gui.sh
```

The launcher opens `http://localhost:6080/vnc.html?autoconnect=true&resize=scale`
automatically after the GUI is ready. The port is bound to `127.0.0.1`, so it
is not exposed to other computers on the network. It uses the same ExpressVPN
connection, output volume, and resume state as `run-scrape.sh`.

The `poe_scraper` service uses `network_mode: service:expressvpn`, so its
network traffic is sent through the ExpressVPN container. Scraped JSON is
written to the named Docker volume `output`. The `run-scrape.sh` wrapper starts
ExpressVPN, asks it to connect, verifies the VPN status, then launches the
scraper through the VPN network namespace.

To copy output back to the host:

```powershell
docker compose cp poe_scraper:/app/output ./output
```

Legacy v1 scrapes use `/app/output/.scrape_progress.json`. The v2 pipeline uses
category-scoped snapshots under `/app/output/.state/`. To rescrape one v2
category without affecting another category or its history:

```powershell
python main.py run rings --ranges default --fresh
```

Season-specific defaults live in `data/season.json`: league endpoints, default
range, default categories, output path, and user agent. Environment variables in
`.env` still override those defaults.

## League item-type audit

At the start of a league, run the type audit before scraping. The fast mode
checks the local type file against the official PoE2 trade item filters and
writes a report with missing types plus recommended trade-valid entries:

```powershell
python audit_trade_types.py --types-file ..\short_types.json
```

To save the official responses for reuse during the same audit pass:

```powershell
python audit_trade_types.py --types-file ..\short_types.json --save-raw-dir output\trade_api_cache
```

If the trade API starts returning 429s, rerun against the saved responses:

```powershell
python audit_trade_types.py --types-file ..\short_types.json --trade-items-file output\trade_api_cache\trade_items.json --leagues-file output\trade_api_cache\trade_leagues.json
```

To also verify that each type currently has recent rare listings in the active
softcore league, add `--probe-live`. This mode intentionally sleeps between
requests to avoid trade API rate limits:

```powershell
python audit_trade_types.py --types-file ..\short_types.json --probe-live --delay 2.0 --output output\type_audit_live.json
```

Useful narrower checks:

```powershell
python audit_trade_types.py --types-file ..\test_types.json --categories body_armour gloves helmets --probe-live --delay 2.0
python audit_trade_types.py --league "Standard" --probe-live --delay 2.0
```

Some trade API categories can exist as filters before they have real in-game
listings. To test whole-category viability, use broad category probing. It
samples several base types in each category with type-only searches and marks a
category inactive if none of the samples return listings:

```powershell
python audit_trade_types.py --types-file data\trade_api_types.json --trade-items-file output\trade_api_cache\trade_items.json --leagues-file output\trade_api_cache\trade_leagues.json --probe-categories --category-sample-size 5 --delay 2.0 --output output\type_audit_categories.json --recommended-output data\trade_api_active_types.json
```

The report includes `recommended_entries`, which keeps only item types exposed
by the official trade site. When `--probe-live` is used, it further keeps only
types with non-zero recent listings for the selected league and scraper-like
filters: rare, identified, securable, indexed in the last two weeks. When
`--probe-categories` is used, inactive categories are excluded from
`recommended_entries` and from `--recommended-output`.

The Conquerors target file was refreshed from the official base catalog with
sampled league searches. Its entries carry the base name in `type`. Price bands
live in `price_lists`; there is no per-base item-level field. Swords, daggers
and traps can be requested explicitly. The default category preset is defined
in `data/season.json`.

To test every base type inside active categories, use the broad type probe. It
is resumable through the progress file and excludes individual zero-result base
types from the generated output:

```powershell
python audit_trade_types.py --types-file data\trade_api_active_types.json --trade-items-file output\trade_api_cache\trade_items.json --leagues-file output\trade_api_cache\trade_leagues.json --probe-types-broad --delay 2.0 --output output\type_audit_active_subtypes.json --recommended-output data\trade_api_active_live_types.json
```

For a smaller targeted check:

```powershell
python audit_trade_types.py --types-file data\trade_api_active_types.json --trade-items-file output\trade_api_cache\trade_items.json --leagues-file output\trade_api_cache\trade_leagues.json --probe-types-broad --categories talismans wands --delay 2.0
```

To build a fresh scraper types file directly from the saved official
`data/items` response:

```powershell
python build_trade_api_types.py --source output\trade_api_cache\trade_items.json --template ..\short_types.json --output data\trade_api_types.json
```

The generated file keeps the existing price ranges from the template and uses
only non-unique equipment/jewel base entries from the trade API response.

## High-divine tail audit

Use `audit_divine_tail.py` when deciding how far the divine price range should
extend. It uses the scraper's own rate-limited `limited_post()` path, so 429s
and trade API rate headers are handled the same way as a scrape. It only runs
search-count POSTs; it does not fetch item details or write training data.

Sample the model-supported categories:

```powershell
python audit_divine_tail.py modeled --delay 2
```

Probe every base in selected categories:

```powershell
python audit_divine_tail.py rings amulets jewels --mode all --delay 2 --fresh
```

Customize the tail bands:

```powershell
python audit_divine_tail.py modeled --bands 501:1000 1001:2000 2001:5000 5001: --delay 2
```

The output JSON includes per-category and per-base summaries, raw totals per
band, and a `recommended_cap` based on `--min-total` (default 10). The progress
file `output\audits\<season>\.divine_tail_audit_progress.json` is updated after every probe so
long audits can resume safely.

The GUI can also run this audit: choose `Divine audit` in the `Job` menu, enter
the categories to sample (blank means `modeled`), and press **Start**. The GUI
uses the default tail bands, sample mode, and the same output/progress files
shown above.

Build a repeatable HTML view from the latest audit output:

```powershell
python visualize_divine_tail.py
```

By default this reads `output\audits\<season>\divine_tail_audit.json` and writes
`output\audits\<season>\divine_tail_audit_viz.html`. To render a different audit file:

```powershell
python visualize_divine_tail.py --input output\audits\conquerors-of-wraeclast\divine_tail_audit.json --output output\audits\conquerors-of-wraeclast\divine_tail_audit_viz.html
```

## Scrape the active live type list

The scraper picks its types file automatically: `SCRAPER_TYPES_FILE` env
override if set, otherwise the `types_file` entry in `data/season.json`
(currently `trade_api_active_live_types.json`, produced by the audits above),
otherwise the legacy `short_types.json`. Relative paths resolve against
`data/`. So after the early-season audit regenerates the live list, both local
and Docker runs use it with no extra configuration:

```powershell
python main.py modeled --ranges default
```

To override for a one-off run:

```powershell
$env:SCRAPER_TYPES_FILE="short_types.json"
python main.py Rings --ranges default
```
