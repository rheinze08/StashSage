# Scraper state operations

The category pipeline is enabled with `SCRAPER_STATE_BACKEND=v2`. State lives
under `output/.state/<worker-id?>/<league>/categories/<category>/`; listings
remain in the shared raw output folders.

```powershell
$env:SCRAPER_STATE_BACKEND = "v2"
python main.py run rings
python main.py run-many modeled
```

`--fresh` is accepted only by `run <category>` and clears only that category's
progress snapshot. It never removes history events. Failed bands remain pending.

```powershell
python main.py status --json
python main.py validate rings
python main.py locks status rings
python main.py override rings --operator dylan --reason "accepted for this cycle"
```

An override contains a digest of the exact gap set and stops validating when
that set changes. History is append-only and can be rebuilt or exchanged:

```powershell
python main.py history rebuild --all
python main.py history merge rings X:\exchange\rings-events --source server-2
python main.py history export --out history-v1.json
python main.py migrate --from output\.scrape_history.json --dry-run
```

Scrape to local disk and replicate completed files afterwards; do not use a
network/FUSE mount for live state. Never use `git clean -fdx`, delete progress
or history files, or run the legacy bare `--fresh` form against v1.

Exit codes are: 0 handoff-ready, 2 incomplete, 3 interrupted, 4 configuration
or runtime failure, and 5 category lock held.
