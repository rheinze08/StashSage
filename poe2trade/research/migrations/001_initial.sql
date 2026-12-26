CREATE SCHEMA IF NOT EXISTS research;
REVOKE ALL ON SCHEMA research FROM PUBLIC;
CREATE TABLE research.datasets (
    build_id text PRIMARY KEY,
    dataset_id text NOT NULL,
    league text NOT NULL,
    manifest jsonb NOT NULL,
    destination text NOT NULL,
    state text NOT NULL DEFAULT 'imported' CHECK (state IN ('imported','published','withdrawn')),
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE TABLE research.dataset_categories (
    build_id text REFERENCES research.datasets ON DELETE CASCADE,
    category text NOT NULL,
    metadata jsonb NOT NULL,
    PRIMARY KEY (build_id, category)
);
CREATE TABLE research.currency_snapshots (
    build_id text NOT NULL,
    category text NOT NULL,
    snapshot jsonb NOT NULL,
    PRIMARY KEY (build_id, category),
    FOREIGN KEY (build_id, category) REFERENCES research.dataset_categories ON DELETE CASCADE
);
CREATE TABLE research.artifacts (
    build_id text REFERENCES research.datasets ON DELETE CASCADE,
    path text NOT NULL,
    kind text NOT NULL,
    category text NOT NULL,
    access text NOT NULL CHECK (access IN ('research','restricted')),
    object_key text NOT NULL,
    sha256 text NOT NULL,
    bytes bigint NOT NULL CHECK (bytes >= 0),
    row_count bigint,
    metadata jsonb NOT NULL,
    PRIMARY KEY (build_id, path)
);
CREATE TABLE research.observations (
    build_id text NOT NULL,
    observation_id text NOT NULL,
    item_id text,
    category text NOT NULL,
    base text,
    name text,
    price_native double precision,
    currency text,
    observed_at timestamptz,
    indexed_at timestamptz,
    source_path text NOT NULL,
    source_sha256 text NOT NULL,
    source_record bigint NOT NULL,
    PRIMARY KEY (build_id, observation_id),
    FOREIGN KEY (build_id, category) REFERENCES research.dataset_categories ON DELETE CASCADE
);
CREATE INDEX observations_filter ON research.observations(build_id, category, base, price_native);
CREATE INDEX observations_item ON research.observations(item_id);
CREATE TABLE research.feature_sets (
    build_id text REFERENCES research.datasets ON DELETE CASCADE,
    feature_set_id text NOT NULL,
    category text NOT NULL,
    variant text NOT NULL,
    artifact_path text NOT NULL,
    schema jsonb NOT NULL,
    pricing jsonb,
    PRIMARY KEY (build_id, feature_set_id),
    FOREIGN KEY (build_id, artifact_path) REFERENCES research.artifacts(build_id, path)
);
CREATE TABLE research.feature_definitions (
    build_id text NOT NULL,
    feature_set_id text NOT NULL,
    feature_id text NOT NULL,
    position integer NOT NULL,
    label text NOT NULL,
    dtype text NOT NULL,
    PRIMARY KEY (build_id, feature_set_id, feature_id),
    FOREIGN KEY (build_id, feature_set_id) REFERENCES research.feature_sets ON DELETE CASCADE
);
CREATE TABLE research.feature_rows (
    build_id text NOT NULL,
    feature_set_id text NOT NULL,
    observation_id text NOT NULL,
    row_number bigint NOT NULL,
    variant text NOT NULL,
    price_exalted double precision,
    features jsonb NOT NULL,
    PRIMARY KEY (build_id, feature_set_id, row_number),
    FOREIGN KEY (build_id, feature_set_id) REFERENCES research.feature_sets ON DELETE CASCADE,
    FOREIGN KEY (build_id, observation_id) REFERENCES research.observations
);
CREATE INDEX feature_observation ON research.feature_rows(build_id, observation_id);
CREATE TABLE research.ingestion_jobs (
    job_id text PRIMARY KEY, build_id text NOT NULL, state text NOT NULL,
    attempts integer NOT NULL DEFAULT 1, error_type text, updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE VIEW research.published_datasets AS
    SELECT build_id, dataset_id, league, created_at, published_at,
           manifest->'categories' AS categories, manifest->'research_notes' AS research_notes
    FROM research.datasets WHERE state='published';
CREATE VIEW research.published_observations AS
    SELECT o.* FROM research.observations o JOIN research.datasets d USING (build_id) WHERE d.state='published';
CREATE VIEW research.published_artifacts AS
    SELECT a.* FROM research.artifacts a JOIN research.datasets d USING (build_id)
    WHERE d.state='published' AND a.access='research';
CREATE VIEW research.published_feature_sets AS
    SELECT f.* FROM research.feature_sets f JOIN research.datasets d USING (build_id) WHERE d.state='published';
CREATE VIEW research.published_feature_definitions AS
    SELECT f.* FROM research.feature_definitions f JOIN research.datasets d USING (build_id) WHERE d.state='published';
CREATE VIEW research.published_feature_rows AS
    SELECT f.* FROM research.feature_rows f JOIN research.datasets d USING (build_id) WHERE d.state='published';
CREATE VIEW research.published_currency_snapshots AS
    SELECT c.* FROM research.currency_snapshots c JOIN research.datasets d USING (build_id) WHERE d.state='published';
REVOKE ALL ON ALL TABLES IN SCHEMA research FROM PUBLIC;
