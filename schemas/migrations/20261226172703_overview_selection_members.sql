-- 20261226172703_overview_selection_members.sql
-- Persist exact constituent Overview membership with verifiable parent member_count

ALTER TABLE overview_selections ADD COLUMN member_count INTEGER NOT NULL DEFAULT 0 CHECK (member_count >= 0);

CREATE TABLE IF NOT EXISTS overview_selection_members (
    session_zid TEXT NOT NULL,
    sentence_index INTEGER NOT NULL,
    token_order INTEGER NOT NULL,
    target_lemma TEXT NOT NULL,
    PRIMARY KEY (session_zid, sentence_index, token_order, target_lemma),
    FOREIGN KEY (session_zid, sentence_index, token_order)
        REFERENCES overview_selections(session_zid, sentence_index, token_order)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_overview_selection_members_session
    ON overview_selection_members(session_zid);
