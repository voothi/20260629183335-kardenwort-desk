-- 20261209120000_cleanup_legacy_overview_and_orphan_synthesized.sql
-- Forward-only cleanup for:
--   1. H3: Already-adapted sessions with orphaned overview_selections left at sentence_index = 0
--      when sentences/words no longer have sentence_index = 0 and sentence_index = 1 exists.
--   2. H6: Orphaned synthesized_project_id sessions whose owning project was hard-deleted or soft-deleted.

-- 1. Promote orphaned overview_selections from sentence_index = 0 -> 1 for already-adapted sessions
INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected)
SELECT o.session_zid, 1, o.token_order, o.selected
FROM overview_selections o
WHERE o.sentence_index = 0
  AND NOT EXISTS (
      SELECT 1 FROM sentences s
      WHERE s.session_zid = o.session_zid AND s.sentence_index = 0
  )
  AND NOT EXISTS (
      SELECT 1 FROM words w
      WHERE w.session_zid = o.session_zid AND w.sentence_index = 0
  )
  AND EXISTS (
      SELECT 1 FROM sentences s1
      WHERE s1.session_zid = o.session_zid AND s1.sentence_index = 1
  )
ON CONFLICT(session_zid, sentence_index, token_order) DO UPDATE SET
    selected = MAX(overview_selections.selected, excluded.selected);

DELETE FROM overview_selections
WHERE sentence_index = 0
  AND NOT EXISTS (
      SELECT 1 FROM sentences s
      WHERE s.session_zid = overview_selections.session_zid AND s.sentence_index = 0
  )
  AND NOT EXISTS (
      SELECT 1 FROM words w
      WHERE w.session_zid = overview_selections.session_zid AND w.sentence_index = 0
  )
  AND EXISTS (
      SELECT 1 FROM sentences s1
      WHERE s1.session_zid = overview_selections.session_zid AND s1.sentence_index = 1
  );

-- 2. Hard-delete synthesized snapshot sessions whose owning project no longer exists
DELETE FROM sessions
WHERE synthesized_project_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1 FROM projects p WHERE p.id = sessions.synthesized_project_id
  );

-- 3. Soft-delete synthesized snapshot sessions whose owning project is soft-deleted
UPDATE sessions
SET deleted_at = COALESCE(
    (SELECT p.deleted_at FROM projects p WHERE p.id = sessions.synthesized_project_id),
    CURRENT_TIMESTAMP
)
WHERE synthesized_project_id IS NOT NULL
  AND deleted_at IS NULL
  AND EXISTS (
      SELECT 1 FROM projects p
      WHERE p.id = sessions.synthesized_project_id AND p.deleted_at IS NOT NULL
  );
