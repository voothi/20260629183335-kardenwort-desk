"""Phase 3 Red-first reproduction tests for MEDIUM (M1-M8) and LOW (L1-L10) defects.

OpenSpec change: 20261208095806-fix-backend-sqlite-enrichment-lookup-and-tokenizer-defects
Covers:
  - M1: Unified gender normalization via kardenwort_grammar.normalize_gender_code across
        enrichment, KardenwortDB, save_session_bundle, save_session, parse_tsv_to_bundle,
        migrate_tsvs_to_db, and core_edit_save.
  - M2: Role-aware checked_fields/checked_value in kardenwort_enrichment.py; explicit
        session language in _run_headless_intellifiller_impl and # language= in restore_session.
  - M3: Fail-fast _resolve_overview_selection_target on multi-sentence ambiguity;
        _connection=connection forwarding in restore_session; include_overview_selections=overview
        and single-transaction auto-save writes in export_favorites.
  - M4: Stored translation failure & DB read error guards in SqliteStorageAdapter.save_session;
        canonical_sqlite_fingerprint without silent swallowing in core_export.
  - M5: Orphan overview_selections cleanup in delete_sentence and save_session_bundle;
        save_receipts cleanup on session delete/orphan purge; idx_sentences_source index &
        bounded scan in find_sentence_by_strategy; literal-safe semicolon parsing in query_readonly.
  - M6: TokenOrder preservation, role_fields, ASCII-strict isdigit(), gender normalization, and
        stored failure filtering in parse_tsv_to_bundle and migrate_tsvs_to_db.
  - M7: Bare relative path resolution in load_config and schema bounds validation in
        SentenceBoundaryConfig.from_config.
  - M8: Blended wordfill guard, fast-path failure validation, row_provenances, and fail-fast
        save_session propagation in run_lookup_flow; role_fields in cross_pollinate_from_siblings.
  - L1-L10: MIGRATION_FAILED & AMBIGUOUS_OCCURRENCE in error_catalog/ErrorCode; dead import
        removal; empty main guard in row_sentence_index; multi-bucket text_work; target_lemma
        verification in _lookup_fallback_index & short-row guard in project_rows; word-bounded
        safe_trace; Set import in kardenwort_db; cooldown task_type normalization / warning log /
        clear_provider_cooldowns / Tier-3 per-lemma ProvenanceString; is_german_noun isupper();
        narrowed/logged handling replacing audited silent except Exception: pass blocks.
"""
from __future__ import annotations

import ast
import configparser
import json
import logging
import sqlite3
from pathlib import Path

import pytest

import kardenwort_alignment as alignment
import kardenwort_db as db_mod
import kardenwort_desk as desk
import kardenwort_enrichment as enrichment
import kardenwort_grammar as grammar
import kardenwort_provider_diagnostics as diagnostics
import kardenwort_reword as reword
import kardenwort_unresolved_work as unresolved_work
from kardenwort_db import KardenwortDB, QuerySecurityError
from kardenwort_desk import (
    ErrorCode,
    ProvenanceString,
    SEC_PIPELINE,
    SEC_SENTENCES_MODE,
    SEC_SERVICES,
    SEC_SETTINGS,
    SEC_STORAGE,
    SentenceBoundaryConfig,
    SqliteStorageAdapter,
    StructuredError,
)


def _write_mapping(
    path: Path,
    *,
    lemma: str = "WordSource",
    word_translation: str = "WordDestination",
    gender: str = "WordSourceGender",
    ipa: str = "WordSourceIPA",
    morphology: str = "WordSourceMorphologyAI",
    sent_idx: str = "SentenceSourceIndex",
    selected: str = "DeskSelected",
    editable: str = "WordDestination,WordSourceGender,DeskSelected",
) -> None:
    path.write_text(
        f"[fields]\n"
        f"TokenOrder=\n"
        f"Quotation=\n"
        f"{lemma}=\n"
        f"WordSourceInflectedForm=\n"
        f"{word_translation}=\n"
        f"WordDestinationInflectedForm=\n"
        f"{gender}=\n"
        f"{ipa}=\n"
        f"{morphology}=\n"
        f"{sent_idx}=\n"
        f"SentenceSource=\n"
        f"SentenceDestination=\n"
        f"SentenceDestination2=\n"
        f"Deck=\n"
        f"LeitnerBox=\n"
        f"{selected}=\n"
        f"\n[desk_columns]\n"
        f"{lemma}=lemma\n"
        f"WordSourceInflectedForm=inflected\n"
        f"{word_translation}=word_translation\n"
        f"{gender}=gender\n"
        f"{ipa}=ipa\n"
        f"{morphology}=morphology\n"
        f"{sent_idx}=sentence_index\n"
        f"SentenceSource=sentence\n"
        f"SentenceDestination=sentence_destination\n"
        f"SentenceDestination2=sentence_destination2\n"
        f"Deck=deck\n"
        f"{selected}=selected\n"
        f"\n[roles]\n"
        f"lemma={lemma}\n"
        f"inflected=WordSourceInflectedForm\n"
        f"word_translation={word_translation}\n"
        f"gender={gender}\n"
        f"ipa={ipa}\n"
        f"morphology={morphology}\n"
        f"sentence_index={sent_idx}\n"
        f"sentence=SentenceSource\n"
        f"sentence_source=SentenceSource\n"
        f"sentence_destination=SentenceDestination\n"
        f"sentence_destination2=SentenceDestination2\n"
        f"deck=Deck\n"
        f"selected={selected}\n"
        f"\n[desk_editable]\n"
        f"editable_columns={editable}\n",
        encoding="utf-8",
    )


def _make_sqlite_env(tmp_path: Path, **mapping_kwargs):
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    fav_dir = tmp_path / "favorites"
    fav_dir.mkdir(parents=True, exist_ok=True)
    mapping_path = tmp_path / "anki-mapping.ini"
    _write_mapping(mapping_path, **mapping_kwargs)

    cfg = configparser.ConfigParser()
    cfg.add_section(SEC_STORAGE)
    cfg.set(SEC_STORAGE, "backend", "sqlite")
    cfg.add_section(SEC_SETTINGS)
    cfg.set(SEC_SETTINGS, "default_language", "de")
    cfg.set(SEC_SETTINGS, "default_target_language", "ru")
    cfg.set(SEC_SETTINGS, "save_to_favorites", "true")
    cfg.set(SEC_SETTINGS, "send_to_anki", "false")
    cfg.set(SEC_SETTINGS, "export_selection_mode", "selected")
    cfg.add_section(SEC_PIPELINE)

    db_path = results_dir / "kardenwort.db"
    resolved_paths = {
        "results_dir": results_dir,
        "favorites_output_dir": fav_dir,
        "anki_mapping_file": mapping_path,
        "sqlite_db_path": db_path,
        "storage_backend": "sqlite",
        "kardenwort_workspace": tmp_path,
    }
    adapter = SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_path)
    return cfg, resolved_paths, adapter


# =============================================================================
# M1: Unified gender normalization
# =============================================================================
def test_m1_unified_gender_normalization_across_all_write_paths(tmp_path: Path):
    # 1. Enrichment normalized_gender
    assert enrichment.normalized_gender("masc") == "m"
    assert enrichment.normalized_gender("masculine") == "m"
    assert enrichment.normalized_gender("m.") == "m"
    assert enrichment.normalized_gender("der") == "m"
    assert enrichment.normalized_gender("fem") == "f"
    assert enrichment.normalized_gender("die") == "f"
    assert enrichment.normalized_gender("neut") == "n"
    assert enrichment.normalized_gender("das") == "n"
    assert enrichment.normalized_gender("None") == ""
    assert enrichment.normalized_gender("n/a") == ""

    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db = adapter.db

    # 2. KardenwortDB._cast_gender, insert_words, update_word, save_session_bundle
    assert db._cast_gender("masc") == "m"
    assert db._cast_gender("der") == "m"
    assert db._cast_gender("None") is None

    zid = "20261209140101"
    db.save_session_bundle(
        session={
            "zid": zid,
            "slug": "gender-test",
            "source_language": "de",
            "target_language": "ru",
            "source_raw_text": "Der Mann und die Frau.",
        },
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Der Mann und die Frau."}],
        words=[
            {"session_zid": zid, "sentence_index": 1, "token_order": 0, "quotation": "Mann", "lemma": "Mann", "gender": "masc"},
            {"session_zid": zid, "sentence_index": 1, "token_order": 1, "quotation": "Frau", "lemma": "Frau", "gender": "None"},
        ],
    )
    words = db.get_words_by_session(zid)
    assert words[0]["gender"] == "m"
    assert words[1]["gender"] is None

    # insert_words directly
    new_ids = db.insert_words([
        {"session_zid": zid, "sentence_index": 1, "token_order": 2, "quotation": "Kind", "lemma": "Kind", "gender": "das"},
        {"session_zid": zid, "sentence_index": 1, "token_order": 3, "quotation": "Weg", "lemma": "Weg", "gender": "n/a"},
    ])
    inserted = {w["id"]: w for w in db.get_words_by_session(zid)}
    assert inserted[new_ids[0]]["gender"] == "n"
    assert inserted[new_ids[1]]["gender"] is None

    # KardenwortDB.update_word
    db.update_word(words[1]["id"], {"gender": "die"})
    assert db.get_word(words[1]["id"])["gender"] == "f"

    # SqliteStorageAdapter.update_word
    adapter.update_word(zid, 1, 3, "WordSourceGender", "masculine")
    assert db.get_word(new_ids[1])["gender"] == "m"

    # SqliteStorageAdapter.save_session (tabular path)
    zid2 = "20261209140102"
    adapter.save_session(
        session_zid=zid2,
        source_language="de",
        target_language="ru",
        source_raw_text="Haus",
        headers=["TokenOrder", "SentenceSourceIndex", "SentenceSource", "WordSource", "WordSourceGender"],
        data_rows=[["0", "1", "Haus", "Haus", "neut"]],
    )
    assert db.get_words_by_session(zid2)[0]["gender"] == "n"

    # parse_tsv_to_bundle
    bundle = desk.parse_tsv_to_bundle(
        "WordSource\tWordSourceGender\tSentenceSource\nTisch\tder\tDer Tisch.\nBuch\tNone\tDas Buch.\n",
        session_zid="20261209140103",
        language="de",
        config=cfg,
        resolved_paths=resolved_paths,
        allow_path=False,
    )
    assert bundle["words"][0]["gender"] == "m"
    assert bundle["words"][1]["gender"] is None

    # core_edit_save
    res = desk.core_edit_save(
        zid2,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "WordSourceGender", "value": "fem"}],
        cfg,
        resolved_paths,
        zid=zid2,
    )
    assert res["status"] == "success"
    assert db.get_words_by_session(zid2)[0]["gender"] == "f"


# =============================================================================
# M2: Role-aware enrichment & explicit headless language + # language= comment
# =============================================================================
def test_m2_enrichment_honors_role_fields():
    roles = {
        "word_translation": "Meaning",
        "gender": "GramGender",
        "sentence_index": "SentIdx",
    }
    # Custom translation role rejects empty or stored failure
    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.checked_value("Meaning", "", roles=roles)
    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.checked_value("Meaning", "[FAILED]", roles=roles)

    # Custom gender role normalizes through normalize_gender_code
    assert enrichment.checked_value("GramGender", "der", roles=roles) == "m"
    assert enrichment.checked_value("GramGender", "None", roles=roles) == ""

    # Custom sentence_index role rejects identity mutation in checked_fields
    original = {"row_id": 0, "SentIdx": "2", "TokenOrder": "0", "Meaning": "", "GramGender": ""}
    mutated = {"row_id": 0, "SentIdx": "9", "Meaning": "house", "GramGender": "das"}
    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.checked_fields(mutated, original, {"SentIdx", "Meaning", "GramGender"}, roles=roles)

    valid = {"row_id": 0, "SentIdx": "2", "Meaning": "house", "GramGender": "das"}
    cleaned = enrichment.checked_fields(valid, original, {"SentIdx", "Meaning", "GramGender"}, roles=roles)
    assert cleaned["GramGender"] == "n"
    assert cleaned["Meaning"] == "house"


def test_m2_restore_session_emits_language_comment_and_headless_uses_explicit_language(tmp_path: Path, monkeypatch):
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261209140201"
    adapter.db.save_session_bundle(
        session={
            "zid": zid,
            "slug": "en-session",
            "source_language": "en",
            "target_language": "ru",
            "source_raw_text": "Hello world.",
        },
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Hello world."}],
        words=[{"session_zid": zid, "sentence_index": 1, "token_order": 0, "quotation": "Hello", "lemma": "hello"}],
    )
    restored = adapter.restore_session(zid)
    assert any(c.strip() == "# language=en" for c in restored["comments"])

    # Headless IntelliFiller HTTP path uses explicit language (and falls back to # language= or filename)
    cfg.add_section(SEC_SERVICES)
    cfg.set(SEC_SERVICES, "intellifiller_server_url", "http://127.0.0.1:9999")
    tsv_path = tmp_path / "20261209140202-sample.ru.tsv"
    desk.save_tsv_rows_safely(
        tsv_path,
        ["# Restored without language comment"],
        ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordDestination", "WordSourceIPA"],
        [["0", "1", "дом", "house", ""]],
    )
    captured_languages = []

    def fake_query(**kwargs):
        captured_languages.append(kwargs.get("language"))
        return {"status": "success", "enriched_rows": [{"row_id": 0, "WordSourceIPA": "[dom]"}]}

    monkeypatch.setattr(desk, "query_intellifiller_server", fake_query)

    # 1. Explicit language parameter takes priority
    ok = desk._run_headless_intellifiller_impl(
        tsv_path, "ipa_extraction", cfg, resolved_paths, reprocess=True, language="en"
    )
    assert ok is True
    assert captured_languages[-1] == "en"

    # 2. Without explicit language or comment, filename suffix '.ru.tsv' resolves to 'ru' (not hardcoded 'de')
    ok2 = desk._run_headless_intellifiller_impl(
        tsv_path, "ipa_extraction", cfg, resolved_paths, reprocess=True
    )
    assert ok2 is True
    assert captured_languages[-1] == "ru"


# =============================================================================
# M3: Overview fail-fast, connection forwarding, atomic export_favorites
# =============================================================================
def test_m3_overview_fail_fast_connection_forwarding_and_atomic_export(tmp_path: Path, monkeypatch):
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261209140301"
    adapter.db.save_session_bundle(
        session={
            "zid": zid,
            "slug": "multi-overview",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "multi",
            "source_raw_text": "Haus.\nBaum.",
        },
        sentences=[
            {"session_zid": zid, "sentence_index": 1, "sentence_source": "Haus."},
            {"session_zid": zid, "sentence_index": 2, "sentence_source": "Baum."},
        ],
        words=[
            {"session_zid": zid, "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "selected": 0},
            {"session_zid": zid, "sentence_index": 2, "token_order": 0, "quotation": "Baum", "lemma": "Baum", "selected": 0},
            {"session_zid": zid, "sentence_index": 2, "token_order": 1, "quotation": "Wald", "lemma": "Wald", "selected": 0},
        ],
    )

    # 1. Ambiguous multi-sentence overview selection without target_sentence_idx fails fast
    with pytest.raises(StructuredError) as exc_info:
        adapter.update_word_selection(zid, 0, 0, 1, overview=True)
    assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD

    # Explicit target_sentence_idx succeeds
    assert adapter.update_word_selection(zid, 0, 0, 1, target_sentence_idx=1, overview=True) is True
    assert adapter.update_word_selection(zid, 0, 1, 1, target_sentence_idx=2, overview=True) is True

    # 2. restore_session forwards active connection into get_overview_selection_coords
    seen_conns = []
    orig_get_coords = adapter.get_overview_selection_coords

    def spy_coords(session_zid, zid=None, _connection=None):
        seen_conns.append(_connection)
        return orig_get_coords(session_zid, zid=zid, _connection=_connection)

    monkeypatch.setattr(adapter, "get_overview_selection_coords", spy_coords)
    with adapter.db.get_connection(read_only=True) as conn:
        restored = adapter.restore_session(zid, include_overview_selections=True, connection=conn)
    assert seen_conns == [conn]
    assert restored["words"][0]["selected"] == 1
    assert restored["words"][2]["selected"] == 1
    monkeypatch.setattr(adapter, "get_overview_selection_coords", orig_get_coords)

    # 3. export_favorites(overview=True) uses include_overview_selections=True & batches writes in 1 tx
    write_conn_opens = 0
    orig_get_connection = adapter.db.get_connection

    def counting_get_connection(*args, **kwargs):
        nonlocal write_conn_opens
        if not kwargs.get("read_only", False):
            write_conn_opens += 1
        return orig_get_connection(*args, **kwargs)

    monkeypatch.setattr(adapter.db, "get_connection", counting_get_connection)
    res = adapter.export_favorites(zid, overview=True)
    assert res.get("import_complete") is True or res.get("status") == "success"
    assert write_conn_opens == 1
    fav_file = Path(resolved_paths["favorites_output_dir"]) / f"{zid}-multi-overview.de.tsv"
    _, _, exported_rows = desk.load_tsv_rows(fav_file)
    assert len(exported_rows) == 2


# =============================================================================
# M4: Failure-free save_session & canonical_sqlite_fingerprint in core_export
# =============================================================================
def test_m4_save_session_scrubs_stored_failures_and_propagates_db_errors(tmp_path: Path, monkeypatch):
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261209140401"
    # Seed DB directly with stored failure strings
    adapter.db.save_session_bundle(
        session={
            "zid": zid,
            "slug": "fail-guard",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "multi",
            "source_raw_text": "Haus.\nBaum.",
        },
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Haus.",
                "sentence_destination": "Error calling Google Translate: HTTP 429 Too Many Requests",
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "sentence_source": "Baum.",
                "sentence_destination": "Дерево.",
            },
        ],
        words=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "Error calling Google Translate: HTTP 429 Too Many Requests",
                "word_destination_inflected": "[FAILED]",
                "word_provenance": "live:google",
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "token_order": 0,
                "quotation": "Baum",
                "lemma": "Baum",
                "word_destination": "дерево",
                "word_provenance": "live:google",
            },
        ],
    )

    # Tabular save with blank destination cells must NOT re-persist stored failures
    adapter.save_session(
        session_zid=zid,
        headers=[
            "TokenOrder",
            "SentenceSourceIndex",
            "SentenceSource",
            "SentenceDestination",
            "WordSource",
            "WordDestination",
            "WordDestinationInflectedForm",
        ],
        data_rows=[
            ["0", "1", "Haus.", "", "Haus", "", ""],
            ["0", "2", "Baum.", "Дерево.", "Baum", "дерево", ""],
        ],
    )
    bundle = adapter.db.get_session_bundle(zid)
    s1 = next(s for s in bundle["sentences"] if s["sentence_index"] == 1)
    w1 = next(w for w in bundle["words"] if w["sentence_index"] == 1)
    assert not desk.is_stored_translation_failure(s1["sentence_destination"])
    assert w1["word_destination"] is None
    assert w1["word_destination_inflected"] is None
    assert w1["word_provenance"] is None

    # DB read error in get_session_bundle must propagate instead of silently wiping metadata
    def broken_bundle(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(adapter.db, "get_session_bundle", broken_bundle)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        adapter.save_session(session_zid=zid, headers=["WordSource"], data_rows=[["Haus"]])


def test_m4_core_export_uses_canonical_fingerprint_and_does_not_swallow_errors(tmp_path: Path, monkeypatch):
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261209140402"
    adapter.db.save_session_bundle(
        session={"zid": zid, "slug": "fp-test", "source_language": "de", "target_language": "ru", "source_raw_text": "Haus."},
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Haus."}],
        words=[{"session_zid": zid, "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "selected": 1}],
    )
    restored = adapter.restore_session(zid)
    canon_fp = desk.canonical_sqlite_fingerprint(restored)

    res = desk.core_export(zid, None, cfg, resolved_paths, fingerprint=canon_fp, zid=zid, language="de")
    assert res.get("import_complete") is True or res.get("status") == "success"

    with pytest.raises(StructuredError) as stale_exc:
        desk.core_export(zid, None, cfg, resolved_paths, fingerprint="deadbeef", zid=zid, language="de")
    assert stale_exc.value.error_code == ErrorCode.ROW_STALE

    # Non-StructuredError during fingerprint check must propagate (not be swallowed)
    def boom_restore(self, *args, **kwargs):
        raise RuntimeError("sqlite read failure")

    monkeypatch.setattr(SqliteStorageAdapter, "restore_session", boom_restore)
    with pytest.raises(RuntimeError, match="sqlite read failure"):
        desk.core_export(zid, None, cfg, resolved_paths, fingerprint=canon_fp, zid=zid, language="de")


# =============================================================================
# M5: Orphan overview_selections, save_receipts, indexed/bounded scan, query_readonly
# =============================================================================
def test_m5_sqlite_orphan_cleanup_index_bounded_scan_and_literal_readonly(tmp_path: Path):
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db = adapter.db

    # 1. Index idx_sentences_source exists after run_migrations
    with db.get_connection(read_only=True) as conn:
        idx_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_sentences_source';"
        ).fetchone()
    assert idx_row is not None

    # 2. delete_sentence & save_session_bundle clean orphaned overview_selections
    zid = "20261209140501"
    db.save_session_bundle(
        session={"zid": zid, "slug": "orph", "source_language": "de", "target_language": "ru", "text_mode": "multi"},
        sentences=[
            {"session_zid": zid, "sentence_index": 1, "sentence_source": "Eins.", "sentence_destination": "One."},
            {"session_zid": zid, "sentence_index": 2, "sentence_source": "Zwei.", "sentence_destination": "Two."},
        ],
        words=[
            {"session_zid": zid, "sentence_index": 1, "token_order": 0, "quotation": "Eins", "lemma": "eins", "morphology": "Num;Card"},
            {"session_zid": zid, "sentence_index": 1, "token_order": 1, "quotation": "und", "lemma": "und"},
            {"session_zid": zid, "sentence_index": 2, "token_order": 0, "quotation": "Zwei", "lemma": "zwei"},
        ],
    )
    adapter.update_word_selection(zid, 0, 0, 1, target_sentence_idx=1, overview=True)
    adapter.update_word_selection(zid, 0, 1, 1, target_sentence_idx=1, overview=True)
    adapter.update_word_selection(zid, 0, 0, 1, target_sentence_idx=2, overview=True)

    # delete_sentence removes sentence 2 overview_selections
    assert db.delete_sentence(zid, 2) is True
    assert (2, 0) not in adapter.get_overview_selection_coords(zid)
    assert (1, 0) in adapter.get_overview_selection_coords(zid)

    # save_session_bundle removing token_order=1 prunes orphaned (1, 1) overview_selection
    db.save_session_bundle(
        session={"zid": zid, "slug": "orph", "source_language": "de", "target_language": "ru", "text_mode": "single"},
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Eins.", "sentence_destination": "One."}],
        words=[{"session_zid": zid, "sentence_index": 1, "token_order": 0, "quotation": "Eins", "lemma": "eins", "morphology": "Num;Card"}],
    )
    coords = adapter.get_overview_selection_coords(zid)
    assert (1, 0) in coords
    assert (1, 1) not in coords

    # 3. query_readonly permits semicolons inside string literals and rejects chained SQL
    rows = db.query_readonly("SELECT lemma FROM words WHERE morphology LIKE '%;%';")
    assert [r["lemma"] for r in rows] == ["eins"]
    lit_rows = db.query_readonly("SELECT 'it''s;ok' AS msg;")
    assert lit_rows == [{"msg": "it's;ok"}]
    with pytest.raises(QuerySecurityError) as qerr1:
        db.query_readonly("SELECT 1; DROP TABLE words;")
    assert qerr1.value.error_code == "MUTATION_NOT_ALLOWED"
    with pytest.raises(QuerySecurityError) as qerr2:
        db.query_readonly("SELECT 1 -- harmless\n; SELECT 2")
    assert qerr2.value.error_code == "MUTATION_NOT_ALLOWED"

    # 4. find_sentence_by_strategy bounded scan works with max_scan
    found = db.find_sentence_by_strategy("Eins.", language="de", target_language="ru", strategy="normalized", max_scan=50)
    assert len(found) == 1 and found[0]["sentence_destination"] == "One."

    # 5. save_receipts cleaned on soft_delete_session, delete_session, and purge_orphan_runtime_state
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO save_receipts(request_id, session_zid, digest, expires_at, outcome) VALUES (?, ?, ?, ?, ?);",
            ("req-1", zid, "dig1", 9999999999, "{}"),
        )
        conn.execute(
            "INSERT INTO save_receipts(request_id, session_zid, digest, expires_at, outcome) VALUES (?, ?, ?, ?, ?);",
            ("req-orphan", "20261209999999", "dig2", 9999999999, "{}"),
        )
    db.soft_delete_session(zid)
    with db.get_connection(read_only=True) as conn:
        left = [r[0] for r in conn.execute("SELECT request_id FROM save_receipts;").fetchall()]
    assert "req-1" not in left
    assert "req-orphan" in left

    removed = db.purge_orphan_runtime_state()
    assert removed >= 1
    with db.get_connection(read_only=True) as conn:
        left_after = [r[0] for r in conn.execute("SELECT request_id FROM save_receipts;").fetchall()]
    assert left_after == []


# =============================================================================
# M6: parse_tsv_to_bundle & migrate_tsvs_to_db
# =============================================================================
def test_m6_parse_tsv_and_migrate_preserve_token_order_roles_ascii_gender_and_filter_failures(tmp_path: Path):
    cfg, resolved_paths, adapter = _make_sqlite_env(
        tmp_path,
        lemma="SrcLemma",
        word_translation="Meaning",
        gender="GramGender",
        selected="Chosen",
    )
    tsv_text = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
        "Quotation\tSrcLemma\tMeaning\tGramGender\tLeitnerBox\tChosen\tExtraCol\n"
        "5\t1\tDer Hund.\tError calling Google Translate: HTTP 429 Too Many Requests\t"
        "Hund\tHund\t[FAILED]\tmasc\t²\t1\tNoteA\n"
        "12\t1\tDer Hund.\tError calling Google Translate: HTTP 429 Too Many Requests\t"
        "läuft\tlaufen\tбежать\tNone\t3\t0\tNoteB\n"
    )
    bundle = desk.parse_tsv_to_bundle(
        tsv_text,
        session_zid="20261209140601",
        language="de",
        config=cfg,
        resolved_paths=resolved_paths,
        allow_path=False,
    )
    assert bundle["sentences"][0]["sentence_destination"] is None
    w0, w1 = bundle["words"]
    assert w0["token_order"] == 5
    assert w0["lemma"] == "Hund"
    assert w0["word_destination"] is None
    assert w0["gender"] == "m"
    assert w0["leitner_box"] == 1
    assert w0["selected"] == 1
    assert w0["extra_fields"] == {"ExtraCol": "NoteA"}
    assert w1["token_order"] == 12
    assert w1["word_destination"] == "бежать"
    assert w1["gender"] is None
    assert w1["leitner_box"] == 3

    # Also test migrate_tsvs_to_db with the same TSV file
    tsv_file = Path(resolved_paths["results_dir"]) / "20261209140602-migrated.de.tsv"
    tsv_file.write_text(tsv_text, encoding="utf-8")
    mig_res = desk.migrate_tsvs_to_db(resolved_paths["results_dir"], config=cfg, resolved_paths=resolved_paths)
    assert mig_res["migrated_sessions"] == 1
    migrated_bundle = adapter.db.get_session_bundle("20261209140602")
    assert migrated_bundle["sentences"][0]["sentence_destination"] is None
    mw0, mw1 = migrated_bundle["words"]
    assert mw0["token_order"] == 5
    assert mw0["word_destination"] is None
    assert mw0["gender"] == "m"
    assert mw0["leitner_box"] == 1
    assert mw0["selected"] == 1
    assert mw0["extra_fields"] == {"ExtraCol": "NoteA"}
    assert mw1["token_order"] == 12
    assert mw1["word_destination"] == "бежать"
    assert mw1["gender"] is None


# =============================================================================
# M7: load_config relative paths & SentenceBoundaryConfig bounds
# =============================================================================
def test_m7_load_config_resolves_bare_relative_paths_from_other_cwd(tmp_path: Path, monkeypatch):
    cfg_dir = tmp_path / "app_cfg"
    cfg_dir.mkdir()
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()

    # Minimal required path fixtures
    (cfg_dir / "kw_ws").mkdir()
    (cfg_dir / "python.exe").write_text("", encoding="utf-8")
    (cfg_dir / "kw.py").write_text("", encoding="utf-8")
    (cfg_dir / "if_headless.py").write_text("", encoding="utf-8")
    (cfg_dir / "anki-mapping.ini").write_text("[fields]\nWordSource=\n", encoding="utf-8")

    ini_path = cfg_dir / "config.ini"
    ini_path.write_text(
        "[paths]\n"
        "kardenwort_workspace = kw_ws\n"
        "kardenwort_python = python.exe\n"
        "kardenwort_script = kw.py\n"
        "intellifiller_headless = if_headless.py\n"
        "\n[settings]\n"
        "favorites_output_dir = favorites\n"
        "anki_mapping_file = anki-mapping.ini\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(other_cwd)
    _, resolved, _, _ = desk.load_config(ini_path)
    assert resolved["favorites_output_dir"] == (cfg_dir / "favorites").resolve()
    assert resolved["anki_mapping_file"] == (cfg_dir / "anki-mapping.ini").resolve()


@pytest.mark.parametrize(
    "section,option,value",
    [
        (SEC_SENTENCES_MODE, "punctuation_marks", ""),
        (SEC_SETTINGS, "anki_context_mode", "invalid"),
        (SEC_SETTINGS, "anki_context_words_before", "-1"),
        (SEC_SETTINGS, "anki_context_words_after", "-2"),
        (SEC_SETTINGS, "anki_context_max_words", "-5"),
        (SEC_SETTINGS, "anki_translated_context_words_before", "-1"),
        (SEC_SETTINGS, "anki_translated_context_words_after", "-1"),
        (SEC_SETTINGS, "anki_translated_context_max_words", "-1"),
    ],
)
def test_m7_sentence_boundary_config_from_config_enforces_schema_bounds(section, option, value):
    cp = configparser.ConfigParser()
    cp.add_section(SEC_SETTINGS)
    cp.add_section(SEC_SENTENCES_MODE)
    cp.set(section, option, value)
    with pytest.raises(ValueError):
        SentenceBoundaryConfig.from_config(cp)


# =============================================================================
# M8: run_lookup_flow & cross_pollinate_from_siblings
# =============================================================================
def test_m8_run_lookup_flow_guards_wordfill_failures_provenance_and_save_errors(tmp_path: Path, monkeypatch):
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261209140801"
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "SentenceDestination",
        "Quotation", "WordSource", "WordDestination", "WordSourceMorphologyAI", "WordSourceIPA",
    ]
    rows = [
        ["0", "1", "Haus und Baum.", "", "Haus", "Haus", "", "", ""],
        ["1", "1", "Haus und Baum.", "", "Baum", "Baum", "", "", ""],
    ]

    adapter.db.save_session_bundle(
        session={"zid": zid, "slug": "haus-und-baum", "source_language": "de", "target_language": "ru", "source_raw_text": "Haus und Baum."},
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Haus und Baum."}],
        words=[
            {"session_zid": zid, "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus"},
            {"session_zid": zid, "sentence_index": 1, "token_order": 1, "quotation": "Baum", "lemma": "Baum"},
        ],
    )

    monkeypatch.setattr(desk, "load_kardenwort_config", lambda ws: cfg)
    monkeypatch.setattr(desk, "get_storage_adapter", lambda c, rp: adapter)
    monkeypatch.setattr(
        desk,
        "_lookup_cached_sentence_translation",
        lambda *a, **kw: ({0: "Дом и дерево."}, "live:google"),
    )
    monkeypatch.setattr(desk, "prepare_lookup_tsv", lambda *a, **kw: str(zid))
    monkeypatch.setattr(adapter, "load_tsv_rows", lambda p: (["# lang"], list(headers), [list(r) for r in rows]))

    # Blended wordfill for 'Haus' should be skipped; 'Baum' wordfill succeeds
    def fake_find_wf(lemma, lang, wf_cfg, exclude_path=None):
        if lemma == "Haus":
            return {"WordDestination": "дом", "_provenance": "corpus:wordfill"}
        return {"WordDestination": "дерево", "_provenance": "corpus:wordfill"}

    monkeypatch.setattr(desk, "find_wordfill_match", fake_find_wf)
    monkeypatch.setattr(
        desk,
        "is_blended_wordfill_match_for_single_occurrence",
        lambda row, h, rf, lemma, match: lemma == "Haus",
    )
    # Fast-path returns a stored failure string for 'Haus' -> must NOT be written
    monkeypatch.setattr(
        desk,
        "translate_lemmas_fast_path",
        lambda lemmas, *a, **kw: desk.ProvenanceDict(
            {"Haus": "Error calling Google Translate: HTTP 429 Too Many Requests"},
            provenance="live:google",
        ),
    )

    saved_calls = []

    def spy_save_session(**kwargs):
        saved_calls.append(kwargs)
        return zid

    monkeypatch.setattr(adapter, "save_session", spy_save_session)
    res = desk.run_lookup_flow(
        "Haus und Baum.",
        "de",
        "ru",
        "html",
        cfg,
        resolved_paths,
        {"lookup_ttl_seconds": 0, "run_intellifiller": False},
        zid,
        wordfill_cfg={"enabled": True},
        no_checksum_lookup=True,
    )
    assert len(saved_calls) == 1
    saved_rows = saved_calls[0]["data_rows"]
    col_wd = headers.index("WordDestination")
    # 'Haus' skipped blended wordfill AND rejected stored 429 fast-path failure
    assert saved_rows[0][col_wd] == ""
    # 'Baum' accepted wordfill and recorded provenance
    assert saved_rows[1][col_wd] == "дерево"
    assert saved_calls[0].get("row_provenances")
    assert any(v == "corpus:wordfill" for v in saved_calls[0]["row_provenances"].values())

    # Fail-fast propagation if save_session raises
    def fail_save_session(**kwargs):
        raise RuntimeError("sqlite disk full")

    monkeypatch.setattr(adapter, "save_session", fail_save_session)
    with pytest.raises(RuntimeError, match="sqlite disk full"):
        desk.run_lookup_flow(
            "Haus und Baum.",
            "de",
            "ru",
            "html",
            cfg,
            resolved_paths,
            {"lookup_ttl_seconds": 0, "run_intellifiller": False},
            zid,
            wordfill_cfg={"enabled": False},
            no_checksum_lookup=True,
        )


def test_m8_cross_pollinate_from_siblings_honors_custom_role_fields(tmp_path: Path):
    cfg, resolved_paths, adapter = _make_sqlite_env(
        tmp_path,
        word_translation="Meaning",
        morphology="MorphNotes",
        ipa="PhoneticIPA",
    )
    sib_zid = "20261209140810"
    cur_zid = "20261209140815"
    adapter.db.save_session_bundle(
        session={"zid": sib_zid, "slug": "sib", "source_language": "de", "target_language": "ru"},
        sentences=[{"session_zid": sib_zid, "sentence_index": 1, "sentence_source": "Haus."}],
        words=[{
            "session_zid": sib_zid, "sentence_index": 1, "token_order": 0,
            "quotation": "Haus", "lemma": "Haus",
            "word_destination": "дом", "morphology": "Noun.Neut", "ipa": "[haʊ̯s]",
        }],
    )
    adapter.db.save_session_bundle(
        session={"zid": cur_zid, "slug": "cur", "source_language": "de", "target_language": "ru"},
        sentences=[{"session_zid": cur_zid, "sentence_index": 1, "sentence_source": "Haus."}],
        words=[{"session_zid": cur_zid, "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus"}],
    )
    headers = ["TokenOrder", "SentenceSourceIndex", "WordSource", "Meaning", "MorphNotes", "PhoneticIPA"]
    data_rows = [["0", "1", "Haus", "", "", ""]]
    role_fields = {
        "lemma": "WordSource",
        "word_translation": "Meaning",
        "morphology": "MorphNotes",
        "ipa": "PhoneticIPA",
        "sentence_index": "SentenceSourceIndex",
    }
    updated = desk.cross_pollinate_from_siblings(
        Path(f"{cur_zid}-cur.de.tsv"),
        data_rows,
        headers,
        role_fields,
        storage_adapter=adapter,
        is_sqlite=True,
    )
    assert updated[0][3] == "дом"
    assert updated[0][4] == "Noun.Neut"
    assert updated[0][5] == "[haʊ̯s]"


# =============================================================================
# L1-L10: LOW backend/config/hygiene items
# =============================================================================
def test_l1_migration_failed_and_ambiguous_occurrence_in_catalog_and_enum():
    catalog = json.loads((Path(__file__).resolve().parent.parent / "schemas" / "error_catalog.json").read_text(encoding="utf-8"))
    catalog_codes = {entry["code"] for entry in catalog["error_codes"]}
    enum_codes = {m.value for m in ErrorCode}
    for code in ("MIGRATION_FAILED", "AMBIGUOUS_OCCURRENCE"):
        assert code in catalog_codes
        assert code in enum_codes


def test_l2_dead_rate_limit_imports_removed():
    root = Path(__file__).resolve().parent.parent
    for fname in ("kardenwort_alignment.py", "kardenwort_progressive_completion.py"):
        src = (root / fname).read_text(encoding="utf-8")
        assert "_is_rate_limit_failure" not in src


def test_l3_row_sentence_index_handles_empty_main_map():
    assert alignment.row_sentence_index(["Haus"], None, {}) is None


def test_l4_text_work_reports_multi_bucket_details_and_preserves_single_bucket_shape():
    # Single-bucket and complete shapes stay minimal for backward compatibility
    assert unresolved_work.text_work(
        [{"sentence_index": 1, "sentence_destination": "[FAILED]", "text_provenance": ""}]
    ) == {"state": "failed", "sentence_indices": [1]}
    assert unresolved_work.text_work(
        [{"sentence_index": 1, "sentence_destination": "Ok.", "text_provenance": "live:google"}]
    ) == {"state": "complete", "sentence_indices": []}

    # Multi-bucket includes full sorted indices and per-bucket breakdown
    multi = unresolved_work.text_work([
        {"sentence_index": 1, "sentence_destination": "[FAILED]", "text_provenance": ""},
        {"sentence_index": 2, "sentence_destination": None, "text_provenance": ""},
        {"sentence_index": 3, "sentence_destination": "", "text_provenance": ""},
        {"sentence_index": 4, "sentence_destination": "Done.", "text_provenance": "live:google"},
    ])
    assert multi["state"] == "failed"
    assert multi["sentence_indices"] == [1, 2, 3]
    assert multi["buckets"] == {"failed": [1], "missing": [2], "unknown": [3]}


def test_l5_reword_fallback_verifies_target_lemma_and_project_rows_handles_short_rows():
    headers = ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordDestination"]
    rows = [["0", "1", "Haus", ""]]
    with pytest.raises(reword.InvalidRewordTarget):
        reword.resolve_selection(
            rows,
            headers,
            targets=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "Baum"}],
            lemma_field="WordSource",
        )
    # Matching target_lemma succeeds
    sel = reword.resolve_selection(
        rows,
        headers,
        targets=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "Haus"}],
        lemma_field="WordSource",
    )
    assert sel.rows == (0,)

    # Short row in project_rows does not raise KeyError (also leaves unprojected missing columns as '')
    short_rows = [["0", "1", "Haus"]]
    projected = reword.project_rows(
        short_rows,
        headers + ["ExtraNote"],
        {"trans": "WordDestination"},
        {("1", "0"): {"0": {"trans": "дом"}}},
        lemma_field="WordSource",
    )
    assert projected == [["0", "1", "Haus", "дом", ""]]


def test_l6_safe_trace_uses_word_bounded_source_redaction():
    assert diagnostics.safe_trace("req-reword-123", "fallback", sources=["word"]) == "req-reword-123"
    assert diagnostics.safe_trace("req-word-123", "fallback", sources=["word"]) == "fallback"
    assert diagnostics.safe_trace("key-secret", "fallback", secrets=["secret"]) == "fallback"


def test_l7_kardenwort_db_imports_set():
    assert hasattr(db_mod, "Set")


def test_l8_cooldown_normalization_warning_clear_and_tier3_per_lemma_provenance(tmp_path: Path, monkeypatch, caplog):
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    desk.clear_provider_cooldowns(config=cfg, resolved_paths=resolved_paths)

    # Warning logged in SQLite mode + normalized task_type lookup
    with caplog.at_level(logging.WARNING):
        desk.record_provider_cooldown("google", duration=30.0, config=cfg, resolved_paths=resolved_paths, task_type="lemma")
    assert any("google" in rec.message and "cooldown" in rec.message.lower() for rec in caplog.records)
    assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=resolved_paths, task_type=" LEMMA ") is True
    assert desk.get_provider_cooldown_remaining("google", config=cfg, resolved_paths=resolved_paths, task_type="LEMMA") > 0

    # clear_provider_cooldowns clears BOTH SQLite AND in-memory state
    desk._provider_cooldowns["lemma:google"] = 9999999999.0
    desk._active_session_providers["20261209140899"] = {"text": "google"}
    desk.clear_provider_cooldowns(config=cfg, resolved_paths=resolved_paths)
    assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=resolved_paths, task_type="lemma") is False
    assert desk._provider_cooldowns == {}
    assert desk._active_session_providers == {}

    # Tier-3 per-lemma ProvenanceString attribution
    cfg.set(SEC_PIPELINE, "lemma_provider_chain", "google, deepl")
    cfg.set(SEC_PIPELINE, "provider_strategy", "chain")
    monkeypatch.setattr(desk, "is_network_online_multi", lambda hosts=None: True)

    def fake_translate_text(text_val, src, tgt, config, rp, provider="google", **kwargs):
        # Force batch tiers (0, 1, 2) to fail alignment via empty/mismatched output
        if ";" in text_val or "\n" in text_val:
            return "unaligned"
        if text_val == "Haus":
            return ProvenanceString("дом", provenance="live:google")
        if text_val == "Baum":
            if provider == "google":
                raise RuntimeError("transient single failure")
            return ProvenanceString("дерево", provenance="live:deepl")
        return ProvenanceString(text_val, provenance=f"live:{provider}")

    monkeypatch.setattr(desk, "translate_text", fake_translate_text)
    res = desk.translate_lemmas_fast_path(["Haus", "Baum"], "de", "ru", cfg, resolved_paths, "google")
    assert res["Haus"] == "дом"
    assert res["Baum"] == "дерево"
    assert getattr(res["Haus"], "provenance", None) == "live:google"
    assert getattr(res["Baum"], "provenance", None) == "live:deepl"


def test_l9_allows_german_article_uses_isupper():
    assert grammar._allows_german_article("Haus", None) is True
    assert grammar._allows_german_article("123", None) is False
    assert grammar._allows_german_article("-test", None) is False
    assert grammar._allows_german_article("(Test)", None) is False
    assert grammar.format_lemma_article_tooltip("123", "m", "de") == "123"
    assert grammar.format_lemma_article_tooltip("Haus", "n", "de") == "das Haus"


def test_l10_audited_silent_except_exception_pass_blocks_replaced():
    root = Path(__file__).resolve().parent.parent
    # kardenwort_db.py must have zero silent 'except Exception: pass' handlers
    db_tree = ast.parse((root / "kardenwort_db.py").read_text(encoding="utf-8"))
    db_silent = [
        node.lineno
        for node in ast.walk(db_tree)
        if isinstance(node, ast.ExceptHandler)
        and len(node.body) == 1
        and isinstance(node.body[0], ast.Pass)
        and (node.type is None or ast.unparse(node.type) == "Exception")
    ]
    assert db_silent == [], f"Unexpected silent except Exception: pass in kardenwort_db.py: {db_silent}"

    # Audited functions in kardenwort_desk.py must have zero silent 'except Exception: pass'
    desk_tree = ast.parse((root / "kardenwort_desk.py").read_text(encoding="utf-8"))
    audited_funcs = {
        "record_provider_cooldown",
        "record_provider_failover",
        "_seed_cli_occurrence_provenances",
        "write_update_js",
        "cmd_progressive_worker",
    }
    desk_silent = []
    for fn in ast.walk(desk_tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name in audited_funcs:
            for sub in ast.walk(fn):
                if (
                    isinstance(sub, ast.ExceptHandler)
                    and len(sub.body) == 1
                    and isinstance(sub.body[0], ast.Pass)
                    and (sub.type is None or ast.unparse(sub.type) == "Exception")
                ):
                    desk_silent.append((fn.name, sub.lineno))
    assert desk_silent == [], f"Unexpected silent except Exception: pass in audited desk funcs: {desk_silent}"
