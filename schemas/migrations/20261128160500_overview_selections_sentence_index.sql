-- 20261128160500_overview_selections_sentence_index.sql
-- Atomically upgrade overview_selections to composite PRIMARY KEY (session_zid, sentence_index, token_order)

DROP TABLE IF EXISTS overview_selections_new;

CREATE TABLE overview_selections_new (
    session_zid TEXT NOT NULL,
    sentence_index INTEGER NOT NULL DEFAULT 1,
    token_order INTEGER NOT NULL,
    selected INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_zid, sentence_index, token_order),
    FOREIGN KEY (session_zid) REFERENCES sessions(zid) ON DELETE CASCADE
);

INSERT OR IGNORE INTO overview_selections_new (session_zid, sentence_index, token_order, selected)
SELECT o.session_zid,
       COALESCE(
           (SELECT MIN(w.sentence_index) FROM words w
            WHERE w.session_zid = o.session_zid AND w.token_order = o.token_order),
           1
       ),
       o.token_order,
       o.selected
FROM overview_selections o;

DROP TABLE overview_selections;

ALTER TABLE overview_selections_new RENAME TO overview_selections;

CREATE INDEX IF NOT EXISTS idx_overview_selections_session ON overview_selections(session_zid);
