"""Phase 1 reproduction tests for Task 1.1: SQLite migrations and cache-free restore/init."""
import sqlite3
from pathlib import Path

import kardenwort_desk as desk
import kardenwort_reword as reword
from kardenwort_db import KardenwortDB


MAPPING_WITHOUT_TOKEN_ORDER = """[fields]
Quotation
WordSource
WordDestination
SentenceSourceIndex
SentenceSource
DeskSelected
[desk_columns]
WordSource=lemma
WordDestination=word_translation
SentenceSourceIndex=sentence_index
SentenceSource=sentence
DeskSelected=selected
"""


def _build_legacy_overview_db(db_path: Path, session_zid: str) -> None:
    """Create a real SQLite DB with legacy overview_selections(session_zid, token_order) and leftover temp table."""
    migrations_dir = Path(KardenwortDB._DEFAULT_MIGRATIONS_DIR)
    applied_before_new = sorted(
        p.name for p in migrations_dir.glob("*.sql")
        if p.name <= "20261116211500_clean_orphan_session_provider_state.sql"
    )
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE _migrations (filename TEXT PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
        )
        for name in applied_before_new:
            if name == "20260907042302_overview_selections.sql":
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS overview_selections (
                        session_zid TEXT NOT NULL,
                        token_order INTEGER NOT NULL,
                        selected INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (session_zid, token_order),
                        FOREIGN KEY (session_zid) REFERENCES sessions(zid) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_overview_selections_session ON overview_selections(session_zid);
                    """
                )
            else:
                sql_text = (migrations_dir / name).read_text(encoding="utf-8")
                conn.executescript(sql_text)
            conn.execute("INSERT INTO _migrations (filename) VALUES (?);", (name,))

        # Simulate an interrupted prior non-atomic rebuild leaving overview_selections_new behind
        conn.execute(
            """
            CREATE TABLE overview_selections_new (
                session_zid TEXT NOT NULL,
                sentence_index INTEGER NOT NULL DEFAULT 1,
                token_order INTEGER NOT NULL,
                selected INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (session_zid, sentence_index, token_order)
            );
            """
        )

        conn.execute(
            """
            INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text)
            VALUES (?, 'legacy', 'de', 'ru', 'single', 'Haus. Baum.');
            """,
            (session_zid,),
        )
        conn.execute(
            "INSERT INTO sentences (session_zid, sentence_index, sentence_source) VALUES (?, 1, 'Haus.');",
            (session_zid,),
        )
        conn.execute(
            "INSERT INTO sentences (session_zid, sentence_index, sentence_source) VALUES (?, 2, 'Baum.');",
            (session_zid,),
        )
        conn.execute(
            """
            INSERT INTO words (session_zid, sentence_index, token_order, quotation, lemma, word_destination)
            VALUES (?, 1, 0, 'Haus', 'Haus', 'дом'), (?, 2, 5, 'Baum', 'Baum', 'дерево');
            """,
            (session_zid, session_zid),
        )
        conn.execute(
            "INSERT INTO overview_selections (session_zid, token_order, selected) VALUES (?, 5, 1);",
            (session_zid,),
        )
        conn.commit()
    finally:
        conn.close()


def test_legacy_overview_selections_migration_atomic_with_leftover_temp_table(tmp_path):
    """Legacy 20260907042302 stays immutable and a new forward migration upgrades overview_selections atomically."""
    db_path = tmp_path / "legacy_overview.db"
    zid = "20261128161001"
    _build_legacy_overview_db(db_path, zid)

    db = KardenwortDB(db_path=db_path)
    result = db.run_migrations()

    assert result["ok"] is True
    assert len(result["applied"]) >= 1

    with db.get_connection(read_only=True) as conn:
        temp_exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='overview_selections_new';"
        ).fetchone()
        assert temp_exists is None

        table_info = conn.execute("PRAGMA table_info(overview_selections);").fetchall()
        cols = [row["name"] for row in table_info]
        pk_cols = [row["name"] for row in sorted((r for r in table_info if r["pk"] > 0), key=lambda r: r["pk"])]
        assert cols == ["session_zid", "sentence_index", "token_order", "selected"]
        assert pk_cols == ["session_zid", "sentence_index", "token_order"]

        rows = conn.execute(
            "SELECT session_zid, sentence_index, token_order, selected FROM overview_selections WHERE session_zid = ?;",
            (zid,),
        ).fetchall()
        assert [(r["session_zid"], r["sentence_index"], r["token_order"], r["selected"]) for r in rows] == [
            (zid, 2, 5, 1)
        ]

    legacy_sql = (Path(KardenwortDB._DEFAULT_MIGRATIONS_DIR) / "20260907042302_overview_selections.sql").read_text(
        encoding="utf-8"
    )
    assert "PRIMARY KEY (session_zid, token_order)" in legacy_sql
    assert "sentence_index INTEGER" not in legacy_sql


def test_in_place_backup_restore_runs_migrations_without_initialized_dbs_cache(tmp_path):
    """Restoring an older SQLite backup in place over an initialized DB path must still run pending migrations."""
    db_path = tmp_path / "kardenwort.db"
    resolved_paths = {"sqlite_db_path": db_path, "base_dir": tmp_path, "results_dir": tmp_path / "results"}

    # Initialize current DB
    _adapter1 = desk.SqliteStorageAdapter(resolved_paths=resolved_paths)

    # Create a backup DB missing the later provider_runtime_state migration
    backup_path = tmp_path / "backup_legacy.db"
    migrations_dir = Path(KardenwortDB._DEFAULT_MIGRATIONS_DIR)
    early_files = sorted(
        p.name for p in migrations_dir.glob("*.sql")
        if p.name < "20261108214133_provider_runtime_state.sql"
    )
    bconn = sqlite3.connect(str(backup_path))
    try:
        bconn.execute(
            "CREATE TABLE _migrations (filename TEXT PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
        )
        for name in early_files:
            bconn.executescript((migrations_dir / name).read_text(encoding="utf-8"))
            bconn.execute("INSERT INTO _migrations (filename) VALUES (?);", (name,))
        bconn.commit()
    finally:
        bconn.close()

    # Overwrite db_path IN PLACE (preserving inode and ctime on Windows) and drop WAL/SHM sidecars
    for sidecar in (Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if sidecar.exists():
            sidecar.unlink()
    backup_bytes = backup_path.read_bytes()
    with open(db_path, "wb") as handle:
        handle.write(backup_bytes)

    adapter2 = desk.SqliteStorageAdapter(resolved_paths=resolved_paths)
    with adapter2.db.get_connection(read_only=True) as conn:
        table_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='provider_runtime_state';"
        ).fetchone()
        assert table_row is not None

    assert not hasattr(desk.SqliteStorageAdapter, "_INITIALIZED_DBS")


def test_cross_process_restore_and_fingerprint_stable_without_token_order_cache(tmp_path):
    """restore_session omits synthetic TokenOrder and keeps canonical_sqlite_fingerprint identical across restarts."""
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(MAPPING_WITHOUT_TOKEN_ORDER, encoding="utf-8")
    db_path = tmp_path / "kardenwort.db"
    resolved_paths = {
        "sqlite_db_path": db_path,
        "anki_mapping_file": mapping_path,
        "base_dir": tmp_path,
        "results_dir": tmp_path / "results",
    }
    adapter = desk.SqliteStorageAdapter(resolved_paths=resolved_paths)
    zid = "20261128161002"

    # Save with TokenOrder header and sparse token orders (5 and 10)
    save_headers = ["TokenOrder", "Quotation", "WordSource", "WordDestination", "SentenceSourceIndex", "SentenceSource", "DeskSelected"]
    save_rows = [
        ["5", "Haus", "Haus", "дом", "1", "Haus.", "0"],
        ["10", "Baum", "Baum", "дерево", "2", "Baum.", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug="sparse-restart",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus. Baum.",
        headers=save_headers,
        data_rows=save_rows,
        sentences=[
            {"sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": "Дом."},
            {"sentence_index": 2, "sentence_source": "Baum.", "sentence_destination": "Дерево."},
        ],
        zid=zid,
    )

    restored_before = adapter.restore_session(zid)
    assert "TokenOrder" not in restored_before["headers"]
    manifest_headers, manifest_rows = reword.restored_manifest_rows(restored_before)
    assert "TokenOrder" in manifest_headers
    assert [row[manifest_headers.index("TokenOrder")] for row in manifest_rows] == ["5", "10"]
    fp_before = desk.canonical_sqlite_fingerprint(restored_before)

    # Mutate extra_fields on a word, then simulate a fresh process / new adapter
    words = adapter.db.get_words_by_session(zid)
    adapter.db.update_word(words[0]["id"], {"extra_fields": {}})

    fresh_adapter = desk.SqliteStorageAdapter(resolved_paths=resolved_paths)
    restored_after = fresh_adapter.restore_session(zid)
    assert restored_after["headers"] == restored_before["headers"]
    assert "TokenOrder" not in restored_after["headers"]
    fp_after = desk.canonical_sqlite_fingerprint(restored_after)
    assert fp_after == fp_before

    # Verify canonical_sqlite_rows sorts using restored["words"] even when headers omit TokenOrder
    shuffled = dict(restored_after)
    shuffled["words"] = list(reversed(restored_after["words"]))
    shuffled["data_rows"] = list(reversed(restored_after["data_rows"]))
    canonical_rows = desk.canonical_sqlite_rows(shuffled)
    lemma_idx = restored_after["headers"].index("WordSource")
    assert [row[lemma_idx] for row in canonical_rows] == ["Haus", "Baum"]

    assert not hasattr(KardenwortDB, "_TOKEN_ORDER_HEADER_SESSIONS")


def test_kardenwort_db_canonicalizes_absolute_path_with_dotdot(tmp_path):
    """KardenwortDB.__init__ must canonicalize absolute paths containing '..' via Path.resolve()."""
    sub = tmp_path / "nested"
    sub.mkdir()
    raw_path = sub / ".." / "kardenwort.db"
    db = KardenwortDB(db_path=raw_path)
    assert db.db_path == (tmp_path / "kardenwort.db").resolve()
