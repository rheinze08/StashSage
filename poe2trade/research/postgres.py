"""Transactional research ingestion using client-side COPY and explicit schemas."""
from __future__ import annotations

import math
import os
from pathlib import Path

import pyarrow.parquet as pq

from .common import digest, read_json, sha256, under
from .snapshot import OBSERVATION_SCHEMA, validate_bundle


def connect(*, readonly=False):
    import psycopg
    dsn = os.environ.get("RESEARCH_DATABASE_URL")
    if not dsn:
        raise ValueError("Set RESEARCH_DATABASE_URL locally")
    # TLS is configured in the DSN: sslmode=verify-full for a public endpoint;
    # an explicitly configured loopback SSH tunnel is also supported.
    options = f"-c statement_timeout={30000 if readonly else 600000} -c idle_in_transaction_session_timeout=60000"
    if readonly:
        options += " -c default_transaction_read_only=on"
    return psycopg.connect(dsn, connect_timeout=15, autocommit=True, options=options)


def migrate(connection):
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(714205, 1)")
        connection.execute("CREATE SCHEMA IF NOT EXISTS research")
        connection.execute("REVOKE ALL ON SCHEMA research FROM PUBLIC")
        connection.execute("CREATE TABLE IF NOT EXISTS research.schema_migrations (version text PRIMARY KEY, sha256 text NOT NULL)")
        for path in sorted((Path(__file__).parent / "migrations").glob("*.sql")):
            previous = connection.execute("SELECT sha256 FROM research.schema_migrations WHERE version=%s", (path.name,)).fetchone()
            checksum = sha256(path)
            if previous:
                if previous[0] != checksum:
                    raise ValueError("Applied migration changed; add a new migration")
                continue
            connection.execute(path.read_text(encoding="utf-8"), prepare=False)
            connection.execute("INSERT INTO research.schema_migrations VALUES (%s,%s)", (path.name, checksum))


def feature_values(row):
    result = {}
    for key, value in row.items():
        if isinstance(value, float) and not math.isfinite(value):
            value = None
        result[str(key)] = value
    return result


def _rows(path):
    for batch in pq.ParquetFile(path).iter_batches(batch_size=4096):
        yield from batch.to_pylist()


def _check_receipt(bundle, manifest, receipt, store):
    if (receipt.get("state") != "uploaded" or receipt.get("build_id") != manifest["build_id"]
            or receipt.get("destination") != store.identity):
        raise ValueError("No verified upload receipt for this build and destination")
    entries = {a["path"]: a for a in manifest["artifacts"]}
    entries["manifest.json"] = {"sha256": sha256(bundle / "manifest.json"),
                                "bytes": (bundle / "manifest.json").stat().st_size}
    remote = {a["path"]: a for a in receipt["objects"]}
    if set(entries) != set(remote) or len(remote) != len(receipt["objects"]):
        raise ValueError("Upload receipt artifact mismatch")
    for path, entry in entries.items():
        uploaded = remote[path]
        key = f"datasets/{manifest['build_id']}/{path}"
        if (uploaded["key"] != key or uploaded["sha256"] != entry["sha256"]
                or uploaded["bytes"] != entry["bytes"] or not store.verify(key, entry["sha256"], entry["bytes"])):
            raise ValueError(f"Missing or corrupt remote artifact: {path}")
    return remote


def ingest_bundle(connection, bundle, receipt, store):
    from psycopg.types.json import Jsonb
    bundle = Path(bundle)
    manifest = validate_bundle(bundle)
    remote = _check_receipt(bundle, manifest, receipt, store)
    build = manifest["build_id"]
    job = digest([build, store.identity])
    connection.execute("""INSERT INTO research.ingestion_jobs(job_id,build_id,state) VALUES (%s,%s,'running')
                          ON CONFLICT(job_id) DO UPDATE SET state='running', attempts=research.ingestion_jobs.attempts+1,
                          error_type=NULL, updated_at=now()""", (job, build))
    try:
        with connection.transaction():
            connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (build,))
            previous = connection.execute("SELECT manifest,destination FROM research.datasets WHERE build_id=%s", (build,)).fetchone()
            if previous:
                if previous[0] != manifest or previous[1] != store.identity:
                    raise ValueError("Existing dataset has conflicting provenance or destination")
            else:
                connection.execute("""INSERT INTO research.datasets(build_id,dataset_id,league,manifest,destination)
                                      VALUES (%s,%s,%s,%s,%s)""",
                                   (build, manifest["dataset_id"], manifest["league"], Jsonb(manifest), store.identity))
                for category in manifest["categories"]:
                    connection.execute("INSERT INTO research.dataset_categories VALUES (%s,%s,%s)",
                                       (build, category["category"], Jsonb(category)))
                    connection.execute("INSERT INTO research.currency_snapshots VALUES (%s,%s,%s)",
                                       (build, category["category"], Jsonb(category["rates"])))
                for a in manifest["artifacts"]:
                    connection.execute("INSERT INTO research.artifacts VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                       (build, a["path"], a["kind"], a["category"], a["access"], remote[a["path"]]["key"],
                                        a["sha256"], a["bytes"], a.get("rows"), Jsonb(a)))
                with connection.cursor() as cursor:
                    with cursor.copy("COPY research.observations FROM STDIN") as copy:
                        for a in manifest["artifacts"]:
                            if a["kind"] == "observations":
                                count = 0
                                for row in _rows(under(bundle, a["path"])):
                                    copy.write_row((build, *(row.get(c) for c in OBSERVATION_SCHEMA.names)))
                                    count += 1
                                if count != a["rows"]:
                                    raise ValueError("Observation count mismatch")
                for a in manifest["artifacts"]:
                    if a["kind"] not in {"parsed", "model", "overlay"}:
                        continue
                    feature_set = digest([a["path"], a["sha256"], a["schema"], manifest["recipe"]])
                    pricing = read_json(under(bundle, a["pricing"])) if a.get("pricing") else None
                    connection.execute("INSERT INTO research.feature_sets VALUES (%s,%s,%s,%s,%s,%s,%s)",
                                       (build, feature_set, a["category"], a["kind"], a["path"], Jsonb(a["schema"]), Jsonb(pricing)))
                    for position, field in enumerate(a["schema"]):
                        connection.execute("INSERT INTO research.feature_definitions VALUES (%s,%s,%s,%s,%s,%s)",
                                           (build, feature_set, "f_" + digest(field)[:24], position, field["name"], field["type"]))
                    with connection.cursor() as cursor:
                        with cursor.copy("COPY research.feature_rows FROM STDIN") as copy:
                            count = 0
                            for index, (row, lineage) in enumerate(zip(_rows(under(bundle, a["path"])),
                                                                       _rows(under(bundle, a["lineage"])), strict=True)):
                                values = feature_values(row)
                                target = values.get("price") if a["kind"] == "model" else None
                                copy.write_row((build, feature_set, lineage["observation_id"], index, a["kind"], target, Jsonb(values)))
                                count += 1
                            if count != a["rows"]:
                                raise ValueError("Feature row count mismatch")
            connection.execute("UPDATE research.ingestion_jobs SET state='imported', updated_at=now() WHERE job_id=%s", (job,))
        return build
    except Exception as exc:
        connection.execute("UPDATE research.ingestion_jobs SET state='failed',error_type=%s,updated_at=now() WHERE job_id=%s",
                           (type(exc).__name__, job))
        raise


def publish_dataset(connection, build_id):
    with connection.transaction():
        result = connection.execute("""UPDATE research.datasets SET state='published',published_at=COALESCE(published_at,now())
                                       WHERE build_id=%s AND state IN ('imported','published') RETURNING build_id""", (build_id,)).fetchone()
        if not result:
            raise ValueError("Dataset is missing or withdrawn")


def withdraw_dataset(connection, build_id):
    connection.execute("UPDATE research.datasets SET state='withdrawn' WHERE build_id=%s", (build_id,))


def grant_reader(connection, role):
    """Grant an existing dedicated role only the published views, never base tables."""
    from psycopg import sql
    attributes = connection.execute("SELECT oid,rolsuper,rolcreaterole,rolcreatedb,rolreplication,rolbypassrls FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
    if not attributes:
        raise ValueError("Create a dedicated PostgreSQL login before granting research access")
    if any(attributes[1:]) or connection.execute("SELECT 1 FROM pg_auth_members WHERE member=%s", (attributes[0],)).fetchone():
        raise ValueError("Use a dedicated unprivileged reader role without inherited memberships")
    if connection.execute("""SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                             WHERE n.nspname='research' AND c.relkind IN ('r','p')
                             AND has_table_privilege(%s,c.oid,'SELECT,INSERT,UPDATE,DELETE') LIMIT 1""", (role,)).fetchone():
        raise ValueError("Use a dedicated reader role without base-table privileges")
    with connection.transaction():
        connection.execute(sql.SQL("GRANT USAGE ON SCHEMA research TO {}").format(sql.Identifier(role)))
        for name in ("datasets", "observations", "artifacts", "feature_sets", "feature_definitions", "feature_rows", "currency_snapshots"):
            connection.execute(sql.SQL("GRANT SELECT ON research.{} TO {}").format(
                sql.Identifier("published_" + name), sql.Identifier(role)))
        connection.execute(sql.SQL("ALTER ROLE {} SET statement_timeout='30s'").format(sql.Identifier(role)))
        connection.execute(sql.SQL("ALTER ROLE {} SET idle_in_transaction_session_timeout='60s'").format(sql.Identifier(role)))
        connection.execute(sql.SQL("ALTER ROLE {} CONNECTION LIMIT 3").format(sql.Identifier(role)))
