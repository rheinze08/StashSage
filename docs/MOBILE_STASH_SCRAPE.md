# Mobile stash scrape

The Android companion in [`mobile/android`](../mobile/android/README.md) runs a
stash scrape without the desktop app: it searches the trade API for the user's
own listings from the phone, prices them locally, and keeps the results
on the phone in the desktop's stash-scrape format.

Status (2026-09-28): Android now uses bundled scalar XGBoost trees and exact
KNN through `LocalScorer`; `ModelPackStore` discovers installed leagues without
network access. Pricing requires no server credentials. Saved raw listings
can be repriced offline. The September 2026 Forbidden Rites development build covers
33 selections / 58 model segments; Ultimatum Tablet has no source model.
See [local implementation and acceptance](../mobile/android/LOCAL_INFERENCE_APP.md)
for build steps and remaining physical-device/release checks.

The native StashWatch source adds direct phone monitoring and optional desktop
connections. Desktop connection controls live in **Help → Setups** in the
redesigned build; v0.5.25 downloads keep them in **StashWatch**. Phone-local
StashScrape files and watches stay separate from desktop records; Tailscale
shares access to desktop watches, not automatic file synchronization. The
native connection supports desktop watch data, not overlay prediction history.
Android keeps a separate observation ledger and encrypted desktop token storage.
See [Android StashWatch](../mobile/android/README.md#stashwatch)
for timer behavior and API compatibility. The published APK still requires a
new signed release to include these changes.

The server-side scoring core
(`poe2trade/utils/stash_listing_scoring.py`) is in this repo and tested. The
HTTP route lives in `StashSage_Serve` (`stashsage_serve/app/api.py`,
`POST /stash/score`); see [Serve route](#serve-route). The app has the
desktop StashScrape's form, progress window and viewer; see
[Desktop parity](#desktop-parity). `Update-Release.ps1` builds, signs, checks
and publishes the APK with each release, and the site offers it (see
[the mobile README](../mobile/android/README.md#release)). This document stays
out of the public site (`Sync-Downstream.ps1` excludes it).

## Historical hosted design and compatibility contract

The rest of this document preserves the hosted API and original design for
legacy clients and shared row/CSV compatibility. The Android production code
no longer calls `/leagues` or `/stash/score`. Its local valuations follow the
same Python per-item reference, not the desktop's batch-relative buckets.

- **The phone scrapes.** A stash scrape is an anonymous trade-API search
  filtered by account name (`scrape_stash_utils.PoETradeClient.build_query_payload`,
  `trade_filters.account`). No login is involved, so any device can run it.
  Each phone uses its own connection and rate limit, which keeps scraping off
  the hosted server. On mobile data it also stays out of the trade quota the
  player's PC uses; on home Wi-Fi the two share one public IP.
- **The server prices.** Scoring needs the model stack. The last Windows build
  was 2.21 GB (`docs/build-size-report.txt`), with `xgboost.dll` alone at
  201 MB and per-league KNN pickles of 15–62 MB each. That does not belong in
  an APK.
- **The server prices one item at a time, as `/predict` does.** The desktop
  stash path (`scrape_stash_utils` → `score_super_utils.score_matrix`) is not
  reusable server-side. It is file-based, writes scoring output into one shared
  directory (unsafe under concurrent requests), buckets against the scraped
  batch itself, and neither module is synced to `StashSage_Serve`
  (`tools/Sync-Downstream.ps1` excludes both). Instead
  `stash_listing_scoring.render_item_text` turns each trade-API item into the
  advanced-copy text (Ctrl+Alt+C) the overlay parses, and it is scored through
  that same path. A phone row therefore says what the overlay or the Discord
  bot would say for the same item.

## Flow

```
phone                                   trade API                 StashSage_Serve
-----                                   ---------                 ---------------
check category IDs against GET /api/trade2/data/filters (at most daily)
for each selected category, in the desktop's order (keys, case-insensitive):
  POST /api/trade2/search/poe2/<league>  ──► query id + listing ids
  GET  /api/trade2/fetch/<10 ids>?query= ──► raw listings (x N/10)
  POST /stash/score {selection, league, listings≤25}   ─────────────► render text → predict
                                                                  ◄── rows (desktop columns)
  checkpoint the run folder (run.json, CSV, <Key>/<Key>_raw.json)
  wait "Wait Between Searches" (default SEARCH_WAIT_DEFAULT, 120 s)
```

The trade client also reads `X-Rate-Limit-<rule>` / `-State` headers and backs
off before a request would trip a limit, and honours `Retry-After` on a 429.
The desktop only waits a fixed interval. A 403 (Cloudflare challenge) ends the
run with whatever it has.

## `POST /stash/score`

Authentication and throttling match the public API documented on the site:
an `X-API-Key` header, and `429` with `retry_after_seconds` in `error.details`
plus a matching `Retry-After` header. One call counts once against the key's
limit (shared with `/predict`), whatever its size.

The server accepts up to `MAX_LISTINGS_PER_REQUEST` (100) listings, but prices
them one after another, so the phone sends `SCORE_CHUNK_SIZE` (25) per request
and reads the answer with a 120 s timeout (`ScoreClient.READ_TIMEOUT_SECONDS`).
A failed chunk costs only that chunk's prices. 100 listings took 1.4 s on a
desktop against the real models.

### Request

| Field | Type | Required | Notes |
|---|---|---|---|
| `selection` | string | yes | A stash-scrape selection name (`ITEM_CLASS_BY_SELECTION` keys, e.g. `Boots`, `Mace_One_Hand_Mace`, `Tablet_Abyss`). Case-insensitive. |
| `listings` | array | yes | Trade fetch `result` entries, **verbatim**. At most `MAX_LISTINGS_PER_REQUEST` (100). |
| `league` | string | no | Resolved against installed model sets exactly as `/predict` resolves `league`: set id, label or trade league name, case-insensitive. Omitted means the server default; anything else that is not installed is `400 invalid_league`, never a fallback. `GET /leagues` lists each set's `id`, `label`, trade `league` name and `trained_at`. |
| `source` | string | no | Client slug, e.g. `stashsage-android`. |

### Response `200`

```json
{
  "request_id": "…",
  "selection": "Boots",
  "rows": [ { "...": "one per listing, in request order" } ],
  "scored": 2,
  "unscored": 1,
  "release": { "model_version": "…", "model_trained_at": "…", "…": "…" },
  "league": { "id": "conquerors-of-wraeclast", "label": "Conquerors of Wraeclast", "defaulted": false },
  "currency_conversions": { "divine_to_exalt": 0, "chaos_to_exalt": 0, "display": "…" }
}
```

`currency_conversions` is the answering set's frozen training rates, as
`/predict` reports them, and `null` when nothing was scored. The client ignores
unknown fields, and decodes a `null` text column as `""` rather than failing
the response.

Each row has `RESPONSE_ROW_COLUMNS`: the desktop `stash_scrape_summary.csv`
columns, plus the three marked *mobile*.

| Field | Meaning |
|---|---|
| `listing_id` | *mobile.* Trade listing id; used to diff runs. |
| `category` | Selection key (`Boots`, `Mace_One_Hand_Mace`, `Tablet_Abyss`), as the desktop CSV writes it: `run_stash_scrape` hands the key, not the display name, to the category writer. `tests/test_stash_listing_scoring.py` drives a real desktop run to its CSV to pin this. The app shows `StashSelections.label(key)`. |
| `segment` | Model segment (`es_only`, `global`, …); `""` when unscored, never `null`. |
| `item` | `Name — Base`. |
| `regex` | Stash search string, identical to the desktop's (shared helper). |
| `price`, `currency` | Listed price in the listing's own currency; `null`/`""` when unpriced. |
| `pred_xgb` | XGBoost estimate, whole exalts. |
| `bucket_label` | Low/Medium/High from training stats (as the overlay shows), not batch-relative like the desktop CSV; `""` when unscored. |
| `knn_median`, `knn_mean` | Neighbour prices, whole exalts. |
| `stash_name`, `stash_x`, `stash_y` | Where the item sits. |
| `price_exalts` | *mobile.* Listed price converted with the answering model's frozen `currency_conversions`; `null` for currencies other than exalted/divine/chaos. |
| `error` | *mobile.* Why a row is unscored; `null` when scored. |

One item that cannot be priced never fails the batch: it comes back with blank
model fields and an `error`.

### Errors

`score_listings` raises `ValueError` for a request that should be rejected as
a whole: unknown `selection`, `listings` not a list, more than 100 listings, or
an entry without an `item` object. Serve maps that to `400 bad_request` in its
usual error shape. The client reads `error.message`, or top-level `message`.

## Serve route

`POST /stash/score` in `StashSage_Serve/stashsage_serve/app/api.py` is a thin
wrapper: API key, rate limit, the same league resolution as `/predict`, then
`score_listings` with a predictor bound to that league. The predictor runs
`/predict`'s own steps on each rendered listing (feature build, the set's
supervised models with the sidecar league check, the set's KNN trimmed to
`knn_k`) and raises where `/predict` would answer with an error, so that one
row carries the reason. A missing KNN model keeps the XGB price rather than
failing the item. `default_predictor` in the module is the desktop mapping and
is not used by serve: it does not route by league.

- The scoring module and the `{ Explicit Modifier }` parser header it relies on
  (`gui_utils._affix_header_type`) reach serve through the normal sync
  (`tools/Sync-Downstream.ps1` copies `stash_listing_scoring.py`). They must
  land together: without the header, serve routes the explicit mods of a
  listing with no affix metadata to "ignore" and prices it wrong, silently.
  serve imports the module per request, so its absence answers `503` instead
  of taking `/predict` down.
- `ml_super_utils` keeps each league set's `category_segment_stats.json` parsed
  once per file (keyed on mtime) instead of re-reading ~225 KB per item.
- `scripts/smoke_test.py` prices a rendered listing on every league's real
  models before a deploy reloads the app; serve's `tests.yml` runs the suite on
  pull requests and in front of the PythonAnywhere deploy.
- Calls are counted as endpoint `stash_score` in the usage metrics, with the
  body's `source` (`stashsage-android`).

Rate limiting: one `/stash/score` call counts as one request against the key's
30/min, shared with `/predict`. A full scrape is at most a few requests per
category, two minutes apart. CPU cost scales with listings, so a per-key
listings-per-hour cap is the guard to add if that ever matters.

## Files the phone writes

`filesDir/runs/stash_scrape_<yyyyMMdd_HHmmss>/`:

- `stash_scrape_summary.csv` — desktop columns and order, UTF-8 with BOM, the
  desktop's batch buckets in `bucket_label`; written only when the run has
  rows, as on the desktop. Copy the folder into the desktop's stash-scrape save
  folder and its results viewer (`_discover_stash_scrape_runs`) lists it.
- `<Key>/<Key>_raw.json` — each selection's fetch results, whole, in the
  desktop's raw layout (`category`, `generated_at`, `result`, `by_base`);
  Re-price sends them again.
- `run.json` — the full run (schema 2): listing ids, per-category outcomes,
  listing type, wait, the model set that priced it, and any category remaps or
  skips. Rewritten after every category, so a run the system ends keeps what
  it had; a schema-1 file still loads.

## Desktop parity

| Desktop | Phone |
|---|---|
| Trade API Username; Wait Between Searches with its < 120 s warning and "~N min estimated" line; Listing Type (All Listings / Merchant Only); category grid sorted by key with All / None; the same validation messages | The same, on the Run tab. The username is required: blank would search every seller. |
| League from the active model set | Picked from the server's `/leagues` (trade league name, training date, server default); the search uses the trade league, pricing uses the set. |
| Save Location | Runs stay on the phone; an optional Storage Access Framework folder gets a copy of every run in the desktop layout. |
| Category IDs checked against `/trade2/data/filters`, remapped by label or skipped (`_validate_category_selections`) | Ported (`CategoryRegistry`), with the live filters cached a day, then the last good copy, then the bundled snapshot. |
| Progress window: Scrape → Parse → Matrix → Score stages, coloured log, "Category i of N", countdown, Cancel, View Results, summary | Scrape → Score (parse, matrix and scoring happen on the server), with the same log wording (`ProgressMessages`) and summary. |
| Viewer: run picker, prediction currency Auto / Exalts / Divines / Chaos on live league rates (Auto switches to divines at 1000 ex; blank without a live rate), word filter, Category filter, click-to-sort on any column with blanks last, copy item / regex, bucket colours | The same (`ResultsView`, `LiveRates`), as a table with the desktop's columns or as cards. |
| Batch-relative Low / Medium / High (50th and 80th percentiles per category and segment) | The same in the CSV and viewer (`DesktopBuckets`). The run also keeps the server's training-data bucket in its rows. The desktop cuts on unrounded predictions and the phone on whole exalts, so a value exactly on a cut can land one bucket over. |
| — | Phone only: "since the previous run" (same account and league), Re-price, share, delete, and an update check. |

`bucket_percentiles.json`, `category_check_sample.json`, `rates_*.json` and
`search_payload_boots_all.json` are shared goldens. The Python side computes
them with the desktop's own functions, and both test suites assert them.

## Re-pricing

The saved raw listings of a run can be sent to the server again, against
whatever models it has now: no trade requests, and the run's league set by id.
A listing the server cannot price this time keeps its earlier price. A
re-price that prices nothing at all fails and leaves the run as it was. The
viewer says when the server's league was trained after the run was priced.

## Keeping the two sides in step

`tests/test_mobile_android_contract.py` fails when the Kotlin mirror drifts
from the Python it copies:

- the selection list vs `STASH_SCRAPE_SELECTIONS`;
- the search body, via shared goldens in
  `mobile/android/core/src/test/resources/search_payload_*.json` (generated
  from `build_query_payload`, and asserted by both test suites);
- the row fields vs `RESPONSE_ROW_COLUMNS`, and the scoring golden
  `score_response_boots.json` produced by `score_listings`, which the Kotlin
  tests parse;
- the CSV columns, file name and folder naming;
- pacing and batch constants (`SEARCH_WAIT_DEFAULT`, `MAX_BATCH_SIZE`,
  `MAX_LISTINGS_PER_REQUEST`, and `SCORE_CHUNK_SIZE` no larger than it);
- the `category` of rows the phone builds itself when scoring fails (the
  selection key, as `score_listings` and the desktop CSV write);
- the listing types, bundled category snapshot and labels, the category check,
  live-rate arithmetic, batch buckets, the viewer's columns, numeric columns,
  Auto threshold, bucket and log colours, the wait warning threshold, and the
  run-folder pattern the desktop viewer discovers.

## Known limits

- **One search page.** Like the desktop, a category fetches only the ids one
  search returns. The reported `total` can be higher. The run records
  `listed` vs `total`, and the "likely sold" diff skips any category a run did
  not see completely.
- **`extended` mod metadata is unverified against live PoE2 responses.** When
  `extended.mods`/`extended.hashes` line up, explicit affixes get real
  `{ Prefix/Suffix Modifier "Name" (Tier: N) }` headers. Otherwise they get
  `{ Explicit Modifier }`, a header the parser gained for this purpose. Pricing
  is the same either way: affix side is never a model feature
  (`gui_utils.cleanup_unused_features`). A captured live fetch response should
  replace the hand-written `trade_fetch_boots.json` fixture.
- **"Likely sold" is a heuristic.** A listing that vanished may have been taken
  down or moved out of a trade tab. A run is only diffed against the newest
  earlier run of the same account and league.
- **Scoring failures keep the listings.** If the server is unreachable, rows are
  saved unscored with the error, and **Re-price** can price them later.
- **Android only.** A full scrape runs over an hour. It runs as a `dataSync`
  foreground service with a partial wake lock sized to the run. Android 15 caps
  `dataSync` at 6 h a day; at the cap the run stops, keeping every finished
  category and saying why. iOS allows nothing similar.
- **Distribution is a sideloaded APK.** Each desktop release carries
  `StashSageAndroid.apk`, signed with the release key and versioned with the
  release; the site links it, and the app's once-a-day update check reads the
  manifest's `platforms.android` through serve's `/updates/manifest` (whose
  download links go through the counted `/updates/download/android/...`
  gateway). There is no Play Store listing. See
  [the mobile README](../mobile/android/README.md#release) for signing.
