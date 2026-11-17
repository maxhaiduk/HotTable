-- Every run of the load (tools/loadgen.py or labd) keeps one row here, updated once a second, so
-- that a lab's check can tell whether its change was made under load and how the writes fared.
-- Both generators run this file when a run starts.
CREATE SCHEMA IF NOT EXISTS hot_table;

CREATE TABLE IF NOT EXISTS hot_table.load_runs (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    generator        text        NOT NULL,
    lab_table        text        NOT NULL,
    started_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    stopped_at       timestamptz,
    -- Indexes of the lab's table when the run started, valid or not.
    indexes_at_start oid[]       NOT NULL,
    -- Valid indexes of the lab's table at the latest update.
    valid_indexes    oid[]       NOT NULL DEFAULT '{}',
    -- The run so far, per load group:
    -- {"write": {"ok": 1200, "errors": 2, "error_codes": {"55P03": 2}, "max": 1.52}, ...}.
    -- error_codes counts the errors by SQLSTATE ("client" for errors without one); max is in
    -- seconds and counts queries that have not finished yet.
    groups           jsonb       NOT NULL DEFAULT '{}'
);

-- Columns that came later; IF NOT EXISTS upgrades a table an older version created.
ALTER TABLE hot_table.load_runs
    -- Columns of the lab's table when the run started and at the latest update.
    ADD COLUMN IF NOT EXISTS columns_at_start text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS columns          text[] NOT NULL DEFAULT '{}',
    -- The longest wait seen, in seconds, of a session asking for a lock on the lab's table
    -- stronger than the load's own: DDL, LOCK TABLE, VACUUM FULL. Sampled once a second, so a
    -- wait shorter than a second may be missed.
    ADD COLUMN IF NOT EXISTS ddl_lock_wait    float8 NOT NULL DEFAULT 0;
