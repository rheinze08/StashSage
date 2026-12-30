# Scraper Rewrite: Category-by-Category Pipeline Architecture

**Status:** implementation started. S12 is fixed; the Phase 3/4 category-state,
locking, completion-artifact, manifest, exit-code, and runtime-reset slice is built
behind `SCRAPER_STATE_BACKEND=v2`. Phases 1-2 and the remaining migration/history
work are still unstarted, so the default remains `v1` (§10).
**Reconciled against:** branch `scraper/concurrency-limiter-and-tooling` @ `cfa2978a`
(merge of `origin/main`). Every line reference below was re-derived against that tree.
**Scope:** `poe2trade/utils/scraper/**` and `homeserver/orchestrator.py`.
**Explicitly out of scope:** training, the db pipeline, the updater, release/publish.
Only the *handoff boundary* to those systems is designed here (§13).

> **Implementation status.** The findings remain pinned to `cfa2978a`, but the branch
> now contains the first implementation slice. With `SCRAPER_STATE_BACKEND=v2`,
> progress is category-scoped, failed bands remain pending, one category lock is
> enforced, runs emit `run.json`, `output-manifest.json`, and `completion.json`, and
> the CLI propagates contract exit codes. The v1 default still has shared progress;
> there is still no event-log history backend, and `schedule.example.json:11` still
> carries `--fresh`. The adjacent concurrency track
> (rate-limiter correctness, `SCRAPER_WORKER_ID` isolation, egress guard, merge/audit
> tooling). See §3.0 for how that interacts with the layout proposed here.

---

## 0. How to read this

- **[C]** = confirmed by reading code or inspecting live state files during this investigation.
- **[I]** = inference, clearly reasoned but not directly proven.
- **[?]** = requires a product decision (collected in §14).

**Line references are pinned to `cfa2978a`** (branch
`scraper/concurrency-limiter-and-tooling`, after the `origin/main` merge). All 59 were
re-derived during the reconciliation pass; 18 had drifted from the original draft
because the concurrency track rewrote `config.py`, `core/fetcher.py`,
`core/processor.py`, and `README.md`. **Re-verify them after any further merge** — a
partially-stale reference set is more dangerous than an obviously stale one, because
the refs that still happen to land lend false confidence to the ones that do not.

The rotating-log work referenced throughout is now committed, not uncommitted:
`ProgressDisplay.configure_log_file()` (`core/progress.py:49-69`) is the hook the
per-run log in §3 needs, and `LOG_FILE`/`LOG_MAX_BYTES`/`LOG_BACKUP_COUNT`
(`config.py:50-52`) become per-run values rather than one shared file. Note those
three now derive from `STATE_DIR`, not `OUTPUT_DIR` — see §3.0.

---

## 1. Current-state findings

### 1.1 Control flow, end to end

| Stage | Location | Behavior |
|---|---|---|
| CLI parse | `main.py:844-866` | positional `item_categories`, `--ranges`, `--rarity`, `--fresh` |
| Preset expansion | `main.py:851-861` | `all`, `models`/`model_supported`/`modeled` |
| Alias resolution | `core/utils.py:34-48` | parents → slots, `split:<name>`, spaces → `_`, lowercase |
| Band source | `main.py:627-640` | `ECONOMY_BANDS` live grid, else `price_lists[<range>]` |
| Plan flattening | `main.py:250-294` | base × currency × band; bands innermost so they are contiguous |
| Resume split | `main.py:297-318` | `_split_pending()` |
| Empty-region skip | `main.py:332-361` | trusted-empty regions dropped, bridging preserved |
| Grouping | `core/planner.py:153-198` | broad-first contiguous merge |
| Search | `core/processor.py:49-98` | one POST, retries, 4xx → `None` |
| Fetch | `core/fetcher.py:378-429` | worker pool, batches of 10 |
| Persist | `main.py:400-591` | `CompletionWriter` — output, progress, history |
| Shutdown | `main.py:801-828` | drain, close writer, stop workers, consolidate, stats |

### 1.2 Progress schema (current) — `.scrape_progress.json` **[C]**

```jsonc
{
  "completed": { "<task_key>": { "base_type", "currency", "min_price", "max_price",
                                 "rarity", "updated_at", "found", "processed",
                                 "skipped_empty"? } },
  "failed":    { "<task_key>": { ...same minus found/processed, "reason"? } },
  "cursor":    { ...last record..., "key": "<task_key>" }
}
```

Live sizes: `output/.scrape_progress.json` = 6.57 MB / 22,542 completed / 22 failed;
`output_split1/.scrape_progress.json` = 6.94 MB / 23,591 completed / 33 failed. **[C]**
Failed bases match the reported gaps exactly: Desert Buckler 16, Bladeguard Buckler 6,
Stalking Spear 26, Double Belt 7 = **55**. **[C]**

A third, authoritative store exists: `correct_output/` (~11 GB output, 46,133
completed, 55 failed, 73,931 history records) — the manually merged union of the two
machines, and the scrape that shipped with the known gaps. **[C]** It is untracked and
**not** covered by `.gitignore:20`. See §8 for its role in migration.

### 1.3 History schema (current) — `.scrape_history.json` **[C]**

```jsonc
{ "version": 1,
  "records": { "<task_key>": { "empty_streak", "found", "peak", "capped",
                               "runs", "updated_at" } } }
```

Live: `output/` 22,542 records, **every record `runs == 1`**; `output_split1/`
72,510 records, `runs` 1–4, and **4,591 records are missing the `peak` field
entirely** (72,510 total vs 67,919 with `peak`). **[C]** A `.scrape_history.before_deleted_stats_merge.json`
backup exists in both output dirs, and an untracked `deleted stats/` directory holds a
rescued 10.8 MB `.scrape_history.json`. **[C]** That is direct evidence that a manual,
undocumented, hand-rolled history merge has already been necessary once — the exact
scenario requirement 9 exists to prevent.

### 1.4 Task key **[C]** — `main.py:210-219`

```
"<base_type>|<currency>|<min_price>|<max_price or ''>"   # rarity appended only when != "rare"
```

Missing dimensions: **league**, **category/slot**, **range-set identity**,
**economy vs fixed bands**, **rate snapshot**. Rarity is conditionally present,
which makes the key format positional-variable. `max_price=None` serialises to an
empty component.

### 1.5 Every reader / writer of shared state **[C]**

| File | Reads | Writes |
|---|---|---|
| `main.py` | progress, history, rates cache, types, output | progress, history, output, log |
| `core/planner.py` `ScrapeHistory` | history | history |
| `core/rates.py` | rates cache | rates cache |
| `core/processor.py` `OutputSaver` | output JSON | output JSON / JSONL |
| `seed_history.py` | output, rates cache, history | **history** |
| `audit_dead_bases.py` | history (`json.load` direct, `:69-70`) | — |
| `plan_scrape_splits.py` | history (`json.load` direct, `:32-34`) | `data/scrape_splits.json` |
| `gui.py` | types, `display` singleton | progress/history *via* `scraper_main.main()` |
| `audit_divine_tail.py` | — | its own `.divine_tail_audit_progress.json` |
| `homeserver/orchestrator.py` | `homeserver/state.json` | `homeserver/state.json` |
| `homeserver/post_scrape.py` | output dirs | `poe2trade/db/files/**` |

**Three of these parse the history schema inline** (`audit_dead_bases`,
`plan_scrape_splits`, and `ScrapeHistory` itself), with independently-written
defaults for missing fields — which is why the 4,591 `peak`-less records
silently behave differently in each tool.

### 1.6 Global module state that leaks across sequential runs **[C]**

- `core/fetcher.py:71-72` `stop_event`, `get_request_queue`
- `core/fetcher.py:78-98` counters (`errors`, `critical_errors`, `total_posts`,
  `total_gets`, `rate_limit_hits`, `softban_hits`), `_softban_level`, `_outage_level`
- `core/fetcher.py:100-137` `session`, `search_limiter`, `fetch_limiter`, `rate_monitor`, `vpn`
- `core/progress.py:332` `display` singleton (now also owning a file logger)
- `main.py:119` `types_data = None`, assigned only in `__main__` or by the GUI

`main()` calls `stop_event.set()` at `main.py:819` and **never clears it**; only the
GUI compensates (`gui.py:267`). Any in-process second category run would abort
immediately. **[C]** The learned rate-limit policy and the API-health counters also
carry over, so a second category's statistics are cumulative, not per-category.

### 1.7 Category → output folder mapping is a three-way disagreement **[C]**

| Source | `rings` | `shields` | `jewels` |
|---|---|---|---|
| `types_data["dirs"]` (data file) | `Ring` | `Shield` | `Jewels` |
| `OutputSaver` runtime (`processor.py:150-157`) | `rings` | `shields` | `jewels` |
| `homeserver/post_scrape.py:49-72` | `Ring` | `Shield` + `Buckler` | `Jewel` |

Commit `6e6b7eb3` (2026-07-21) switched `OutputSaver` from item-property-derived
folders to the raw slot name. The live output dir now contains **both** naming
schemes side by side: `Ring/` (23 files) *and* `rings/` (23 files), `Shield/` (88)
+ `Buckler/` (29) *and* `shields/` (117). **[C]** `post_scrape.py`'s map was not
updated, so the bridge step reads folders the scraper no longer writes. **[I — the
bridge currently works only because the legacy folders still exist on disk.]**

### 1.8 Orchestrator semantics **[C]**

`cycle()` (`homeserver/orchestrator.py:137-146`) calls `_stamp(state, name, ok)`
unconditionally, and `_stamp` (`:130-134`) always sets `last_run = now()`.
`homeserver/README.md:47-48` states the opposite ("A failed scrape … leaves that
category's clock **unchanged**"). Only `last_result` distinguishes them, and
`_due_at()` (`:79-83`) ignores `last_result`. A failed category therefore waits a
full interval before retry.

`schedule.example.json:11` sets `"scrape_args": ["--fresh"]` for every category. **[C]**

---

## 2. Confirmed risks and blockers, by severity

### S1 — `--fresh` on one category destroys every category's progress **[C]**

`_load_progress()` (`main.py:189-199`) does `os.remove(path)` on the **single shared**
`.scrape_progress.json`. Combined with `schedule.example.json:11`, the documented
home-server configuration wipes all 22,542 completed records every time any one
category is scheduled. This is the single most damaging defect and it is *configured
on by default in the shipped example*.

### S2 — Failed bands are laundered into "done" **[C]**

`_split_pending()` (`main.py:311`):

```python
done = key in progress["completed"] or (not retry_failed and key in progress["failed"])
```

With `SCRAPER_RETRY_FAILED` unset (the default, `config.py:150`), a failed band is
never retried, never re-planned, and never surfaced. `display.advance(..., found=0)`
(`main.py:483`) counts it toward the progress bar. The run reaches "All planned tasks
are already completed" and exits.

### S3 — Process exit code is not a completion signal **[C]**

`main()` has no `sys.exit`, no return value, and no failure branch (`grep` for
`sys.exit` in `main.py` → no matches). A run in which every single search returns
403 exits **0**. The orchestrator's only success test is `returncode != 0`
(`orchestrator.py:121`), so it stamps `last_run` and reports `ok`.

### S4 — An unknown category name silently "succeeds" **[C]**

`resolve_categories()` (`core/utils.py:47`) appends any unrecognised name verbatim.
`_planned_work()` then finds no matching slot, produces 0 tasks, logs "All planned
tasks are already completed", and exits 0. A typo in `schedule.json` is
indistinguishable from a completed scrape.

### S5 — History and progress checkpoint independently and can diverge **[C]**

`ScrapeHistory.save()` (`planner.py:94-106`) only writes when `_dirty >= 25`;
`_checkpoint()` (`main.py:448-459`) writes every 25 units *or* 30 s. A hard kill loses
up to 24 history observations that progress already records as complete.

The repair path makes this worse: `main.py:605-611` seeds history from completed
progress records, setting `runs = 1` and **`updated_at = now`**. A band whose real
observation is three weeks old is thereby re-stamped as fresh, which directly feeds
`should_skip_empty()` (`planner.py:65-77`, TTL-based) and the staleness inflation in
`predict_found()` (`planner.py:46-63`). A stale zero can be laundered into a trusted
skip for another 7 days.

### S6 — Double Ctrl+C loses buffered state **[C]**

The `KeyboardInterrupt` handler (`main.py:801-809`) logs and releases the semaphore
but **never sets `stop_event`**. Workers keep running; a soft-ban pause of up to 300 s
(`config.py:109`) is waited out in full. A second Ctrl+C during the drain
(`main.py:812-815`) escapes the `try`, so `writer.close()`/`join()` never run: up to
24 history observations and one progress checkpoint are lost, `consolidate_jsonl_outputs()`
never runs, and no statistics are written.

### S7 — No lock of any kind **[C]**

`grep` for file locking across `poe2trade/utils/scraper/` and `homeserver/` finds
nothing. Two CLI runs, a CLI plus the GUI, or two orchestrators will interleave
read-modify-write cycles on the same `.scrape_progress.json`, `.scrape_history.json`,
and output JSON arrays. `README.md:86` addresses this with a documentation warning
("Don't run it alongside a terminal scrape").

### S8 — History records carry no league, category, or provenance **[C]**

A league rollover reuses `.scrape_history.json` verbatim because `output_dir` in
`season.json` is a constant `"output"`. Merging two machines' histories requires
hand-written tooling (which is what `deleted stats/` and
`.scrape_history.before_deleted_stats_merge.json` are). `empty_streak` and `runs` are
mutable counters with no event trail, so merging two snapshots **cannot** be done
correctly at all — taking max, sum, or newest each produces a different, wrong answer.

### S9 — Output inventory is unbounded, unhashed, undated, and dual-named **[C]**

See §1.7. Nothing records which files a run touched. `append-and-deduplicate`
(`processor.py:101-115`) means a file's presence proves nothing about the current run.
Output paths carry no rarity dimension, so `--rarity unique` writes into the same
`<slot>/<Base>.json` as rare. **[C]**

### S10 — Progress rewrite cost **[C]**

6.5 MB rewritten every ≤25 units. A full category pass writes on the order of
gigabytes to disk for bookkeeping alone. Stale keys from superseded band grids are
never pruned, so the file only grows.

### S11 — Failure records carry almost no diagnosis **[C]**

`CompletionWriter._record()` (`main.py:461-472`) writes only the band identity and a
timestamp; `reason` is set in exactly one case (`unreliable_frontier`,
`main.py:531-533`). Inspecting the live failed sets confirms: no `reason` on any of
the 55 recorded failures. Nothing distinguishes "403 soft-ban cap" from "4xx query
rejected" from "retries exhausted", so no automated retry policy can be written.

### S12 — This branch writes output folders the db pipeline cannot find **[C]**

*Found during the `cfa2978a` reconciliation. Severity: high, and it blocks Phase 4.*

`OutputSaver.folder_for()` (`core/processor.py:150-157`, added on this branch)
normalises every slot through `types_data["dirs"]`. `origin/main` instead keeps raw
slot names and translates downstream via `db/categories.py::RAW_CATEGORY_FOLDERS`.
Both are now live after the merge, and they disagree for most categories:

| slot | `folder_for()` writes | in `RAW_CATEGORY_FOLDERS`? |
|---|---|---|
| rings | `Ring` | **no** (expects `rings`) |
| shields | `Shield` | **no** (expects `shields`) |
| jewels | `Jewel` | **no** (expects `jewels`) |
| helmets | `Helmet` | **no** (expects `helmets`) |
| boots | `Boots` | yes (coincidence) |
| waystones | `Waystone` | yes |
| tablets | `Tablet` | yes |

A scrape run from this branch writes `output/Ring/`, which `parse_cat` and every other
stage will not see. Only the three coincidental matches survive.

The full test suite passes (844) because nothing exercises scraper-output-folder to
db-pipeline end to end — which is itself worth fixing.

**Fix:** revert to `origin/main`'s `save()` (raw slot plus the explicit
`waystones`/`tablets` overrides) and drop `folder_for()`. Do this *before* Phase 4,
since the output manifest inventories these paths. See §14 Q1.

---

## 3. Proposed directory and data schemas

### 3.0 Reconciliation with the shipped worker isolation **[C]**

Added during the `cfa2978a` reconciliation. Sections 3.1-3.7 were written before the
concurrency track landed and did not know that `.state/` already exists with a
different meaning.

**What shipped** (`config.py:45-46`):

```python
WORKER_ID = os.getenv("SCRAPER_WORKER_ID", "").strip()
STATE_DIR = os.path.join(OUTPUT_DIR, ".state", WORKER_ID) if WORKER_ID else OUTPUT_DIR
```

`PROGRESS_FILE` (`:49`), `LOG_FILE` (`:50`), `HISTORY_FILE` (`:137`), and
`RATES_CACHE_FILE` (`:172`) all derive from `STATE_DIR`. So `.state/<worker-id>/`
already holds v1-schema files; the live tree has `.state/a`, `.state/b`, `.state/c`.

**The collision.** This plan proposes `.state/<league-slug>/categories/<category>/`.
Both claim the same directory with different second-level meanings. They are also
solving *different* problems, which is why neither subsumes the other yet:

| | Isolates | Granularity | Guarantee |
|---|---|---|---|
| `WORKER_ID` (shipped) | who writes | one process / exit IP | disjoint paths, by convention |
| This plan (§9) | what unit of work | one category | exclusive lock, enforced |

**Resolution.** Worker namespacing stays as the *outer* dimension through Phase 6,
then narrows:

```
<OUTPUT_DIR>/.state/                       # no WORKER_ID (default, single machine)
  <league-slug>/categories/<category>/...
<OUTPUT_DIR>/.state/<worker-id>/           # WORKER_ID set
  <league-slug>/categories/<category>/...
```

`layout.py` (§6) is the only module that resolves this, so the branch is one function.

At **Phase 7**, worker namespacing is retired *for progress and history only*. It
becomes redundant once the category lock guarantees a single writer (§5.6) and the
event log makes merges order-independent (§5.3) — that is precisely the guarantee
`merge_worker_state.py` cannot offer today, which is why it refuses any key where its
time-disjoint precondition fails. Two things stay per-worker permanently because they
describe the *machine*, not the work: the rates cache and the VPN rotate flag.

**Consequence for `merge_worker_state.py`:** it is a bridge, not a permanent fixture.
Phase 2 must keep it working against v1 files; Phase 7 removes it. Do not extend it
with new merge rules in the meantime — that logic belongs in `history_store.fold()`.

### 3.1 Location

Root: `SCRAPER_STATE_DIR`, defaulting to **`<OUTPUT_DIR>/.state`**.

Rationale, and why not a sibling `scrape-state/`: `.gitignore:20` already ignores
`poe2trade/utils/scraper/output/`, the Docker compose file mounts the output dir into
the container, and `run-scrape.sh` / `start-gui.*` pass `SCRAPER_OUTPUT_DIR` through.
Nesting state inside the output root means **zero changes** to ignore rules, volume
mounts, or launcher scripts, and state travels with the data it describes. Everything
under `.state/` is dot-prefixed, matching the existing convention and the
`seed_history.py:51` skip rule for dot-files.

> **Updated.** This section originally said the compose file mounts the output dir as
> a *named volume*. It is now a **host bind mount** (`SCRAPER_HOST_OUTPUT_DIR`, a
> required variable — see §16.3). The rationale is unchanged and in fact stronger:
> state nested under the output root is now directly visible on the host while a run
> is in progress, with no `docker cp` needed.

### 3.2 Layout

```
<OUTPUT_DIR>/.state/
  layout.json                       # {schema_version, created_at}
  <league-slug>/
    league.json                     # league name, slug, season file hash, first_seen
    shared/
      rates-cache.json              # replaces .rates_cache.json
      search-policy.json            # planner params + policy_version
      locks/
        <category>.lock             # exclusive, heartbeat-bearing
    categories/
      <category>/
        state.json                  # lifecycle — single writer, atomic replace
        progress.snapshot.json      # resumable set + applied_seq
        history/
          events/
            <run-id>.jsonl          # append-only observation events
            0000-checkpoint-<n>.jsonl
          snapshot.json             # derived; rebuildable from events/
          snapshot.meta.json        # {source_files: {name: sha256}, folded_through}
        runs/
          <run-id>/
            run.json                # provenance + resolved config snapshot
            progress.jsonl          # append-only task journal for this run
            scrape.log              # rotating, per run
            output-manifest.json    # files touched + sha256 + counts
            completion.json         # the completion contract
```

`<league-slug>`: lowercase, non-alphanumerics → `-` (`Runes of Aldur` → `runes-of-aldur`).
`<run-id>`: `<UTC compact timestamp>-<category>-<6 hex of a random nonce>`, e.g.
`20260729T101500Z-rings-a1b2c3`. Lexicographic order equals chronological order, which
the merge total order in §5.3 depends on.

### 3.3 Band key v2

```
v2|<league-slug>|<category>|<rarity>|<base_type>|<currency>|<min>|<max>
```

- `<max>` is the literal `open` when unbounded — never an empty component.
- Rarity is **always** present (unlike v1's conditional suffix).
- Each component is percent-escaped for `|` and `%`.
- `state/identity.py` also exposes `legacy_key(record) -> str` producing the exact
  v1 form, used only by the migrator and the v1 compatibility reader.

Adding league and category to the key is what makes per-category sharding, league
rollover, and cross-machine merge safe. Band edges already encode the range set
implicitly (a band is the same observation regardless of which range set proposed it),
so range-set identity belongs in run metadata, not the key.

### 3.4 History event (one JSONL line)

```jsonc
{
  "event_id": "9f2c1a7b3d4e5f60",     // sha256(run_id + NUL + band_key + NUL + attempt)[:16]
  "attempt": 0,                        // 0-based; a recursive suffix re-search of the same band is 1
  "seq": 1487,                         // monotonic within the run
  "observed_at": "2026-07-29T10:22:31.004Z",
  "run_id": "20260729T101500Z-rings-a1b2c3",
  "source": "homeserver-1",            // machine identity
  "band_key": "v2|runes-of-aldur|rings|rare|Unset%20Ring|chaos|1|4",
  "band": { "base_type": "Unset Ring", "currency": "chaos",
            "min_price": 1, "max_price": 4, "rarity": "rare" },
  "category": "rings",
  "league": "Runes of Aldur",
  "outcome": "observed|empty|capped|failed|skipped_empty",
  "found": 12,
  "capped": false,
  "search_seconds": 1.83,
  "group_size": 4,                     // bands covered by the search that produced this
  "policy_version": 3,
  "rate_snapshot": "8c1d0f2a",         // sha256[:8] of shared/rates-cache.json content
  "failure": { "kind": "softban_cap|query_rejected|retries_exhausted|fetch_batch|unreliable_frontier",
               "status": 403, "detail": "..." }   // present only when outcome == failed
}
```

`event_id` is deterministic from `(run_id, band_key, attempt)` and **not** from the
payload. Re-importing the same file yields identical ids, so dedupe is exact; and a
band legitimately observed twice in one run (broad search then suffix re-search)
gets distinct ids via `attempt`.

### 3.5 Derived history snapshot

```jsonc
{ "schema_version": 2,
  "league": "Runes of Aldur", "category": "rings",
  "folded_through": { "seq": 1487, "run_id": "...", "observed_at": "..." },
  "records": {
    "<band_key>": { "found", "peak", "capped", "runs", "empty_streak",
                    "updated_at", "first_seen", "failures", "last_failure_at" } } }
```

Field-for-field a superset of v1 `records`, so `ScrapeHistory` keeps working by
reading `records` and ignoring the extras.

### 3.6 Progress journal + snapshot

`runs/<run-id>/progress.jsonl` — one line per band outcome:

```jsonc
{"seq": 1487, "at": "...", "band_key": "...", "state": "completed|failed|skipped_empty",
 "found": 12, "processed": 1, "failure": {...}}
```

`categories/<c>/progress.snapshot.json`:

```jsonc
{ "schema_version": 2, "applied": {"run_id": "...", "seq": 1487},
  "completed": {"<band_key>": {...}},
  "failed":    {"<band_key>": {"attempts": 2, "last_failure": {...}}},
  "skipped_empty": {"<band_key>": {...}},
  "cursor": {...} }
```

Startup = load snapshot, then replay journal lines with `seq > applied.seq`. Snapshot
is rewritten atomically every N events or on clean exit. A torn final JSONL line is
discarded with a logged warning; output dedupe (`processor.py:101-115`) makes the
replayed band harmless. This removes the S10 rewrite cost — appends are O(1).

### 3.7 Run metadata (`run.json`)

```jsonc
{ "run_id", "category", "league", "started_at",
  "code_revision": {"git_sha": "cae64b25", "dirty": true},
  "config_snapshot": { ...every resolved SCRAPER_*/POE_* value, secrets redacted... },
  "config_sha256": "...",
  "season_file_sha256": "...", "types_file": "...", "types_file_sha256": "...",
  "range_set": "market_adjusted", "economy_bands": false,
  "rate_snapshot": {"exalted":1.0,"chaos":62.11,"divine":460.63,"source":"poe2scout","id":"8c1d0f2a"},
  "policy_version": 3, "rarity": "rare",
  "planned_tasks": 4210, "skipped_bases": {...},
  "source": "homeserver-1", "pid": 12345, "host": "..." }
```

---

## 4. Category lifecycle

The smallest model that supports correct restart *and* audit. `queued`,
`validating`, and `ready_for_handoff` from the brief are deliberately **not**
stored states — see the rationale below.

```
                    ┌──────────────────────────────────────────┐
                    │                                          │
  idle ──run──> running ──clean, 0 gaps──────> complete ───────┤
                  │  │                                         │
                  │  ├──clean, gaps remain──> incomplete ──override──> complete_with_override
                  │  │                            │                          │
                  │  │                    retry-failures                     │
                  │  │                            └──> running               │
                  │  ├──signal/crash───────> interrupted ──resume──> running │
                  │  └──abort (softban cap,                                  │
                  │      config error)────> failed ──resume/retry──> running │
                  └───────────────────────────────────────────────────────────
```

| State | Invariant | Operator action |
|---|---|---|
| `idle` | no lock held, no run in flight | `run` |
| `running` | lock held with a live heartbeat | wait, or `status` |
| `interrupted` | lock released, **no** `completion.json` for the last run | `resume` |
| `failed` | `completion.json` exists with `exit_reason != "normal"` | `resume` / `retry-failures` |
| `incomplete` | `completion.json` exists, `gaps` non-empty | `retry-failures` / `override` |
| `complete` | `completion.json`, `gaps` empty, validation passed | hand off |
| `complete_with_override` | as above but `override` block present | hand off, flagged |

**Why `queued` is dropped:** it is the orchestrator's due-clock, not a property of the
category's data. Storing it in two places creates a second source of truth to keep
consistent.

**Why `validating` is dropped:** validation (§6 `completion.py`) is pure, cheap, and
idempotent over already-persisted artifacts. A crash mid-validation is
indistinguishable from a crash just before it, and both are correctly handled by
"no `completion.json` ⇒ `interrupted`". Adding the state adds a transition to test
and buys nothing.

**Why `ready_for_handoff` is a field, not a state:** it is derivable
(`state ∈ {complete, complete_with_override} ∧ validation.passed`). Consumers get an
explicit `handoff_ready: true` in `completion.json` so they never re-derive it, but
there is only one place it can disagree with reality: none.

`state.json` is written by the lock holder only, atomically, and records
`{state, since, last_run_id, last_completion, gap_count}`.

### 4.1 Recurring refresh generations **[D]**

Progress answers "what remains in this refresh", not "has this band ever been
scraped". It therefore cannot be a permanent completed set. History is permanent;
progress belongs to one refresh generation.

Starting a category follows these rules:

1. If its latest generation is `running`, `interrupted`, `failed`, or `incomplete`,
   `resume` reopens that generation and preserves its completed bands.
2. If its latest generation is `complete` or `complete_with_override` and the
   orchestrator says the category is due again, `run` creates a new `run_id` with
   empty progress. It does **not** clear, rename, copy, or reset history.
3. The prior run journal, completion contract, and manifest remain immutable under
   `runs/<run-id>/`; only the canonical item files are refreshed in place.
4. `--fresh` remains an exceptional operator command for abandoning an unfinished
   generation. Normal recurring operation never uses it.

This resolves the otherwise contradictory requirements that completed bands are not
re-searched on resume, while a later scheduled refresh must search them again. The
orchestrator's due clock selects when a new generation starts; category progress
selects whether an existing generation must resume.

---

## 5. History storage and deterministic merge semantics

> **Scope correction — who actually reads history. [C]**
>
> An earlier reading of this plan assumed history feeds the planner's merge
> predictions. Under the shipped default it does not. `build_search_groups`
> (`core/planner.py:153-179`) dispatches to `build_broad_search_groups`
> (`:182-200`) when `BROAD_FIRST_SEARCH` is set — the default and what every
> observed run used — and that function **takes no `history` argument at all**.
> It groups purely by band contiguity. `predict_found` has exactly one call site,
> `core/planner.py:219`, inside `build_budgeted_search_groups`, which is the
> legacy path behind `SCRAPER_BROAD_FIRST_SEARCH=0`.
>
> Consequences:
> - `MERGE_BUDGET`, `MERGE_MAX_BANDS`, and `MERGE_DEFAULT_GUESS` are **inert**
>   in broad-first mode. Advice to raise `default_guess` before a cold run has no
>   effect there.
> - `peak`, `capped`, and `found` are written by `ScrapeHistory.update()` and read
>   by nothing in the scrape loop.
> - Broad-first is not a weaker substitute for prediction. Splitting a capped
>   search at the frontier (`main.py:524`) is a *rank* split, which the hidden-
>   database crawling literature (Sheng, Zhang, Tao & Jin, VLDB 2012,
>   arXiv:1208.0075) shows dominates domain-halving and is asymptotically optimal
>   at Θ(n/k) queries. Measured against the live logs: 93,920 items / 1,064
>   searches and 153,705 / 1,847, i.e. **88% and 83% of the n/k bound** with
>   k = 100. At most ~17% is available to *any* algorithm, and that residue is
>   sparse regions, not mis-merged dense ones.
>
> This section's machinery is therefore justified by a narrower set of readers
> than "the planner":
>
> | Reader | Status |
> |---|---|
> | `should_skip_empty` (`main.py:342`) | the one in-loop reader; currently unreachable — `runs` never exceeds 1 under resume, so `empty_streak` caps at 1 against `SKIP_EMPTY_STREAK=3` |
> | `plan_scrape_splits.py` | live; weights categories for balancing |
> | `audit_dead_bases.py` | live; requires `runs >= 2`, so it reports nothing against a single-pass history |
> | cross-season priors | §14 Q6 |
> | budgeted planner | dormant; would consume it if re-enabled |
>
> Sequencing follows: the value of §5 is realised only once a reader exists.
> Fixing the skip path (reachable `empty_streak`, or driving skips from events
> rather than a counter) should therefore land **with or before** the event store,
> not after it. Merge-prediction quality is not a reason to build any of this.

### 5.1 Why events, not snapshots

`empty_streak` and `runs` are *sequence-dependent* accumulators. Given two snapshots
of the same band there is no function of the two that recovers the true value:
`max`, `sum`, and `newest-wins` each give a different answer, and none is right when
the two histories overlap in time. The mutable snapshot is therefore **unmergeable by
construction** — this is the root cause of S8 and of the manual merge preserved in
`deleted stats/`.

An append-only event log makes merge a set union plus a deterministic fold. That
satisfies requirement 9 exactly.

### 5.2 Deduplication

Union by `event_id`. Since `event_id = f(run_id, band_key, attempt)` and `run_id`
contains a random nonce, two different machines can never mint the same id for
different observations, and re-importing a file is a no-op. **[C on construction]**

### 5.3 Total order

Sort the deduped union by:

```
(observed_at, run_id, attempt, event_id)
```

Every component is a string or int, present on every event, and `event_id` breaks
all remaining ties. The order is therefore total and independent of input order,
file order, or machine — which is what makes the fold deterministic.

### 5.4 Fold rules

Per band, over its events in sorted order. Let `S = {observed, empty, capped}`
("a search actually happened").

| Field | Rule | Order-sensitive? |
|---|---|---|
| `runs` | count of events with `outcome ∈ S` | no |
| `peak` | `max(found)` over `outcome ∈ S` | no |
| `found` | `found` of the **last** event with `outcome ∈ S` | yes — needs the total order |
| `capped` | `capped` of that same last event | yes |
| `updated_at` | `observed_at` of that same last event | yes |
| `first_seen` | `observed_at` of the first event with `outcome ∈ S` | yes |
| `empty_streak` | length of the trailing run of `found == 0` among `outcome ∈ S` | yes |
| `failures` | count of `outcome == failed` | no |
| `last_failure_at` | latest `observed_at` with `outcome == failed` | yes |

`skipped_empty` events are recorded (for audit) but **excluded from every rule**.
This preserves the current, correct behavior: a skipped band must not inflate its own
empty streak and must not refresh its own TTL (`main.py:484-492` never calls
`history.update`). `failed` events likewise never advance `runs` or `empty_streak` —
a failure is the absence of an observation, and treating it as one is precisely S2's
mistake in a different guise.

Because the order is total and every rule is a fold over that order, **merging in
either input order produces byte-identical snapshots**.

### 5.5 Compaction (bounded growth)

When a category's event files exceed a threshold (default: events older than
`SCRAPER_HISTORY_RETAIN_DAYS`, default 90, **and** already folded), the prefix is
replaced by one checkpoint event per band:

```jsonc
{ "event_id": "...", "kind": "checkpoint",
  "run_id": "0000-checkpoint-0007",             // sorts before every real run-id
  "observed_at": "<observed_at of the last folded event for this band>",
  "attempt": 0, "band_key": "...",
  "carry": { "runs", "peak", "found", "capped", "empty_streak",
             "first_seen", "failures", "last_failure_at" } }
```

The fold seeds its accumulator from a checkpoint instead of zero. The `0000-` prefix
guarantees a checkpoint sorts before any real run at the same timestamp, so
compaction cannot change the result. Compaction is itself deterministic: given the
same input events and threshold, it emits the same checkpoint.

### 5.6 Single writer

One writer per `(league, category)`, enforced by the §9 lock. Cross-machine
contribution is by **export/import of event files**, never by concurrent writes to a
shared path — `history merge` ingests another machine's `events/*.jsonl` and refolds.
This keeps the whole design safe on a network share without any distributed locking.

### 5.7 Rebuilding the combined view

`history rebuild --all` folds every category's events into a single combined
snapshot. Because the fold is a pure function of the deduped, totally-ordered event
union, the combined view is reproducible from category data alone, with no
privileged global file. This is requirement 6 and the last verification bullet.

---

## 6. Shared API / module boundaries

New package `poe2trade/utils/scraper/state/` — pure, no network, no `display`
dependency, fully unit-testable.

| Module | Responsibility | Replaces |
|---|---|---|
| `identity.py` | league slug, category canonicalisation + alias resolution + **strict validation**, band key v2, `legacy_key`, output-folder resolution | `core/utils.resolve_categories`, `main._task_key`, `plan_scrape_splits._task_key`, `processor` folder logic, `post_scrape.CATEGORY_FOLDERS` |
| `layout.py` | every path under `.state/` | scattered `os.path.join` in `config.py` |
| `locks.py` | `CategoryLock` — acquire/heartbeat/release/inspect/break | nothing (new) |
| `journal.py` | atomic replace, JSONL append with torn-line tolerance, sha256 | `_save_progress`, `ScrapeHistory.save`, `_write_json`, `rates._write_cache` |
| `progress_store.py` | per-category progress: journal + snapshot + replay, `split_pending` | `main._load_progress`, `_save_progress`, `_split_pending` |
| `history_store.py` | **sole** owner of history schema: `append_event`, `fold`, `rebuild`, `merge`, `compact`, `migrate_v1` | `ScrapeHistory` internals, `audit_dead_bases` inline load, `plan_scrape_splits` inline load, `seed_history` writes |
| `run_state.py` | lifecycle transitions, `state.json`, `run.json` | nothing (new) |
| `completion.py` | build + validate `completion.json`, build `output-manifest.json` | nothing (new) |

**`ScrapeHistory` survives as a read-only view** over a folded snapshot, keeping
`get`, `predict_found`, `should_skip_empty` byte-identical. That is what makes the
planner-equivalence test in §11 meaningful: the prediction logic does not change,
only where its records come from.

Consumers to move behind the boundary, in dependency order:
`seed_history.py` → `audit_dead_bases.py` → `plan_scrape_splits.py` →
`core/planner.py` → `main.py` → `gui.py` → `homeserver/orchestrator.py`.
`audit_divine_tail.py` does not touch history (verified: it only imports
`OUTPUT_DIR`); it adopts `layout.py` for path consistency only.

---

## 7. CLI and operator workflow

`main.py` gains subcommands. **The bare positional form
`python main.py <category> [--ranges …] [--rarity …]` keeps working** and is routed
to `run`, so `run-scrape.sh`, the Docker entrypoints, Windows Task Scheduler, and
`orchestrator.py`'s `scrape_cmd` (`orchestrator.py:109`) need no change on day one.

| Requirement | Command |
|---|---|
| Run the next category | `main.py next [--config homeserver/schedule.json]` |
| Run a named category | `main.py run <category>` |
| Resume an interrupted category | `main.py resume <category>` (or `run --resume`) |
| Retry only failures | `main.py run <category> --retry-failures` |
| Explicit fresh, one category | `main.py run <category> --fresh` (scoped; refuses without a category) |
| Show category status | `main.py status [<category>] [--json]` |
| Validate a completed category | `main.py validate <category>` |
| Merge / import history | `main.py history merge <path…> [--source <name>]` |
| Rebuild snapshots | `main.py history rebuild [<category>\|--all]` |
| Mark override | `main.py override <category> --reason "…" [--operator "…"]` |
| Prevent two workers | automatic — `run` acquires `locks/<category>.lock` |
| Recover a stale lock | `main.py locks status\|release <category> [--break-lock]` |
| Migrate v1 state | `main.py migrate [--from <history.json>…] [--dry-run]` |
| Sequential multi-category | `main.py run-many <category…>\|all\|modeled\|split:half_1` |

### Elastic whole-category worker pool **[D]**

Production workers do not own static splits. Every worker is identical and repeatedly
requests `next`; the scheduler returns one entire due category and the worker holds
that category's lock through scrape, validation, and completion-artifact creation.
When it finishes, it requests `next` again. A worker never subdivides a category and
two workers never write one category concurrently.

The pool may contain one to four workers without changing paths, state, history, or
the schedule. Scaling is an operational action: add or remove worker processes with
unique ids and distinct VPN regions. Graceful scale-down lets the current category
finish and takes no new claim; forced termination leaves an interrupted generation
that any worker may resume after safe lock recovery. `split:*` remains a diagnostic
and manual compatibility facility, not the production scheduling mechanism.

`next` uses dynamic longest-processing-time-first list scheduling:

1. Build the set of due, unlocked categories.
2. Urgency dominates: a materially more overdue category cannot be starved by a
   larger but newly-due category.
3. Within the same urgency tier, claim the category with the largest estimated cost.
4. When a worker finishes, it repeats the selection against the remaining live set.

The initial estimate may use `plan_scrape_splits.py` history weights. Each completion
then records wall time, planned and completed requests, retries, failures, bands, and
worker id. The scheduler uses a rolling robust estimate (median or bounded EMA) of
recent successful duration, adjusted by current pending-band count. Wall time and
request count are authoritative; listing count is not, because empty bands, capped
searches, pacing, and retries dominate cost. Deterministic tie-breaking is
`(urgency tier, estimated cost descending, priority, category name)`.

With four idle workers the four largest due categories are claimed first; with two,
the two largest are. This is the same queue and algorithm at every pool size, so no
split regeneration or worker-to-category assignment is required.

Enforcement of requirement 1: **`run` accepts exactly one category and rejects
anything that expands to more than one** — `main.py run accessory` errors with
"'accessory' is a parent covering amulets, belts, rings; use `run-many accessory` or
name one". `run-many` iterates, and each iteration takes its own lock, run-id,
progress, log, and completion artifact, so only one category is ever in flight.

Enforcement against S4: `identity.canonical_category()` raises on an unknown name
instead of passing it through, and `run` exits **4** (config error) before any
network call.

Exit codes — non-zero whenever the artifact is not clean, so a code check alone can
never over-report success:

| Code | Meaning |
|---|---|
| 0 | `complete` or `complete_with_override` |
| 2 | `incomplete` — unresolved gaps |
| 3 | `interrupted` |
| 4 | `failed` / config error / unknown category |
| 5 | lock held by another worker |

### Completion contract (`completion.json`)

```jsonc
{ "schema_version": 1,
  "category": "rings", "league": "Runes of Aldur", "run_id": "20260729T101500Z-rings-a1b2c3",
  "state": "complete|incomplete|complete_with_override|failed",
  "handoff_ready": true,
  "exit_reason": "normal|interrupted|softban_cap|config_error|fetch_failure",
  "started_at": "...", "completed_at": "...", "duration_seconds": 4821.3,
  "counts": { "planned": 4210, "searched": 3980, "completed": 4188,
              "skipped_empty": 208, "failed": 22, "pending": 0,
              "items_saved": 51203 },
  "outputs": { "manifest": "output-manifest.json", "manifest_sha256": "...",
               "files": 23, "bytes": 88123456 },
  "provenance": { "code_revision": {"git_sha": "cae64b25", "dirty": true},
                  "config_sha256": "...", "season_file_sha256": "...",
                  "types_file_sha256": "...", "rate_snapshot": "8c1d0f2a",
                  "policy_version": 3, "scrape_schema_version": 2,
                  "range_set": "market_adjusted", "rarity": "rare",
                  "source": "homeserver-1" },
  "history": { "events_file": "history/events/20260729T101500Z-rings-a1b2c3.jsonl",
               "event_count": 4188, "first_seq": 1, "last_seq": 4188,
               "snapshot_revision": "sha256:…" },
  "validation": { "passed": true, "checks": [
      {"name": "no_pending_bands", "passed": true},
      {"name": "no_failed_bands", "passed": true},
      {"name": "progress_history_agree", "passed": true, "detail": "4188/4188"},
      {"name": "output_files_hashed", "passed": true},
      {"name": "manifest_matches_disk", "passed": true},
      {"name": "journal_intact", "passed": true} ] },
  "gaps": [ {"band_key": "…", "base_type": "Desert Buckler", "currency": "exalted",
             "min_price": 50, "max_price": 59, "attempts": 3,
             "last_failure": {"kind": "softban_cap", "status": 403, "at": "…"}} ],
  "override": null }
```

`override`, when set: `{ "operator": "dylan", "reason": "shipping with known buckler
gaps", "at": "…", "gap_count": 22, "gap_digest": "sha256:…" }`. The `gap_digest`
pins the override to the *exact* gap set: if new gaps appear later, the override no
longer covers them and validation fails again. That is what makes an override
"remain visible" rather than becoming a permanent blanket.

`output-manifest.json`: `[{path, sha256, bytes, records, mtime, first_written_by_run}]`
for every file the run wrote, plus a `roll_up` with totals.

---

## 8. Migration strategy

Non-destructive and reversible. **Nothing is deleted; v1 files are frozen, not removed.**

**Step 1 — history.** `main.py migrate` reads each v1 `.scrape_history.json` and emits
**one checkpoint event per record** (§5.5), carrying `runs`, `peak`, `empty_streak`,
`found`, `capped` verbatim and `observed_at = record["updated_at"]`. Using a
checkpoint rather than a plain event is the whole trick: it preserves counters
*exactly* instead of recomputing them as `runs = 1`, which is the loss mode already
observed in `output/.scrape_history.json` (§1.3). Missing `peak` (4,591 records)
defaults to `found`, matching `plan_scrape_splits._history_weight` (`:90-99`);
the count of such repairs is reported.

Category assignment: v1 keys lack a category (§1.4). Derive it from
`base_type → slot` using the active types file. Unresolvable bases go to
`categories/_unassigned/`, are **still read by the planner**, and are reported by
count and by name. No record is ever dropped.

`--from` accepts multiple files, so all four live histories merge in one
deterministic pass — replacing the hand-rolled merge that produced
`.scrape_history.before_deleted_stats_merge.json` and `correct_output/`:

| Source | History records | Progress completed / failed |
|---|---|---|
| `correct_output/` (merged, authoritative, ~11 GB) | 73,931 | 46,133 / **55** |
| `output/` (machine 1) | 22,542 | 22,542 / 22 |
| `output_split1/` (machine 2) | 72,510 | 23,591 / 33 |
| `deleted stats/` (rescued) | (10.8 MB, unfolded) | — |

**[C]** `correct_output/` is exactly the union of the two machines
(22,542 + 23,591 = 46,133 completed; 22 + 33 = 55 failed) and is the shipped scrape
with the 55 known gaps. It is the migration's primary input; the other three are
merged in for the history depth they carry (`output_split1` alone has `runs` up to 4
where `output` has been flattened to 1). Because the fold is order-independent
(§5.3), merging all four cannot double-count.

**Step 2 — progress.** Split the shared `.scrape_progress.json` by derived category.
`completed` entries carry over as-is. **`failed` entries become pending** (correcting
S2) *and* are written as `failed` events so the 55 known gaps appear in the first new
`completion.json` rather than vanishing. This is the migration's single intentional
behavior change and it is the point of the exercise.

**Step 3 — rates + audit data.** `.rates_cache.json` copies to
`shared/rates-cache.json`; `core/rates.get_rates` reads the new path and falls back to
the old one for one release. `audit_divine_tail`'s progress files move under
`layout.py` paths with the same fallback. `data/scrape_splits.json` is regenerated by
`plan_scrape_splits` against the new store; the old file stays readable.

**Step 4 — output.** Output files are **not moved or renamed** in this phase. Only the
manifest (hashes + counts) is added. The `Ring/` vs `rings/` split (§1.7) is recorded
as a finding and left to the decision in §14 Q1, because resolving it changes what
`post_scrape.py` and training read.

**Compatibility readers.** `ScrapeHistory(path)` continues to accept a v1 file for one
release. `SCRAPER_STATE_BACKEND=v1|v2` selects the code path; default flips to `v2`
only at Phase 6.

**No rescrape is required at any point.**

---

## 9. Failure, restart, locking, recovery

### Locking

`locks/<category>.lock` created with `O_CREAT|O_EXCL` (atomic on NTFS and POSIX),
containing `{pid, host, run_id, started_at, heartbeat_at, state_dir}`. The holder
refreshes `heartbeat_at` every 30 s from a daemon thread.

Staleness: heartbeat older than 150 s (5×).
- Stale **and** `host == this host` **and** the PID is not alive → break automatically,
  log loudly, mark the previous run `interrupted`.
- Stale and any other case (different host, PID still alive) → **refuse**, exit 5,
  and instruct `locks release <category> --break-lock`. Never guess about another
  machine's liveness.

Acquisition happens before any network call and before any state write.

### Restart / resume

Resume = load `progress.snapshot.json`, replay the journal tail, recompute pending.
A band recorded `completed` is never re-searched; a band recorded `failed` **is**
pending again (with `attempts` incremented), unless `--no-retry-failures` is passed.

`SCRAPER_MAX_BAND_ATTEMPTS` (default 3) caps retries within a run. A band at the cap
stops consuming requests but stays in `gaps` — it is a *known unresolved gap*, not a
completion.

### Shutdown

Fixes for S6, all inside `main.py`'s existing structure:

1. Install a `SIGINT`/`SIGTERM` handler that **sets `stop_event` first**, so soft-ban
   and pacing waits (which already honour it via `stop_event.wait`,
   `fetcher.py:202-207`, `:224-231`, `:301`) unwind promptly.
2. Second signal → escalate: flush the journal, write a `completion.json` with
   `exit_reason: "interrupted"`, release the lock, exit 3. Never leave the lock held.
3. Wrap the drain in `try/finally` so `writer.close()`/`join()` and the final
   `history` flush always run.
4. Reset the module globals in §1.6 at the start of every run (`stop_event.clear()`,
   counters to 0, limiters re-created) so `run-many` and the GUI behave identically
   to a fresh process.

### Corrupt / partial files

| Artifact | Behavior |
|---|---|
| `progress.jsonl` torn last line | drop the line, warn, continue (output dedupe covers it) |
| `progress.snapshot.json` unparseable | rebuild from journals; if impossible, refuse to run and exit 4 — **never** silently start from empty |
| `events/*.jsonl` torn last line | drop the line, warn; the band re-observes next run |
| `snapshot.json` unparseable or `snapshot.meta` mismatched | rebuild from events automatically |
| `state.json` unparseable | derive state from artifacts on disk (completion present? lock held?) and rewrite |
| `.tmp` leftovers | ignored on read, cleaned on next atomic write |

The rule throughout: **a derived file may be rebuilt silently; a source-of-truth file
that cannot be read is a hard failure.** Today `ScrapeHistory.__init__`
(`planner.py:39-40`) swallows a corrupt history into `{}` — silently discarding 72,510
records and re-planning the world. That behavior is replaced by the table above.

---

## 10. Phased implementation order

| Phase | Content | Depends on | Ships behind |
|---|---|---|---|
| **0** | Characterisation tests pinning today's planner/writer/skip behavior. No production change. | — | — |
| **1** | `state/`: `identity`, `layout`, `journal`, `locks`. Pure + unit-tested, imported by nothing. | 0 | — |
| **2** | `history_store` (append/fold/rebuild/merge/compact/migrate_v1) + `migrate` CLI. Repoint `seed_history`, `audit_dead_bases`, `plan_scrape_splits` to read through it. Planner still on v1. | 1 | `SCRAPER_STATE_BACKEND` |
| **3** | `progress_store`; per-category progress; **scope `--fresh`**; **fix `_split_pending` failed semantics**; acquire the category lock; strict category validation. **Precondition: fix S12 first.** | 1, 2 | `SCRAPER_STATE_BACKEND` |
| **4** | `run_state` + `run.json` + per-run log (uses the user's `configure_log_file`) + `output-manifest.json` + `completion.json` + exit codes + signal handling + global-state reset. | 3 | flag |
| **5** | CLI restructure (`run`/`next`/`resume`/`status`/`validate`/`override`/`history`/`locks`/`run-many`); recurring refresh generations; atomic whole-category claims; LPT/urgency scheduling; orchestrator reads `completion.json`, stops stamping failures; **remove `--fresh` from `schedule.example.json`**; docs. | 4 | flag |
| **6** | Planner reads the v2 snapshot; equivalence test vs. v1; default `SCRAPER_STATE_BACKEND=v2`. | 2, 3 | flip default |
| **7** | Retire v1 read paths and the compatibility shims; compaction enabled; final docs. | 6 | — |

Phases 1–4 are individually mergeable and individually inert until the flag flips,
so the home server can keep scraping throughout.

---

## 11. Verification strategy and acceptance criteria

All tests use `pytest`, live under `tests/`, and follow the existing convention
(`tests/test_scraper_broad_first.py` builds tasks and drives `CompletionWriter`
directly — the new tests extend that style rather than inventing one).

Test env: `.\.venv\Scripts\python.exe -m pytest tests/ -k scraper`. Python 3.12.10 /
pytest 9.1.1. If a restricted sandbox cannot execute the venv (its base interpreter
lives under `%LOCALAPPDATA%\Python\pythoncore-3.12-64\`), **request elevated
execution — do not recreate the venv.**

| # | Required proof | Test | Acceptance criterion |
|---|---|---|---|
| 1 | Only one category processed at a time | `test_scraper_category_isolation.py::test_run_rejects_multi_category_expansion` | `run accessory` exits 4, no lock taken, no network call |
| 2 | Two workers cannot take the same category | `…::test_second_acquire_fails_while_lock_live` | second `CategoryLock` raises/exits 5; lock file unchanged |
| 3 | Categories do not share/clear progress | `…::test_progress_files_are_disjoint_per_category` | writing `rings` leaves `amulets` snapshot byte-identical |
| 4 | `--fresh` is scoped | `…::test_fresh_clears_only_requested_category` | `amulets` completed set unchanged; `rings` emptied |
| 5 | Interrupt resumes without loss | `test_scraper_resume.py::test_resume_after_kill_preserves_completed` | kill after N bands → resume plans exactly `planned − N`; no completed band re-searched |
| 6 | Failures stay pending | `…::test_failed_band_is_pending_on_next_run` | failed band appears in pending with `attempts == 1` |
| 7 | Unresolved failures block completion | `test_scraper_completion_contract.py::test_gaps_force_incomplete` | `state == "incomplete"`, exit 2, `gaps` length 22 |
| 8 | Override stays visible | `…::test_override_recorded_with_digest` | `override.gap_digest` present; adding a new gap re-fails validation |
| 9 | Outputs inventoried + hashed | `…::test_manifest_hashes_match_disk` | every file re-hashed equals manifest; tamper → validation fails |
| 10 | History survives progress reset | `test_scraper_history_store.py::test_fresh_preserves_events` | event count and folded `runs` unchanged after `--fresh` |
| 11 | Merge is order-independent | `…::test_merge_is_commutative` | fold(A∪B) == fold(B∪A), byte-identical snapshots, ≥3 permutations |
| 12 | Duplicates idempotent | `…::test_reimport_is_noop` | importing the same file twice leaves the snapshot unchanged |
| 13 | Empty streaks chronological | `…::test_empty_streak_uses_total_order` | interleaved out-of-order import yields the same streak as in-order |
| 14 | Peaks + capped preserved | `…::test_peak_and_capped_survive_merge_and_compaction` | peak == max over all events; capped from the last observation |
| 15 | Run counts correct | `…::test_runs_excludes_failed_and_skipped` | `runs` counts only `observed\|empty\|capped` |
| 16 | v1 migrates without loss | `test_scraper_history_migration.py::test_v1_records_roundtrip` | for all 22,542 + 72,510 fixture records, folded fields equal v1 fields exactly |
| 17 | Missing `peak` repaired, not dropped | `…::test_peakless_records_default_to_found` | 4,591-record fixture migrates with 0 losses |
| 18 | Corrupt state fails safely | `test_scraper_corrupt_state.py` (5 cases) | derived → rebuilt silently; source-of-truth → exit 4, never empty-start |
| 19 | Aliases resolve consistently | `test_scraper_identity.py::test_alias_table` | `Rings`/`rings`/`body armour`/`body_armour` agree; `ringz` raises |
| 20 | Sequential runs preserve prior state | `test_scraper_sequential_runs.py` | after `run-many a b c`, all three completions valid, all outputs and events intact |
| 21 | Completed category starts a new refresh generation | `test_scraper_recurring_generations.py` | due completed category gets a new run id and empty progress; history and prior run artifacts are byte-identical |
| 22 | Interrupted category resumes its generation | `test_scraper_recurring_generations.py` | `next` selects the interrupted run before creating a new one and does not repeat completed bands |
| 23 | Elastic workers claim whole categories once | `test_scraper_worker_pool.py` | 2, 3, and 4 concurrent claimers receive distinct category locks; scaling changes no state paths |
| 24 | Largest due work is scheduled first | `test_scraper_worker_pool.py` | for equal urgency, claims follow descending estimated cost with deterministic ties |
| 25 | Overdue work cannot starve | `test_scraper_worker_pool.py` | an older urgency tier is selected ahead of a larger newly-due category |
| 26 | Graceful and forced scale-down recover | `test_scraper_worker_pool.py` | graceful worker takes no second claim; killed worker's interrupted generation is resumable by a peer |
| 27 | Planner equivalence | `test_scraper_planner_equivalence.py` | for the live 72,510-record history, `predict_found` / `should_skip_empty` / `build_search_groups` outputs are identical v1 vs v2 |
| 28 | Combined view rebuildable | `…::test_global_view_from_categories_only` | `history rebuild --all` from category events equals the union snapshot |
| 29 | No release/updater/training change | `test_scraper_scope_guard.py` | `git diff --name-only <merge-base>` touches nothing under `poe2trade/db/`, `poe2trade/app/`, `tools/`; `test_release_contract.py`, `test_db_artifacts.py`, `test_pipeline_e2e.py` pass unchanged |

Additional regression guard: every existing `tests/test_scraper_*.py` must pass
unmodified through Phase 6. If one needs editing, that is a signal the change is not
behavior-preserving and needs an explicit decision.

---

## 12. Rollback strategy

1. **Flag flip.** `SCRAPER_STATE_BACKEND=v1` restores every v1 code path. Phases 1–5
   are inert with the flag off, so rollback during them is a no-op.
2. **v1 files are frozen, never deleted.** Rolling back before Phase 6 loses nothing.
3. **After Phase 6**, rolling back loses observations made under v2. Mitigation:
   `main.py history export --format v1 --out <path>` folds the v2 snapshot into a v1
   `{"version":1,"records":{…}}` file using `legacy_key()`. Run it before rolling back;
   the result drops in as `.scrape_history.json`.
4. **`.state/` is disposable.** Deleting it costs the audit trail, not the data:
   output JSON and (pre-Phase-7) the v1 files are untouched, and history can be
   re-seeded via `seed_history.py`.
5. **Orchestrator rollback** is a config revert — the pre-change `schedule.json` and
   the bare `main.py <category>` form keep working throughout.
6. **Point of no return:** Phase 7 (removing compatibility readers). Do not enter it
   until the gate in §15 has held for at least two full scrape cycles.

---

## 13. Explicitly deferred training / release work

Not in this plan, documented only as the boundary:

- The consumer contract is: read `completion.json`; proceed only when
  `handoff_ready == true`; use `outputs.manifest` for the file list. Nothing in this
  phase makes any consumer do that.
- `homeserver/post_scrape.py` is **unchanged**. Its stale `CATEGORY_FOLDERS` map
  (§1.7) is documented, not fixed.
- The `Ring/` vs `rings/` output-folder split is documented, not resolved (§14 Q1).
- `poe2trade/db` parse/matrix/train_super/score_super, artifact promotion, the
  updater, `write_update_manifest.py`, and publishing: untouched.
- Whether training should hard-refuse a `complete_with_override` category: deferred.

---

## 14. Open questions requiring a product decision

**Q1 — Output folder naming. RESOLVED at `cfa2978a`; now a blocker, see S12.**
Upstream decided it: `poe2trade/db/categories.py` holds `RAW_CATEGORY_FOLDERS`, the
exact raw folder names the scraper emits, and translates them to model names in one
place. Six pipeline stages consume it (`parse_cat`, `matrix_cat`, `score_super_cat`,
`train_super_cat`, `train_unsuper_cat`, `__main__`). The scraper therefore keeps
emitting raw slot names with the explicit `waystones`/`tablets` overrides, exactly as
`origin/main`'s `OutputSaver.save()` does, and **must not** normalise them.

This branch's `OutputSaver.folder_for()` does normalise them, which breaks the
contract — see S12. The plan's original recommendation (option (a), canonical
capitalised names from `types_data["dirs"]`) is **withdrawn**: it predates
`db/categories.py` and would require editing a table that six stages share.

Phase 4's output manifest therefore inventories raw folder names and resolves model
names through `db.categories`, never through `types_data["dirs"]`.

**Q2 — Auto-complete threshold.** Should a category with ≥99.5% coverage
auto-promote to `complete`, or must every gap be explicitly overridden? The 55-band
incident was 55 / 46,133 ≈ 0.12%. Auto-promotion is convenient and is exactly how S2
happens by accident. **Recommendation: always require an explicit override**, with
`override --auto-if-below <pct>` available for scripted acceptance so the decision is
still recorded.

**Q3 — Event retention.** 90 days before compaction is the proposed default. Longer
retention means a deeper audit trail; the live histories suggest ~4 events per band
per week, so a 22 k-band category generates roughly 90 k events/quarter (~30 MB).

**Q4 — Are `split:*` splits still needed? [D]** Not for production. With
per-category locking and atomic `next`, any number of workers can safely draw from the
same category list. Keep `split:*` as a diagnostic/manual compatibility facility and
keep `plan_scrape_splits.py` as the cold-start cost estimator until measured run
durations supersede its history weights.

**Q5 — Cross-machine history exchange.** Manual `history merge` from a shared folder,
or a scheduled pull? This determines whether `source` needs a registered-machine
table or stays a free-text label.

**Q6 — League rollover.** Archive `.state/<old-league>/` and start clean, or carry
band-density priors forward as a seed? Carrying forward speeds the first week; band
edges are league-stable (`rates._grid`, `rates.py:110-136`), so it is technically viable.

---

## 15. Gate: "scrape architecture ready"

No training or release restructuring begins until **every** item below passes.

**Correctness**
- [ ] `run` accepts exactly one category; multi-category input is rejected before any network call.
- [ ] An unknown category exits 4; it can no longer exit 0.
- [ ] `--fresh <category>` provably leaves every other category's progress byte-identical.
- [ ] A failed band is pending on the next run without `SCRAPER_RETRY_FAILED`.
- [ ] A category with ≥1 unresolved gap cannot reach `complete`; exit code is 2.
- [ ] Process exit code and `completion.json.state` agree in all 5 code paths.
- [ ] S12 fixed: scraper output folders match `db/categories.py::RAW_CATEGORY_FOLDERS`, proven by an end-to-end scraper-folder -> `parse_cat` test.
- [ ] `layout.py` resolves `WORKER_ID` and per-category paths in one place (§3.0); no other module joins `.state` by hand.

**Durability**
- [ ] Kill -9 mid-run → resume loses no completed band and no folded history event.
- [ ] Double Ctrl+C → lock released, `completion.json` written with `exit_reason: "interrupted"`, exit 3.
- [ ] Every corrupt-state case in §9 behaves per the table; no path silently starts from empty.

**History**
- [ ] Merge determinism proven over ≥3 input permutations, byte-identical snapshots.
- [ ] Duplicate ingestion is a provable no-op.
- [ ] All four live v1 histories (73,931 + 22,542 + 72,510 + `deleted stats/`) migrate with **zero** field loss; `runs`, `peak`, `empty_streak` preserved exactly.
- [ ] The 55 known gaps in `correct_output/` appear as `gaps` in the first new `completion.json` rather than as completions.
- [ ] `history rebuild --all` reproduces the combined view from category data alone.
- [ ] Planner outputs are identical v1 vs v2 across the full live history.

**Isolation & concurrency**
- [ ] Two `run` invocations on one category: second exits 5, first unaffected.
- [ ] A stale lock from a dead local PID is auto-recovered; a foreign-host lock is not.
- [ ] `run-many a b c` leaves three valid completions and no cross-contamination.
- [ ] A completed due category starts a new progress generation without changing its
      history or prior run artifacts; an interrupted category resumes its existing
      generation instead.
- [ ] The same queue supports 2, 3, and 4 workers with no duplicate category claims,
      path changes, split regeneration, or history copying.
- [ ] Equal-urgency categories are claimed largest-estimated-cost first, overdue work
      cannot starve, and scheduling ties are deterministic.

**Contract**
- [ ] `completion.json` carries every field in §7 and validates against its schema.
- [ ] Output manifest hashes re-verify against disk; tampering fails validation.
- [ ] An override is recorded with operator, reason, timestamp, and `gap_digest`, and stops covering a changed gap set.

**Scope**
- [ ] `git diff --name-only` against the merge base touches nothing under `poe2trade/db/`, `poe2trade/app/`, or `tools/`.
- [ ] `test_release_contract.py`, `test_db_artifacts.py`, `test_pipeline_e2e.py` pass unchanged.
- [ ] Every pre-existing `tests/test_scraper_*.py` passes unmodified.

**Operations**
- [ ] `--fresh` removed from `schedule.example.json`.
- [ ] `orchestrator.py` reads `completion.json` and no longer stamps `last_run` on failure; `homeserver/README.md:47-48` becomes true.
- [ ] `SCRAPER_OPERATIONS.md` and `README.md` document the new commands and the state directory.
- [ ] One full home-server cycle completes with every category reaching `complete` or a recorded `complete_with_override`.
- [ ] A second full home-server cycle creates new run ids and performs real searches
      without `--fresh`, while preserving first-cycle history and completion artifacts.
- [ ] Scaling the live pool 2 -> 4 -> 3 workers completes cleanly; graceful workers
      drain, and an interrupted claim is resumed by another worker.

---

## 16. Deployment topology: containers, shared storage, and remote siting

Added after the rate-limiter investigation surfaced facts that change what concurrency
is *worth*, not just what it is *safe*. Sections 1-15 design a layout that is safe for
many writers; this section decides how many writers there should actually be, and
where their bytes live.

### 16.1 Concurrency is bounded by public IP, not by locking **[C]**

`docker-compose.yml:50,78` — both `poe_scraper` and `poe_scraper_gui` declare
`network_mode: "service:expressvpn"`. They join the VPN container's network namespace,
so **every scraper container behind one `expressvpn` service shares one public IP.**

The trade API's quota is per-IP. The live policy observed in `output/.scrape.log` is:

```
search[Ip=5:10, 15:60, 30:300, 600:21600]
fetch [Ip=12:4, 16:12, 50:300, 1000:21600]
```

The binding term is **1000 fetches per 6 hours**. Two containers on one IP do not get
2000; they split 1000 and reach the wall twice as fast. The section 9 per-category lock
makes that concurrency *correct*, and it remains worth having for crash recovery and
operator error, but it buys **zero throughput** on a single IP.

Consequences for the plan:

- **Q4 (`split:*` splits) is answered by physics, not preference.** Splits are only
  useful when each worker has a distinct public IP. Within one machine and one VPN
  container the correct worker count is **one**.
- Horizontal scale means *one `expressvpn` service per scraper*, each pinned to a
  different `EXPRESSVPN_REGIONS` entry — or genuinely separate machines. Anything else
  is a rewrite of the same budget.
- A verified IP change resets the server-side quota, and the limiter now detects that
  from `X-Rate-Limit-*-State` alone (`core/limiter.py::_reconcile_window`). Measured
  A/B on the real policy: 166.7 fetch/h on a stable IP versus 589.9 fetch/h when the
  exit IP rotates every 82 minutes, 0 rate-limit violations in both. **Rotation cadence
  is a bigger throughput lever than worker count**, and it needs none of the
  concurrency machinery in sections 5-9.

### 16.2 Output layout is invariant to the invoked category set **[C]**

The requirement: the tree must look the same whether a run was invoked as `modeled`,
`rings`, or `all`. Section 3.2 already satisfies this, because every path is a function
of data (`<league-slug>`, `<category>`, `<run-id>`) and never of the command line.

That makes the sharding axis **category, not "split"**. A split is a scheduling concept
— which categories a machine happened to be handed — and must not appear in any path.
Concretely:

- **Yes, each category owns its own history**, at
  `.state/<league>/categories/<category>/history/` (section 3.2). This is not a
  workaround for write contention; it is the natural grain, because a band key
  (section 3.3, `v2|<league>|<category>|<rarity>|<base>|<currency>|<min>|<max>`)
  belongs to exactly one category. No two categories can ever contend for one record.
- The combined view is derived, not stored: `history rebuild --all` (section 5.7) folds
  every category's events into one snapshot. There is no privileged global history
  file, so there is nothing to merge by hand and nothing that goes stale.
- **Item output stays in one shared root** — `<OUTPUT_DIR>/<Slot>/<BaseType>.json`
  (subject to Q1). Runs with disjoint categories write disjoint files, so a shared root
  is merged *by construction*. That is the "seamless merge" property; it does not
  require, and is not improved by, per-split output folders.

> **Supersedes the interim `run-scrape.sh` behaviour.** The launcher currently derives
> the host output directory from the category argument (`<caller>/<categories>`), which
> puts a scheduling concept into a path. Under this plan the output root is fixed per
> league and the category appears only under `.state/`. See 16.5.

### 16.3 Host bind mount, and why the mount must be uniform **[C]**

`docker-compose.yml` now binds `${SCRAPER_HOST_OUTPUT_DIR}` (a **required** variable —
compose refuses to start rather than defaulting) into three places:
`poe_scraper:/app/output`, `poe_scraper_gui:/app/output`, and `expressvpn:/vpnshare`.

The `expressvpn` mount is not incidental: `VPN_FLAG_FILE` defaults to
`<OUTPUT_DIR>/.rotate_vpn` and `vpn-rotator.sh` watches `/vpnshare/.rotate_vpn`. If the
two mounts ever resolve to different host directories the rotation handshake silently
stops working — the scraper writes a flag nobody reads. **Any change to the output
mount must change all three together.**

Requiring the variable also removes a live hazard: a bare `docker compose run` used to
fall back to `./output`, which is the real on-disk scrape.

### 16.4 Remote storage (Drive, PythonAnywhere, network shares) — sync, never mount **[I]**

Section 5.6 already states the *logical* claim that cross-machine contribution is by
export/import of event files and never by concurrent writes, "safe on a network share
without any distributed locking". This section constrains the *physical* siting, which
is a different question:

- **Do not site `<OUTPUT_DIR>` or `.state/` on a FUSE / network mount during a run.**
  Every durable write in the design is write-temp-then-`os.replace` (`main.py:202-207`,
  `core/planner.py:102-105`, `core/processor.py:204-207`). `os.replace` is atomic on a
  local filesystem; that guarantee does not hold on Google Drive for Desktop, rclone
  mounts, WebDAV, or SMB. The failure mode is a truncated `progress.snapshot.json`, and
  section 8 and AGENTS.md both price a lost progress file in days.
- Throughput makes it moot anyway: today's `.scrape_progress.json` is 6.3 MB rewritten
  every 25 units or less (S10). Sustained multi-MB round trips would exceed the
  scrape's own data rate. Section 3.6's journal-plus-snapshot reduces this but does not
  remove it.
- PythonAnywhere exposes no mountable filesystem to an external host — only its API or
  SFTP, neither of which is a filesystem `os.replace` can be atomic on.

**Decision: scrape to a local disk, replicate afterwards.** Replication is a post-run
concern and belongs in `homeserver/post_scrape.py`, which already exists to drive
external CLIs as subprocesses and imports nothing from the app. An `rclone sync` of
`<OUTPUT_DIR>` after `completion.json` validates fits that boundary without the scraper
learning about remote storage at all.

Event files (section 5.1) are the right unit for cross-machine exchange because they
are append-only and order-independent: publishing `events/*.jsonl` to a shared location
is safe even when the fold is not.

### 16.5 Interim position, pending section 10 implementation

Sections 1-15 are unimplemented. Until they are, the shipped launcher must not paint us
into a corner:

1. Keep `SCRAPER_HOST_OUTPUT_DIR` **required** in compose (16.3). Independent of this
   plan and already a correctness fix.
2. Treat the category-derived output directory as **temporary scaffolding**. It is safe
   today only because one container runs at a time; it conflicts with 16.2 and is
   removed when `.state/` lands.
3. **Do not add a second concurrent scraper container behind the existing `expressvpn`
   service** (16.1). It cannot increase throughput and it will interleave
   read-modify-write cycles on the unprotected state files (S7).
4. Prefer tuning rotation cadence over adding workers.

### 16.6 New open questions

**Q7 — One VPN container per scraper, or one scraper? [D]** The production worker pool
uses one Compose project and one VPN container per active scraper, with a distinct
explicit region for each. That gives independent network namespaces and, when the
provider assigns distinct exit addresses, independent API quotas. The supported
operator target is one to four workers, bounded by VPN device/session limits. The
launcher reports the connected location and public IP and refuses duplicate active
egress unless the operator explicitly overrides it. Aggressive rotation remains useful
inside each worker; it is complementary to pool size, not a substitute for safe state.

**Q8 — Where does the canonical merged tree live?** `correct_output/` is currently the
authoritative merged scrape (~11 GB, untracked and not gitignored, per AGENTS.md). Does
it become `<OUTPUT_DIR>` for a single always-on scraper, or stay a separate merge target
fed by `rclone` / `history merge`? This decides whether 16.4's replication is one-way or
bidirectional.

**Q9 — Does the GUI get its own output root?** `run-gui.sh` currently uses a fixed
`scrape-gui/`. A container's bind mount is fixed at start, so the GUI cannot choose its
own output root after launch; per-run siting would require `OUTPUT_DIR` to stop being a
module-level constant read once at import (`config.py:38`). Either the GUI shares the
one root (recommended, and consistent with 16.2) or that refactor is scoped in.

### 16.7 Elastic pool operations **[D]**

The operator manages capacity, not category assignment. A thin launcher owns the
repetitive Compose plumbing and exposes an interface equivalent to:

```text
workers up 2
workers scale 4
workers scale 3
workers status
workers down
```

Worker ids, Compose project names, noVNC ports, and configured VPN regions are stable
slots (`a` through `d`). They identify runtime resources only and must not appear in
category progress or history paths after Phase 7. `scale N` starts or drains slots to
reach `N`; it never edits category splits, copies history, clears progress, or changes
the output mount. Each worker loops over `main.py next`, processing exactly one whole
category per claim.

All workers bind the same fixed local league output root. Category locks serialize
writes at the category boundary, recurring generations distinguish refresh from
resume, and immutable completion artifacts make post-scrape handoff independent of
which worker performed the work. `status` reports worker/VPN health, current category,
lock heartbeat, run id, duration, and remaining due-category estimates.
