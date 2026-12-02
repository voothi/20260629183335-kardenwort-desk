-- 20261202210501_sessions_synthesized_project_id.sql
-- Tag materialized project desk snapshots so Sessions Library omits them and project linking rejects cycles

ALTER TABLE sessions ADD COLUMN synthesized_project_id INTEGER DEFAULT NULL;
CREATE INDEX IF NOT EXISTS idx_sessions_synthesized_project_id ON sessions(synthesized_project_id);
