-- 20261221190000_project_materialization_receipts.sql
-- Durable versioned command proof binding a materialized project snapshot session_zid
-- to its exact admitted command intent (project_id, normalized input language, enrich_headings).
CREATE TABLE IF NOT EXISTS project_materialization_receipts (
    session_zid TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL DEFAULT 1,
    project_id INTEGER NOT NULL,
    normalized_language TEXT NOT NULL,
    enrich_headings INTEGER NOT NULL CHECK (enrich_headings IN (0, 1)),
    command_digest TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (session_zid) REFERENCES sessions(zid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pmr_project_id
    ON project_materialization_receipts(project_id);
