import os
import sys
import json
import sqlite3
import pytest
from pathlib import Path
from datetime import datetime, timezone

# Add project root to sys.path
root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

from kardenwort_db import (
    KardenwortDB,
    KardenwortConnection,
    QueryExecutionError,
    QuerySecurityError,
)


@pytest.fixture
def temp_db(tmp_path):
    """Fixture providing a fresh KardenwortDB instance with migration directory."""
    db_file = tmp_path / "data" / "test_kardenwort.db"
    migrations_dir = root_dir / "schemas" / "migrations"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)

    db = KardenwortDB(
        db_path=db_file,
        migrations_dir=migrations_dir,
        resolved_paths={"results_dir": results_dir},
    )
    return db


# ---------------------------------------------------------------------------
def test_status_survives_wal_disposal_during_metadata_read(temp_db, monkeypatch):
    owner = temp_db.get_connection()
    owner.execute('CREATE TABLE metadata_probe (value TEXT)')
    owner.execute("INSERT INTO metadata_probe VALUES ('retained')")
    owner.commit()
    assert temp_db.wal_path.exists()
    exists = Path.exists

    def observed_exists(path):
        result = exists(path)
        if path == temp_db.wal_path and result:
            # Close the real last SQLite owner after an optional existence probe.
            owner.close()
        return result

    monkeypatch.setattr(Path, 'exists', observed_exists)
    try:
        status = temp_db.get_status()
        assert status['ok'] is True
        assert status['tables']['metadata_probe'] == 1
        assert status['wal_size_bytes'] >= 0
    finally:
        owner.close()


# Section 1: Database Initialization & Pragmas
# ---------------------------------------------------------------------------
def test_db_init_and_pragmas(temp_db):
    """Verify WAL mode, normal synchronous, busy timeout, and foreign keys on connection."""
    conn = temp_db.get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode;")
        assert cursor.fetchone()[0].lower() == "wal"

        cursor.execute("PRAGMA synchronous;")
        # NORMAL synchronous is 1
        assert cursor.fetchone()[0] in (1, "NORMAL", "normal")

        cursor.execute("PRAGMA foreign_keys;")
        assert cursor.fetchone()[0] == 1

        cursor.execute("PRAGMA busy_timeout;")
        assert cursor.fetchone()[0] == temp_db.busy_timeout_ms
        cursor.close()
    finally:
        conn.close()


def test_transaction_context_manager(temp_db):
    """Verify atomic transaction block with context manager."""
    temp_db.run_migrations()

    # Successful insert inside context manager
    with temp_db.get_connection() as conn:
        conn.execute("INSERT INTO sessions (zid, slug, source_language, source_raw_text) VALUES ('20260821000001', 's1', 'en', 'Hello');")

    sess = temp_db.get_session("20260821000001")
    assert sess is not None
    assert sess["slug"] == "s1"

    # Transaction helper
    with temp_db.transaction() as conn:
        conn.execute("INSERT INTO sessions (zid, slug, source_language, source_raw_text) VALUES ('20260821000002', 's2', 'en', 'World');")

    sess2 = temp_db.get_session("20260821000002")
    assert sess2 is not None
    assert sess2["slug"] == "s2"


def test_transaction_rollback_on_error(temp_db):
    """Verify automatic transaction rollback when an exception occurs inside context block."""
    temp_db.run_migrations()

    # Pre-populate session
    temp_db.insert_session({"zid": "20260821100001", "slug": "base", "source_language": "de", "source_raw_text": "Hallo"})

    # Attempt transaction that fails halfway
    with pytest.raises(ValueError):
        with temp_db.get_connection() as conn:
            conn.execute("INSERT INTO sessions (zid, slug, source_language, source_raw_text) VALUES ('20260821100002', 'should_rollback', 'de', 'Test');")
            raise ValueError("Simulated unexpected failure during processing")

    # The uncommitted session must not exist
    assert temp_db.get_session("20260821100002") is None
    # The pre-populated session must remain intact
    assert temp_db.get_session("20260821100001") is not None


# ---------------------------------------------------------------------------
# Section 2: Migration Runner & _migrations Tracking
# ---------------------------------------------------------------------------
def test_concurrent_migration_runners_recheck_after_writer_lock(tmp_path, monkeypatch):
    """Both runners discover pending DDL; only its transaction owner applies it."""
    import threading
    from tests.thread_support import Worker, finish_workers

    migrations = tmp_path / 'migrations'
    migrations.mkdir()
    script = migrations / '001_once.sql'
    script.write_text('CREATE TABLE witnesses (value TEXT); INSERT INTO witnesses VALUES (\'once\');', encoding='utf-8')
    readers = threading.Barrier(2, timeout=5)
    original_read = Path.read_text

    def synchronized_read(path, *args, **kwargs):
        content = original_read(path, *args, **kwargs)
        if path == script:
            readers.wait()
        return content

    monkeypatch.setattr(Path, 'read_text', synchronized_read)
    databases = [KardenwortDB(tmp_path / 'shared.db', migrations_dir=migrations) for _ in range(2)]
    workers = [Worker(database.run_migrations) for database in databases]
    results = finish_workers(workers)
    assert all(result['ok'] and result['total_applied'] == 1 for result in results)
    assert sorted(len(result['applied']) for result in results) == [0, 1]
    assert sorted(len(result['already_applied']) for result in results) == [0, 1]
    with databases[0].get_connection(read_only=True) as connection:
        assert [tuple(row) for row in connection.execute('SELECT * FROM witnesses')] == [('once',)]
        assert connection.execute('SELECT COUNT(*) FROM _migrations').fetchone()[0] == 1


def test_migration_runner_initial_schema(temp_db):
    """Verify deterministic migration execution and _migrations table recording."""
    res = temp_db.run_migrations()
    assert res["ok"] is True
    assert "20260820173633_initial_schema.sql" in res["applied"]
    assert res["total_applied"] >= 1

    # Check status
    status = temp_db.get_status()
    assert status["ok"] is True
    assert "20260820173633_initial_schema.sql" in status["migrations_applied"]
    assert "sessions" in status["tables"]
    assert "sentences" in status["tables"]
    assert "words" in status["tables"]
    assert "_migrations" in status["tables"]

    # Running migrations again should skip already applied migrations without error
    res_second = temp_db.run_migrations()
    assert res_second["ok"] is True
    assert len(res_second["applied"]) == 0
    assert "20260820173633_initial_schema.sql" in res_second["already_applied"]


def test_migration_runner_custom_scripts(tmp_path):
    """Verify sequential execution in alphabetical order for custom migrations."""
    db_file = tmp_path / "custom.db"
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir(parents=True, exist_ok=True)

    # Write 001 and 002 migration files
    (mig_dir / "001_alpha.sql").write_text("CREATE TABLE alpha (id INTEGER PRIMARY KEY, name TEXT);", encoding="utf-8")
    (mig_dir / "002_beta.sql").write_text("CREATE TABLE beta (id INTEGER PRIMARY KEY, alpha_id INTEGER REFERENCES alpha(id));", encoding="utf-8")

    db = KardenwortDB(db_path=db_file, migrations_dir=mig_dir)
    res = db.run_migrations()
    assert res["ok"] is True
    assert res["applied"] == ["001_alpha.sql", "002_beta.sql"]

    status = db.get_status()
    assert "alpha" in status["tables"]
    assert "beta" in status["tables"]


def test_migration_runner_failure_rollback(tmp_path):
    """Verify failed migration rolls back cleanly without recording into _migrations."""
    db_file = tmp_path / "fail.db"
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir(parents=True, exist_ok=True)

    (mig_dir / "001_good.sql").write_text("CREATE TABLE good (id INT PRIMARY KEY);", encoding="utf-8")
    (mig_dir / "002_bad.sql").write_text("CREATE TABLE bad (id INT PRIMARY KEY); SYNTAX ERROR INVALID SQL;", encoding="utf-8")

    db = KardenwortDB(db_path=db_file, migrations_dir=mig_dir)
    with pytest.raises(QueryExecutionError):
        db.run_migrations()

    status = db.get_status()
    assert "001_good.sql" in status["migrations_applied"]
    assert "002_bad.sql" not in status["migrations_applied"]
    assert "good" in status["tables"]
    assert "bad" not in status["tables"]


# ---------------------------------------------------------------------------
# Section 3: Normalized Relational CRUD & Foreign Key Cascading
# ---------------------------------------------------------------------------
def test_crud_sessions(temp_db):
    """Test insert, read, list, update, and delete on sessions."""
    temp_db.run_migrations()

    sess_data = {
        "zid": "20260821120000",
        "slug": "kafka-verwandlung",
        "source_language": "de",
        "target_language": "en",
        "text_mode": "multi",
        "source_raw_text": "Als Gregor Samsa eines Morgens erwachte...",
    }

    zid = temp_db.insert_session(sess_data)
    assert zid == "20260821120000"

    # Get session
    retrieved = temp_db.get_session("20260821120000")
    assert retrieved is not None
    assert retrieved["slug"] == "kafka-verwandlung"
    assert retrieved["source_language"] == "de"
    assert retrieved["text_mode"] == "multi"

    # List sessions
    sessions_list = temp_db.list_sessions()
    assert len(sessions_list) == 1
    assert sessions_list[0]["zid"] == "20260821120000"

    # Update session
    updated = temp_db.update_session("20260821120000", {"slug": "kafka-metamorphosis", "target_language": "fr"})
    assert updated is True

    retrieved2 = temp_db.get_session("20260821120000")
    assert retrieved2["slug"] == "kafka-metamorphosis"
    assert retrieved2["target_language"] == "fr"

    # Delete session
    deleted = temp_db.delete_session("20260821120000")
    assert deleted is True
    assert temp_db.get_session("20260821120000") is None


def test_crud_sentences_and_words_with_json_extra(temp_db):
    """Test insert, query, update of sentences and words with JSON extra_fields serialization."""
    temp_db.run_migrations()

    sess_zid = "20260821130000"
    temp_db.insert_session({
        "zid": sess_zid,
        "slug": "ein-beispiel",
        "source_language": "de",
        "target_language": "en",
        "source_raw_text": "Das ist ein schöner Tag.",
    })

    # Insert sentence
    temp_db.insert_sentence({
        "session_zid": sess_zid,
        "sentence_index": 0,
        "sentence_source": "Das ist ein schöner Tag.",
        "sentence_destination": "That is a beautiful day.",
        "sentence_source_ipa": "das ɪst aɪn ˈʃøːnɐ taːk",
    })

    sentences = temp_db.get_sentences_by_session(sess_zid)
    assert len(sentences) == 1
    assert sentences[0]["sentence_source"] == "Das ist ein schöner Tag."

    # Insert words with extra_fields dict
    extra_dict = {"anki_note_id": 12345678, "custom_tag": "A1", "morphemes": ["schön", "er"]}
    word_id = temp_db.insert_word({
        "session_zid": sess_zid,
        "sentence_index": 0,
        "token_order": 3,
        "quotation": "schöner",
        "inflected_form": "schöner",
        "lemma": "schön",
        "pos": "ADJ",
        "morphology": "Pos|Masc|Nom|Sg",
        "ipa": "ˈʃøːnɐ",
        "word_destination": "beautiful",
        "classification_goethe": "A1",
        "extra_fields": extra_dict,
    })
    assert word_id > 0

    # Retrieve word and verify JSON deserialization
    retrieved_word = temp_db.get_word(word_id, parse_json=True)
    assert retrieved_word is not None
    assert retrieved_word["quotation"] == "schöner"
    assert retrieved_word["lemma"] == "schön"
    assert isinstance(retrieved_word["extra_fields"], dict)
    assert retrieved_word["extra_fields"]["anki_note_id"] == 12345678
    assert retrieved_word["extra_fields"]["morphemes"] == ["schön", "er"]

    # Update word
    upd_ok = temp_db.update_word(word_id, {"selected": 1, "leitner_box": 2})
    assert upd_ok is True
    updated_word = temp_db.get_word(word_id)
    assert updated_word["selected"] == 1
    assert updated_word["leitner_box"] == 2


def test_cascading_deletion(temp_db):
    """Verify that deleting a session cleanly cascades and removes associated sentences and words."""
    temp_db.run_migrations()

    sess_zid = "20260821140000"
    temp_db.insert_session({
        "zid": sess_zid,
        "slug": "cascade-test",
        "source_language": "en",
        "source_raw_text": "Apple is good. Banana is sweet.",
    })

    # Insert 2 sentences
    temp_db.insert_sentences([
        {"session_zid": sess_zid, "sentence_index": 0, "sentence_source": "Apple is good."},
        {"session_zid": sess_zid, "sentence_index": 1, "sentence_source": "Banana is sweet."},
    ])

    # Insert words for both sentences
    temp_db.insert_words([
        {"session_zid": sess_zid, "sentence_index": 0, "token_order": 0, "quotation": "Apple", "lemma": "apple"},
        {"session_zid": sess_zid, "sentence_index": 0, "token_order": 1, "quotation": "is", "lemma": "be"},
        {"session_zid": sess_zid, "sentence_index": 1, "token_order": 0, "quotation": "Banana", "lemma": "banana"},
    ])

    # Verify counts before deletion
    status_before = temp_db.get_status()
    assert status_before["tables"]["sessions"] == 1
    assert status_before["tables"]["sentences"] == 2
    assert status_before["tables"]["words"] == 3

    # Delete session
    del_ok = temp_db.delete_session(sess_zid)
    assert del_ok is True

    # Verify cascading deletion
    status_after = temp_db.get_status()
    assert status_after["tables"]["sessions"] == 0
    assert status_after["tables"]["sentences"] == 0
    assert status_after["tables"]["words"] == 0

    # Foreign key check should be completely clean
    integrity = temp_db.check_integrity()
    assert integrity["ok"] is True
    assert integrity["foreign_key_violations"] == []


def test_case_insensitive_queries_collate_nocase(temp_db):
    """Verify case-insensitive search on lemma and quotation backed by COLLATE NOCASE indexes."""
    temp_db.run_migrations()

    sess_zid = "20260821150000"
    temp_db.insert_session({
        "zid": sess_zid,
        "slug": "case-test",
        "source_language": "de",
        "source_raw_text": "Haus haus HAUS",
    })
    temp_db.insert_sentence({
        "session_zid": sess_zid,
        "sentence_index": 0,
        "sentence_source": "Haus haus HAUS",
    })
    temp_db.insert_words([
        {"session_zid": sess_zid, "sentence_index": 0, "token_order": 0, "quotation": "Haus", "lemma": "Haus"},
        {"session_zid": sess_zid, "sentence_index": 0, "token_order": 1, "quotation": "haus", "lemma": "haus"},
        {"session_zid": sess_zid, "sentence_index": 0, "token_order": 2, "quotation": "HAUS", "lemma": "HAUS"},
    ])

    # Query with lowercase 'haus'
    res_lower = temp_db.find_words_by_lemma("haus")
    assert len(res_lower) == 3

    # Query with uppercase 'HAUS'
    res_upper = temp_db.find_words_by_lemma("HAUS")
    assert len(res_upper) == 3

    # Query quotation with mixed case 'HaUs'
    res_quot = temp_db.find_words_by_quotation("HaUs")
    assert len(res_quot) == 3


def test_session_bundle_atomic_save_and_retrieve(temp_db):
    """Verify atomic bundle saving and retrieval."""
    temp_db.run_migrations()

    sess_zid = "20260821160000"
    session_data = {
        "zid": sess_zid,
        "slug": "bundle-test",
        "source_language": "en",
        "target_language": "de",
        "source_raw_text": "Quick test.",
    }
    sentences_data = [
        {"sentence_index": 0, "sentence_source": "Quick test.", "sentence_destination": "Schneller Test."}
    ]
    words_data = [
        {"sentence_index": 0, "token_order": 0, "quotation": "Quick", "lemma": "quick", "pos": "ADJ", "extra_fields": {"tag": "fast"}},
        {"sentence_index": 0, "token_order": 1, "quotation": "test", "lemma": "test", "pos": "NOUN", "extra_fields": {"tag": "exam"}},
    ]

    bundle_zid = temp_db.save_session_bundle(session_data, sentences_data, words_data)
    assert bundle_zid == sess_zid

    bundle = temp_db.get_session_bundle(sess_zid)
    assert bundle is not None
    assert bundle["session"]["slug"] == "bundle-test"
    assert len(bundle["sentences"]) == 1
    assert bundle["sentences"][0]["sentence_destination"] == "Schneller Test."
    assert len(bundle["words"]) == 2
    assert bundle["words"][0]["extra_fields"] == {"tag": "fast"}
    assert bundle["words"][1]["extra_fields"] == {"tag": "exam"}


def test_concurrent_readers_and_writer_under_wal(temp_db):
    """Verify concurrency resilience under WAL mode: readers do not block writers and vice versa."""
    import threading

    temp_db.run_migrations()
    sess_zid = "20260821170000"
    temp_db.insert_session({
        "zid": sess_zid,
        "slug": "concurrency",
        "source_language": "en",
        "source_raw_text": "Concurrent test.",
    })
    temp_db.insert_sentence({
        "session_zid": sess_zid,
        "sentence_index": 0,
        "sentence_source": "Concurrent test.",
    })

    errors = []

    def reader_worker():
        try:
            for _ in range(25):
                res = temp_db.query_readonly("SELECT count(*) as cnt FROM sessions WHERE zid = ?;", (sess_zid,))
                assert res[0]["cnt"] == 1
        except Exception as e:
            errors.append(e)

    def writer_worker():
        try:
            for i in range(25):
                temp_db.insert_word({
                    "session_zid": sess_zid,
                    "sentence_index": 0,
                    "token_order": i,
                    "quotation": f"word{i}",
                    "lemma": f"word{i}",
                })
        except Exception as e:
            errors.append(e)

    threads = [
        threading.Thread(target=reader_worker),
        threading.Thread(target=reader_worker),
        threading.Thread(target=writer_worker),
        threading.Thread(target=reader_worker),
    ]

    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0
    words = temp_db.get_words_by_session(sess_zid)
    assert len(words) == 25


def test_get_session_bundle_single_connection(temp_db):
    """Verify that get_session_bundle retrieves all items within exactly one connection."""
    temp_db.run_migrations()
    sess_zid = "20260823021500"
    session_data = {"zid": sess_zid, "slug": "atomic-bundle", "source_language": "en"}
    sentences_data = [{"sentence_index": 0, "sentence_source": "Fast test."}]
    words_data = [{"sentence_index": 0, "token_order": 0, "quotation": "Fast", "lemma": "fast"}]
    temp_db.save_session_bundle(session_data, sentences_data, words_data)

    connection_count = 0
    orig_get_connection = temp_db.get_connection

    def counting_get_connection(*args, **kwargs):
        nonlocal connection_count
        connection_count += 1
        return orig_get_connection(*args, **kwargs)

    temp_db.get_connection = counting_get_connection

    bundle = temp_db.get_session_bundle(sess_zid)
    assert bundle is not None
    assert bundle["session"]["slug"] == "atomic-bundle"
    assert len(bundle["sentences"]) == 1
    assert len(bundle["words"]) == 1
    assert connection_count == 1

    connection_count = 0
    missing = temp_db.get_session_bundle("non_existent_zid")
    assert missing is None
    assert connection_count == 1


def test_wal_pragma_optimization(temp_db):
    """Verify that PRAGMA journal_mode=WAL is executed once and cached via _wal_initialized."""
    assert temp_db._wal_initialized is False
    conn1 = temp_db.get_connection(read_only=False)
    conn1.close()
    assert temp_db._wal_initialized is True

    conn_ro = temp_db.get_connection(read_only=True)
    conn_ro.close()
    assert temp_db._wal_initialized is True


def test_word_provenance_round_trip(temp_db):
    """Verify round-trip write and read for word_provenance via insert_words and batch_update_words."""
    temp_db.run_migrations()
    sess_zid = "20260830225500"
    temp_db.insert_session({
        "zid": sess_zid,
        "slug": "prov-word-test",
        "source_language": "en",
        "source_raw_text": "Apple tree.",
    })
    temp_db.insert_sentence({
        "session_zid": sess_zid,
        "sentence_index": 1,
        "sentence_source": "Apple tree.",
    })
    temp_db.insert_words([
        {
            "session_zid": sess_zid,
            "sentence_index": 1,
            "token_order": 0,
            "quotation": "Apple",
            "lemma": "apple",
            "word_destination": "яблоко",
            "word_provenance": "live:argos",
        },
        {
            "session_zid": sess_zid,
            "sentence_index": 1,
            "token_order": 1,
            "quotation": "tree",
            "lemma": "tree",
            "word_destination": "дерево",
            "word_provenance": "corpus:wordfill:20260101120000",
        },
    ])

    words = temp_db.get_words_by_session(sess_zid)
    assert len(words) == 2
    assert words[0]["word_provenance"] == "live:argos"
    assert words[1]["word_provenance"] == "corpus:wordfill:20260101120000"

    # Batch update word_provenance
    temp_db.batch_update_words(
        sess_zid,
        [
            {
                "sentence_index": 1,
                "token_order": 0,
                "updates": {"word_destination": "яблочко", "word_provenance": "live:google"},
            }
        ],
    )
    updated_words = temp_db.get_words_by_session(sess_zid)
    assert updated_words[0]["word_destination"] == "яблочко"
    assert updated_words[0]["word_provenance"] == "live:google"


def test_text_provenance_round_trip(temp_db):
    """Verify round-trip write and read for text_provenance via insert_sentences and get_sentences_by_session."""
    temp_db.run_migrations()
    sess_zid = "20260830225501"
    temp_db.insert_session({
        "zid": sess_zid,
        "slug": "prov-sent-test",
        "source_language": "en",
        "source_raw_text": "Hello world.",
    })
    temp_db.insert_sentences([
        {
            "session_zid": sess_zid,
            "sentence_index": 1,
            "sentence_source": "Hello world.",
            "sentence_destination": "Привет мир.",
            "text_provenance": "live:argos",
        }
    ])

    sents = temp_db.get_sentences_by_session(sess_zid)
    assert len(sents) == 1
    assert sents[0]["sentence_destination"] == "Привет мир."
    assert sents[0]["text_provenance"] == "live:argos"

    bundle = temp_db.get_session_bundle(sess_zid)
    assert bundle is not None
    assert bundle["sentences"][0]["text_provenance"] == "live:argos"


def test_pre_migration_simulation_returns_none_provenance(temp_db):
    """Verify that rows without provenance values return None gracefully."""
    temp_db.run_migrations()
    sess_zid = "20260830225502"
    temp_db.insert_session({
        "zid": sess_zid,
        "slug": "pre-mig-test",
        "source_language": "en",
        "source_raw_text": "Old session.",
    })
    temp_db.insert_sentence({
        "session_zid": sess_zid,
        "sentence_index": 1,
        "sentence_source": "Old session.",
        "sentence_destination": "Старая сессия.",
    })
    temp_db.insert_word({
        "session_zid": sess_zid,
        "sentence_index": 1,
        "token_order": 0,
        "quotation": "Old",
        "lemma": "old",
        "word_destination": "старый",
    })

    sents = temp_db.get_sentences_by_session(sess_zid)
    words = temp_db.get_words_by_session(sess_zid)
    assert sents[0].get("text_provenance") is None
    assert words[0].get("word_provenance") is None


def test_worker_status_round_trip(temp_db):
    """Verify set_worker_status -> get_worker_status round-trip for all lifecycle statuses."""
    temp_db.run_migrations()
    sess_zid = "20260830230001"
    temp_db.insert_session({
        "zid": sess_zid,
        "slug": "worker-status-test",
        "source_language": "en",
        "source_raw_text": "Liveness test text.",
    })

    # Initially null status
    initial_st = temp_db.get_worker_status(sess_zid)
    assert initial_st == {
        "worker_status": None,
        "worker_started_at": None,
        "worker_heartbeat_at": None,
        "worker_finished_at": None,
    }

    # Running
    t_start = "2026-08-30T22:48:10.000000+00:00"
    temp_db.set_worker_status(sess_zid, "running", started_at=t_start)
    st = temp_db.get_worker_status(sess_zid)
    assert st["worker_status"] == "running"
    assert st["worker_started_at"] == t_start
    assert st["worker_finished_at"] is None

    # Finished
    t_fin = "2026-08-30T22:48:15.000000+00:00"
    temp_db.set_worker_status(sess_zid, "finished", finished_at=t_fin)
    st = temp_db.get_worker_status(sess_zid)
    assert st["worker_status"] == "finished"
    assert st["worker_started_at"] == t_start
    assert st["worker_finished_at"] == t_fin

    # Failed
    t_fail = "2026-08-30T22:48:20.000000+00:00"
    temp_db.set_worker_status(sess_zid, "failed", finished_at=t_fail)
    st = temp_db.get_worker_status(sess_zid)
    assert st["worker_status"] == "failed"
    assert st["worker_finished_at"] == t_fail


def test_update_worker_heartbeat_isolated(temp_db):
    """Verify update_worker_heartbeat updates worker_heartbeat_at without modifying other columns."""
    temp_db.run_migrations()
    sess_zid = "20260830230002"
    temp_db.insert_session({
        "zid": sess_zid,
        "slug": "worker-hb-test",
        "source_language": "en",
        "source_raw_text": "Heartbeat isolation test.",
    })

    t_start = "2026-08-30T22:48:10.000000+00:00"
    temp_db.set_worker_status(sess_zid, "running", started_at=t_start)

    t_hb = "2026-08-30T22:48:12.500000+00:00"
    temp_db.update_worker_heartbeat(sess_zid, heartbeat_at=t_hb)

    st = temp_db.get_worker_status(sess_zid)
    assert st["worker_status"] == "running"
    assert st["worker_started_at"] == t_start
    assert st["worker_heartbeat_at"] == t_hb
    assert st["worker_finished_at"] is None


def test_get_worker_status_pre_migration_simulation(tmp_path):
    """Verify get_worker_status returns all-None dict for pre-migration schema (missing worker columns)."""
    import sqlite3
    db_file = tmp_path / "legacy.db"
    # Create baseline sessions table without worker status columns
    conn = sqlite3.connect(db_file)
    conn.execute("""
        CREATE TABLE sessions (
            zid TEXT PRIMARY KEY,
            slug TEXT NOT NULL,
            source_language TEXT NOT NULL,
            target_language TEXT NOT NULL DEFAULT '',
            text_mode TEXT NOT NULL DEFAULT 'single',
            source_raw_text TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            deleted_at TIMESTAMP DEFAULT NULL
        );
    """)
    conn.execute("INSERT INTO sessions (zid, slug, source_language, source_raw_text) VALUES ('legacy_001', 'legacy-slug', 'en', 'Legacy text');")
    conn.commit()
    conn.close()

    legacy_db = KardenwortDB(db_path=db_file)
    res = legacy_db.get_worker_status("legacy_001")
    assert res == {
        "worker_status": None,
        "worker_started_at": None,
        "worker_heartbeat_at": None,
        "worker_finished_at": None,
    }

    # Missing session also returns all-None dict
    missing_res = legacy_db.get_worker_status("non_existent_zid")
    assert missing_res == {
        "worker_status": None,
        "worker_started_at": None,
        "worker_heartbeat_at": None,
        "worker_finished_at": None,
    }


def test_gender_and_pos_persistence_and_restore(temp_db):
    """Verify pos and gender storage, retrieval, batch update, and session bundle round-trip."""
    temp_db.run_migrations()

    sess_zid = "20260912170000"
    session_record = {
        "zid": sess_zid,
        "slug": "test-gender-pos",
        "source_language": "de",
        "target_language": "ru",
        "source_raw_text": "Der Tisch ist schön. Die Tür geht auf.",
    }
    temp_db.insert_session(session_record)

    temp_db.insert_sentence({
        "session_zid": sess_zid,
        "sentence_index": 0,
        "sentence_source": "Der Tisch ist schön.",
        "sentence_destination": "Стол красивый.",
    })

    # 1. Insert words with pos and gender
    w1_id = temp_db.insert_word({
        "session_zid": sess_zid,
        "sentence_index": 0,
        "token_order": 1,
        "quotation": "Tisch",
        "inflected_form": "Tisch",
        "lemma": "Tisch",
        "pos": "n.",
        "gender": "m",
    })
    w2_id = temp_db.insert_word({
        "session_zid": sess_zid,
        "sentence_index": 0,
        "token_order": 2,
        "quotation": "ist",
        "inflected_form": "ist",
        "lemma": "sein",
        "pos": "v.",
        "gender": "",
    })

    # 2. Retrieve words and check pos/gender fields
    w1 = temp_db.get_word(w1_id)
    assert w1["pos"] == "n."
    assert w1["gender"] == "m"

    w2 = temp_db.get_word(w2_id)
    assert w2["pos"] == "v."
    assert w2["gender"] in ("", None)

    # 3. Direct update_word
    temp_db.update_word(w1_id, {"gender": "n"})
    w1_upd = temp_db.get_word(w1_id)
    assert w1_upd["gender"] == "n"

    # 4. Batch update words with field mapping alias (e.g. wordsourcegender)
    temp_db.batch_update_words(
        session_zid=sess_zid,
        updates_list=[
            {"id": w1_id, "updates": {"wordsourcegender": "m", "wordsourcepos": "n."}},
            {"id": w2_id, "updates": {"gender": None, "pos": "v."}},
        ],
    )
    w1_batch = temp_db.get_word(w1_id)
    assert w1_batch["gender"] == "m"
    assert w1_batch["pos"] == "n."

    # 5. Session bundle save & restore parity
    bundle_sess_zid = "20260912170001"
    temp_db.save_session_bundle(
        session={
            "zid": bundle_sess_zid,
            "slug": "bundle-test",
            "source_language": "de",
            "target_language": "en",
            "source_raw_text": "Das Haus",
        },
        sentences=[{
            "session_zid": bundle_sess_zid,
            "sentence_index": 0,
            "sentence_source": "Das Haus",
        }],
        words=[{
            "session_zid": bundle_sess_zid,
            "sentence_index": 0,
            "token_order": 1,
            "quotation": "Haus",
            "lemma": "Haus",
            "pos": "n.",
            "gender": "n",
        }],
    )

    bundle = temp_db.get_session_bundle(bundle_sess_zid)
    assert bundle is not None
    assert len(bundle["words"]) == 1
    assert bundle["words"][0]["lemma"] == "Haus"
    assert bundle["words"][0]["pos"] == "n."
    assert bundle["words"][0]["gender"] == "n"


def test_gender_migration_on_legacy_db(tmp_path):
    """Verify running migrations on a legacy database adds the gender column properly."""
    import sqlite3
    db_file = tmp_path / "legacy_migration.db"

    # Create schema without gender column (baseline)
    conn = sqlite3.connect(db_file)
    conn.execute("""
        CREATE TABLE _migrations (
            filename TEXT PRIMARY KEY,
            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.execute("""
        CREATE TABLE sessions (
            zid TEXT PRIMARY KEY,
            slug TEXT NOT NULL,
            source_language TEXT NOT NULL,
            target_language TEXT NOT NULL DEFAULT '',
            text_mode TEXT NOT NULL DEFAULT 'single',
            source_raw_text TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            deleted_at TIMESTAMP DEFAULT NULL
        );
    """)
    conn.execute("""
        CREATE TABLE sentences (
            session_zid TEXT NOT NULL,
            sentence_index INTEGER NOT NULL,
            sentence_source TEXT NOT NULL,
            sentence_destination TEXT,
            sentence_destination2 TEXT,
            sentence_source_ipa TEXT,
            sentence_source_audio TEXT,
            text_provenance TEXT,
            PRIMARY KEY (session_zid, sentence_index)
        );
    """)
    conn.execute("""
        CREATE TABLE words (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_zid TEXT NOT NULL,
            sentence_index INTEGER NOT NULL,
            token_order INTEGER NOT NULL,
            quotation TEXT NOT NULL COLLATE NOCASE,
            inflected_form TEXT COLLATE NOCASE,
            lemma TEXT NOT NULL COLLATE NOCASE,
            pos TEXT,
            morphology TEXT,
            ipa TEXT,
            word_destination TEXT,
            word_destination_inflected TEXT,
            selected INTEGER NOT NULL DEFAULT 0,
            leitner_box INTEGER DEFAULT 1,
            leitner_due TIMESTAMP,
            deck TEXT,
            classification_oxford TEXT,
            classification_goethe TEXT,
            word_provenance TEXT,
            extra_fields TEXT
        );
    """)
    prior_migrations = [
        "20260820173633_initial_schema.sql",
        "20260821203538_projects_and_soft_delete.sql",
        "20260822093437_deduplicate_words_and_unique_index.sql",
        "20260830224810_add_provenance_columns.sql",
        "20260830224810_add_worker_status_columns.sql",
        "20260907042302_overview_selections.sql",
    ]
    for m in prior_migrations:
        conn.execute("INSERT INTO _migrations (filename) VALUES (?);", (m,))
    conn.commit()
    conn.close()

    db = KardenwortDB(db_path=db_file)
    applied = db.run_migrations()
    assert "20260912174500_add_word_gender.sql" in applied["applied"]

    # Verify column exists via PRAGMA table_info
    with db.get_connection(read_only=True) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(words);")
        columns = [row[1] for row in cursor.fetchall()]
        assert "gender" in columns
        assert "pos" in columns


def test_batch_update_words_multisentence_coordinates(temp_db):
    """
    Verifies that KardenwortDB.batch_update_words accurately targets words using
    composite coordinates (session_zid, sentence_index, token_order) without affecting
    words in other sentences with the same token_order.
    """
    temp_db.run_migrations()
    sess_zid = "20260913102030"
    temp_db.insert_session({
        "zid": sess_zid,
        "language": "de",
        "target_language": "ru",
        "sentence_count": 2,
    })
    temp_db.insert_sentences([
        {"session_zid": sess_zid, "sentence_index": 1, "sentence_source": "Satz eins."},
        {"session_zid": sess_zid, "sentence_index": 2, "sentence_source": "Satz zwei."},
    ])

    temp_db.insert_words([
        {"session_zid": sess_zid, "sentence_index": 1, "token_order": 0, "quotation": "Satz", "lemma": "Satz", "word_destination": "предложение_1"},
        {"session_zid": sess_zid, "sentence_index": 1, "token_order": 1, "quotation": "eins", "lemma": "eins", "word_destination": "один"},
        {"session_zid": sess_zid, "sentence_index": 2, "token_order": 0, "quotation": "Satz", "lemma": "Satz", "word_destination": "предложение_2"},
        {"session_zid": sess_zid, "sentence_index": 2, "token_order": 1, "quotation": "zwei", "lemma": "zwei", "word_destination": "два"},
    ])

    # Update sentence 2, token 0 only
    updates = [
        {"sentence_index": 2, "token_order": 0, "field": "word_destination", "value": "фраза_2"},
        {"sentence_index": 2, "token_order": 0, "field": "custom_tag", "value": "tag_val_2"},
    ]
    updated_cnt = temp_db.batch_update_words(sess_zid, updates)
    assert updated_cnt >= 1

    words = temp_db.get_words_by_session(sess_zid)
    word_map = {(w["sentence_index"], w["token_order"]): w for w in words}

    # Sentence 1, Token 0 must be UNCHANGED
    assert word_map[(1, 0)]["word_destination"] == "предложение_1"
    assert word_map[(1, 0)].get("extra_fields") is None or "custom_tag" not in (word_map[(1, 0)].get("extra_fields") or {})

    # Sentence 2, Token 0 must be UPDATED
    assert word_map[(2, 0)]["word_destination"] == "фраза_2"
    ef = word_map[(2, 0)].get("extra_fields")
    if isinstance(ef, str):
        import json
        ef = json.loads(ef)
    assert ef.get("custom_tag") == "tag_val_2"

    # Sentence 1, Token 1 and Sentence 2, Token 1 remain intact
    assert word_map[(1, 1)]["word_destination"] == "один"
    assert word_map[(2, 1)]["word_destination"] == "два"


def test_batch_update_words_sanitizes_non_canonical_gender(temp_db):
    """Verify batch_update_words and update_word convert non-canonical gender values to NULL."""
    temp_db.run_migrations()
    sess_zid = "20260914103721"

    temp_db.insert_session({"zid": sess_zid, "language": "de", "target_language": "ru"})
    temp_db.insert_sentences([{"session_zid": sess_zid, "sentence_index": 1, "sentence_source": "der Hund geben"}])

    temp_db.insert_words([
        {"session_zid": sess_zid, "sentence_index": 1, "token_order": 0, "quotation": "der", "lemma": "der", "gender": "m"},
        {"session_zid": sess_zid, "sentence_index": 1, "token_order": 1, "quotation": "geben", "lemma": "geben", "gender": None},
        {"session_zid": sess_zid, "sentence_index": 1, "token_order": 2, "quotation": "Hund", "lemma": "Hund", "gender": None},
    ])

    # Batch update with literal "None", "none", and canonical "m"
    updates = [
        {"sentence_index": 1, "token_order": 0, "field": "gender", "value": "None"},
        {"sentence_index": 1, "token_order": 1, "field": "gender", "value": "none"},
        {"sentence_index": 1, "token_order": 2, "field": "gender", "value": "m"},
    ]
    updated_cnt = temp_db.batch_update_words(sess_zid, updates)
    assert updated_cnt >= 1

    words = temp_db.get_words_by_session(sess_zid)
    word_map = {w["token_order"]: w for w in words}

    # "None" and "none" must be converted to NULL (None)
    assert word_map[0]["gender"] is None
    assert word_map[1]["gender"] is None
    # Canonical "m" must be preserved
    assert word_map[2]["gender"] == "m"

    # Test update_word directly with non-canonical values
    token_2_id = word_map[2]["id"]
    temp_db.update_word(token_2_id, {"gender": "null"})
    refreshed_w2 = [w for w in temp_db.get_words_by_session(sess_zid) if w["id"] == token_2_id][0]
    assert refreshed_w2["gender"] is None


def test_link_sessions_batch_explicit_and_filter(temp_db):
    """Verify link_sessions_batch sequentially orders links and supports filters/exclusions."""
    temp_db.run_migrations()
    proj_id = temp_db.create_project(title="Batch Test Project", slug="batch-test")

    s1 = "20260925200001"
    s2 = "20260925200002"
    s3 = "20260925200003"
    temp_db.insert_session({"zid": s1, "slug": "s1", "source_language": "de", "source_raw_text": "Session 1 text"})
    temp_db.insert_session({"zid": s2, "slug": "s2", "source_language": "de", "source_raw_text": "Session 2 text"})
    temp_db.insert_session({"zid": s3, "slug": "s3", "source_language": "en", "source_raw_text": "Session 3 text"})

    # 1. Explicit linking of s1 and s2
    linked = temp_db.link_sessions_batch(proj_id, session_zids=[s1, s2])
    assert linked == 2

    links = temp_db.get_project_sessions(proj_id)
    assert len(links) == 2
    assert links[0]["session_zid"] == s1
    assert links[0]["order_index"] == 0
    assert links[1]["session_zid"] == s2
    assert links[1]["order_index"] == 1

    # 2. Append s3 explicitly, ensuring sequential continuation (order_index == 2)
    linked_s3 = temp_db.link_sessions_batch(proj_id, session_zids=[s3])
    assert linked_s3 == 1
    links_after = temp_db.get_project_sessions(proj_id)
    assert len(links_after) == 3
    assert links_after[2]["session_zid"] == s3
    assert links_after[2]["order_index"] == 2

    # 3. New project with filter-based batch linking (language="de", excluding s1)
    proj2_id = temp_db.create_project(title="German Only", slug="german-only")
    linked_de = temp_db.link_sessions_batch(proj2_id, language="de", excluded_zids=[s1])
    assert linked_de == 1
    proj2_links = temp_db.get_project_sessions(proj2_id)
    assert len(proj2_links) == 1
    assert proj2_links[0]["session_zid"] == s2
    assert proj2_links[0]["order_index"] == 0


def test_cross_process_busy_timeout_release_and_expiry(tmp_path):
    """Verify non-default busy_timeout_ms waits across OS processes and expires on sustained lock."""
    from pathlib import Path
    import sqlite3
    import subprocess
    import sys

    db_path = tmp_path / "cross_proc_lock.db"
    migrations_dir = Path(__file__).resolve().parents[1] / "schemas" / "migrations"
    holder_script = tmp_path / "lock_holder.py"
    holder_script.write_text(
        "import sqlite3, sys, threading\n"
        "db_path, mode, zid = sys.argv[1:4]\n"
        "conn = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)\n"
        "conn.execute('BEGIN IMMEDIATE')\n"
        "conn.execute(\"INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text) VALUES (?, 'lock', 'de', 'ru', 'single', 'Wort.')\", (zid,))\n"
        "print('locked', flush=True)\n"
        "if mode.startswith('hold:'):\n"
        "    threading.Event().wait(float(mode.split(':', 1)[1]))\n"
        "else:\n"
        "    sys.stdin.read(1)\n"
        "conn.commit()\n"
        "conn.close()\n",
        encoding="utf-8",
    )

    db_wait = KardenwortDB(db_path=db_path, migrations_dir=migrations_dir, busy_timeout_ms=2500)
    db_wait.run_migrations()
    with db_wait.get_connection(read_only=True) as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 2500

    # Schedule A: child releases lock (~0.2s) before parent's 2500ms busy_timeout_ms expires
    proc1 = subprocess.Popen(
        [sys.executable, str(holder_script), str(db_path), "hold:0.2", "20261116210001"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc1.stdout.readline().strip() == "locked"
        with db_wait.get_connection() as conn:
            conn.execute(
                "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text) "
                "VALUES ('20261116210002', 'after-release', 'de', 'ru', 'single', 'Haus.')"
            )
    finally:
        proc1.wait(timeout=5)
    assert proc1.returncode == 0

    # Schedule B: child holds lock past short non-default busy_timeout_ms=200
    db_short = KardenwortDB(db_path=db_path, migrations_dir=migrations_dir, busy_timeout_ms=200)
    proc2 = subprocess.Popen(
        [sys.executable, str(holder_script), str(db_path), "stdin", "20261116210003"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc2.stdout.readline().strip() == "locked"
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            with db_short.get_connection():
                pass
    finally:
        if proc2.stdin:
            proc2.stdin.close()
        proc2.wait(timeout=5)
    assert proc2.returncode == 0


def test_pragma_ordering_before_wal_and_cold_wal_contention(tmp_path):
    """Verify PRAGMA busy_timeout and foreign_keys execute before WAL, and cold WAL handles contention."""
    from pathlib import Path
    import sqlite3
    import subprocess
    import sys

    db_path = tmp_path / "cold_wal_order.db"
    migrations_dir = Path(__file__).resolve().parents[1] / "schemas" / "migrations"
    init_db = KardenwortDB(db_path=db_path, migrations_dir=migrations_dir, busy_timeout_ms=1350)
    statements = []
    orig_configure = init_db._configure_connection

    class TracingConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            statements.append(sql.strip())
            return self._inner.execute(sql, *args, **kwargs)

    conn = init_db.get_connection()
    conn.close()
    statements.clear()
    raw_conn = sqlite3.connect(db_path)
    try:
        init_db._wal_initialized = False
        orig_configure(TracingConn(raw_conn), read_only=False)
    finally:
        raw_conn.close()

    idx_timeout = next(i for i, s in enumerate(statements) if s.startswith("PRAGMA busy_timeout = 1350"))
    idx_fk = next(i for i, s in enumerate(statements) if s.startswith("PRAGMA foreign_keys = ON"))
    idx_wal = next(i for i, s in enumerate(statements) if s.startswith("PRAGMA journal_mode = WAL"))
    assert idx_timeout < idx_wal
    assert idx_fk < idx_wal

    # Cold WAL transition under contention on a DELETE-mode DB
    wal_db_path = tmp_path / "cold_transition.db"
    setup_conn = sqlite3.connect(wal_db_path)
    setup_conn.execute("PRAGMA journal_mode = DELETE;")
    setup_conn.execute("CREATE TABLE t (x INT);")
    setup_conn.commit()
    setup_conn.close()

    holder = tmp_path / "wal_holder.py"
    holder.write_text(
        "import sqlite3, sys, threading\n"
        "db_path, mode = sys.argv[1:3]\n"
        "c = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)\n"
        "c.execute('BEGIN EXCLUSIVE')\n"
        "print('held', flush=True)\n"
        "if mode.startswith('hold:'):\n"
        "    threading.Event().wait(float(mode.split(':', 1)[1]))\n"
        "else:\n"
        "    sys.stdin.read(1)\n"
        "c.commit()\n"
        "c.close()\n",
        encoding="utf-8",
    )

    p1 = subprocess.Popen(
        [sys.executable, str(holder), str(wal_db_path), "hold:0.15"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert p1.stdout.readline().strip() == "held"
        cold_ok = KardenwortDB(db_path=wal_db_path, migrations_dir=migrations_dir, busy_timeout_ms=2500)
        with cold_ok.get_connection() as c:
            assert c.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
    finally:
        p1.wait(timeout=5)

    wal_expire_path = tmp_path / "cold_expire.db"
    sc2 = sqlite3.connect(wal_expire_path)
    sc2.execute("PRAGMA journal_mode = DELETE;")
    sc2.execute("CREATE TABLE t (x INT);")
    sc2.commit()
    sc2.close()

    p2 = subprocess.Popen(
        [sys.executable, str(holder), str(wal_expire_path), "stdin"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert p2.stdout.readline().strip() == "held"
        cold_fail = KardenwortDB(db_path=wal_expire_path, migrations_dir=migrations_dir, busy_timeout_ms=150)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            cold_fail.get_connection()
        assert cold_fail._wal_initialized is False
    finally:
        if p2.stdin:
            p2.stdin.close()
        p2.wait(timeout=5)


def test_session_deletion_purge_cleanup_orphans_and_late_worker_rejection(tmp_path):
    """Verify deletion/purge/age/project cleanup removes view+provider state and blocks late recreation."""
    from pathlib import Path
    from kardenwort_client_views import ClientViewAdapter
    from kardenwort_provider_state import cooldowns, providers, set_cooldown, set_providers

    db_path = tmp_path / "lifecycle.db"
    migrations_dir = Path(__file__).resolve().parents[1] / "schemas" / "migrations"
    db = KardenwortDB(db_path=db_path, migrations_dir=migrations_dir)
    db.run_migrations()

    zids = {
        "soft": "20261116210101",
        "batch": "20261116210102",
        "hard": "20261116210103",
        "purge": "20261116210104",
        "age": "20261116210105",
        "keep": "20261116210106",
    }
    for key, z in zids.items():
        db.save_session_bundle(
            {"zid": z, "slug": key, "source_language": "de", "target_language": "ru",
             "text_mode": "single", "source_raw_text": f"Text {key}."},
            [{"session_zid": z, "sentence_index": 1, "sentence_source": f"Text {key}.", "sentence_destination": "T."}],
            [{"session_zid": z, "sentence_index": 1, "token_order": 0, "quotation": "Wort", "lemma": "Wort", "selected": 0}],
        )
        set_providers(db, z, {"active_provider": "google", "active_text_provider": "deepl"})

    proj_id = db.create_project(title="Cleanup Project", slug="cleanup-project")
    db.link_session_to_project(proj_id, zids["batch"])
    set_cooldown(db, "google", 9999999999.0)
    with db.get_connection() as conn:
        conn.execute("INSERT INTO preferences(key, value, revision) VALUES ('theme', '\"light\"', 1)")
    raw_orphan_conn = sqlite3.connect(db_path)
    try:
        raw_orphan_conn.execute("PRAGMA foreign_keys = OFF;")
        raw_orphan_conn.execute("INSERT INTO session_provider_state(session_zid, field, value) VALUES ('preexisting-orphan', 'active_provider', 'google')")
        raw_orphan_conn.commit()
    finally:
        raw_orphan_conn.close()

    cv = ClientViewAdapter(db)
    for z in zids.values():
        cv.set(z, "a" * 32, 1, [{"sentence_idx": 1, "token_order": 0}])

    # 1. soft_delete_session + late worker completion blocked
    assert db.soft_delete_session(zids["soft"]) is True
    assert providers(db, zids["soft"]) == {}
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM client_view_state WHERE session_zid=?", (zids["soft"],)).fetchone()[0] == 0
    assert db.restore_session(zids["soft"]) is True
    assert cv.get(zids["soft"], "a" * 32)["active_tokens"] == []
    assert db.soft_delete_session(zids["soft"]) is True
    set_providers(db, zids["soft"], {"active_provider": "argos"})
    assert providers(db, zids["soft"]) == {}

    # 2. soft_delete_sessions_batch(project_id=...) preserves exact count and unrelated sessions
    assert db.soft_delete_sessions_batch(project_id=proj_id) == 1
    assert providers(db, zids["batch"]) == {}
    set_providers(db, zids["batch"], {"active_provider": "argos"})
    assert providers(db, zids["batch"]) == {}

    # 3. delete_session
    assert db.delete_session(zids["hard"]) is True
    assert providers(db, zids["hard"]) == {}
    set_providers(db, zids["hard"], {"active_provider": "argos"})
    assert providers(db, zids["hard"]) == {}

    # 4. purge_deleted_sessions (also purges pre-existing orphans)
    assert db.soft_delete_session(zids["purge"]) is True
    purged = db.purge_deleted_sessions()
    assert purged == 3
    assert providers(db, "preexisting-orphan") == {}

    # 5. cleanup_db (age-based deletion)
    with db.get_connection() as conn:
        conn.execute("UPDATE sessions SET created_at = datetime('now', '-30 days') WHERE zid = ?", (zids["age"],))
    assert db.cleanup_db(older_than_days=7) == 1
    assert providers(db, zids["age"]) == {}

    # Unrelated session, cooldowns, and preferences remain untouched
    assert providers(db, zids["keep"]) == {"active_provider": "google", "active_text_provider": "deepl"}
    assert cv.get(zids["keep"], "a" * 32)["active_tokens"] == [{"sentence_idx": 1, "token_order": 0}]
    assert cooldowns(db) == {"google": 9999999999.0}
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT value FROM preferences WHERE key='theme'").fetchone()[0] == '"light"'


def _seed_legacy_db_through_save_receipts(db_path: Path, *, record_legacy_worker_alias: bool = False) -> None:
    """Create a pre-Phase-1 SQLite DB with all migrations up to 20261130184349_save_receipts.sql."""
    migrations_dir = Path(KardenwortDB._DEFAULT_MIGRATIONS_DIR)
    early_files = sorted(
        p for p in migrations_dir.glob("*.sql")
        if p.name <= "20261130184349_save_receipts.sql"
    )
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE _migrations (filename TEXT PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
        )
        for sql_file in early_files:
            conn.executescript(sql_file.read_text(encoding="utf-8"))
            recorded_name = sql_file.name
            if record_legacy_worker_alias and recorded_name == "20260830224811_add_worker_status_columns.sql":
                recorded_name = "20260830224810_add_worker_status_columns.sql"
            conn.execute("INSERT INTO _migrations (filename) VALUES (?);", (recorded_name,))
        conn.commit()
    finally:
        conn.close()


def test_session_provider_state_fk_cascade_and_orphan_migration(tmp_path):
    """Verify forward-only migration adds ON DELETE CASCADE FK to session_provider_state and prunes orphans."""
    db_path = tmp_path / "legacy_provider_state.db"
    _seed_legacy_db_through_save_receipts(db_path)

    active_zid = "20261202210001"
    deleted_zid = "20261202210002"
    raw_conn = sqlite3.connect(str(db_path))
    try:
        raw_conn.execute(
            "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text) "
            "VALUES (?, 'active', 'de', 'ru', 'single', 'Haus.');",
            (active_zid,),
        )
        raw_conn.execute(
            "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text, deleted_at) "
            "VALUES (?, 'deleted', 'de', 'ru', 'single', 'Baum.', '2026-12-01T00:00:00+00:00');",
            (deleted_zid,),
        )
        raw_conn.executemany(
            "INSERT INTO session_provider_state (session_zid, field, value) VALUES (?, ?, ?);",
            [
                (active_zid, "active_provider", "google"),
                (deleted_zid, "active_provider", "deepl"),
                ("orphan-zid", "active_provider", "argos"),
            ],
        )
        raw_conn.commit()
    finally:
        raw_conn.close()

    db = KardenwortDB(db_path=db_path)
    result = db.run_migrations()
    assert result["ok"] is True

    with db.get_connection(read_only=True) as conn:
        temp_exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='session_provider_state_new';"
        ).fetchone()
        assert temp_exists is None

        fks = [
            (row["table"], row["from"], row["to"], row["on_delete"])
            for row in conn.execute("PRAGMA foreign_key_list(session_provider_state);").fetchall()
        ]
        assert ("sessions", "session_zid", "zid", "CASCADE") in fks

        rows = [
            (r["session_zid"], r["field"], r["value"])
            for r in conn.execute("SELECT session_zid, field, value FROM session_provider_state;").fetchall()
        ]
        assert rows == [(active_zid, "active_provider", "google")]

    integrity = db.check_integrity()
    assert integrity["ok"] is True
    assert integrity["foreign_key_violations"] == []

    # Direct SQLite DELETE on sessions must cascade automatically without helper cleanup
    with db.get_connection() as conn:
        conn.execute("DELETE FROM sessions WHERE zid = ?;", (active_zid,))
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM session_provider_state;").fetchone()[0] == 0

    # FK enforcement must reject orphaned inserts
    with pytest.raises(sqlite3.IntegrityError):
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO session_provider_state (session_zid, field, value) "
                "VALUES ('nonexistent', 'active_provider', 'google');"
            )


def test_migrations_have_unique_zid_prefixes_and_legacy_20260830224810_alias_is_idempotent(tmp_path):
    """Verify migration ZID prefixes are unique and legacy 20260830224810 alias does not re-apply DDL."""
    import re

    migrations_dir = Path(KardenwortDB._DEFAULT_MIGRATIONS_DIR)
    prefixes = []
    for sql_file in sorted(migrations_dir.glob("*.sql")):
        match = re.match(r"^(\d+)_", sql_file.name)
        assert match is not None, f"Migration missing leading ZID prefix: {sql_file.name}"
        prefixes.append(match.group(1))
    assert len(prefixes) == len(set(prefixes)), f"Duplicate migration ZID prefixes found: {prefixes}"

    db_path = tmp_path / "legacy_alias.db"
    _seed_legacy_db_through_save_receipts(db_path, record_legacy_worker_alias=True)

    db = KardenwortDB(db_path=db_path)
    first = db.run_migrations()
    assert first["ok"] is True
    assert "20260830224811_add_worker_status_columns.sql" not in first["applied"]

    with db.get_connection(read_only=True) as conn:
        recorded = {
            r[0] for r in conn.execute("SELECT filename FROM _migrations;").fetchall()
        }
        assert "20260830224810_add_worker_status_columns.sql" in recorded

    second = db.run_migrations()
    assert second["ok"] is True
    assert second["applied"] == []


def test_backup_snapshot_strips_controller_sequence_suffix(temp_db, tmp_path):
    """Verify backup_snapshot strips -NNNN controller request suffixes from snapshot filenames."""
    import re

    temp_db.run_migrations()
    backups = tmp_path / "backups"

    stripped = temp_db.backup_snapshot(backup_dir=backups, zid="20261202210501-0001")
    assert stripped.name == "20261202210501-kardenwort.db"
    assert stripped.exists()

    pure = temp_db.backup_snapshot(backup_dir=backups, zid="20261202210502")
    assert pure.name == "20261202210502-kardenwort.db"
    assert pure.exists()

    generated = temp_db.backup_snapshot(backup_dir=backups)
    assert re.fullmatch(r"\d{14}-kardenwort\.db", generated.name)
    assert generated.exists()
