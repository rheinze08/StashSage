"""Persistent observations and serialized jobs for the desktop listing monitor."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import json
import logging
import math
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4

from poe2trade.app.mispricings import _rate
from poe2trade.app.stash_watch_results import COUNT_KEYS, SALE_EVENT, snapshot_rows
from poe2trade.pricing import conversion

PRICE_COLUMNS = {"model", "knn", "percent", "delta", "confidence"}
_EVENTS = "SELECT e.*,r.settings FROM events e JOIN watch_revisions r USING(watch_id,revision)"


@dataclass(frozen=True)
class WatchSpec:
    account: str
    league: str
    listing_type: str = "merchant"
    categories: tuple[str, ...] = ()
    interval_minutes: int = 30

    def __post_init__(self):
        for name in ("account", "league"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise ValueError(f"{name} is required (maximum 128 characters)")
            object.__setattr__(self, name, value.strip())
        if self.listing_type not in ("merchant", "all"):
            raise ValueError("listing_type must be merchant or all")
        if type(self.interval_minutes) is not int or not 1 <= self.interval_minutes <= 10080:
            raise ValueError("interval_minutes must be an integer from 1 to 10080")
        if not isinstance(self.categories, (tuple, list)) or any(
            not isinstance(c, str) or not c.strip() or len(c) > 128 for c in self.categories
        ) or len(self.categories) > 100:
            raise ValueError("categories must be a list of category names")
        object.__setattr__(self, "categories", tuple(sorted(set(c.strip() for c in self.categories))))

    @property
    def scope(self):
        return json.dumps([self.account.casefold(), self.league.casefold(),
                           self.listing_type, self.categories], separators=(",", ":"))


@dataclass(frozen=True)
class PollResult:
    listings: list[dict]
    complete: bool
    error: str | None = None


class PollCancelled(Exception):
    pass


class WatchConflict(ValueError):
    pass


class WatchStore:
    def __init__(self, path: Path, *, on_sale=None, on_arm=None):
        self.path = Path(path)
        self.on_sale = on_sale
        self.on_arm = on_arm
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS watches (
                    id TEXT PRIMARY KEY, scope TEXT UNIQUE NOT NULL, settings TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 0,
                    next_check REAL, last_check REAL, last_complete INTEGER, last_error TEXT
                );
                CREATE TABLE IF NOT EXISTS listings (
                    watch_id TEXT, listing_id TEXT, data TEXT NOT NULL, visible INTEGER NOT NULL,
                    last_seen_at REAL NOT NULL, PRIMARY KEY (watch_id, listing_id)
                );
                CREATE TABLE IF NOT EXISTS watch_revisions (
                    watch_id TEXT, revision INTEGER, settings TEXT NOT NULL,
                    PRIMARY KEY (watch_id, revision)
                );
                CREATE TABLE IF NOT EXISTS watch_sessions (
                    id INTEGER PRIMARY KEY, watch_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    started_at REAL NOT NULL, armed_at REAL, ended_at REAL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_session ON watch_sessions(watch_id)
                    WHERE ended_at IS NULL;
                CREATE TABLE IF NOT EXISTS observations (
                    id INTEGER PRIMARY KEY, watch_id TEXT, revision INTEGER,
                    observed_at REAL, data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, watch_id TEXT, revision INTEGER, type TEXT,
                    listing_id TEXT, observed_at REAL, last_seen_at REAL,
                    before_data TEXT, after_data TEXT
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, watch_id TEXT, status TEXT,
                    started_at REAL, finished_at REAL, error TEXT, count INTEGER
                );
                CREATE INDEX IF NOT EXISTS event_watch ON events(watch_id, id);
                CREATE INDEX IF NOT EXISTS observation_watch ON observations(watch_id, id);
                CREATE INDEX IF NOT EXISTS run_watch ON runs(watch_id, started_at);
                CREATE TABLE IF NOT EXISTS watch_requests (
                    watch_id TEXT, request_id TEXT, run_id TEXT NOT NULL,
                    PRIMARY KEY (watch_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS watch_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            watch_columns = {r[1] for r in db.execute("PRAGMA table_info(watches)")}
            for name, declaration in {"settings_version": "INTEGER NOT NULL DEFAULT 1",
                                      "baseline_ready": "INTEGER NOT NULL DEFAULT 0",
                                      "last_complete_at": "REAL"}.items():
                if name not in watch_columns:
                    db.execute(f"ALTER TABLE watches ADD COLUMN {name} {declaration}")
            if "baseline" not in {r[1] for r in db.execute("PRAGMA table_info(events)")}:
                db.execute("ALTER TABLE events ADD COLUMN baseline INTEGER NOT NULL DEFAULT 0")
            for table, additions in {
                "runs": {"revision": "INTEGER", "observed_at": "REAL", "baseline": "INTEGER"},
                "observations": {"run_id": "TEXT"},
                "events": {"run_id": "TEXT", "session_id": "INTEGER", "first_seen_at": "REAL", "exalted": "REAL"},
                "listings": {"first_seen_at": "REAL", "absent_at": "REAL"},
            }.items():
                columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                for name, definition in additions.items():
                    if name not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS run_listings (
                    run_id TEXT NOT NULL, listing_id TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(run_id,listing_id)
                );
                CREATE TABLE IF NOT EXISTS push_devices (
                    device_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    push_token TEXT NOT NULL,
                    device_name TEXT NOT NULL DEFAULT '',
                    sandbox INTEGER NOT NULL DEFAULT 0,
                    registered_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    revoked_at REAL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_push_token
                    ON push_devices(platform, push_token) WHERE revoked_at IS NULL;
                CREATE TABLE IF NOT EXISTS push_deliveries (
                    event_id INTEGER NOT NULL,
                    device_id TEXT NOT NULL,
                    attempted_at REAL NOT NULL,
                    status TEXT NOT NULL,
                    error TEXT,
                    PRIMARY KEY (event_id, device_id)
                );
                CREATE INDEX IF NOT EXISTS observation_run ON observations(run_id);
                CREATE INDEX IF NOT EXISTS event_run ON events(run_id);
                CREATE INDEX IF NOT EXISTS event_kind ON events(watch_id,type,id);
                CREATE INDEX IF NOT EXISTS run_revision ON runs(watch_id,revision,observed_at);
            """)
            db.execute("INSERT OR IGNORE INTO watch_metadata VALUES('history_generation',?)", (uuid4().hex,))
            db.execute("INSERT OR IGNORE INTO watch_revisions SELECT id,revision,settings FROM watches")

    @contextmanager
    def _db(self):
        with self._lock:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                with db:
                    yield db
            finally:
                db.close()

    @staticmethod
    def _watch(db, watch_id):
        row = db.execute("SELECT * FROM watches WHERE id=?", (watch_id,)).fetchone()
        if row is None:
            raise KeyError("Watch not found")
        result = dict(row)
        result.pop("scope")
        result["settings"] = json.loads(result["settings"])
        result["enabled"] = bool(result["enabled"])
        result["baseline_ready"] = bool(result["baseline_ready"])
        if result["last_complete"] is not None:
            result["last_complete"] = bool(result["last_complete"])
        latest = db.execute("SELECT * FROM runs WHERE watch_id=? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                            (watch_id,)).fetchone()
        result["last_run"] = dict(latest) if latest else None
        session = db.execute("SELECT * FROM watch_sessions WHERE watch_id=? AND ended_at IS NULL",
                             (watch_id,)).fetchone()
        result["session"] = dict(session) if session else None
        return result

    def get(self, watch_id):
        with self._db() as db:
            return self._watch(db, watch_id)

    def watches(self):
        with self._db() as db:
            return [self._watch(db, r[0]) for r in db.execute("SELECT id FROM watches ORDER BY rowid")]

    def save(self, spec: WatchSpec, *, watch_id=None, expected_version=None, now=None):
        data = json.dumps(asdict(spec), ensure_ascii=False)
        with self._db() as db:
            if watch_id is None:
                found = db.execute("SELECT id FROM watches WHERE scope=?", (spec.scope,)).fetchone()
                watch_id = found[0] if found else uuid4().hex
            previous = db.execute("SELECT * FROM watches WHERE id=?", (watch_id,)).fetchone()
            if expected_version is not None and (previous is None or previous["settings_version"] != expected_version):
                raise WatchConflict("Watch settings changed; refresh before editing")
            changed = previous is not None and previous["scope"] != spec.scope
            try:
                if previous:
                    db.execute("UPDATE watches SET scope=?, settings=?, revision=revision+?, settings_version=settings_version+1 WHERE id=?",
                               (spec.scope, data, int(changed), watch_id))
                    if changed:
                        self._end_session(db, watch_id, time.time() if now is None else now)
                        db.execute("DELETE FROM listings WHERE watch_id=?", (watch_id,))
                        db.execute("UPDATE watches SET last_check=NULL,last_complete=NULL,last_error=NULL,last_complete_at=NULL,baseline_ready=0 WHERE id=?", (watch_id,))
                else:
                    db.execute("INSERT INTO watches(id,scope,settings) VALUES(?,?,?)", (watch_id, spec.scope, data))
                db.execute("INSERT OR IGNORE INTO watch_revisions SELECT id,revision,settings FROM watches WHERE id=?", (watch_id,))
            except sqlite3.IntegrityError as exc:
                raise ValueError("A watch for these settings already exists") from exc
            return self._watch(db, watch_id)

    def set_enabled(self, watch_id, enabled, now):
        with self._db() as db:
            self._watch(db, watch_id)
            if not enabled:
                self._end_session(db, watch_id, now)
            db.execute("UPDATE watches SET enabled=?, next_check=? WHERE id=?",
                       (int(enabled), now if enabled else None, watch_id))
            return self._watch(db, watch_id)

    @staticmethod
    def _end_session(db, watch_id, now):
        db.execute("UPDATE watch_sessions SET ended_at=? WHERE watch_id=? AND ended_at IS NULL",
                   (now, watch_id))

    def _notify_arm(self, watch):
        if watch is not None and self.on_arm is not None:
            try:
                self.on_arm(watch)
            except Exception:
                logging.exception("StashWatch arm notification failed for watch %s", watch["id"])

    def arm(self, watch_id, now, *, notify=True):
        armed_watch = None
        with self._db() as db:
            watch = self._watch(db, watch_id)
            if watch["session"] is None:
                db.execute("INSERT INTO watch_sessions(watch_id, revision, started_at) VALUES(?,?,?)",
                           (watch_id, watch["revision"], now))
                db.execute("UPDATE watches SET enabled=1, next_check=? WHERE id=?", (now, watch_id))
                watch = self._watch(db, watch_id)
                if notify:
                    armed_watch = watch
        self._notify_arm(armed_watch)
        return watch

    def disarm(self, watch_id, now):
        with self._db() as db:
            self._watch(db, watch_id)
            self._end_session(db, watch_id, now)
            return self._watch(db, watch_id)

    @staticmethod
    def _public_device(row):
        return {
            "device_id": row["device_id"],
            "platform": row["platform"],
            "device_name": row["device_name"],
            "sandbox": bool(row["sandbox"]),
            "registered_at": row["registered_at"],
            "updated_at": row["updated_at"],
        }

    def register_push_device(self, device_id, platform, push_token, *, device_name="", sandbox=False, now=None):
        if not isinstance(device_id, str) or not device_id.strip() or len(device_id.strip()) > 128:
            raise ValueError("device_id is required (maximum 128 characters)")
        if not isinstance(platform, str) or platform.strip().lower() not in ("android", "ios"):
            raise ValueError("platform must be android or ios")
        if not isinstance(push_token, str) or not push_token.strip() or len(push_token.strip()) > 4096:
            raise ValueError("push_token is required")
        if not isinstance(device_name, str) or len(device_name.strip()) > 128:
            raise ValueError("device_name must be at most 128 characters")
        if not isinstance(sandbox, bool):
            raise ValueError("sandbox must be a boolean")
        clean_id = device_id.strip()
        clean_platform = platform.strip().lower()
        clean_token = push_token.strip()
        clean_name = device_name.strip()
        timestamp = time.time() if now is None else now
        with self._db() as db:
            # One active token per physical device, and never let two active
            # device rows share the same platform token.
            db.execute(
                "UPDATE push_devices SET revoked_at=?, updated_at=? "
                "WHERE platform=? AND push_token=? AND device_id!=? AND revoked_at IS NULL",
                (timestamp, timestamp, clean_platform, clean_token, clean_id),
            )
            existing = db.execute(
                "SELECT registered_at, revoked_at FROM push_devices WHERE device_id=?",
                (clean_id,),
            ).fetchone()
            registered_at = (
                existing["registered_at"]
                if existing is not None and existing["revoked_at"] is None
                else timestamp
            )
            db.execute(
                """
                INSERT INTO push_devices(
                    device_id, platform, push_token, device_name, sandbox,
                    registered_at, updated_at, revoked_at
                ) VALUES(?,?,?,?,?,?,?,NULL)
                ON CONFLICT(device_id) DO UPDATE SET
                    platform=excluded.platform,
                    push_token=excluded.push_token,
                    device_name=excluded.device_name,
                    sandbox=excluded.sandbox,
                    registered_at=excluded.registered_at,
                    updated_at=excluded.updated_at,
                    revoked_at=NULL
                """,
                (clean_id, clean_platform, clean_token, clean_name, int(sandbox), registered_at, timestamp),
            )
            row = db.execute("SELECT * FROM push_devices WHERE device_id=?", (clean_id,)).fetchone()
            return self._public_device(row)

    def revoke_push_device(self, device_id, *, now=None):
        if not isinstance(device_id, str) or not device_id.strip():
            raise KeyError("Device not found")
        clean_id = device_id.strip()
        timestamp = time.time() if now is None else now
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM push_devices WHERE device_id=? AND revoked_at IS NULL",
                (clean_id,),
            ).fetchone()
            if row is None:
                raise KeyError("Device not found")
            db.execute(
                "UPDATE push_devices SET revoked_at=?, updated_at=? WHERE device_id=?",
                (timestamp, timestamp, clean_id),
            )
            return self._public_device(row) | {"revoked_at": timestamp}

    def push_devices(self):
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM push_devices WHERE revoked_at IS NULL ORDER BY registered_at ASC, device_id ASC"
            ).fetchall()
            return [self._public_device(row) for row in rows]

    def active_push_targets(self):
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM push_devices WHERE revoked_at IS NULL ORDER BY registered_at ASC, device_id ASC"
            ).fetchall()
            return [dict(row) | {"sandbox": bool(row["sandbox"])} for row in rows]

    def claim_push_delivery(self, event_id, device_id, now=None):
        timestamp = time.time() if now is None else now
        with self._db() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO push_deliveries(event_id, device_id, attempted_at, status) VALUES(?,?,?,'sending')",
                (int(event_id), str(device_id), timestamp),
            )
            return cursor.rowcount == 1

    def finish_push_delivery(self, event_id, device_id, status, *, error=None):
        with self._db() as db:
            db.execute(
                "UPDATE push_deliveries SET status=?, error=? WHERE event_id=? AND device_id=?",
                (str(status), error, int(event_id), str(device_id)),
            )

    @staticmethod
    def _validated_rows(result):
        # Validate before opening a transaction so malformed/duplicated fetches
        # cannot turn into a partially committed baseline.
        rows = {}
        for row in result.listings:
            key = row.get("listing_id")
            price = row.get("price")
            if not isinstance(key, str) or not key or key in rows:
                raise ValueError("Listings must have unique, nonempty listing_id values")
            if price is not None and (type(price) not in (int, float) or not math.isfinite(price) or price < 0):
                raise ValueError("Listing price must be a nonnegative finite number or null")
            rows[key] = dict(row)
        return rows

    def record(self, watch_id, result: PollResult, observed_at):
        rows = self._validated_rows(result)
        with self._db() as db:
            sales = self._record(db, watch_id, result, observed_at, rows)
        self._notify_sales(sales)

    def _notify_sales(self, sales):
        # Only dispatch committed sales. A notification failure must never mark
        # a successful poll failed or replay a sale on the next check.
        for sale in sales:
            try:
                self.on_sale(sale)
            except Exception:
                logging.exception("StashWatch sale notification failed for event %s", sale["id"])

    def _record(self, db, watch_id, result, observed_at, rows, run_id=None):
        watch = self._watch(db, watch_id)
        before = {r["listing_id"]: dict(r) for r in db.execute("SELECT * FROM listings WHERE watch_id=?", (watch_id,))}
        baseline = not watch["baseline_ready"]
        # A watch may have years of history, but the first complete poll after
        # each arm is only a baseline. Partial coverage cannot establish it.
        session = watch["session"]
        armed = session is not None and session["armed_at"] is not None
        sales = []
        if run_id is not None:
            projected = snapshot_rows(before, rows, baseline=baseline, complete=result.complete,
                                      observed_at=observed_at, armed=armed)
            db.executemany("INSERT INTO run_listings VALUES(?,?,?)",
                           [(run_id, row["listing_id"], json.dumps(row, ensure_ascii=False)) for row in projected])
            db.execute("UPDATE runs SET observed_at=?,baseline=? WHERE id=?", (observed_at, int(baseline), run_id))

        def event(kind, key, old, new, last_seen, *, first_seen=None, exalted=None):
            cursor = db.execute("""
                INSERT INTO events(watch_id,revision,type,listing_id,observed_at,last_seen_at,
                                   before_data,after_data,baseline,run_id,session_id,first_seen_at,exalted)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (watch_id, watch["revision"], kind, key, observed_at, last_seen,
                 json.dumps(old, ensure_ascii=False) if old is not None else None,
                 json.dumps(new, ensure_ascii=False) if new is not None else None, int(baseline), run_id,
                 session["id"] if armed else None, first_seen, exalted))
            if kind == SALE_EVENT and self.on_sale is not None:
                sales.append(self._event(db.execute(_EVENTS + " WHERE e.id=?", (cursor.lastrowid,)).fetchone()))

        for key, row in rows.items():
            # Only the exact desktop snapshot above needs model input. Keep it
            # out of the baseline, observations and event/API payloads.
            row.pop("_pricing", None)
            previous = before.get(key)
            old = json.loads(previous["data"]) if previous else None
            if previous is None:
                event("listing_added", key, None, row, None)
            elif not previous["visible"]:
                event("listing_reappeared", key, old, row, previous["last_seen_at"])
            elif (old.get("price"), old.get("currency")) != (row.get("price"), row.get("currency")):
                event("price_changed", key, old, row, previous["last_seen_at"])
            data = json.dumps(row, ensure_ascii=False)
            first_seen = previous["first_seen_at"] if previous and previous["first_seen_at"] is not None else observed_at
            db.execute("INSERT OR REPLACE INTO listings(watch_id,listing_id,data,visible,last_seen_at,first_seen_at,absent_at) VALUES(?,?,?,?,?,?,NULL)",
                       (watch_id, key, data, 1, observed_at, first_seen))
            db.execute("INSERT INTO observations(watch_id,revision,observed_at,data,run_id) VALUES(?,?,?,?,?)",
                       (watch_id, watch["revision"], observed_at, data, run_id))
        if result.complete:
            rates = conversion.snapshot() if armed else None
            for key, previous in before.items():
                if previous["visible"] and key not in rows:
                    old = json.loads(previous["data"])
                    if armed:
                        event(SALE_EVENT, key, old, None, previous["last_seen_at"],
                              first_seen=previous["first_seen_at"],
                              exalted=self._take(old, watch["settings"]["league"], rates))
                    else:
                        event("listing_no_longer_observed", key, old, None, previous["last_seen_at"])
                    db.execute("UPDATE listings SET visible=0,absent_at=? WHERE watch_id=? AND listing_id=?", (observed_at, watch_id, key))
            if session and not armed:
                db.execute("UPDATE watch_sessions SET armed_at=? WHERE id=?", (observed_at, session["id"]))
        db.execute("UPDATE watches SET last_check=?,last_complete=?,last_error=? WHERE id=?",
                   (observed_at, int(result.complete), result.error, watch_id))
        if result.complete:
            db.execute("UPDATE watches SET baseline_ready=1,last_complete_at=? WHERE id=?", (observed_at, watch_id))
        return sales

    @staticmethod
    def _take(listing, league, snapshot):
        # Lock in this poll's league rates so later refreshes cannot change a
        # historical take. Exalts themselves never need a live rate.
        if listing.get("price") is None:
            return None
        rates = snapshot.as_dict() if snapshot.source != "fallback" and snapshot.league.casefold() == league.casefold() else {}
        try:
            value = listing["price"] * _rate(listing.get("currency"), rates)
        except ValueError:
            return None
        return value if math.isfinite(value) else None

    def complete_run(self, run_id, result, observed_at, finished_at):
        rows = self._validated_rows(result)
        with self._db() as db:
            run = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if run is None:
                raise KeyError("Run not found")
            if run["status"] != "running" or run["observed_at"] is not None:
                raise ValueError("The check already finished")
            watch = self._watch(db, run["watch_id"])
            if watch["revision"] != run["revision"]:
                raise WatchConflict("Watch scope changed during the check")
            sales = self._record(db, watch["id"], result, observed_at, rows, run_id)
            self._finish_run(db, run, finished_at, "complete" if result.complete else "incomplete",
                             error=result.error, count=len(rows))
        self._notify_sales(sales)

    def listings(self, watch_id):
        with self._db() as db:
            self._watch(db, watch_id)
            return [json.loads(r["data"]) | {"last_seen_at": r["last_seen_at"]}
                    for r in db.execute("SELECT * FROM listings WHERE watch_id=? AND visible=1 ORDER BY listing_id", (watch_id,))]

    def observations(self, watch_id):
        with self._db() as db:
            self._watch(db, watch_id)
            return [json.loads(r["data"]) | {"observed_at": r["observed_at"], "revision": r["revision"],
                                            "settings": json.loads(r["settings"])}
                    for r in db.execute("SELECT o.*, r.settings FROM observations o JOIN watch_revisions r USING(watch_id,revision) WHERE watch_id=? ORDER BY o.id", (watch_id,))]

    @staticmethod
    def _event(value):
        row = dict(value)
        before, following = row.pop("before_data"), row.pop("after_data")
        row["before"] = json.loads(before) if before else None
        row["after"] = json.loads(following) if following else None
        row["settings"] = json.loads(row["settings"])
        row["baseline"] = bool(row["baseline"])
        return row

    def events(self, watch_id, *, after=0, limit=500):
        with self._db() as db:
            self._watch(db, watch_id)
            return [self._event(r) for r in db.execute(
                _EVENTS + " WHERE watch_id=? AND e.id>? ORDER BY e.id LIMIT ?", (watch_id, after, limit))]

    def sales(self, watch_id):
        with self._db() as db:
            db.execute("BEGIN")
            self._watch(db, watch_id)
            total = {"sold": 0, "exalted": 0.0, "unconverted": 0}
            sessions = {r["id"]: dict(r) | total for r in db.execute("""
                SELECT s.*, json_extract(r.settings,'$.league') AS league
                FROM watch_sessions s JOIN watch_revisions r USING(watch_id,revision)
                WHERE watch_id=? ORDER BY s.id DESC""", (watch_id,))}
            sales = [self._event(r) for r in db.execute(
                _EVENTS + " WHERE watch_id=? AND e.type=? ORDER BY e.id DESC", (watch_id, SALE_EVENT))]
        for sale in sales:
            for summary in (sessions[sale["session_id"]], total):
                summary["sold"] += 1
                if sale["exalted"] is None:
                    summary["unconverted"] += 1
                else:
                    summary["exalted"] += sale["exalted"]
        return {"sessions": list(sessions.values()), "sales": sales, "total": total}

    def history_identity(self, watch_id):
        with self._db() as db:
            self._watch(db, watch_id)
            generation = db.execute("SELECT value FROM watch_metadata WHERE key='history_generation'").fetchone()[0]
            head = db.execute("SELECT COALESCE(MAX(id),0) FROM events WHERE watch_id=?", (watch_id,)).fetchone()[0]
            return {"generation": generation, "head_cursor": head}

    def requested_run(self, watch_id, request_id):
        with self._db() as db:
            row = db.execute("SELECT run_id FROM watch_requests WHERE watch_id=? AND request_id=?",
                             (watch_id, request_id)).fetchone()
            return self.run(row[0]) if row else None

    def remember_request(self, watch_id, request_id, run_id):
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO watch_requests VALUES(?,?,?)", (watch_id, request_id, run_id))

    def begin_run(self, watch_id, now, request_id=None):
        with self._db() as db:
            watch = self._watch(db, watch_id)
            run_id = uuid4().hex
            db.execute("INSERT INTO runs(id,watch_id,status,started_at,revision) VALUES(?,?,'running',?,?)", (run_id, watch_id, now, watch["revision"]))
            if request_id:
                db.execute("INSERT INTO watch_requests VALUES(?,?,?)", (watch_id, request_id, run_id))
        return self.run(run_id)

    def run(self, run_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError("Run not found")
            return dict(row)

    def finish_run(self, run_id, now, status, *, error=None, count=0):
        with self._db() as db:
            run = self.run(run_id)
            self._finish_run(db, run, now, status, error=error, count=count)

    def _finish_run(self, db, run, now, status, *, error=None, count=0):
        watch = self._watch(db, run["watch_id"])
        db.execute("UPDATE runs SET status=?,finished_at=?,error=?,count=? WHERE id=?", (status, now, error, count, run["id"]))
        next_check = now + watch["settings"]["interval_minutes"] * 60 if watch["enabled"] else None
        db.execute("UPDATE watches SET next_check=? WHERE id=?", (next_check, watch["id"]))
        if status in ("failed", "interrupted"):
            db.execute("UPDATE watches SET last_complete=0,last_error=? WHERE id=?", (error, watch["id"]))

    @staticmethod
    def _limit(limit, maximum=5000):
        if type(limit) is not int or not 1 <= limit <= maximum:
            raise ValueError(f"Page size must be from 1 to {maximum}")
        return limit

    @staticmethod
    def _counts(db, run):
        counts = {"captured": None, "new": None, "price_changed": None, "no_longer_observed": None, "reappeared": None}
        if run is None or run["observed_at"] is None:
            return counts
        counts = dict.fromkeys(counts, 0)
        counts["captured"] = run["count"]
        for row in db.execute("SELECT type,COUNT(*) FROM events WHERE run_id=? AND baseline=0 GROUP BY type", (run["id"],)):
            if row[0] in COUNT_KEYS:
                counts[COUNT_KEYS[row[0]]] = row[1]
        if run["status"] != "complete":
            counts["no_longer_observed"] = None
        return counts

    def recent_runs(self, watch_id, *, limit=100, before=None):
        self._limit(limit, 500)
        with self._db() as db:
            self._watch(db, watch_id)
            clause = " AND rowid<?" if before is not None else ""
            args = [watch_id] + ([before] if before is not None else []) + [limit]
            runs = [dict(row) for row in db.execute("SELECT rowid AS cursor,* FROM runs WHERE watch_id=?" + clause + " ORDER BY rowid DESC LIMIT ?", args)]
            for run in runs:
                run["counts"] = self._counts(db, run)
                scope = db.execute("SELECT settings FROM watch_revisions WHERE watch_id=? AND revision=?",
                                   (watch_id, run["revision"])).fetchone()
                run["settings"] = json.loads(scope[0]) if scope else None
            return runs

    def recent_events(self, watch_id, *, limit=200, before=None, revision=None):
        self._limit(limit, 500)
        with self._db() as db:
            self._watch(db, watch_id)
            clause, args = "", [watch_id]
            if before is not None:
                clause += " AND e.id<?"
                args.append(before)
            if revision is not None:
                clause += " AND e.revision=?"
                args.append(revision)
            return [self._event(r) for r in db.execute(
                _EVENTS + " WHERE watch_id=?" + clause + " ORDER BY e.id DESC LIMIT ?", args + [limit])]

    def listing_history(self, watch_id, listing_id, *, revision, limit=100, before=None):
        self._limit(limit, 500)
        with self._db() as db:
            self._watch(db, watch_id)
            clause = " AND o.id<?" if before is not None else ""
            args = [watch_id, revision, listing_id] + ([before] if before is not None else []) + [limit]
            return [json.loads(row["data"]) | {"id": row["id"], "observed_at": row["observed_at"],
                                              "run_id": row["run_id"], "status": row["status"]} for row in db.execute(
                "SELECT o.*,r.status FROM observations o LEFT JOIN runs r ON o.run_id=r.id WHERE o.watch_id=? AND o.revision=? AND json_extract(o.data,'$.listing_id')=?"
                + clause + " ORDER BY o.id DESC LIMIT ?", args)]

    def desktop_result(self, watch_id, run_id=None, *, limit=500, offset=0, search="", status="All", sort="item", descending=False, pricing=None):
        self._validate_result_query(limit, offset, status, sort)
        with self._db() as db:
            db.execute("BEGIN")
            return self._desktop_result(db, watch_id, run_id, limit, offset, search, status, sort, descending, pricing)

    def desktop_export(self, watch_id, run_id=None, *, search="", status="All", sort="item", descending=False, page_size=5000, pricing=None):
        self._validate_result_query(page_size, 0, status, sort)
        # Legacy projections are mutable too: one read transaction keeps every
        # exported page under the same scope and observation, across clients.
        with self._db() as db:
            db.execute("BEGIN")
            result = self._desktop_result(db, watch_id, run_id, page_size, 0, search, status, sort, descending, pricing)
            rows = list(result["rows"])
            while len(rows) < result["total"]:
                page = self._desktop_result(db, watch_id, run_id, page_size, len(rows), search, status, sort, descending, pricing)
                rows.extend(page["rows"])
            return result | {"rows": rows}

    def _validate_result_query(self, limit, offset, status, sort):
        self._limit(limit)
        if type(offset) is not int or offset < 0:
            raise ValueError("Offset must be nonnegative")
        if status not in {"All", "Still listed", "No longer observed", "Changed", "Unknown"} or sort not in {
            "item", "remaining", "price", "previous_price", "change", "stash_name", "last_seen_at", *PRICE_COLUMNS}:
            raise ValueError("Unknown result filter or sort")

    def _desktop_result(self, db, watch_id, run_id, limit, offset, search, status, sort, descending, pricing):
        watch = self._watch(db, watch_id)
        run = db.execute("SELECT * FROM runs WHERE watch_id=? AND id=?", (watch_id, run_id)).fetchone() if run_id else db.execute(
            "SELECT * FROM runs WHERE watch_id=? AND revision=? AND observed_at IS NOT NULL ORDER BY rowid DESC LIMIT 1",
            (watch_id, watch["revision"])).fetchone()
        if run_id and run is None:
            raise KeyError("Check not found for this watch")
        run = dict(run) if run else None
        captured = run is not None and run["observed_at"] is not None
        legacy = run is None
        scope = watch["settings"]
        if run and run["revision"] is not None:
            saved = db.execute("SELECT settings FROM watch_revisions WHERE watch_id=? AND revision=?", (watch_id, run["revision"])).fetchone()
            scope = json.loads(saved[0]) if saved else scope
        if captured:
            source, args = "SELECT listing_id,data FROM run_listings WHERE run_id=?", [run["id"]]
        elif legacy:
            source = """SELECT listing_id,json_set(data,'$.remaining',CASE WHEN visible=0 THEN 'No'
                WHEN ?=0 AND last_seen_at!=? THEN 'Unknown' ELSE 'Yes' END,'$.change','Legacy',
                '$.last_seen_at',last_seen_at,'$.first_seen_at',first_seen_at,'$.absent_at',absent_at,
                '$.had_previous',json('false')) AS data FROM listings WHERE watch_id=?"""
            args = [watch["last_complete"], watch["last_check"], watch_id]
        else:
            source, args = "SELECT listing_id,data FROM run_listings WHERE 0", []
        clauses = []
        if search:
            clauses.append("instr(lower(COALESCE(json_extract(data,'$.item'),'') || ' ' || COALESCE(json_extract(data,'$.stash_name'),'') || ' ' || COALESCE(json_extract(data,'$._pricing.category'),json_extract(data,'$.category'),'')),lower(?))>0")
            args.append(search)
        if status == "Changed":
            clauses.append("json_extract(data,'$.change') IN ('New','Price changed','Appeared again','No longer observed','Sold')")
        elif status != "All":
            clauses.append("json_extract(data,'$.remaining')=?")
            args.append({"Still listed": "Yes", "No longer observed": "No", "Unknown": "Unknown"}[status])
        # The latest check can advance between a background scan and this read.
        # Never join an older valuation to a newer observation of the same ID.
        if not captured or pricing is None or pricing.run_id != run["id"]:
            pricing = None
        if pricing and (pricing.category or pricing.threshold or pricing.minimum is not None or pricing.maximum is not None):
            db.create_function("matches_price", 1, pricing.matches)
            clauses.append("matches_price(listing_id)")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        base = "WITH projected AS (" + source + ") "
        total = db.execute(base + "SELECT COUNT(*) FROM projected" + where, args).fetchone()[0]
        order = f"json_extract(data,'$.{sort}') {'DESC' if descending else 'ASC'},listing_id"
        if sort in PRICE_COLUMNS:
            if pricing:
                db.create_function("price_value", 1, lambda key: pricing.value(key, sort))
                order = f"price_value(listing_id) {'DESC' if descending else 'ASC'} NULLS LAST,listing_id"
            else:
                order = "json_extract(data,'$.item'),listing_id"
        elif sort in {"price", "previous_price"}:
            currency = "previous_currency" if sort == "previous_price" else "currency"
            order = f"json_extract(data,'$.{currency}')," + order
        values = db.execute(base + "SELECT data FROM projected" + where + " ORDER BY " + order + " LIMIT ? OFFSET ?", args + [limit, offset])
        return {"watch": watch, "run": run, "scope": scope, "rows": [json.loads(row[0]) for row in values],
                "total": total, "counts": self._counts(db, run), "captured": captured, "legacy": legacy}

    def recover(self, now):
        # The user could have edited the tab while the desktop was offline.
        self.disarm_all(now)
        with self._db() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM runs WHERE status='running'")]
        for run_id in ids:
            self.finish_run(run_id, now, "interrupted", error="App stopped during the previous check")
        if ids:
            with self._db() as db:
                db.execute("UPDATE watches SET next_check=? WHERE enabled=1", (now,))

    def disarm_all(self, now):
        with self._db() as db:
            db.execute("UPDATE watch_sessions SET ended_at=? WHERE ended_at IS NULL", (now,))


class WatchManager:
    def __init__(self, store: WatchStore, collector, *, clock=time.time):
        self.store, self.collector, self.clock = store, collector, clock
        self._lock = threading.RLock()
        self._worker = None
        self._active = None
        self._cancel = threading.Event()
        self._shutdown = threading.Event()
        self._scheduler = None
        self.store.recover(self.clock())

    def save(self, spec, *, watch_id=None, expected_version=None):
        with self._lock:
            if self._active and (watch_id is None or self._active["watch_id"] == watch_id):
                raise ValueError("A check is running; pause it before changing settings")
            if watch_id is not None:
                self.store.get(watch_id)
            return self.store.save(spec, watch_id=watch_id, expected_version=expected_version, now=self.clock())

    def arm(self, watch_id, *, notify=True):
        with self._lock:
            watch = self.store.get(watch_id)
            if watch["session"]:
                return watch
            if self._shutdown.is_set():
                raise ValueError("Sold! is stopping")
            if self._active:
                raise WatchConflict("A check is running. Wait for it to finish before arming.")
            armed = self.store.arm(watch_id, self.clock(), notify=False)
            self.check_now(watch_id)
            result = self.store.get(watch_id)
        if notify:
            self.store._notify_arm(armed)
        return result

    def disarm(self, watch_id):
        with self._lock:
            return self.store.disarm(watch_id, self.clock())

    def start(self, watch_id):
        with self._lock:
            return self.store.set_enabled(watch_id, True, self.clock())

    def pause(self, watch_id):
        with self._lock:
            watch = self.store.set_enabled(watch_id, False, self.clock())
            if self._active and self._active["watch_id"] == watch_id:
                self._cancel.set()
            return watch

    def check_now(self, watch_id, request_id=None):
        with self._lock:
            if request_id is not None:
                if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
                    raise ValueError("X-Request-ID must contain 1 to 128 characters")
                previous = self.store.requested_run(watch_id, request_id)
                if previous:
                    return previous
            if self._shutdown.is_set():
                raise ValueError("Sold! is stopping")
            watch = self.store.get(watch_id)
            if self._active:
                if self._active["watch_id"] == watch_id:
                    if request_id:
                        self.store.remember_request(watch_id, request_id, self._active["id"])
                    return self.store.run(self._active["id"])
                raise ValueError("Another check is running; try again when it finishes")
            run = self.store.begin_run(watch_id, self.clock(), request_id=request_id)
            self._active = run
            self._cancel = threading.Event()
            self._worker = threading.Thread(target=self._poll, args=(run, WatchSpec(**watch["settings"]), self._cancel),
                                            name="StashWatch poll", daemon=True)
            self._worker.start()
            return run

    def _poll(self, run, spec, cancel):
        try:
            result = self.collector(spec, cancel)
            with self._lock:
                if cancel.is_set():
                    raise PollCancelled()
                self.store.complete_run(run["id"], result, self.clock(), self.clock())
        except PollCancelled:
            self.store.finish_run(run["id"], self.clock(), "cancelled")
        except Exception as exc:
            self.store.finish_run(run["id"], self.clock(), "failed", error=str(exc))
        finally:
            with self._lock:
                self._active = None

    def tick(self):
        with self._lock:
            if self._active or self._shutdown.is_set():
                return None
            due = [w for w in self.store.watches() if w["enabled"] and
                   (w["next_check"] is None or w["next_check"] <= self.clock())]
            if due:
                return self.check_now(min(due, key=lambda w: w["next_check"] or 0)["id"])
            return None

    def active_run(self):
        with self._lock:
            return dict(self._active) | {"cancelling": self._cancel.is_set()} if self._active else None

    def run_scheduler(self):
        if self._scheduler is not None:
            return

        def loop():
            while not self._shutdown.wait(1):
                self.tick()

        self._scheduler = threading.Thread(target=loop, name="StashWatch timer", daemon=True)
        self._scheduler.start()

    def wait_idle(self, timeout=35):
        worker = self._worker
        if worker:
            worker.join(timeout)
        return worker is None or not worker.is_alive()

    def close(self):
        with self._lock:
            self._shutdown.set()
            self._cancel.set()
            self.store.disarm_all(self.clock())
        if self._scheduler:
            self._scheduler.join(2)
        return self.wait_idle()
