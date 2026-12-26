-- Expose collection facts without publishing internal worker/run provenance.
CREATE OR REPLACE VIEW research.published_datasets AS
    SELECT build_id, dataset_id, league, created_at, published_at,
           (SELECT jsonb_agg(jsonb_build_object(
               'category', c->'category', 'records', c->'records',
               'started_at', c->'started_at', 'completed_at', c->'completed_at',
               'timestamp_precision', c->'timestamp_precision',
               'rate_hash_verified_at_completion', c->'rate_hash_verified_at_completion'))
            FROM jsonb_array_elements(manifest->'categories') c) AS categories,
           manifest->'research_notes' AS research_notes
    FROM research.datasets WHERE state='published';
CREATE OR REPLACE VIEW research.published_artifacts AS
    SELECT a.*, d.destination FROM research.artifacts a JOIN research.datasets d USING (build_id)
    WHERE d.state='published' AND a.access='research';
