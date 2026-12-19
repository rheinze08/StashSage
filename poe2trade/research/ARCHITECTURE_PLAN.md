# Research dataset publication

The home server freezes an explicitly selected completed sweep under the existing
category locks. It verifies file hashes, league, category, dataset and completion
state, captures rates and run records, and produces a content-addressed bundle.
It never edits scrape files or uses a mutable newest-directory selection.

Raw JSON is restricted archival evidence. An allowlisted observations Parquet is
the research interface. Rebuilt parsed/model/overlay Parquets use the existing
parser and feature transformation, pinned to the category's rate snapshot. Row
lineage is separate from numeric features. Existing unversioned training folders
are not silently labelled as a particular sweep. Historical per-item collection
times remain unknown; future scrapes record collection time without account data.

Publication is prepare -> upload -> import -> publish. Uploads are resumable and
verified by SHA-256. PostgreSQL ingestion is transactional and idempotent by build
identity. Only a published catalog entry is visible through read-only research
views/API. A failed upload or import never advances the visible dataset. A local
outbox retries independently of scraping, so a cloud failure does not rescrape.

PostgreSQL stores observations, artifacts, rate snapshots, feature definitions and
feature values. Long modifier labels stay values in JSONB/a dictionary, not SQL
identifiers. Parquet remains the exact downloadable matrix representation.

The portal is a new, separate service under research_service; it does not copy or
modify the downstream pricing app. Object storage serves large downloads directly.
Authenticated researchers get curated artifacts; original raw data is restricted.
Individual read-only PostgreSQL users receive only published research views.

All generated bundles and outbox state are ignored under output/research. Source,
SQL migrations and documentation are tracked, never bulk data or credentials.
Release curation excludes this package and service. Application/model releases
continue through Update-Release.ps1.

Validation uses synthetic sweeps first: wrong run/league, live lock, tampering,
path traversal, filtering lineage, variant prices, upload retry, SQL rollback,
duplicate import, authentication and artifact authorization. A dedicated local
PostgreSQL container verifies actual migrations/COPY/permissions. Repository gates
run only while scraping is idle. Cloud activation requires configured account,
bucket, database and access policy; no default bucket or public visibility exists.
