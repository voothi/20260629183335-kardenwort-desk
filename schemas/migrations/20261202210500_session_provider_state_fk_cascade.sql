-- 20261202210500_session_provider_state_fk_cascade.sql
-- Atomically rebuild session_provider_state with FOREIGN KEY (session_zid) REFERENCES sessions(zid) ON DELETE CASCADE

DROP TABLE IF EXISTS session_provider_state_new;

CREATE TABLE session_provider_state_new (
    session_zid TEXT NOT NULL,
    field TEXT NOT NULL CHECK(field IN ('active_text_provider', 'active_lemma_provider', 'active_provider')),
    value TEXT NOT NULL,
    PRIMARY KEY(session_zid, field),
    FOREIGN KEY (session_zid) REFERENCES sessions(zid) ON DELETE CASCADE
);

INSERT OR IGNORE INTO session_provider_state_new (session_zid, field, value)
SELECT sps.session_zid, sps.field, sps.value
FROM session_provider_state sps
WHERE sps.session_zid IN (SELECT zid FROM sessions WHERE deleted_at IS NULL);

DROP TABLE session_provider_state;

ALTER TABLE session_provider_state_new RENAME TO session_provider_state;
