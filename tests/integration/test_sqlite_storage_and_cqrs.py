"""Canonical integration & property suite for SQLite storage, CQRS, preferences, and backup safety.

Covers UC-01, UC-04, and UC-09 against real isolated SQLite databases with zero DB mocks
and zero sleeps, including Seeded Property Test #2 (CQRS & Occurrence Isolation).
"""
from __future__ import annotations

import configparser
import errno
import json
import logging
import os
from pathlib import Path
import random
import re
import socket
import sqlite3
import time
from types import SimpleNamespace
from typing import Any
import urllib.error
import urllib.request

import pytest

from kardenwort_db import KardenwortDB, QueryExecutionError
import kardenwort_desk as desk
from kardenwort_desk import ErrorCode, SqliteStorageAdapter, StructuredError
from kardenwort_isolation import OFFLINE_MOCK_PORT, derive_protected_ports
import kardenwort_preferences as legacy_preferences
from kardenwort_save_receipts import SaveReceipt, SaveReceiptError
from kardenwort_sqlite_preferences import PreferenceConflict, PreferencesAdapter
import kardenwort_state_backup as state_backup
from tests.live_asset_firewall import (
    LiveAssetPolicy,
    consume_firewall_violations,
    expect_firewall_violation,
    get_active_firewall_policy,
    load_live_config,
    resolve_live_db_path,
    temporary_firewall_policy,
)


DEFAULT_MAPPING = (
    "[fields]\n"
    "TokenOrder\n"
    "SentenceSourceIndex\n"
    "SentenceSourceContextLeft\n"
    "SentenceSource\n"
    "SentenceSourceContextRight\n"
    "SentenceDestinationContextLeft\n"
    "SentenceDestination\n"
    "SentenceDestinationContextRight\n"
    "Quotation\n"
    "WordSource\n"
    "WordSourceInflectedForm\n"
    "WordDestination\n"
    "WordSourceMorphologyAI\n"
    "WordSourceIPA\n"
    "WordSourcePOS\n"
    "WordSourceGender\n"
    "DeskSelected\n\n"
    "[desk_columns]\n"
    "Quotation=quotation\n"
    "WordSource=lemma\n"
    "WordSourceInflectedForm=inflected\n"
    "SentenceSourceIndex=sentence_index\n"
    "SentenceSource=sentence_source\n"
    "SentenceDestination=sentence_destination\n"
    "WordDestination=word_translation\n"
    "WordSourceMorphologyAI=morphology\n"
    "WordSourceIPA=ipa\n"
    "WordSourcePOS=pos\n"
    "WordSourceGender=gender\n"
    "DeskSelected=selected\n\n"
    "[desk_editable]\n"
    "editable_columns=WordSource,WordDestination,WordSourceGender,DeskSelected\n"
)


def _make_sqlite_env(
    tmp_path: Path,
    *,
    mapping_text: str | None = None,
    context_window_left: int = 1,
    context_window_right: int = 1,
) -> tuple[configparser.ConfigParser, dict[str, Any], SqliteStorageAdapter]:
    db_path = tmp_path / "kardenwort.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(exist_ok=True)
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(mapping_text or DEFAULT_MAPPING, encoding="utf-8")

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(db_path),
                "cache_ttl_seconds": "86400",
            },
            "settings": {
                "default_language": "de",
                "default_target_language": "ru",
                "anki_mapping_file": str(mapping_path),
                "lookup_ttl_seconds": "300",
                "context_window_left": str(context_window_left),
                "context_window_right": str(context_window_right),
            },
            "pipeline": {
                "text_provider_chain": "google",
                "lemma_provider_chain": "google",
                "lemma_base_provider": "google",
                "failover_strategy": "strict",
            },
        }
    )
    resolved_paths: dict[str, Any] = {
        "base_dir": tmp_path,
        "results_dir": results_dir,
        "sqlite_db_path": db_path,
        "anki_mapping_file": mapping_path,
    }
    adapter = SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_path)
    return cfg, resolved_paths, adapter


def _seed_three_sentence_session(adapter: SqliteStorageAdapter, zid: str = "20261214100001") -> str:
    sentences = [
        {"sentence_index": 1, "sentence_source": "Das Haus ist alt.", "sentence_destination": "Dom staryi."},
        {"sentence_index": 2, "sentence_source": "Im Haus wohnt Anna.", "sentence_destination": "V dome zhivet Anna."},
        {"sentence_index": 3, "sentence_source": "Ein Haus am See.", "sentence_destination": "Dom u ozera."},
    ]
    words = [
        {
            "sentence_index": 1,
            "token_order": 0,
            "quotation": "Haus",
            "lemma": "Haus",
            "inflected_form": "Haus",
            "word_destination": "dom-1",
            "pos": "NOUN",
            "gender": "n",
            "selected": 0,
        },
        {
            "sentence_index": 1,
            "token_order": 1,
            "quotation": "alt",
            "lemma": "alt",
            "inflected_form": "alt",
            "word_destination": "staryi",
            "pos": "ADJ",
            "gender": "",
            "selected": 0,
        },
        {
            "sentence_index": 2,
            "token_order": 0,
            "quotation": "Haus",
            "lemma": "Haus",
            "inflected_form": "Haus",
            "word_destination": "dom-2",
            "pos": "NOUN",
            "gender": "n",
            "selected": 0,
        },
        {
            "sentence_index": 3,
            "token_order": 0,
            "quotation": "Haus",
            "lemma": "Haus",
            "inflected_form": "Haus",
            "word_destination": "dom-3",
            "pos": "NOUN",
            "gender": "n",
            "selected": 0,
        },
    ]
    adapter.save_session(
        session_zid=zid,
        slug="das-haus-multi",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Das Haus ist alt. Im Haus wohnt Anna. Ein Haus am See.",
        sentences=sentences,
        words=words,
    )
    return zid


def _make_pre_ddl_db(tmp_path: Path, name: str) -> KardenwortDB:
    db_path = tmp_path / f"{name}.db"
    db = KardenwortDB(db_path=db_path)
    with db.get_connection() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS _migrations (filename TEXT PRIMARY KEY, applied_at TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS sessions (zid TEXT PRIMARY KEY, slug TEXT)")
        conn.execute("INSERT OR REPLACE INTO sessions(zid, slug) VALUES ('20261214101010', 'pre-ddl')")
    return db


# =============================================================================
# 1. Migrations, Integrity & WAL Pragmas
# =============================================================================

def test_sqlite_migrations_idempotent_and_wal_readonly_pragmas(tmp_path: Path):
    db_path = tmp_path / "pragmas.db"
    db = KardenwortDB(db_path=db_path, resolved_paths={"results_dir": tmp_path / "results"})

    first = db.run_migrations()
    assert len(first["applied"]) > 0
    second = db.run_migrations()
    assert second["applied"] == []

    with db.get_connection() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] > 0

    with db.get_connection(read_only=True) as ro_conn:
        assert ro_conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute(
                "INSERT INTO sessions(zid, slug, source_language, source_raw_text) "
                "VALUES ('20261214100099', 'ro-fail', 'de', 'Nope')"
            )


# =============================================================================
# 2. CQRS Single-Row Write Integrity, Case A Selection Isolation & Cascade Delete
# =============================================================================

def test_cqrs_single_row_write_isolation_and_stale_fingerprint_rejection(tmp_path: Path):
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    zid = _seed_three_sentence_session(adapter)

    # Single-row update_word mutates strictly sentence 1, token 0
    ok = adapter.update_word(zid, sentence_idx=1, token_order=0, field="word_destination", value="house-s1")
    assert ok is True

    by_coord = {(w["sentence_index"], w["token_order"]): w for w in adapter.db.get_words_by_session(zid)}
    assert by_coord[(1, 0)]["word_destination"] == "house-s1"
    assert by_coord[(2, 0)]["word_destination"] == "dom-2"
    assert by_coord[(3, 0)]["word_destination"] == "dom-3"
    assert "," not in by_coord[(1, 0)]["word_destination"]

    # core_edit_save mutates strictly sentence 2, token 0 without bleeding into sentences 1 or 3
    desk.core_edit_save(
        zid,
        [{"row_id": 2, "sentence_idx": 2, "token_order": 0, "column": "WordDestination", "value": "house-s2"}],
        cfg,
        resolved_paths,
        language="de",
    )
    by_coord = {(w["sentence_index"], w["token_order"]): w for w in adapter.db.get_words_by_session(zid)}
    assert by_coord[(1, 0)]["word_destination"] == "house-s1"
    assert by_coord[(2, 0)]["word_destination"] == "house-s2"
    assert by_coord[(3, 0)]["word_destination"] == "dom-3"

    # Stale fingerprint fails fast with ROW_STALE and leaves DB unchanged
    with pytest.raises(StructuredError) as exc_info:
        desk.core_edit_save(
            zid,
            [{"row_id": 3, "sentence_idx": 3, "token_order": 0, "column": "WordDestination", "value": "no-commit"}],
            cfg,
            resolved_paths,
            fingerprint="stale-fingerprint-value",
            language="de",
        )
    assert exc_info.value.error_code == ErrorCode.ROW_STALE
    by_coord = {(w["sentence_index"], w["token_order"]): w for w in adapter.db.get_words_by_session(zid)}
    assert by_coord[(3, 0)]["word_destination"] == "dom-3"


def test_case_a_selection_plane_isolation_and_cascading_session_delete(tmp_path: Path):
    _, _, adapter = _make_sqlite_env(tmp_path)
    zid = _seed_three_sentence_session(adapter, zid="20261214100002")

    # Overview selection via overview=True and via sentence_idx=0 must NOT mutate words.selected
    assert adapter.update_word_selection(zid, 1, 0, True, overview=True) is True
    assert adapter.update_word_selection(zid, 0, 1, True) is True

    words_after_overview = {
        (w["sentence_index"], w["token_order"]): w["selected"]
        for w in adapter.db.get_words_by_session(zid)
    }
    assert all(selected == 0 for selected in words_after_overview.values())
    overview_coords = adapter.get_overview_selection_coords(zid)
    assert (1, 0) in overview_coords
    assert (1, 1) in overview_coords

    # Sentence-scoped selection updates words.selected strictly for sentence 2, token 0
    assert adapter.update_word_selection(zid, 2, 0, True, overview=False) is True
    words_after_sent = {
        (w["sentence_index"], w["token_order"]): w["selected"]
        for w in adapter.db.get_words_by_session(zid)
    }
    assert words_after_sent[(2, 0)] == 1
    assert words_after_sent[(1, 0)] == 0
    assert words_after_sent[(3, 0)] == 0
    assert (2, 0) not in adapter.get_overview_selection_coords(zid)

    # Seed runtime tables and verify delete_session cascades completely
    with adapter.db.get_connection() as conn:
        conn.execute("INSERT INTO client_view_state(session_zid, client_id) VALUES (?, ?)", (zid, "a" * 32))
    assert adapter.db.delete_session(zid) is True

    with adapter.db.get_connection(read_only=True) as conn:
        for table in ("sessions", "sentences", "words", "overview_selections", "client_view_state"):
            col = "zid" if table == "sessions" else "session_zid"
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", (zid,)).fetchone()[0] == 0


# =============================================================================
# 3. Session Restore & Error Contracts
# =============================================================================

def test_session_restore_dynamic_context_and_missing_invalid_zid_errors(tmp_path: Path):
    _, _, adapter = _make_sqlite_env(tmp_path, context_window_left=2, context_window_right=2)
    zid = "20261214100003"
    sentences = [
        {"sentence_index": 1, "sentence_source": "S1.", "sentence_destination": "T1."},
        {"sentence_index": 2, "sentence_source": "S2.", "sentence_destination": "T2."},
        {"sentence_index": 3, "sentence_source": "S3.", "sentence_destination": "T3."},
        {"sentence_index": 4, "sentence_source": "S4.", "sentence_destination": "T4."},
    ]
    words = [
        {"sentence_index": 3, "token_order": 0, "quotation": "S3", "lemma": "S3", "selected": 1},
    ]
    adapter.save_session(
        session_zid=zid,
        slug="ctx-window",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="S1. S2. S3. S4.",
        sentences=sentences,
        words=words,
    )
    adapter.update_word_selection(zid, 3, 0, True, overview=True)

    restored = adapter.restore_session(zid, include_overview_selections=True)
    headers = restored["headers"]
    row = restored["data_rows"][0]
    assert row[headers.index("SentenceSourceIndex")] == "3"
    assert row[headers.index("SentenceSourceContextLeft")] == "S1. S2."
    assert row[headers.index("SentenceSource")] == "S3."
    assert row[headers.index("SentenceSourceContextRight")] == "S4."
    assert row[headers.index("SentenceDestinationContextLeft")] == "T1. T2."
    assert row[headers.index("SentenceDestination")] == "T3."
    assert row[headers.index("SentenceDestinationContextRight")] == "T4."
    assert row[headers.index("DeskSelected")] == "1"
    assert (3, 0) in set(restored.get("overview_selections") or set())

    with pytest.raises(StructuredError) as missing_exc:
        adapter.restore_session("20990101000000")
    assert missing_exc.value.error_code == ErrorCode.NOT_FOUND

    for invalid_zid in ("", "00000000000000"):
        with pytest.raises(StructuredError) as invalid_exc:
            adapter.restore_session(invalid_zid)
        assert invalid_exc.value.error_code == ErrorCode.INVALID_STATE


# =============================================================================
# 4. SQLite PreferencesAdapter & Legacy Dual-Section Sync
# =============================================================================

def test_sqlite_preferences_adapter_revisions_conflicts_and_browser_import(tmp_path: Path):
    db = KardenwortDB(db_path=tmp_path / "prefs.db", resolved_paths={"results_dir": tmp_path / "results"})
    db.run_migrations()
    store = PreferencesAdapter(db)

    # Invalid initial config rolls back completely without completion marker
    bad_cfg = configparser.ConfigParser()
    bad_cfg.read_dict({"rendering": {"filter_selected_only": "not-a-bool"}})
    with pytest.raises(ValueError):
        store.initialize(bad_cfg)
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM preferences").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM preference_metadata").fetchone()[0] == 0

    # Valid static import is atomic and idempotent on repeat calls
    cfg = configparser.ConfigParser()
    cfg.read_dict({"rendering": {"filter_selected_only": "true"}, "settings": {"default_language": "de"}})
    store.initialize(cfg)
    snap0 = store.snapshot()
    assert snap0["values"]["filter_selected_only"] is True
    assert snap0["revisions"]["filter_selected_only"] == 0

    updated = store.set("filter_selected_only", False, expected_revision=0)
    assert updated["revision"] == 1

    # Re-initializing with original config does not overwrite committed edit
    store.initialize(cfg)
    assert store.get("filter_selected_only") is False

    # Stale expected_revision raises PreferenceConflict with live snapshot
    with pytest.raises(PreferenceConflict) as conflict_exc:
        store.set("filter_selected_only", True, expected_revision=0)
    assert conflict_exc.value.current["values"]["filter_selected_only"] is False
    assert conflict_exc.value.current["revisions"]["filter_selected_only"] == 1

    # Browser import: atomic rollback on conflict, single commit on valid revisions, idempotent on retry
    client_id = "c" * 32
    with pytest.raises(PreferenceConflict):
        store.import_browser(
            client_id,
            {"filter_selected_only": True, "theme": "light"},
            {"filter_selected_only": 0, "theme": 0},
        )
    assert store.get("theme") != "light"

    first_import = store.import_browser(
        client_id,
        {"filter_selected_only": True, "theme": "light"},
        {"filter_selected_only": 1, "theme": 0},
    )
    assert first_import["imported"] is True
    assert first_import["values"]["filter_selected_only"] is True
    assert first_import["values"]["theme"] == "light"

    retry_import = store.import_browser(
        client_id,
        {"filter_selected_only": False, "theme": "dark"},
        {"filter_selected_only": 99, "theme": 99},
    )
    assert retry_import["imported"] is False
    assert retry_import["values"]["theme"] == "light"


def test_legacy_write_language_patches_both_sections_and_rejects_multiline(tmp_path: Path):
    cfg_path = tmp_path / "config.ini"
    original = (
        "; Top comment\n"
        "[settings]\n"
        "default_language = de\n"
        "default_target_language = ru\n\n"
        "[ui]\n"
        "theme = dark\n"
        "default_language = de\n"
    )
    cfg_path.write_text(original, encoding="utf-8")

    assert legacy_preferences.write_legacy_language("en", tmp_path) is True
    parsed = configparser.ConfigParser(interpolation=None)
    parsed.read(cfg_path, encoding="utf-8")
    assert parsed.get("settings", "default_language") == "en"
    assert parsed.get("ui", "default_language") == "en"
    assert parsed.get("settings", "default_target_language") == "ru"
    assert "; Top comment" in cfg_path.read_text(encoding="utf-8")

    before_bad = cfg_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        legacy_preferences.write_legacy_language("en\n[injected]\nx=1", tmp_path)
    assert cfg_path.read_text(encoding="utf-8") == before_bad


# =============================================================================
# 5. Custom anki-mapping.ini Role Column Canonicalization
# =============================================================================

def test_custom_role_columns_canonicalize_in_cross_pollinate_and_batch_update(tmp_path: Path):
    custom_mapping = (
        "[fields]\n"
        "TokenOrder\n"
        "SentenceSourceIndex\n"
        "SentenceSource\n"
        "Quotation\n"
        "CustomLemma\n"
        "CustomInflected\n"
        "CustomTrans\n"
        "CustomMorph\n"
        "CustomIPA\n"
        "CustomPOS\n"
        "CustomGender\n"
        "CustomNote\n\n"
        "[desk_columns]\n"
        "Quotation=quotation\n"
        "CustomLemma=lemma\n"
        "CustomInflected=inflected\n"
        "SentenceSourceIndex=sentence_index\n"
        "SentenceSource=sentence_source\n"
        "CustomTrans=word_translation\n"
        "CustomMorph=morphology\n"
        "CustomIPA=ipa\n"
        "CustomPOS=pos\n"
        "CustomGender=gender\n"
    )
    _, resolved_paths, adapter = _make_sqlite_env(tmp_path, mapping_text=custom_mapping)
    db = adapter.db

    sib_zid = "20261214102001"
    target_zid = "20261214102002"
    db.save_session_bundle(
        session={
            "zid": sib_zid,
            "slug": "sibling",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Baum.",
        },
        sentences=[{"session_zid": sib_zid, "sentence_index": 1, "sentence_source": "Baum."}],
        words=[
            {
                "session_zid": sib_zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Baum",
                "lemma": "Baum",
                "word_destination": "derevo",
                "morphology": "der Baum, die Baeume",
                "ipa": "/baum/",
                "pos": "NOUN",
                "gender": "m",
            }
        ],
    )
    db.save_session_bundle(
        session={
            "zid": target_zid,
            "slug": "target",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Baum.",
        },
        sentences=[{"session_zid": target_zid, "sentence_index": 1, "sentence_source": "Baum."}],
        words=[
            {
                "session_zid": target_zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Baum",
                "lemma": "Baum",
            }
        ],
    )

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "Quotation",
        "CustomLemma",
        "CustomInflected",
        "CustomTrans",
        "CustomMorph",
        "CustomIPA",
        "CustomPOS",
        "CustomGender",
        "CustomNote",
    ]
    data_rows = [["0", "1", "Baum.", "Baum", "Baum", "", "", "", "", "", "", ""]]
    mapping = desk.load_anki_mapping(resolved_paths["anki_mapping_file"])
    role_fields = desk.get_role_fields(mapping, headers)

    desk.cross_pollinate_from_siblings(
        resolved_paths["results_dir"] / f"{target_zid}-target.de.tsv",
        data_rows,
        headers,
        role_fields,
        storage_adapter=adapter,
        is_sqlite=True,
    )

    words = db.get_words_by_session(target_zid, parse_json=True)
    assert words[0]["word_destination"] == "derevo"
    assert words[0]["morphology"] == "der Baum, die Baeume"
    assert words[0]["ipa"] == "/baum/"
    assert not words[0].get("extra_fields")

    updated = adapter.batch_update_words(
        session_zid=target_zid,
        updates_list=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "updates": {
                    "CustomTrans": "tree-updated",
                    "CustomInflected": "Baeume",
                    "CustomPOS": "NOUN",
                    "CustomGender": "m",
                    "CustomMorph": "Nom Pl",
                    "CustomIPA": "/bɔʏmə/",
                    "CustomNote": "custom-extra-note",
                },
            }
        ],
        role_fields=role_fields,
    )
    assert updated == 1

    after = db.get_words_by_session(target_zid, parse_json=True)[0]
    assert after["word_destination"] == "tree-updated"
    assert after["inflected_form"] == "Baeume"
    assert after["pos"] == "NOUN"
    assert after["gender"] == "m"
    assert after["morphology"] == "Nom Pl"
    assert after["ipa"] == "/bɔʏmə/"
    assert after["extra_fields"] == {"CustomNote": "custom-extra-note"}


# =============================================================================
# 6. kardenwort_state_backup Atomic Non-Hardlink Fallback & TOCTOU Protection
# =============================================================================

def test_state_backup_verified_snapshot_and_corrupt_guard(tmp_path: Path):
    # Case 1: Clean pre-DDL snapshot via normal path
    db_clean = _make_pre_ddl_db(tmp_path, "clean_normal")
    target_clean = state_backup.backup_preference_migration(db_clean, state_backup.MIGRATION)
    assert target_clean is not None and target_clean.is_file()
    with sqlite3.connect(target_clean) as bak_conn:
        assert bak_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert bak_conn.execute("SELECT slug FROM sessions").fetchone()[0] == "pre-ddl"

    # Case 2: Existing corrupt backup must fail fast and never be overwritten
    db_corrupt = _make_pre_ddl_db(tmp_path, "existing_corrupt")
    corrupt_target = db_corrupt.db_path.with_name(db_corrupt.db_path.name + ".before-preferences.sqlite")
    corrupt_target.write_bytes(b"corrupt-owned-snapshot")
    with pytest.raises(sqlite3.DatabaseError):
        state_backup.backup_preference_migration(db_corrupt, state_backup.MIGRATION)
    assert corrupt_target.read_bytes() == b"corrupt-owned-snapshot"


def test_state_backup_exdev_fallback_and_corrupt_toctou_race(tmp_path: Path, monkeypatch):
    # Case 3: EXDEV fallback clean promotion with zero temp/lock residue
    def _raise_exdev(src, dst):
        raise OSError(errno.EXDEV, "cross-device link", str(src), None, str(dst))

    monkeypatch.setattr(state_backup.os, "link", _raise_exdev)
    db_exdev = _make_pre_ddl_db(tmp_path, "clean_exdev")
    target_exdev = state_backup.backup_preference_migration(db_exdev, state_backup.MIGRATION)
    assert target_exdev is not None and target_exdev.is_file()
    assert not target_exdev.with_name(target_exdev.name + ".lock").exists()
    assert not list(tmp_path.glob("clean_exdev.db.before-preferences.sqlite.*.tmp"))

    # Case 4: EXDEV TOCTOU race with corrupt target appearing before rename/replace
    db_race_bad = _make_pre_ddl_db(tmp_path, "race_corrupt")
    target_bad = db_race_bad.db_path.with_name(db_race_bad.db_path.name + ".before-preferences.sqlite")
    lock_bad = target_bad.with_name(target_bad.name + ".lock")
    raced_bytes = b"raced-corrupt-target"
    orig_open = state_backup.os.open
    rename_attr = "rename" if os.name == "nt" else "replace"
    orig_promote = getattr(state_backup.os, rename_attr)
    lock_flags: list[int] = []

    def _spy_open(path, flags, *args, **kwargs):
        if str(path) == str(lock_bad):
            lock_flags.append(flags)
        return orig_open(path, flags, *args, **kwargs)

    def _raced_corrupt_promote(src, dst):
        if str(dst) == str(target_bad) and not target_bad.exists():
            target_bad.write_bytes(raced_bytes)
        return orig_promote(src, dst)

    monkeypatch.setattr(state_backup.os, "open", _spy_open)
    monkeypatch.setattr(state_backup.os, rename_attr, _raced_corrupt_promote)
    with pytest.raises(sqlite3.DatabaseError):
        state_backup.backup_preference_migration(db_race_bad, state_backup.MIGRATION)
    assert target_bad.read_bytes() == raced_bytes
    assert lock_flags and all((f & state_backup.os.O_CREAT) and (f & state_backup.os.O_EXCL) for f in lock_flags)
    assert not lock_bad.exists()
    assert not list(tmp_path.glob("race_corrupt.db.before-preferences.sqlite.*.tmp"))


def test_state_backup_exdev_valid_toctou_race_reuses_snapshot(tmp_path: Path, monkeypatch):
    # Case 5: EXDEV TOCTOU race where valid identical snapshot appears before rename/replace
    def _raise_exdev(src, dst):
        raise OSError(errno.EXDEV, "cross-device link", str(src), None, str(dst))

    db_race_ok = _make_pre_ddl_db(tmp_path, "race_valid")
    target_ok = db_race_ok.db_path.with_name(db_race_ok.db_path.name + ".before-preferences.sqlite")
    rename_attr = "rename" if os.name == "nt" else "replace"
    orig_promote = getattr(state_backup.os, rename_attr)

    def _raced_valid_promote(src, dst):
        if str(dst) == str(target_ok) and not target_ok.exists():
            with sqlite3.connect(db_race_ok.db_path) as s_conn, sqlite3.connect(target_ok) as d_conn:
                s_conn.backup(d_conn)
        return orig_promote(src, dst)

    monkeypatch.setattr(state_backup.os, "link", _raise_exdev)
    monkeypatch.setattr(state_backup.os, rename_attr, _raced_valid_promote)
    out_ok = state_backup.backup_preference_migration(db_race_ok, state_backup.MIGRATION)
    assert out_ok == target_ok and target_ok.is_file()
    assert not target_ok.with_name(target_ok.name + ".lock").exists()
    assert not list(tmp_path.glob("race_valid.db.before-preferences.sqlite.*.tmp"))


# =============================================================================
# 7. Seeded Property Test #2: CQRS & Occurrence Isolation (220+ randomized ops)
# =============================================================================

def _build_property_session(adapter: SqliteStorageAdapter, zid: str) -> dict[tuple[int, int], dict[str, Any]]:
    shared_lemmas = ["Haus", "Weg", "Zeit", "Licht"]
    sentences = [
        {
            "sentence_index": s_idx,
            "sentence_source": f"Satz {s_idx} Haus Weg Zeit.",
            "sentence_destination": f"T{s_idx}",
        }
        for s_idx in range(1, 5)
    ]
    words: list[dict[str, Any]] = []
    model: dict[tuple[int, int], dict[str, Any]] = {}
    for s_idx in range(1, 5):
        token_count = 4 if s_idx % 2 == 1 else 3
        for t_idx in range(token_count):
            lemma = shared_lemmas[(s_idx + t_idx) % len(shared_lemmas)]
            dest = f"init_s{s_idx}_t{t_idx}"
            words.append(
                {
                    "sentence_index": s_idx,
                    "token_order": t_idx,
                    "quotation": lemma,
                    "lemma": lemma,
                    "inflected_form": lemma,
                    "word_destination": dest,
                    "pos": "NOUN",
                    "gender": "n",
                    "selected": 0,
                }
            )
            model[(s_idx, t_idx)] = {
                "alive": True,
                "lemma": lemma,
                "word_destination": dest,
                "gender": "n",
                "sentence_selected": False,
                "overview_selected": False,
            }
    adapter.save_session(
        session_zid=zid,
        slug="cqrs-property",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text=" ".join(s["sentence_source"] for s in sentences),
        sentences=sentences,
        words=words,
    )
    return model


def _assert_sqlite_matches_model(
    adapter: SqliteStorageAdapter,
    zid: str,
    model: dict[tuple[int, int], dict[str, Any]],
) -> None:
    db_words = {(w["sentence_index"], w["token_order"]): w for w in adapter.db.get_words_by_session(zid)}
    expected_alive = {coord for coord, state in model.items() if state["alive"]}
    assert set(db_words.keys()) == expected_alive

    for coord, state in model.items():
        if not state["alive"]:
            continue
        row = db_words[coord]
        assert row["word_destination"] == state["word_destination"]
        assert "," not in (row["word_destination"] or "")
        assert (row["gender"] or "") == state["gender"]
        assert bool(row["selected"]) is state["sentence_selected"]

    db_overview = adapter.get_overview_selection_coords(zid)
    expected_overview = {
        coord for coord, state in model.items() if state["alive"] and state["overview_selected"]
    }
    # Overview table retains coordinates for rows that were selected while alive; check alive rows strictly.
    alive_overview = db_overview & expected_alive
    assert alive_overview == expected_overview


def _next_receipt_id(rng: random.Random, epoch_now: int) -> str:
    return f"{epoch_now:010d}-{rng.getrandbits(128):032x}"


def test_property_cqrs_occurrence_isolation_seeded(tmp_path: Path):
    """Seeded Property Test #2: 240 randomized CQRS edit/select/delete/undo/reload ops."""
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261214109999"
    model = _build_property_session(adapter, zid)
    rng = random.Random(202612142)
    epoch_now = int(time.time())
    deleted_receipts: dict[tuple[int, int], str] = {}
    gender_choices = ["m", "f", "n", ""]

    for step in range(240):
        alive_coords = sorted(c for c, st in model.items() if st["alive"])
        deleted_coords = sorted(deleted_receipts.keys())
        op = rng.choices(
            ["edit_word", "edit_gender", "toggle_sentence_select", "toggle_overview_select",
             "delete_row", "undo_delete", "reload_cold"],
            weights=[30, 10, 20, 20, 10, 10, 10],
            k=1,
        )[0]

        if op == "edit_word" and alive_coords:
            s_idx, t_idx = rng.choice(alive_coords)
            new_val = f"v{step}_s{s_idx}_t{t_idx}"
            desk.core_edit_save(
                zid,
                [
                    {
                        "row_id": t_idx,
                        "sentence_idx": s_idx,
                        "token_order": t_idx,
                        "column": "WordDestination",
                        "value": new_val,
                    }
                ],
                cfg,
                resolved_paths,
                language="de",
            )
            model[(s_idx, t_idx)]["word_destination"] = new_val

        elif op == "edit_gender" and alive_coords:
            s_idx, t_idx = rng.choice(alive_coords)
            new_gender = rng.choice(gender_choices)
            desk.core_edit_save(
                zid,
                [
                    {
                        "row_id": t_idx,
                        "sentence_idx": s_idx,
                        "token_order": t_idx,
                        "column": "WordSourceGender",
                        "value": new_gender,
                    }
                ],
                cfg,
                resolved_paths,
                language="de",
            )
            model[(s_idx, t_idx)]["gender"] = new_gender

        elif op == "toggle_sentence_select" and alive_coords:
            s_idx, t_idx = rng.choice(alive_coords)
            new_flag = not model[(s_idx, t_idx)]["sentence_selected"]
            assert adapter.update_word_selection(zid, s_idx, t_idx, new_flag, overview=False) is True
            model[(s_idx, t_idx)]["sentence_selected"] = new_flag

        elif op == "toggle_overview_select" and alive_coords:
            s_idx, t_idx = rng.choice(alive_coords)
            new_flag = not model[(s_idx, t_idx)]["overview_selected"]
            assert adapter.update_word_selection(zid, s_idx, t_idx, new_flag, overview=True) is True
            model[(s_idx, t_idx)]["overview_selected"] = new_flag

        elif op == "delete_row" and len(alive_coords) > 2:
            s_idx, t_idx = rng.choice(alive_coords)
            delta = {
                "row_id": t_idx,
                "sentence_idx": s_idx,
                "token_order": t_idx,
                "column": "_delete",
                "value": True,
            }
            req_id = _next_receipt_id(rng, epoch_now)
            receipt = SaveReceipt.from_snapshot(req_id, zid, [delta], None, "de")
            desk.core_edit_save(zid, [delta], cfg, resolved_paths, language="de", receipt=receipt)
            model[(s_idx, t_idx)]["alive"] = False
            deleted_receipts[(s_idx, t_idx)] = req_id

        elif op == "undo_delete" and deleted_coords:
            s_idx, t_idx = rng.choice(deleted_coords)
            orig_req_id = deleted_receipts.pop((s_idx, t_idx))
            delta = {
                "row_id": t_idx,
                "sentence_idx": s_idx,
                "token_order": t_idx,
                "column": "_delete",
                "value": False,
                "restore_receipt": orig_req_id,
            }
            undo_req_id = _next_receipt_id(rng, epoch_now)
            undo_receipt = SaveReceipt.from_snapshot(undo_req_id, zid, [delta], None, "de")
            desk.core_edit_save(zid, [delta], cfg, resolved_paths, language="de", receipt=undo_receipt)
            model[(s_idx, t_idx)]["alive"] = True

        elif op == "reload_cold":
            fresh_adapter = SqliteStorageAdapter(
                config=cfg,
                resolved_paths=resolved_paths,
                db_path=resolved_paths["sqlite_db_path"],
            )
            restored_sent = fresh_adapter.restore_session(zid, include_overview_selections=False)
            restored_ov = fresh_adapter.restore_session(zid, include_overview_selections=True)
            headers = restored_sent["headers"]
            s_col = headers.index("SentenceSourceIndex")
            t_col = headers.index("TokenOrder")
            d_col = headers.index("WordDestination")
            sel_col = headers.index("DeskSelected")
            restored_map = {
                (int(r[s_col]), int(r[t_col])): (r[d_col], r[sel_col] == "1")
                for r in restored_sent["data_rows"]
            }
            expected_alive = {c for c, st in model.items() if st["alive"]}
            assert set(restored_map.keys()) == expected_alive
            for coord in expected_alive:
                assert restored_map[coord] == (
                    model[coord]["word_destination"],
                    model[coord]["sentence_selected"],
                )
            ov_coords = set(restored_ov.get("overview_selections") or set()) & expected_alive
            expected_ov = {c for c in expected_alive if model[c]["overview_selected"]}
            assert ov_coords == expected_ov

        _assert_sqlite_matches_model(adapter, zid, model)

    # Confirm invalid restoration receipt fails cleanly with SaveReceiptError
    with pytest.raises(SaveReceiptError):
        bad_delta = {
            "row_id": 0,
            "sentence_idx": 1,
            "token_order": 0,
            "column": "_delete",
            "value": False,
            "restore_receipt": _next_receipt_id(rng, epoch_now),
        }
        bad_receipt = SaveReceipt.from_snapshot(_next_receipt_id(rng, epoch_now), zid, [bad_delta], None, "de")
        desk.core_edit_save(zid, [bad_delta], cfg, resolved_paths, language="de", receipt=bad_receipt)


# =============================================================================
# 9. Malformed Anki Mapping Fail-Fast & Reprocess / Sibling Diagnostics
# =============================================================================

def test_malformed_anki_mapping_fails_fast_in_export_and_selected_pipeline(tmp_path: Path):
    bad_mapping = tmp_path / "bad-anki-mapping.ini"
    bad_mapping.write_text("bare line without section header\n", encoding="utf-8")

    results_dir = tmp_path / "results"
    results_dir.mkdir()
    fav_dir = tmp_path / "favorites"
    fav_dir.mkdir()
    kw_ws = tmp_path / "kw_ws"
    kw_ws.mkdir()
    (kw_ws / "config.ini").write_text("[settings]\ndefault_language = de\n", encoding="utf-8")

    zid = "20261215190201"
    tsv_path = results_dir / f"{zid}-sample.de.tsv"
    tsv_path.write_text("TokenOrder\tWordSource\tDeskSelected\n0\tHaus\t1\n", encoding="utf-8")

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "settings": {
                "save_to_favorites_on_export": "true",
                "copy_source_txt_to_favorites_on_export": "false",
                "send_to_anki_after_export": "false",
            }
        }
    )

    with pytest.raises(ValueError, match=r"anki_mapping_file"):
        desk.execute_export(
            tsv_path,
            [0],
            cfg,
            {"anki_mapping_file": bad_mapping, "favorites_output_dir": fav_dir},
            results_dir,
            zid,
            "de",
            False,
            [["0", "Haus", "1"]],
            ["TokenOrder", "WordSource", "DeskSelected"],
            [],
            save_to_favorites_override=True,
            send_to_anki_override=False,
        )

    cfg_path = tmp_path / "config.ini"
    cfg_path.write_text(
        f"[environment]\nkardenwort_workspace = {kw_ws}\n"
        f"[project_structure]\ngenerated_results_dir = {results_dir}\n"
        f"[storage]\nbackend = tsv\n"
        f"[settings]\ndefault_language = de\nfavorites_output_dir = {fav_dir}\n"
        f"anki_mapping_file = {bad_mapping}\nsend_to_anki_after_export = false\n",
        encoding="utf-8",
    )
    args = SimpleNamespace(config=cfg_path, language="de", files=[str(tsv_path)], trace_id=None, pause=False)
    with pytest.raises(ValueError, match=r"anki_mapping_file"):
        desk.execute_selected_pipeline(args, force_send_to_anki=False)

    assert desk._load_optional_anki_mapping({"anki_mapping_file": tmp_path / "missing.ini"}) is None


def test_reprocess_provenance_sqlite_error_and_corrupt_sibling_tsv_log_warnings(tmp_path: Path, caplog):
    reproc_root = tmp_path / "reproc"
    reproc_root.mkdir()
    _, resolved_paths, adapter = _make_sqlite_env(reproc_root)
    zid = "20261215190301"
    _seed_three_sentence_session(adapter, zid=zid)

    tsv_path = resolved_paths["results_dir"] / f"{zid}-sample.de.tsv"
    tsv_path.write_text(
        "TokenOrder\tWordSource\tWordDestination\tSentenceSourceIndex\n0\tHaus\tdom-1\t1\n",
        encoding="utf-8",
    )
    cfg_path = reproc_root / "config.ini"
    cfg_path.write_text(
        f"[storage]\nbackend = sqlite\nsqlite_db_path = {resolved_paths['sqlite_db_path']}\n"
        f"[settings]\ndefault_language = de\ndefault_target_language = ru\n"
        f"anki_mapping_file = {resolved_paths['anki_mapping_file']}\n"
        f"[project_structure]\ngenerated_results_dir = {resolved_paths['results_dir']}\n"
        f"[pipeline]\nlemma_reprocess_provider = none\nrun_lemmatizer = false\n"
        f"[classification]\nenabled = false\n"
        f"[wordfill]\nenabled = false\n",
        encoding="utf-8",
    )

    raw_conn = sqlite3.connect(adapter.db.db_path)
    try:
        raw_conn.execute("DROP TABLE words;")
        raw_conn.commit()
    finally:
        raw_conn.close()

    reproc_args = SimpleNamespace(
        config=cfg_path,
        tsv=str(tsv_path),
        rows="0",
        zid=zid,
        trace_id=f"{zid}:reproc",
        language="de",
    )
    with caplog.at_level(logging.WARNING, logger="kardenwort_desk"):
        desk.cmd_reprocess_worker(reproc_args)

    reproc_warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(zid in msg and "no such table: words" in msg for msg in reproc_warnings), reproc_warnings

    caplog.clear()
    sib_dir = tmp_path / "siblings"
    sib_dir.mkdir()
    working_tsv = sib_dir / "20261215190310-current.de.tsv"
    corrupt_sib = sib_dir / "20261215190311-corrupt.de.tsv"
    working_tsv.write_text("TokenOrder\tWordSource\tWordDestination\n0\tHaus\t\n", encoding="utf-8")
    corrupt_sib.write_bytes(b"\xff\xfe\x80\x81")

    with caplog.at_level(logging.WARNING, logger="kardenwort_desk"):
        desk.cross_pollinate_from_siblings(
            working_tsv,
            [["0", "Haus", ""]],
            ["TokenOrder", "WordSource", "WordDestination"],
            {"lemma": "WordSource", "word_translation": "WordDestination"},
            storage_adapter=None,
            is_sqlite=False,
        )

    sib_warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(corrupt_sib.name in msg for msg in sib_warnings), sib_warnings


def test_owner_checklist_runtime_defaults_provenance_and_tsv_deskselected_serialization(tmp_path: Path):
    """Task 3.3 (Owner Items 10A, 11A, 12A, 18A): runtime defaults, router, lookup provenance, and TSV selection."""
    # Items 11A & 12A: minimal config defaults match config.ini.template and omit dead fallback_to_tsv
    min_root = tmp_path / "min_cfg"
    min_root.mkdir()
    (min_root / "anki-mapping.ini").write_text(DEFAULT_MAPPING, encoding="utf-8")
    min_ini = min_root / "config.ini"
    min_ini.write_text("[settings]\nanki_mapping_file = ./anki-mapping.ini\n", encoding="utf-8")

    cfg, paths, gd, _ = desk.load_config(min_ini)
    assert cfg.get("settings", "default_language", fallback="") == "en"
    assert cfg.get("triggers", "run_lemma_enrichment", fallback="") == "manual"
    assert paths.get("storage_backend") == "sqlite"
    assert gd.get("server_enabled") is True
    assert "storage_fallback_to_tsv" not in paths
    router = desk.StorageRouter(config=cfg, resolved_paths=paths)
    assert not hasattr(router, "fallback_to_tsv")

    # Item 10A & 18A: SQLite provenance stays None when missing; SQLite words.selected stays 0/1
    # while restore_session serializes unchecked DeskSelected as "" (never "0")
    sq_root = tmp_path / "sq_env"
    sq_root.mkdir()
    sq_cfg, sq_paths, adapter = _make_sqlite_env(sq_root)
    zid = "20261215193301"
    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "WordSource",
        "WordSourceInflectedForm",
        "WordDestination",
        "DeskSelected",
    ]
    rows = [
        ["0", "1", "Das Haus.", "Dom.", "Haus", "Haus", "dom", "1"],
        ["1", "1", "Das Haus.", "Dom.", "Baum", "Baum", "derevo", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug="owner-checklist",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        headers=headers,
        data_rows=rows,
        text_provenance=None,
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Das Haus.",
                "sentence_destination": "Dom.",
                "sentence_destination2": "Dom.",
                "text_provenance": None,
            }
        ],
    )
    matches = adapter.find_sentence_by_strategy(
        sentence_text="Das Haus.",
        language="de",
        target_language="ru",
        strategy="normalized",
        allow_fallback=True,
        exclude_zid="99999999999999",
        limit=1,
    )
    sent_map, prov = desk._validated_lookup_sentence_match(matches)
    assert sent_map == {0: "Dom.", "FULL_TEXT": "Dom."}
    assert prov is None

    raw_selected = [w["selected"] for w in adapter.load_session(zid)["words"]]
    assert raw_selected == [1, 0]

    restored = adapter.restore_session(zid)
    sel_idx = restored["headers"].index("DeskSelected")
    assert [r[sel_idx] for r in restored["data_rows"]] == ["1", ""]

    # Item 18A: TSV core_edit_save normalizes unchecked DeskSelected ("0") to "" on disk
    tsv_root = tmp_path / "tsv_env"
    tsv_root.mkdir()
    tsv_mapping = tsv_root / "anki-mapping.ini"
    tsv_mapping.write_text(DEFAULT_MAPPING, encoding="utf-8")
    tsv_results = tsv_root / "results"
    tsv_results.mkdir()
    tsv_ini = tsv_root / "config.ini"
    tsv_ini.write_text(
        "[storage]\nbackend = tsv\n[settings]\nanki_mapping_file = ./anki-mapping.ini\n"
        "[project_structure]\ngenerated_results_dir = ./results\n",
        encoding="utf-8",
    )
    tsv_cfg, tsv_paths, _, _ = desk.load_config(tsv_ini)
    tsv_paths["results_dir"] = tsv_results
    tsv_file = tsv_results / f"{zid}-owner.de.tsv"
    desk.save_tsv_rows_safely(tsv_file, [], headers, [["0", "1", "Das Haus.", "Dom.", "Haus", "Haus", "dom", "1"]])

    desk.core_edit_save(
        tsv_file,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "0"}],
        tsv_cfg,
        tsv_paths,
        language="de",
    )
    _, loaded_headers, loaded_rows = desk.load_tsv_rows(tsv_file)
    assert loaded_rows[0][loaded_headers.index("DeskSelected")] == ""


def test_update_word_leitner_box_and_selected_casting_parity(tmp_path: Path):
    """Step 7.5 Task 2.1: SqliteStorageAdapter.update_word and KardenwortDB.update_word cast identically."""
    _, _, adapter = _make_sqlite_env(tmp_path)
    db = adapter.db
    zid = "20261216120101"
    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "Quotation",
        "WordSource",
        "WordDestination",
        "DeskSelected",
    ]
    adapter.save_session(
        session_zid=zid,
        slug="leitner-cast",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        comments=[],
        headers=headers,
        data_rows=[["0", "1", "Das Haus.", "Dom.", "Haus", "Haus", "dom", "0"]],
    )

    def _read_word_row() -> dict:
        with db.get_connection(read_only=True) as conn:
            row = conn.execute(
                "SELECT id, leitner_box, selected FROM words WHERE session_zid = ? AND token_order = 0;",
                (zid,),
            ).fetchone()
            return dict(row)

    # 1. Adapter update_word casts leitner_box without NameError and routes selected via selection_is_selected
    assert adapter.update_word(zid, 1, 0, "leitner_box", "3") is True
    assert adapter.update_word(zid, 1, 0, "selected", "TRUE") is True
    row = _read_word_row()
    assert row["leitner_box"] == 3 and row["selected"] == 1

    assert adapter.update_word(zid, 1, 0, "LeitnerBox", "not-an-int") is True
    assert adapter.update_word(zid, 1, 0, "DeskSelected", "false") is True
    row = _read_word_row()
    assert row["leitner_box"] == 1 and row["selected"] == 0

    # 2. Direct KardenwortDB.update_word casts leitner_box and selected identically
    word_id = row["id"]
    assert db.update_word(word_id, {"leitner_box": "4", "selected": "TRUE"}) is True
    row = _read_word_row()
    assert row["leitner_box"] == 4 and row["selected"] == 1

    assert db.update_word(word_id, {"leitner_box": "bad", "selected": "0"}) is True
    row = _read_word_row()
    assert row["leitner_box"] == 1 and row["selected"] == 0


def test_run_render_flow_tsv_override_and_bootstrap_bookmarks_int(tmp_path: Path):
    """Step 7.5 Task 2.3: _render_storage_override='tsv' reaches ui_config and hover_highlight_bookmarks is int."""
    cfg_root = tmp_path / "tsv_render"
    cfg_root.mkdir()
    mapping_path = cfg_root / "anki-mapping.ini"
    mapping_path.write_text(DEFAULT_MAPPING, encoding="utf-8")
    results_dir = cfg_root / "results"
    results_dir.mkdir()

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "settings": {"anki_mapping_file": str(mapping_path)},
            "ui": {"hover_highlight_bookmarks": "3"},
            "project_structure": {"generated_results_dir": str(results_dir)},
        }
    )
    resolved_paths = {
        "base_dir": cfg_root,
        "kardenwort_workspace": cfg_root,
        "anki_mapping_file": mapping_path,
        "results_dir": results_dir,
    }
    zid = "20261216120202"
    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "Quotation",
        "WordSource",
        "WordDestination",
        "DeskSelected",
    ]
    tsv_path = results_dir / f"{zid}-override.de.tsv"
    desk.save_tsv_rows_safely(
        tsv_path,
        [],
        headers,
        [["0", "1", "Das Haus.", "Dom.", "Haus", "Haus", "dom", "0"]],
    )

    html_page = desk.run_render_flow(
        text="Das Haus.",
        language="de",
        zid=zid,
        text_mode="single",
        config=cfg,
        resolved_paths=resolved_paths,
        tsv_path=tsv_path,
        spawn_children=False,
        api_token="",
        server_enabled=False,
    )
    match = re.search(
        r'<script id="kardenwort-bootstrap" type="application/json">\s*(.*?)\s*</script>',
        html_page,
        re.DOTALL,
    )
    assert match is not None
    bootstrap = json.loads(match.group(1))
    assert bootstrap["ui_config"]["storage_backend"] == "tsv"
    assert bootstrap["ui_config"]["client_view_enabled"] is False
    assert type(bootstrap["hover_highlight_bookmarks"]) is int
    assert bootstrap["hover_highlight_bookmarks"] == 3


def test_live_asset_and_port_firewall_blocks_live_mutations_secrets_and_ports(tmp_path: Path):
    """Step 7.8 Tasks 1.2/1.3: Verify active live policy read-only; run all destructive probes against tmp_path."""
    live_policy = get_active_firewall_policy()
    assert live_policy is not None

    # 1. Read-only verification of active live workspace policy (zero destructive probes on real live files)
    live_root = Path(live_policy.repo_root)
    live_cfg = load_live_config(live_root)
    expected_ports = derive_protected_ports(live_cfg)
    assert expected_ports and live_policy.protected_ports == expected_ports
    assert os.path.normcase(os.path.abspath(str(resolve_live_db_path(live_root, live_cfg)))) == (
        live_policy.live_db_path
    )
    assert os.path.normcase(os.path.abspath(str(live_root / "config.ini"))) == live_policy.live_config_path
    assert any(
        live_policy.live_results_dir.startswith(prefix) or live_policy.live_results_dir + os.sep == prefix
        for prefix in live_policy.live_dir_prefixes
    )
    assert any(
        live_policy.live_favorites_dir.startswith(prefix) or live_policy.live_favorites_dir + os.sep == prefix
        for prefix in live_policy.live_dir_prefixes
    )
    if Path(live_policy.live_config_path).is_file():
        with open(live_policy.live_config_path, "r", encoding="utf-8-sig") as fh:
            assert len(fh.read(64)) > 0

    # 2. Construct isolated fake repo strictly inside tmp_path for all destructive negative probes
    fake_root = tmp_path / "fake_live_repo"
    fake_data = fake_root / "data"
    fake_results = fake_root / "results"
    fake_existing_sub = fake_results / "existing_sub"
    fake_favorites = fake_root / "favorites"
    fake_data.mkdir(parents=True)
    fake_existing_sub.mkdir(parents=True)
    fake_favorites.mkdir(parents=True)

    fake_cfg_text = (
        "[server]\n"
        "port = 49101\n"
        "[services]\n"
        "spacy_server_url = http://127.0.0.1:49102\n"
        "translation_server_url = http://127.0.0.1:49103\n"
        "[storage]\n"
        "sqlite_db_path = data/kardenwort.db\n"
        "[project_structure]\n"
        "generated_results_dir = ./results\n"
        "[settings]\n"
        "favorites_output_dir = ./favorites\n"
    )
    fake_config_path = fake_root / "config.ini"
    fake_config_path.write_text(fake_cfg_text, encoding="utf-8")

    fake_db_path = fake_data / "kardenwort.db"
    seed_conn = sqlite3.connect(fake_db_path)
    try:
        seed_conn.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY)")
        seed_conn.commit()
    finally:
        seed_conn.close()

    probe_src = tmp_path / "rename_probe.tmp"
    probe_src.write_text("probe", encoding="utf-8")

    fake_policy = LiveAssetPolicy.from_repo(fake_root)
    assert fake_policy.protected_ports == frozenset({49101, 49102, 49103})
    tmp_guard_root = tmp_path.parent.resolve()
    for protected_file in (
        fake_policy.live_config_path,
        fake_policy.live_db_path,
        fake_policy.live_secrets_path,
        fake_policy.live_results_dir,
        fake_policy.live_favorites_dir,
    ):
        assert Path(protected_file).resolve().is_relative_to(tmp_guard_root)

    with temporary_firewall_policy(fake_policy):
        with expect_firewall_violation():
            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                open(fake_policy.live_db_path, "ab").close()

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(fake_policy.live_db_path)

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(str(fake_policy.live_db_path).encode("utf-8"))

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(f"file:{fake_policy.live_db_path}?x=mode=memory", uri=True)

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(f"file:{fake_policy.live_db_path}?mode=rw&mode=memory", uri=True)

            # Step 7.13 Task 4.3: reject mode=memory inside protected DB/dirs and preserve file://U:/... drive letters
            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(f"file:{fake_policy.live_db_path}?mode=memory", uri=True)

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(f"file:{Path(fake_policy.live_results_dir) / 'mem_evil.db'}?mode=memory", uri=True)

            two_slash_uri = "file://" + Path(fake_policy.live_db_path).as_posix()
            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(two_slash_uri, uri=True)

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(Path(fake_policy.live_results_dir) / "evil.db")

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(str(Path(fake_policy.live_results_dir) / "evil_bytes.db").encode("utf-8"))

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(Path(fake_policy.live_favorites_dir) / "evil.db")

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                open(fake_policy.live_config_path, "a", encoding="utf-8").close()

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                open(Path(fake_policy.live_results_dir) / "firewall_escape_probe.tmp", "w", encoding="utf-8").close()

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                open(Path(fake_policy.live_favorites_dir) / "firewall_escape_probe.tmp", "w", encoding="utf-8").close()

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                open(fake_policy.live_secrets_path, "r", encoding="utf-8").close()

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                open(fake_policy.live_secrets_path, "a", encoding="utf-8").close()

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                os.replace(probe_src, fake_policy.live_config_path)

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                os.link(probe_src, Path(fake_policy.live_results_dir) / "linked_escape.tmp")

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                os.symlink(probe_src, Path(fake_policy.live_results_dir) / "symlink_escape.tmp")

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                os.mkdir(Path(fake_policy.live_results_dir) / "blocked_sub")

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                os.rmdir(fake_existing_sub)
            assert fake_existing_sub.is_dir()

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                os.truncate(fake_policy.live_config_path, 0)
            assert fake_config_path.read_text(encoding="utf-8") == fake_cfg_text

            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                os.chmod(fake_policy.live_config_path, 0o600)

            for fake_port in sorted(fake_policy.protected_ports):
                sock_conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                        sock_conn.connect(("127.0.0.1", fake_port))
                finally:
                    sock_conn.close()

                sock_bind = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                        sock_bind.bind(("127.0.0.1", fake_port))
                finally:
                    sock_bind.close()

            # Task 1.3: Canonical sidecar helpers fail fast with PermissionError on protected ports,
            # while OFFLINE_MOCK_PORT (59999) remains cleanly simulated as offline.
            sample_fake_port = min(fake_policy.protected_ports)
            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                desk.check_endpoint_reachable(f"http://127.0.0.1:{sample_fake_port}")
            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                desk.check_endpoint_reachable(f"http://0.0.0.0:{sample_fake_port}")
            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                desk.query_spacy_server("Haus", server_url=f"http://127.0.0.1:{sample_fake_port}")
            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                urllib.request.urlopen(f"http://127.0.0.1:{sample_fake_port}/health", timeout=0.5)
            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                urllib.request.urlopen(f"http://0.0.0.0:{sample_fake_port}/health", timeout=0.5)

        # Step 7.13 Task 4.3: Out-of-band _STATE.violations records breaches even when swallowed by except Exception!
        assert consume_firewall_violations() == []
        try:
            urllib.request.urlopen(f"http://0.0.0.0:{sample_fake_port}/health", timeout=0.5)
        except Exception:
            pass
        try:
            open(fake_policy.live_config_path, "a", encoding="utf-8").close()
        except Exception:
            pass
        swallowed_violations = consume_firewall_violations()
        assert len(swallowed_violations) == 2, swallowed_violations
        assert any(str(sample_fake_port) in v for v in swallowed_violations), swallowed_violations
        assert any("config.ini" in v for v in swallowed_violations), swallowed_violations

        # Verify DigitalTwinSuite.apply_to_config wires anki_connect_url & _merge_twin_port_kwargs handles port=None
        from tests.fixtures.sidecar_twins import _merge_twin_port_kwargs, digital_twin_suite

        assert _merge_twin_port_kwargs({"port": None}, 52101, ()) == {"port": 52101}
        assert _merge_twin_port_kwargs({"port": None}, 0, ()) == {}
        with digital_twin_suite(protected_ports=fake_policy.protected_ports) as twin_suite:
            twin_cfg = configparser.ConfigParser(interpolation=None)
            twin_suite.apply_to_config(twin_cfg)
            assert twin_cfg.get("services", "anki_connect_url") == twin_suite.ankiconnect_url

        assert desk.check_endpoint_reachable(f"http://127.0.0.1:{OFFLINE_MOCK_PORT}") is False
        with pytest.raises(urllib.error.URLError):
            urllib.request.urlopen(f"http://127.0.0.1:{OFFLINE_MOCK_PORT}/health", timeout=0.5)

        # Pure in-memory SQLite URIs, hermetic tmp_path DB, read-only config, and ephemeral sockets remain permitted
        mem_conn = sqlite3.connect(":memory:")
        mem_conn.close()
        uri_mem_conn = sqlite3.connect("file:fw_mem_ok?mode=memory&cache=shared", uri=True)
        uri_mem_conn.close()

        hermetic_db = tmp_path / "hermetic_ok.db"
        conn = sqlite3.connect(hermetic_db)
        try:
            conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO probe (val) VALUES ('ok')")
            conn.commit()
            assert conn.execute("SELECT val FROM probe").fetchone() == ("ok",)
        finally:
            conn.close()

        with open(fake_policy.live_config_path, "r", encoding="utf-8-sig") as fh:
            assert len(fh.read(64)) > 0

        ephemeral = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            ephemeral.bind(("127.0.0.1", 0))
            _, bound_port = ephemeral.getsockname()
            assert bound_port > 0
            assert bound_port not in fake_policy.protected_ports
        finally:
            ephemeral.close()

    assert get_active_firewall_policy() == live_policy


def test_blank_line_multi_padding_sqlite_tsv_parity_and_ipa_audio_preservation(tmp_path: Path):
    """Step 7.7 Task 1.1: Blank lines in multi mode match TSV/SQLite padded sources and retain IPA/audio on re-save."""
    text = "Alpha beta.\n\nGamma delta."
    mapping_with_word = (
        DEFAULT_MAPPING
        + "\n[fields_mapping.word]\n"
        + "Quotation=quotation\n"
        + "WordSource=lemma\n"
        + "WordSourceInflectedForm=inflected\n"
        + "SentenceSourceIndex=sentence_index\n"
        + "SentenceSource=sentence_source\n"
    )
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path, mapping_text=mapping_with_word)
    cfg.set("settings", "anki_context_mode", "both")
    cfg.set("settings", "anki_context_words_before", "1")
    cfg.set("settings", "anki_context_words_after", "1")
    cfg.set("settings", "anki_context_max_words", "40")
    cfg.set("storage", "cache_ttl_seconds", "0")
    resolved_paths["kardenwort_workspace"] = tmp_path
    resolved_paths["kardenwort_python"] = tmp_path / "python"

    # 1. TSV backend with blank-line-separated multi-mode input and padding enabled
    tsv_cfg = configparser.ConfigParser(interpolation=None)
    tsv_cfg.read_dict({sec: dict(cfg.items(sec)) for sec in cfg.sections()})
    tsv_cfg.set("storage", "backend", "tsv")
    tsv_results = tmp_path / "tsv_results"
    tsv_results.mkdir()
    tsv_paths = dict(resolved_paths, results_dir=tsv_results, storage_backend="tsv")
    tsv_zid = "20261216210101"
    tsv_file = desk.prepare_lookup_tsv(
        text,
        "und",
        "ru",
        tsv_cfg,
        tsv_paths,
        tsv_zid,
        ttl_seconds=0,
        cache_key=f"{tsv_zid}-blankpad.und.tsv",
        text_mode="multi",
    )
    _, tsv_headers, tsv_rows = desk.load_tsv_rows(Path(tsv_file))
    idx_col = tsv_headers.index("SentenceSourceIndex")
    src_col = tsv_headers.index("SentenceSource")
    tsv_by_idx = {}
    for row in tsv_rows:
        tsv_by_idx.setdefault(int(row[idx_col]), row[src_col])
    assert sorted(tsv_by_idx.keys()) == [1, 2]
    assert tsv_by_idx[1] == "Alpha beta. Gamma"
    assert tsv_by_idx[2] == "beta. Gamma delta."

    # 2. SQLite backend persists exact same non-blank padded sentences
    sql_zid = "20261216210102"
    sql_paths = dict(resolved_paths, storage_backend="sqlite")
    identity = desk.prepare_lookup_tsv(
        text,
        "und",
        "ru",
        cfg,
        sql_paths,
        sql_zid,
        ttl_seconds=0,
        cache_key=f"{sql_zid}-blankpad.und.tsv",
        text_mode="multi",
    )
    assert identity == sql_zid
    sql_sents = adapter.db.get_sentences_by_session(sql_zid)
    assert [(s["sentence_index"], s["sentence_source"]) for s in sql_sents] == [
        (1, tsv_by_idx[1]),
        (2, tsv_by_idx[2]),
    ]

    # 3. Populate sentence IPA/audio, then run monolithic authoritative re-save omitting IPA/audio
    with adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_source_ipa = ?, sentence_source_audio = ? "
            "WHERE session_zid = ? AND sentence_index = 1;",
            ("/alpha beta/", "[sound:s1.mp3]", sql_zid),
        )
        conn.execute(
            "UPDATE sentences SET sentence_source_ipa = ?, sentence_source_audio = ? "
            "WHERE session_zid = ? AND sentence_index = 2;",
            ("/gamma delta/", "[sound:s2.mp3]", sql_zid),
        )

    comments, headers, data_rows = adapter.load_tsv_rows(sql_zid)
    mono_sents = desk._monolithic_authoritative_sentences(
        sql_zid,
        text,
        "multi",
        cfg,
        {0: "Alfa beta.", 1: "Gamma delta."},
        provenance="live:google",
    )
    assert mono_sents is not None
    adapter.save_session(
        session_zid=sql_zid,
        slug="blankpad",
        source_language="und",
        target_language="ru",
        text_mode="multi",
        source_raw_text=text,
        sentences=mono_sents,
        comments=comments,
        headers=headers,
        data_rows=data_rows,
        working_tsv_path=None,
        text_provenance="live:google",
        zid=sql_zid,
    )
    after_mono = adapter.db.get_sentences_by_session(sql_zid)
    assert [(s["sentence_index"], s["sentence_source"]) for s in after_mono] == [
        (1, tsv_by_idx[1]),
        (2, tsv_by_idx[2]),
    ]
    assert [s["sentence_destination"] for s in after_mono] == ["Alfa beta.", "Gamma delta."]
    assert [s["sentence_source_ipa"] for s in after_mono] == ["/alpha beta/", "/gamma delta/"]
    assert [s["sentence_source_audio"] for s in after_mono] == ["[sound:s1.mp3]", "[sound:s2.mp3]"]

    # 4. Changing sentence_source on index 1 drops stale IPA/audio for index 1 while keeping unchanged index 2
    mutated = [
        {
            "session_zid": sql_zid,
            "sentence_index": 1,
            "sentence_source": "Completely different sentence.",
            "sentence_destination": "Drugoye.",
        },
        {
            "session_zid": sql_zid,
            "sentence_index": 2,
            "sentence_source": tsv_by_idx[2],
            "sentence_destination": "Gamma delta.",
        },
    ]
    adapter.save_session(
        session_zid=sql_zid,
        slug="blankpad",
        source_language="und",
        target_language="ru",
        text_mode="multi",
        source_raw_text=text,
        sentences=mutated,
        words=adapter.db.get_words_by_session(sql_zid),
        zid=sql_zid,
    )
    after_mut = adapter.db.get_sentences_by_session(sql_zid)
    assert after_mut[0]["sentence_source_ipa"] is None
    assert after_mut[0]["sentence_source_audio"] is None
    assert after_mut[1]["sentence_source_ipa"] == "/gamma delta/"
    assert after_mut[1]["sentence_source_audio"] == "[sound:s2.mp3]"


def test_will_split_sqlite_padding_parity_tabular_media_update_and_insert_sentences(tmp_path: Path):
    """Step 7.13 Task 1.1: will_split SQLite padding matches TSV, tabular IPA/audio updates, insert keeps media."""
    from profiling import run_goldens

    text = "Alpha beta. Gamma delta."
    mapping_with_media = (
        DEFAULT_MAPPING.replace(
            "SentenceSource\n",
            "SentenceSource\nSentenceSourceIPA\nSentenceSourceAudio\n",
            1,
        )
        + "\n[fields_mapping.word]\n"
        + "Quotation=quotation\n"
        + "WordSource=lemma\n"
        + "WordSourceInflectedForm=inflected\n"
        + "SentenceSourceIndex=sentence_index\n"
        + "SentenceSource=sentence_source\n"
    )
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path, mapping_text=mapping_with_media)
    cfg.set("settings", "anki_context_mode", "single")
    cfg.set("settings", "anki_context_words_before", "1")
    cfg.set("settings", "anki_context_words_after", "1")
    cfg.set("settings", "anki_context_max_words", "40")
    cfg.set("storage", "cache_ttl_seconds", "0")
    cfg.read_dict(
        {
            "sentences_mode": {"enabled": "true", "delivery_mode": "window", "max_chars": "5"},
            "triggers": {
                "run_text_translation": "manual",
                "run_lemma_base_translation": "manual",
            },
            "progressive_translation": {"enabled": "false"},
            "server": {"enabled": "true", "port": str(OFFLINE_MOCK_PORT), "api_key": "split-tok"},
            "wordfill": {"enabled": "false"},
            "rendering": {"display_mode": "monolithic"},
        }
    )
    resolved_paths["kardenwort_workspace"] = tmp_path
    resolved_paths["kardenwort_python"] = tmp_path / "python"

    policy = get_active_firewall_policy()
    protected = policy.protected_ports if policy is not None else frozenset()

    # 1. TSV backend baseline for will_split master + child padded SentenceSource
    tsv_cfg = configparser.ConfigParser(interpolation=None)
    tsv_cfg.read_dict({sec: dict(cfg.items(sec)) for sec in cfg.sections()})
    tsv_cfg.set("storage", "backend", "tsv")
    tsv_results = tmp_path / "tsv_split_results"
    tsv_results.mkdir()
    tsv_paths = dict(resolved_paths, results_dir=tsv_results, storage_backend="tsv")
    tsv_master_zid = "20261218200100"
    with run_goldens._isolated_controller_enqueue_server(0, protected, "split-tok") as ctrl_port:
        cfg.set("server", "port", str(ctrl_port))
        tsv_cfg.set("server", "port", str(ctrl_port))
        desk.run_render_flow(
            text=text,
            language="und",
            zid=tsv_master_zid,
            text_mode="single",
            config=tsv_cfg,
            resolved_paths=tsv_paths,
            spawn_children=False,
            wordfill_cfg={"enabled": False},
            api_token="split-tok",
            server_enabled=True,
        )
        tsv_master_files = list(tsv_results.glob(f"{tsv_master_zid}-*.tsv"))
        assert len(tsv_master_files) == 1
        _, m_headers, m_rows = desk.load_tsv_rows(tsv_master_files[0])
        m_idx_col = m_headers.index("SentenceSourceIndex")
        m_src_col = m_headers.index("SentenceSource")
        tsv_master_by_idx: dict[int, str] = {}
        for row in m_rows:
            tsv_master_by_idx.setdefault(int(row[m_idx_col]), row[m_src_col])
        assert tsv_master_by_idx == {1: "Alpha beta. Gamma", 2: "beta. Gamma delta."}

        tsv_child1_files = list(tsv_results.glob("20261218200101-*.tsv"))
        tsv_child2_files = list(tsv_results.glob("20261218200102-*.tsv"))
        assert len(tsv_child1_files) == 1 and len(tsv_child2_files) == 1
        _, c1_headers, c1_rows = desk.load_tsv_rows(tsv_child1_files[0])
        _, c2_headers, c2_rows = desk.load_tsv_rows(tsv_child2_files[0])
        assert c1_rows[0][c1_headers.index("SentenceSource")] == tsv_master_by_idx[1]
        assert c2_rows[0][c2_headers.index("SentenceSource")] == tsv_master_by_idx[2]

        # 2. Pre-seed child 1 with padded sentence_source + IPA/audio, then run SQLite will_split
        #    so both master & child padding parity AND child media preservation under will_split are proven.
        sql_master_zid = "20261218200200"
        sql_paths = dict(resolved_paths, storage_backend="sqlite")
        adapter.save_session(
            session_zid="20261218200201",
            slug="alpha-beta",
            source_language="und",
            target_language="ru",
            text_mode="single",
            source_raw_text="Alpha beta.",
            sentences=[
                {
                    "session_zid": "20261218200201",
                    "sentence_index": 1,
                    "sentence_source": tsv_master_by_idx[1],
                    "sentence_source_ipa": "/c1-pre/",
                    "sentence_source_audio": "[sound:c1-pre.mp3]",
                }
            ],
            words=[],
            zid="20261218200201",
        )
        desk.run_render_flow(
            text=text,
            language="und",
            zid=sql_master_zid,
            text_mode="single",
            config=cfg,
            resolved_paths=sql_paths,
            spawn_children=False,
            wordfill_cfg={"enabled": False},
            api_token="split-tok",
            server_enabled=True,
        )
        sql_master_sents = adapter.db.get_sentences_by_session(sql_master_zid)
        assert [(s["sentence_index"], s["sentence_source"]) for s in sql_master_sents] == [
            (1, tsv_master_by_idx[1]),
            (2, tsv_master_by_idx[2]),
        ]
        sql_child1_sents = adapter.db.get_sentences_by_session("20261218200201")
        sql_child2_sents = adapter.db.get_sentences_by_session("20261218200202")
        assert [(s["sentence_index"], s["sentence_source"]) for s in sql_child1_sents] == [
            (1, tsv_master_by_idx[1]),
        ]
        assert sql_child1_sents[0]["sentence_source_ipa"] == "/c1-pre/"
        assert sql_child1_sents[0]["sentence_source_audio"] == "[sound:c1-pre.mp3]"
        assert [(s["sentence_index"], s["sentence_source"]) for s in sql_child2_sents] == [
            (1, tsv_master_by_idx[2]),
        ]

        # 3. Seed IPA/audio on master, then re-render master -> media stays preserved
        with adapter.db.get_connection() as conn:
            conn.execute(
                "UPDATE sentences SET sentence_source_ipa = ?, sentence_source_audio = ? "
                "WHERE session_zid = ? AND sentence_index = 1;",
                ("/m1/", "[sound:m1.mp3]", sql_master_zid),
            )
            conn.execute(
                "UPDATE sentences SET sentence_source_ipa = ?, sentence_source_audio = ? "
                "WHERE session_zid = ? AND sentence_index = 2;",
                ("/m2/", "[sound:m2.mp3]", sql_master_zid),
            )
        desk.run_render_flow(
            text=text,
            language="und",
            zid=sql_master_zid,
            text_mode="single",
            config=cfg,
            resolved_paths=sql_paths,
            spawn_children=False,
            wordfill_cfg={"enabled": False},
            api_token="split-tok",
            server_enabled=True,
        )
        resaved_master = adapter.db.get_sentences_by_session(sql_master_zid)
        assert [s["sentence_source_ipa"] for s in resaved_master] == ["/m1/", "/m2/"]
        assert [s["sentence_source_audio"] for s in resaved_master] == ["[sound:m1.mp3]", "[sound:m2.mp3]"]

    # 4. Explicit non-empty tabular SentenceSourceIPA / SentenceSourceAudio updates existing multi-sentence session
    comments, headers, data_rows = adapter.load_tsv_rows(sql_master_zid)
    col_sidx = headers.index("SentenceSourceIndex")
    col_ipa = headers.index("SentenceSourceIPA")
    col_aud = headers.index("SentenceSourceAudio")
    updated_s1 = False
    for row in data_rows:
        if row[col_sidx] == "1" and not updated_s1:
            row[col_ipa] = "/m1-updated/"
            row[col_aud] = "[sound:m1-updated.mp3]"
            updated_s1 = True
        else:
            row[col_ipa] = ""
            row[col_aud] = ""
    assert updated_s1 is True
    adapter.save_session(
        session_zid=sql_master_zid,
        slug="alpha-beta",
        source_language="und",
        target_language="ru",
        text_mode="single",
        source_raw_text=text,
        comments=comments,
        headers=headers,
        data_rows=data_rows,
        working_tsv_path=None,
        zid=sql_master_zid,
    )
    after_tab = adapter.db.get_sentences_by_session(sql_master_zid)
    assert after_tab[0]["sentence_source_ipa"] == "/m1-updated/"
    assert after_tab[0]["sentence_source_audio"] == "[sound:m1-updated.mp3]"
    assert after_tab[1]["sentence_source_ipa"] == "/m2/"
    assert after_tab[1]["sentence_source_audio"] == "[sound:m2.mp3]"

    # 5. KardenwortDB.insert_sentences preserves media on unchanged source, updates explicit, drops on source change
    adapter.db.insert_sentences(
        [
            {
                "session_zid": sql_master_zid,
                "sentence_index": 1,
                "sentence_source": tsv_master_by_idx[1],
                "sentence_destination": "Dest 1",
            },
            {
                "session_zid": sql_master_zid,
                "sentence_index": 2,
                "sentence_source": tsv_master_by_idx[2],
                "sentence_destination": "Dest 2",
                "sentence_source_ipa": "/m2-explicit/",
                "sentence_source_audio": "[sound:m2-explicit.mp3]",
            },
        ],
        zid=sql_master_zid,
    )
    after_insert = adapter.db.get_sentences_by_session(sql_master_zid)
    assert after_insert[0]["sentence_source_ipa"] == "/m1-updated/"
    assert after_insert[0]["sentence_source_audio"] == "[sound:m1-updated.mp3]"
    assert after_insert[1]["sentence_source_ipa"] == "/m2-explicit/"
    assert after_insert[1]["sentence_source_audio"] == "[sound:m2-explicit.mp3]"

    adapter.db.insert_sentence(
        {
            "session_zid": sql_master_zid,
            "sentence_index": 1,
            "sentence_source": "Changed sentence text.",
            "sentence_destination": "Dest 1 changed",
        },
        zid=sql_master_zid,
    )
    after_change = adapter.db.get_sentences_by_session(sql_master_zid)
    assert after_change[0]["sentence_source_ipa"] is None
    assert after_change[0]["sentence_source_audio"] is None
    assert after_change[1]["sentence_source_ipa"] == "/m2-explicit/"


def test_digital_twin_suite_honors_explicit_testing_ports_and_golden_enqueue_auth():
    """Step 7.9/7.10/7.12: Bounded collision-retry explicit & mixed [testing] twin binding, clone guard, 403 auth."""
    from kardenwort_isolation import TestingIsolationConfig
    from profiling import run_goldens
    from tests.fixtures.sidecar_twins import digital_twin_suite
    from tests.integration import test_live_db_clone_smoke as clone_smoke

    policy = get_active_firewall_policy()
    protected = policy.protected_ports if policy is not None else frozenset()
    blocked = protected | frozenset({OFFLINE_MOCK_PORT})

    candidate_pool = [port for port in range(49152, 65536) if port not in blocked]
    collision_errnos = {errno.EADDRINUSE, errno.EACCES, 10013}
    bound_verified = False
    for attempt in range(8):
        picked = random.sample(candidate_pool, 4)
        testing_cfg = TestingIsolationConfig(
            spacy_twin_port=picked[0],
            translation_twin_port=picked[1],
            intellifiller_twin_port=picked[2],
            anki_connect_twin_port=picked[3],
        )
        try:
            with digital_twin_suite(testing_cfg=testing_cfg, protected_ports=protected) as twins:
                assert twins.spacy.port == picked[0]
                assert twins.translation.port == picked[1]
                assert twins.intellifiller.port == picked[2]
                assert twins.ankiconnect.port == picked[3]
                bound_verified = True
                break
        except OSError as exc:
            if exc.errno not in collision_errnos or attempt == 7:
                raise
    assert bound_verified is True

    mixed_verified = False
    for attempt in range(8):
        mixed_picked = random.sample(candidate_pool, 2)
        mixed_cfg = TestingIsolationConfig(
            spacy_twin_port=0,
            translation_twin_port=mixed_picked[0],
            intellifiller_twin_port=0,
            anki_connect_twin_port=mixed_picked[1],
        )
        try:
            with digital_twin_suite(testing_cfg=mixed_cfg, protected_ports=protected) as mixed_twins:
                bound_ports = {
                    mixed_twins.spacy.port,
                    mixed_twins.translation.port,
                    mixed_twins.intellifiller.port,
                    mixed_twins.ankiconnect.port,
                }
                assert mixed_twins.translation.port == mixed_picked[0]
                assert mixed_twins.ankiconnect.port == mixed_picked[1]
                assert len(bound_ports) == 4
                assert bound_ports.isdisjoint(blocked)
                mixed_verified = True
                break
        except OSError as exc:
            if exc.errno not in collision_errnos or attempt == 7:
                raise
    assert mixed_verified is True

    with pytest.raises(ValueError, match="protected or reserved"):
        clone_smoke._bind_clone_http_server(OFFLINE_MOCK_PORT, protected)

    with run_goldens._isolated_controller_enqueue_server(0, protected, "expected-tok") as ctrl_port:
        assert ctrl_port not in blocked
        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{ctrl_port}/session/progressive/enqueue",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-API-Token": "wrong-tok"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as err_info:
            urllib.request.urlopen(bad_req, timeout=5.0)
        assert err_info.value.code == 403
        err_payload = json.loads(err_info.value.read().decode("utf-8"))
        assert err_payload.get("error_code") == "UNAUTHORIZED"


def test_bcp47_and_dotted_slug_filenames_across_sqlite_save_load_and_migration(tmp_path: Path):
    """Step 7.13 Task 1.2: SQLite save/load and migrate_tsvs_to_db honor BCP-47 and dotted slugs."""
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    results_dir = resolved_paths["results_dir"]
    headers = ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "DeskSelected"]

    cases = [
        ("20261218201101", "20261218201101-hello.und.tsv", "hello", "und"),
        ("20261218201102", "20261218201102-ola.pt_br.tsv", "ola", "pt_br"),
        ("20261218201103", "20261218201103-text.zh-Hans.tsv", "text", "zh-hans"),
        ("20261218201104", "20261218201104-text.es-419.tsv", "text", "es-419"),
        ("20261218201105", "20261218201105-dr.smith.tsv", "dr.smith", "en"),
    ]
    for zid, fname, exp_slug, exp_lang in cases:
        tsv_path = results_dir / fname
        rows = [["0", "1", f"Sentence for {exp_slug}.", "Word", "Word", "0"]]
        adapter.save_tsv_rows_safely(tsv_path, [], headers, rows)
        sess = adapter.db.get_session(zid)
        assert sess is not None
        assert sess["slug"] == exp_slug
        assert sess["source_language"] == exp_lang

        # Create on-disk TSV matching the same filename; load_tsv_rows MUST NOT raise false INVALID_STATE
        desk.save_tsv_rows_safely(tsv_path, [], headers, rows)
        _, loaded_headers, loaded_rows = adapter.load_tsv_rows(tsv_path)
        assert loaded_headers and len(loaded_rows) == 1

    # Genuine slug mismatch on an existing .und.tsv MUST still fail fast with INVALID_STATE
    bad_path = results_dir / "20261218201101-wrongslug.und.tsv"
    desk.save_tsv_rows_safely(bad_path, [], headers, [["0", "1", "Mismatch.", "Word", "Word", "0"]])
    with pytest.raises(StructuredError) as mismatch_exc:
        adapter.load_tsv_rows(bad_path)
    assert mismatch_exc.value.error_code == ErrorCode.INVALID_STATE
    bad_path.unlink()

    # migrate_tsvs_to_db parses BCP-47 & dotted-slug filenames into a fresh SQLite DB consistently
    mig_root = tmp_path / "mig_db"
    mig_root.mkdir()
    mig_cfg, mig_paths, mig_adapter = _make_sqlite_env(mig_root)
    mig_res = desk.migrate_tsvs_to_db(results_dir, config=mig_cfg, resolved_paths=mig_paths)
    assert mig_res["ok"] is True
    for zid, _fname, exp_slug, exp_lang in cases:
        sess = mig_adapter.db.get_session(zid)
        assert sess is not None
        assert sess["slug"] == exp_slug
        assert sess["source_language"] == (exp_lang if exp_lang != "en" else "de")


# =============================================================================
# 8. Step 7.14 Phase 2: Bundle Ownership (F2) & Deterministic Sentence Reducer (F5)
# =============================================================================


def _snapshot_full_session_state(db_path: Path, session_zid: str) -> dict[str, Any]:
    ro = KardenwortDB(db_path=db_path, read_only=True)
    with ro.get_connection(read_only=True) as conn:
        sess = conn.execute("SELECT * FROM sessions WHERE zid = ?;", (session_zid,)).fetchone()
        sents = conn.execute(
            "SELECT * FROM sentences WHERE session_zid = ? ORDER BY sentence_index ASC;", (session_zid,)
        ).fetchall()
        words = conn.execute(
            "SELECT * FROM words WHERE session_zid = ? ORDER BY id ASC;", (session_zid,)
        ).fetchall()
        overview = conn.execute(
            "SELECT * FROM overview_selections WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC;",
            (session_zid,),
        ).fetchall()
        links = conn.execute(
            "SELECT * FROM project_sessions WHERE session_zid = ? ORDER BY project_id ASC, order_index ASC;",
            (session_zid,),
        ).fetchall()
        receipts = conn.execute(
            "SELECT * FROM save_receipts WHERE session_zid = ? ORDER BY request_id ASC;", (session_zid,)
        ).fetchall()
        views = conn.execute(
            "SELECT * FROM client_view_state WHERE session_zid = ? ORDER BY client_id ASC;", (session_zid,)
        ).fetchall()
        prov = conn.execute(
            "SELECT * FROM session_provider_state WHERE session_zid = ? ORDER BY field ASC;", (session_zid,)
        ).fetchall()
    return {
        "session": dict(sess) if sess else None,
        "sentences": [dict(r) for r in sents],
        "words": [dict(r) for r in words],
        "overview_selections": [dict(r) for r in overview],
        "project_sessions": [dict(r) for r in links],
        "save_receipts": [dict(r) for r in receipts],
        "client_view_state": [dict(r) for r in views],
        "session_provider_state": [dict(r) for r in prov],
    }


def _seed_independent_session_with_dependents(
    adapter: SqliteStorageAdapter,
    zid: str,
    project_id: int,
    *,
    source: str,
    dest: str,
    word_dest: str,
) -> None:
    adapter.save_session(
        session_zid=zid,
        slug=f"sess-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=source,
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": source,
                "sentence_destination": dest,
                "sentence_source_ipa": f"/ipa-{zid}/",
                "sentence_source_audio": f"[sound:{zid}.mp3]",
                "text_provenance": "live:google",
            }
        ],
        words=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": word_dest,
                "selected": 1,
            }
        ],
    )
    adapter.update_word_selection(zid, 1, 0, True, overview=True)
    assert adapter.db.link_session_to_project(project_id, zid) is True
    with adapter.db.get_connection() as conn:
        conn.execute(
            "INSERT INTO save_receipts (request_id, session_zid, digest, expires_at, outcome) "
            "VALUES (?, ?, 'dg', 9999999999, '{}');",
            (f"rcpt-{zid}", zid),
        )
        conn.execute(
            "INSERT INTO client_view_state (session_zid, client_id, active_card, active_tokens, revision, touched_at) "
            "VALUES (?, 'client-1', 1, '[]', 1, 1700000000);",
            (zid,),
        )
        conn.execute(
            "INSERT INTO session_provider_state (session_zid, field, value) "
            "VALUES (?, 'active_text_provider', 'google');",
            (zid,),
        )


def test_f2_bundle_ownership_enforced_at_adapter_and_db_boundaries(tmp_path: Path):
    """Step 7.14 Task 2.1: Foreign/null/blank/orphaned children fail atomically at both adapter and DB boundaries."""
    from kardenwort_db import QuerySecurityError

    _, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db_path = Path(resolved_paths["sqlite_db_path"])
    db = adapter.db
    proj_id = db.create_project(title="Ownership Deck", slug="ownership-deck")

    zid_a = "20261219210001"
    zid_b = "20261219210002"
    _seed_independent_session_with_dependents(
        adapter, zid_a, proj_id, source="Das Haus A.", dest="Dom A.", word_dest="dom-a"
    )
    _seed_independent_session_with_dependents(
        adapter, zid_b, proj_id, source="Das Haus B.", dest="Dom B.", word_dest="dom-b"
    )

    snap_a = _snapshot_full_session_state(db_path, zid_a)
    snap_b = _snapshot_full_session_state(db_path, zid_b)

    valid_sent_b = {"sentence_index": 1, "sentence_source": "Das Haus B.", "sentence_destination": "Dom B."}
    valid_word_b = {
        "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "x"
    }

    # 1. SqliteStorageAdapter.save_session rejects foreign/null/blank/malformed/orphaned/duplicate children
    bad_adapter_cases: list[dict[str, Any]] = [
        # Foreign word at the end of an otherwise valid bundle (exact audit F2 case)
        {
            "sentences": [valid_sent_b],
            "words": [
                valid_word_b,
                {"session_zid": zid_a, "sentence_index": 1, "token_order": 1, "quotation": "Alt", "lemma": "alt"},
            ],
        },
        # Foreign sentence owner
        {
            "sentences": [{"session_zid": zid_a, **valid_sent_b}],
            "words": [valid_word_b],
        },
        # Hybrid: foreign sentence owner alongside tabular data_rows
        {
            "sentences": [{"session_zid": zid_a, **valid_sent_b}],
            "headers": ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource"],
            "data_rows": [["0", "1", "Das Haus B.", "Haus", "Haus"]],
        },
        # Explicitly null / blank / malformed child owner on word and sentence
        {"sentences": [{"session_zid": None, **valid_sent_b}], "words": [valid_word_b]},
        {"sentences": [{"session_zid": "", **valid_sent_b}], "words": [valid_word_b]},
        {"sentences": [{"session_zid": 123, **valid_sent_b}], "words": [valid_word_b]},
        {"sentences": [valid_sent_b], "words": [{"session_zid": None, **valid_word_b}]},
        {"sentences": [valid_sent_b], "words": [{"session_zid": "   ", **valid_word_b}]},
        {"sentences": [valid_sent_b], "words": [{"session_zid": 456, **valid_word_b}]},
        # Orphaned word referencing unknown sentence_index
        {"sentences": [valid_sent_b], "words": [{**valid_word_b, "sentence_index": 99}]},
        # Same-lemma duplicate at shared coordinate
        {
            "sentences": [valid_sent_b],
            "words": [valid_word_b, dict(valid_word_b)],
        },
    ]
    for case in bad_adapter_cases:
        with pytest.raises(StructuredError):
            adapter.save_session(session_zid=zid_b, **case)
        assert _snapshot_full_session_state(db_path, zid_a) == snap_a
        assert _snapshot_full_session_state(db_path, zid_b) == snap_b

    # 2. KardenwortDB.save_session_bundle independently enforces the same rules
    session_b_meta = {
        "zid": zid_b,
        "slug": "sess-b-updated",
        "source_language": "de",
        "target_language": "ru",
        "text_mode": "single",
        "source_raw_text": "Das Haus B.",
    }
    bad_db_cases: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = [
        (
            [valid_sent_b],
            [
                valid_word_b,
                {"session_zid": zid_a, "sentence_index": 1, "token_order": 1, "quotation": "Alt", "lemma": "alt"},
            ],
        ),
        ([{"session_zid": zid_a, **valid_sent_b}], [valid_word_b]),
        ([{"session_zid": None, **valid_sent_b}], [valid_word_b]),
        ([{"session_zid": "", **valid_sent_b}], [valid_word_b]),
        ([{"session_zid": 999, **valid_sent_b}], [valid_word_b]),
        ([valid_sent_b], [{"session_zid": None, **valid_word_b}]),
        ([valid_sent_b], [{"session_zid": "   ", **valid_word_b}]),
        ([valid_sent_b], [{"session_zid": 999, **valid_word_b}]),
        ([valid_sent_b], [{**valid_word_b, "sentence_index": 77}]),
        ([], [{**valid_word_b, "sentence_index": 77}]),
        ([valid_sent_b], [valid_word_b, dict(valid_word_b)]),
    ]
    for bad_sents, bad_words in bad_db_cases:
        with pytest.raises(QuerySecurityError):
            db.save_session_bundle(session=session_b_meta, sentences=bad_sents, words=bad_words)
        assert _snapshot_full_session_state(db_path, zid_a) == snap_a
        assert _snapshot_full_session_state(db_path, zid_b) == snap_b

    # 3. Forced mid-transaction failure rolls back completely preserving IDs and timestamps
    with db.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER fail_sentinel_word BEFORE INSERT ON words "
            "WHEN NEW.quotation = 'TRIGGER_FAIL' "
            "BEGIN SELECT RAISE(ABORT, 'forced tx failure'); END;"
        )
    try:
        with pytest.raises(sqlite3.IntegrityError):
            db.save_session_bundle(
                session=session_b_meta,
                sentences=[valid_sent_b],
                words=[
                    valid_word_b,
                    {"sentence_index": 1, "token_order": 1, "quotation": "TRIGGER_FAIL", "lemma": "fail"},
                ],
            )
    finally:
        with db.get_connection() as conn:
            conn.execute("DROP TRIGGER IF EXISTS fail_sentinel_word;")
    assert _snapshot_full_session_state(db_path, zid_a) == snap_a
    assert _snapshot_full_session_state(db_path, zid_b) == snap_b

    # 4. Valid local save: absent + matching child owners, distinct contraction lemmas, and words-only update
    # Step 7.16 storage-router policy: explicit replace intent required when replacing occurrence identity.
    adapter.save_session(
        session_zid=zid_b,
        sentences=[{"sentence_index": 1, "sentence_source": "Im Haus B.", "sentence_destination": "V dome B."}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Im", "lemma": "in", "word_destination": "v"},
            {
                "session_zid": zid_b,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Im",
                "lemma": "der",
                "word_destination": "art",
            },
        ],
        save_mode="replace",
    )
    assert _snapshot_full_session_state(db_path, zid_a) == snap_a
    b_words = db.get_words_by_session(zid_b)
    assert [(w["sentence_index"], w["token_order"], w["lemma"]) for w in b_words] == [
        (1, 0, "in"),
        (1, 0, "der"),
    ]

    # Valid words-only update through DB keeps sentence 1 intact and leaves A untouched
    # Step 7.16 coherence & explicit intent: match updated sentence 1 source_raw_text and declare replace.
    db.save_session_bundle(
        session={**session_b_meta, "source_raw_text": "Im Haus B."},
        sentences=[],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Im", "lemma": "in", "word_destination": "v-only"},
            {"sentence_index": 1, "token_order": 0, "quotation": "Im", "lemma": "der", "word_destination": "art-only"},
        ],
        save_mode="replace",
    )
    assert _snapshot_full_session_state(db_path, zid_a) == snap_a
    assert len(db.get_sentences_by_session(zid_b)) == 1
    assert [w["word_destination"] for w in db.get_words_by_session(zid_b)] == ["v-only", "art-only"]


def test_f5_order_independent_sentence_reconciliation_first_and_last_row_edits(tmp_path: Path):
    """Step 7.14 Task 2.2: First-row and last-row edits yield identical results; conflicts reject atomically."""
    _, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db_path = Path(resolved_paths["sqlite_db_path"])
    db = adapter.db

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "SentenceDestination2",
        "SentenceSourceIPA",
        "SentenceSourceAudio",
        "Quotation",
        "WordSource",
        "WordDestination",
        "DeskSelected",
    ]

    def _seed_single(zid: str) -> None:
        adapter.save_session(
            session_zid=zid,
            slug=f"f5-{zid}",
            source_language="de",
            target_language="ru",
            text_mode="single",
            source_raw_text="Das alte Haus.",
            sentences=[
                {
                    "session_zid": zid,
                    "sentence_index": 1,
                    "sentence_source": "Das alte Haus.",
                    "sentence_destination": "Old dest.",
                    "sentence_destination2": "Old dest2.",
                    "sentence_source_ipa": "/old-ipa/",
                    "sentence_source_audio": "[sound:old.mp3]",
                    "text_provenance": "live:google",
                }
            ],
            words=[
                {
                    "sentence_index": 1, "token_order": 0, "quotation": "Das",
                    "lemma": "der", "word_destination": "to", "selected": 1,
                },
                {
                    "sentence_index": 1, "token_order": 1, "quotation": "alte",
                    "lemma": "alt", "word_destination": "staryi", "selected": 0,
                },
                {
                    "sentence_index": 1, "token_order": 2, "quotation": "Haus",
                    "lemma": "Haus", "word_destination": "dom", "selected": 0,
                },
            ],
        )

    # 1. Existing single-sentence session: first-row edit + omitted siblings vs last-row edit + omitted siblings
    zid_first = "20261219210201"
    zid_last = "20261219210202"
    _seed_single(zid_first)
    _seed_single(zid_last)

    first_row_edit = [
        [
            "0", "1", "Das alte Haus.", "New dest.", "New dest2.",
            "/new-ipa/", "[sound:new.mp3]", "Das", "der", "to", "1",
        ],
        ["1", "1", "Das alte Haus.", "", "", "", "", "alte", "alt", "staryi", "0"],
        ["2", "1", "Das alte Haus.", "", "", "", "", "Haus", "Haus", "dom", "0"],
    ]
    last_row_edit = [
        ["0", "1", "Das alte Haus.", "", "", "", "", "Das", "der", "to", "1"],
        ["1", "1", "Das alte Haus.", "", "", "", "", "alte", "alt", "staryi", "0"],
        [
            "2", "1", "Das alte Haus.", "New dest.", "New dest2.",
            "/new-ipa/", "[sound:new.mp3]", "Haus", "Haus", "dom", "0",
        ],
    ]

    adapter.save_session(session_zid=zid_first, headers=headers, data_rows=first_row_edit, text_provenance="live:deepl")
    adapter.save_session(session_zid=zid_last, headers=headers, data_rows=last_row_edit, text_provenance="live:deepl")

    s_first = db.get_sentences_by_session(zid_first)[0]
    s_last = db.get_sentences_by_session(zid_last)[0]
    sent_cols = (
        "sentence_source",
        "sentence_destination",
        "sentence_destination2",
        "sentence_source_ipa",
        "sentence_source_audio",
        "text_provenance",
    )
    for col in sent_cols:
        assert s_first[col] == s_last[col], f"Order-dependent mismatch on {col}: {s_first[col]!r} vs {s_last[col]!r}"
    assert s_first["sentence_destination"] == "New dest."
    assert s_first["sentence_destination2"] == "New dest2."
    assert s_first["sentence_source_ipa"] == "/new-ipa/"
    assert s_first["sentence_source_audio"] == "[sound:new.mp3]"
    assert s_first["text_provenance"] == "live:deepl"

    # 2. Old baseline copy vs edited copy MUST reject in BOTH row orders, leaving DB untouched
    snap_before_conflict = _snapshot_full_session_state(db_path, zid_first)
    conflict_pairs = [
        (3, "New dest.", "Conflict dest."),
        (4, "New dest2.", "Conflict dest2."),
        (2, "Das alte Haus.", "Das neue Haus."),
        (5, "/new-ipa/", "/other-ipa/"),
        (6, "[sound:new.mp3]", "[sound:other.mp3]"),
    ]
    for col_idx, val_a, val_b in conflict_pairs:
        row_a = [
            "0", "1", "Das alte Haus.", "New dest.", "New dest2.",
            "/new-ipa/", "[sound:new.mp3]", "Das", "der", "to", "1",
        ]
        row_b = [
            "1", "1", "Das alte Haus.", "New dest.", "New dest2.",
            "/new-ipa/", "[sound:new.mp3]", "alte", "alt", "staryi", "0",
        ]
        row_a[col_idx] = val_a
        row_b[col_idx] = val_b
        for perm in ([row_a, row_b], [row_b, row_a]):
            with pytest.raises(StructuredError):
                adapter.save_session(session_zid=zid_first, headers=headers, data_rows=perm)
            assert _snapshot_full_session_state(db_path, zid_first) == snap_before_conflict

    # 3. Source change drops omitted old media; same normalized source preserves omitted media
    # Step 7.16 storage-router policy: explicit replace intent required when omitting word 3 (Haus).
    adapter.save_session(
        session_zid=zid_first,
        headers=headers,
        data_rows=[
            ["0", "1", "Geaenderter Satz.", "Changed dest.", "", "", "", "Das", "der", "to", "1"],
            ["1", "1", "", "", "", "", "", "alte", "alt", "staryi", "0"],
        ],
        save_mode="replace",
    )
    after_src_change = db.get_sentences_by_session(zid_first)[0]
    assert after_src_change["sentence_source"] == "Geaenderter Satz."
    assert after_src_change["sentence_source_ipa"] is None
    assert after_src_change["sentence_source_audio"] is None
    assert after_src_change["sentence_destination2"] is None
    assert after_src_change["text_provenance"] is None
    ro_src_change = KardenwortDB(db_path=db_path, read_only=True)
    assert ro_src_change.get_session(zid_first)["source_raw_text"] == "Geaenderter Satz."

    # 4. parse_tsv_to_bundle uses the exact same sentence reducer (no first-wins drop, rejects conflicts)
    tsv_hdr = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\t"
        "SentenceDestination\tSentenceSourceIPA\tQuotation\tWordSource\n"
    )
    tsv_first_omitted = (
        tsv_hdr
        + "0\t1\tDas Haus.\t\t\tDas\tder\n"
        + "1\t1\tDas Haus.\tDom.\t/haus/\tHaus\tHaus\n"
    )
    tsv_last_omitted = (
        tsv_hdr
        + "0\t1\tDas Haus.\tDom.\t/haus/\tDas\tder\n"
        + "1\t1\tDas Haus.\t\t\tHaus\tHaus\n"
    )
    b1 = desk.parse_tsv_to_bundle(tsv_first_omitted, session_zid="20261219210250", language="de")
    b2 = desk.parse_tsv_to_bundle(tsv_last_omitted, session_zid="20261219210250", language="de")
    assert b1["sentences"] == b2["sentences"]
    assert b1["sentences"][0]["sentence_destination"] == "Dom."
    assert b1["sentences"][0]["sentence_source_ipa"] == "/haus/"

    tsv_conflict = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\tQuotation\tWordSource\n"
        "0\t1\tDas Haus.\tDom A.\tDas\tder\n"
        "1\t1\tDas Haus.\tDom B.\tHaus\tHaus\n"
    )
    with pytest.raises(StructuredError):
        desk.parse_tsv_to_bundle(tsv_conflict, session_zid="20261219210251", language="de")


def test_f5_seeded_permutations_contractions_repeated_text_clears_hybrid_and_concurrent_writer(tmp_path: Path):
    """Step 7.14 Task 2.3: Permutations, repeated text, contractions, clears, hybrid, rollback & concurrent writer."""
    import threading

    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db_path = Path(resolved_paths["sqlite_db_path"])
    db = adapter.db
    rng = random.Random(2026121923)

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "SentenceDestination2",
        "SentenceSourceIPA",
        "SentenceSourceAudio",
        "text_provenance",
        "Quotation",
        "WordSource",
        "WordDestination",
        "DeskSelected",
    ]

    # 1. Seeded permutations on a multi-sentence session with repeated sentence text,
    #    padded source, distinct contraction lemmas, and independent expected outcomes
    canonical_rows = [
        [
            "0", "1", "  Das Haus im Park.  ", "Dom 1.", "Pad 1.",
            "/ipa-1/", "[sound:s1.mp3]", "live:deepl", "Im", "in", "v", "1",
        ],
        ["0", "1", "", "", "", "", "", "", "Im", "der", "art", "0"],
        ["1", "1", "  Das Haus im Park.  ", "Dom 1.", "", "", "", "", "Haus", "Haus", "dom-s1", "0"],
        ["0", "2", "  Das Haus im Park.  ", "", "Pad 2.", "", "[sound:s2.mp3]", "", "Haus", "Haus", "dom-s2", "1"],
        ["1", "2", "  Das Haus im Park.  ", "Dom 2.", "", "/ipa-2/", "", "live:google", "Park", "Park", "park", "0"],
    ]
    expected_sentences = {
        1: ("  Das Haus im Park.  ", "Dom 1.", "Pad 1.", "/ipa-1/", "[sound:s1.mp3]", "live:deepl"),
        2: ("  Das Haus im Park.  ", "Dom 2.", "Pad 2.", "/ipa-2/", "[sound:s2.mp3]", "live:google"),
    }
    expected_words = {
        (1, 0, "in"): ("Im", "v", 1),
        (1, 0, "der"): ("Im", "art", 0),
        (1, 1, "Haus"): ("Haus", "dom-s1", 0),
        (2, 0, "Haus"): ("Haus", "dom-s2", 1),
        (2, 1, "Park"): ("Park", "park", 0),
    }
    for perm_idx in range(8):
        zid = f"202612192103{perm_idx:02d}"
        shuffled = list(canonical_rows)
        rng.shuffle(shuffled)
        adapter.save_session(
            session_zid=zid,
            slug=f"perm-{perm_idx}",
            source_language="de",
            target_language="ru",
            text_mode="multi",
            source_raw_text="Das Haus im Park.\nDas Haus im Park.",
            headers=headers,
            data_rows=shuffled,
        )
        ro = KardenwortDB(db_path=db_path, read_only=True)
        got_sents = {
            s["sentence_index"]: (
                s["sentence_source"],
                s["sentence_destination"],
                s["sentence_destination2"],
                s["sentence_source_ipa"],
                s["sentence_source_audio"],
                s["text_provenance"],
            )
            for s in ro.get_sentences_by_session(zid)
        }
        assert got_sents == expected_sentences
        got_words = {
            (w["sentence_index"], w["token_order"], w["lemma"]): (
                w["quotation"],
                w["word_destination"],
                w["selected"],
            )
            for w in ro.get_words_by_session(zid)
        }
        assert got_words == expected_words
        assert all("," not in (w["word_destination"] or "") for w in ro.get_words_by_session(zid))

    # 2. Stored failure marker & intentional clear vs contradictory live value reject atomically
    target_zid = "20261219210300"
    adapter.update_word_selection(target_zid, 1, 0, True, overview=True, target_lemma="in")
    adapter.update_word_selection(target_zid, 1, 0, True, overview=True, target_lemma="der")
    snap_clean = _snapshot_full_session_state(db_path, target_zid)

    for bad_rows in (
        [
            ["0", "1", "  Das Haus im Park.  ", "[Google Failed]", "", "", "", "", "Im", "in", "v", "1"],
            ["1", "1", "  Das Haus im Park.  ", "Live dest.", "", "", "", "", "Haus", "Haus", "dom-s1", "0"],
        ],
        [
            ["0", "1", "  Das Haus im Park.  ", "Live dest.", "", "", "", "", "Im", "in", "v", "1"],
            ["1", "1", "  Das Haus im Park.  ", "[Google Failed]", "", "", "", "", "Haus", "Haus", "dom-s1", "0"],
        ],
        [
            ["0", "1", "  Das Haus im Park.  ", "Dom 1.", "", "", "", "live:a", "Im", "in", "v", "1"],
            ["1", "1", "  Das Haus im Park.  ", "Dom 1.", "", "", "", "live:b", "Haus", "Haus", "dom-s1", "0"],
        ],
    ):
        with pytest.raises(StructuredError):
            adapter.save_session(session_zid=target_zid, headers=headers, data_rows=bad_rows)
        assert _snapshot_full_session_state(db_path, target_zid) == snap_clean

    # Intentional clear clears ONLY the empty destination column and rejects conflicting explicit value
    with pytest.raises(StructuredError):
        adapter.save_session(
            session_zid=target_zid,
            headers=headers,
            data_rows=[
                ["0", "1", "  Das Haus im Park.  ", "", "", "", "", "", "Im", "in", "v", "1"],
                ["1", "1", "  Das Haus im Park.  ", "Still here.", "", "", "", "", "Haus", "Haus", "dom-s1", "0"],
            ],
            clear_sentence_destinations=True,
        )
    assert _snapshot_full_session_state(db_path, target_zid) == snap_clean

    # Hybrid path: explicit sentences + tabular media (permuted) merges cleanly and rejects conflicts
    hyb_zid = "20261219210380"
    auth_sents = [
        {
            "sentence_index": 1,
            "sentence_source": "... pad Satz eins. ...",
            "sentence_destination": "T1",
            "sentence_destination2": "T1 pad",
        },
    ]
    hyb_rows = [
        ["0", "1", "... pad Satz eins. ...", "T1 pad", "", "/hyb-ipa/", "", "", "Satz", "Satz", "fraza", "1"],
        ["1", "1", "... pad Satz eins. ...", "T1 pad", "", "", "[sound:hyb.mp3]", "", "eins", "eins", "odin", "0"],
    ]
    adapter.save_session(
        session_zid=hyb_zid,
        slug="hybrid-perm",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Satz eins.",
        sentences=auth_sents,
        headers=headers,
        data_rows=list(reversed(hyb_rows)),
    )
    hyb_sent = db.get_sentences_by_session(hyb_zid)[0]
    assert hyb_sent["sentence_source"] == "... pad Satz eins. ..."
    assert hyb_sent["sentence_destination"] == "T1"
    assert hyb_sent["sentence_destination2"] == "T1 pad"
    assert hyb_sent["sentence_source_ipa"] == "/hyb-ipa/"
    assert hyb_sent["sentence_source_audio"] == "[sound:hyb.mp3]"

    # 3. Coordinated concurrent writers preserve both committed updates under locked baseline read
    conc_zid = "20261219210390"
    adapter.save_session(
        session_zid=conc_zid,
        slug="concurrent-f5",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Satz eins. Satz zwei.",
        sentences=[
            {"sentence_index": 1, "sentence_source": "Satz eins.", "sentence_destination": "Init 1."},
            {"sentence_index": 2, "sentence_source": "Satz zwei.", "sentence_destination": "Init 2."},
        ],
        words=[
            {
                "sentence_index": 1, "token_order": 0, "quotation": "Satz",
                "lemma": "Satz", "word_destination": "init-w1", "selected": 1,
            },
            {
                "sentence_index": 2, "token_order": 0, "quotation": "zwei",
                "lemma": "zwei", "word_destination": "init-w2", "selected": 0,
            },
        ],
    )
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def _writer_one() -> None:
        a1 = SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_path)
        rows_1 = [
            ["0", "1", "Satz eins.", "Updated S1.", "", "", "", "", "Satz", "Satz", "w1-updated", "1"],
            ["0", "2", "Satz zwei.", "", "", "", "", "", "zwei", "zwei", "", "0"],
        ]
        barrier.wait(timeout=5.0)
        try:
            a1.save_session(session_zid=conc_zid, headers=headers, data_rows=rows_1)
        except Exception as exc:
            errors.append(exc)

    def _writer_two() -> None:
        a2 = SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_path)
        rows_2 = [
            ["0", "1", "Satz eins.", "", "", "/conc-ipa/", "[sound:conc.mp3]", "", "Satz", "Satz", "", "1"],
            ["0", "2", "Satz zwei.", "Updated S2.", "", "", "", "", "zwei", "zwei", "w2-updated", "0"],
        ]
        barrier.wait(timeout=5.0)
        try:
            a2.save_session(session_zid=conc_zid, headers=headers, data_rows=rows_2)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_writer_one)
    t2 = threading.Thread(target=_writer_two)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []

    ro_conc = KardenwortDB(db_path=db_path, read_only=True)
    conc_sents = {s["sentence_index"]: s for s in ro_conc.get_sentences_by_session(conc_zid)}
    assert conc_sents[1]["sentence_destination"] == "Updated S1."
    assert conc_sents[1]["sentence_source_ipa"] == "/conc-ipa/"
    assert conc_sents[1]["sentence_source_audio"] == "[sound:conc.mp3]"
    assert conc_sents[2]["sentence_destination"] == "Updated S2."
    conc_words = {(w["sentence_index"], w["token_order"]): w for w in ro_conc.get_words_by_session(conc_zid)}
    assert conc_words[(1, 0)]["word_destination"] == "w1-updated"
    assert conc_words[(2, 0)]["word_destination"] == "w2-updated"


# =============================================================================
# 9. Step 7.14 Phase 3: Logical TSV Stream (F8) & Companion Source Matching (F4)
# =============================================================================


def test_f8_logical_tsv_stream_across_parse_restore_and_migration(tmp_path: Path):
    """Step 7.14 Task 3.2: Logical TSV reader handles multiline/CRLF/BOM/hash/tabs across all input forms."""
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    results_dir = Path(resolved_paths["results_dir"])

    src_crlf = 'First\r\n# hash inside\r\n\r\nThird\t"quoted"'
    dst_lf = 'Перевод 1\n# хэш\nСтрока 2'

    def _q(val: str) -> str:
        return '"' + val.replace('"', '""') + '"'

    tsv_str = (
        "\ufeff"
        "# leading metadata comment\n"
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
        "Quotation\tWordSource\tWordDestination\tDeskSelected\n"
        f"0\t1\t{_q(src_crlf)}\t{_q(dst_lf)}\tIm\tin\tв\t1\n"
        f"0\t1\t{_q(src_crlf)}\t\tIm\tder\tартикль\t0\n"
    )
    tsv_lines = tsv_str.splitlines(keepends=True)
    tsv_file = results_dir / "20261219220501-logical.de.tsv"
    tsv_file.write_bytes(tsv_str.encode("utf-8"))

    # 1. parse_tsv_to_bundle across raw string, line-list, and explicit CLI Path
    b_raw = desk.parse_tsv_to_bundle(tsv_str, session_zid="20261219220501", language="de", allow_path=False)
    b_lines = desk.parse_tsv_to_bundle(tsv_lines, session_zid="20261219220501", language="de", allow_path=False)
    b_path = desk.parse_tsv_to_bundle(tsv_file, allow_path=True)
    for bundle in (b_raw, b_lines, b_path):
        assert bundle["comments"] == ["# leading metadata comment"]
        assert len(bundle["sentences"]) == 1
        assert bundle["sentences"][0]["sentence_source"] == src_crlf
        assert bundle["sentences"][0]["sentence_destination"] == dst_lf
        assert [(w["sentence_index"], w["token_order"], w["lemma"]) for w in bundle["words"]] == [
            (1, 0, "in"),
            (1, 0, "der"),
        ]

    # 2. TsvStorageAdapter.restore_session preserves logical fields without fusing lines
    tsv_adapter = desk.TsvStorageAdapter(config=cfg, resolved_paths=resolved_paths)
    restored = tsv_adapter.restore_session("20261219220501", results_dir=results_dir)
    assert restored["comments"] == ["# leading metadata comment"]
    s_col = restored["headers"].index("SentenceSource")
    d_col = restored["headers"].index("SentenceDestination")
    assert restored["data_rows"][0][s_col] == src_crlf
    assert restored["data_rows"][0][d_col] == dst_lf

    # 3. Historical file without TokenOrder/SentenceSourceIndex still migrates deterministically
    legacy_tsv = results_dir / "20261219220502-legacy-cols.de.tsv"
    legacy_tsv.write_text(
        "Quotation\tWordSource\tWordDestination\tSentenceSource\tSentenceDestination\n"
        "Haus\tHaus\tдом\tDas Haus.\tДом.\n"
        "Baum\tBaum\tдерево\tDer Baum.\tДерево.\n",
        encoding="utf-8",
    )
    mig = desk.migrate_tsvs_to_db(results_dir, config=cfg, resolved_paths=resolved_paths)
    assert mig["ok"] is True and mig["migrated_sessions"] == 2
    b_mig_1 = adapter.db.get_session_bundle("20261219220501")
    assert b_mig_1 is not None and b_mig_1["sentences"][0]["sentence_source"] == src_crlf
    b_mig_2 = adapter.db.get_session_bundle("20261219220502")
    assert b_mig_2 is not None and [s["sentence_index"] for s in b_mig_2["sentences"]] == [1, 2]

    # 4. Contradictory source facts at one sentence index fail parse_tsv_to_bundle with INVALID_PAYLOAD
    bad_tsv = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
        "0\t1\tSource A.\tHaus\n"
        "1\t1\tSource B.\tBaum\n"
    )
    with pytest.raises(StructuredError) as bad_exc:
        desk.parse_tsv_to_bundle(bad_tsv, session_zid="20261219220599", language="de", allow_path=False)
    assert bad_exc.value.error_code == ErrorCode.INVALID_PAYLOAD


def test_f4_companion_source_matching_restore_migration_cli_and_concurrency(tmp_path: Path):
    """Step 7.14 Task 3.4: Exact/unsuffixed companions, no prefix guessing, CLI exit codes, retry & race."""
    import subprocess
    import sys

    # 1. Exact vs unsuffixed vs competing unrelated files across dotted, regional, and bare ZIDs
    comp_dir = tmp_path / "companions"
    comp_dir.mkdir()
    z_exact = "20261219220601"
    tsv_exact = comp_dir / f"{z_exact}-dr.smith.de.tsv"
    tsv_exact.write_text("Quotation\tWordSource\tSentenceSource\nHaus\tHaus\tSatz.\n", encoding="utf-8")
    (comp_dir / f"{z_exact}-dr.smith.ru.txt").write_text("RU translation", encoding="utf-8")
    (comp_dir / f"{z_exact}-other.fr.txt").write_text("FR unrelated", encoding="utf-8")
    (comp_dir / f"{z_exact}-dr.smith.txt").write_text("Unsuffixed text", encoding="utf-8")
    (comp_dir / f"{z_exact}-dr.smith.de.txt").write_text("Exact DE text", encoding="utf-8")

    picked_exact = desk._resolve_companion_source_txt_path(
        tsv_exact, z_exact, "dr.smith", comp_dir, target_lang="ru"
    )
    assert picked_exact == comp_dir / f"{z_exact}-dr.smith.de.txt"

    # Remove exact -> falls back ONLY to matching unsuffixed slug
    (comp_dir / f"{z_exact}-dr.smith.de.txt").unlink()
    picked_unsuf = desk._resolve_companion_source_txt_path(
        tsv_exact, z_exact, "dr.smith", comp_dir, target_lang="ru"
    )
    assert picked_unsuf == comp_dir / f"{z_exact}-dr.smith.txt"

    # Remove unsuffixed -> MUST NOT pick unrelated FR or RU translation sidecar
    (comp_dir / f"{z_exact}-dr.smith.txt").unlink()
    picked_none = desk._resolve_companion_source_txt_path(
        tsv_exact, z_exact, "dr.smith", comp_dir, target_lang="ru"
    )
    assert picked_none is None

    # Regional tag and bare ZID preserve exact identities
    z_reg = "20261219220602"
    tsv_reg = comp_dir / f"{z_reg}-text.zh-Hans.tsv"
    tsv_reg.write_text("Quotation\tWordSource\tSentenceSource\n猫\t猫\t猫。\n", encoding="utf-8")
    (comp_dir / f"{z_reg}-text.zh-Hans.txt").write_text("ZH exact", encoding="utf-8")
    (comp_dir / f"{z_reg}-other.txt").write_text("Wrong slug", encoding="utf-8")
    assert desk._resolve_companion_source_txt_path(tsv_reg, z_reg, "text", comp_dir, target_lang="ru") == (
        comp_dir / f"{z_reg}-text.zh-Hans.txt"
    )

    z_bare = "20261219220603"
    tsv_bare = comp_dir / f"{z_bare}.de.tsv"
    tsv_bare.write_text("Quotation\tWordSource\tSentenceSource\nHaus\tHaus\tHaus.\n", encoding="utf-8")
    (comp_dir / f"{z_bare}-other.de.txt").write_text("Wrong bare prefix", encoding="utf-8")
    assert desk._resolve_companion_source_txt_path(tsv_bare, z_bare, "", comp_dir, target_lang="ru") is None
    (comp_dir / f"{z_bare}.txt").write_text("Bare unsuffixed", encoding="utf-8")
    assert desk._resolve_companion_source_txt_path(tsv_bare, z_bare, "", comp_dir, target_lang="ru") == (
        comp_dir / f"{z_bare}.txt"
    )

    # 2. TsvStorageAdapter.restore_session exposes absence without inventing text & fails on invalid/empty source
    tsv_cfg = configparser.ConfigParser(interpolation=None)
    tsv_cfg.read_dict({"settings": {"default_language": "de", "default_target_language": "ru"}})
    tsv_adapter = desk.TsvStorageAdapter(config=tsv_cfg, resolved_paths={"results_dir": comp_dir})
    restored_absent = tsv_adapter.restore_session(z_exact, results_dir=comp_dir)
    assert restored_absent["txt_path"] is None and restored_absent["source_text"] == ""

    # Invalid UTF-8 companion fails explicitly without replacing bytes
    (comp_dir / f"{z_exact}-dr.smith.de.txt").write_bytes(b"\xff\xfe\x80invalid")
    with pytest.raises(StructuredError) as bad_utf8_exc:
        tsv_adapter.restore_session(z_exact, results_dir=comp_dir)
    assert bad_utf8_exc.value.error_code == ErrorCode.INVALID_STATE
    assert "byte offset" in str(bad_utf8_exc.value)

    # Empty companion for non-empty source fails explicitly
    (comp_dir / f"{z_exact}-dr.smith.de.txt").write_text("   \n", encoding="utf-8")
    with pytest.raises(StructuredError):
        tsv_adapter.restore_session(z_exact, results_dir=comp_dir)

    # 3. Mixed migration directory + real CLI (--json and human modes), correction, and idempotent retry
    mig_root = tmp_path / "mixed_mig"
    mig_root.mkdir()
    mig_cfg, mig_paths, mig_adapter = _make_sqlite_env(mig_root)
    mig_res_dir = Path(mig_paths["results_dir"])
    mig_db = mig_adapter.db
    db_path = Path(mig_paths["sqlite_db_path"])

    # Seed pre-existing active & trashed sessions
    z_active = "20261219220701"
    z_trashed = "20261219220702"
    mig_db.save_session_bundle(
        session={
            "zid": z_active, "slug": "existing-active", "source_language": "de",
            "target_language": "ru", "text_mode": "single", "source_raw_text": "Keep active.",
        },
        sentences=[{"session_zid": z_active, "sentence_index": 1, "sentence_source": "Keep active."}],
        words=[{"session_zid": z_active, "sentence_index": 1, "token_order": 0, "quotation": "A", "lemma": "A"}],
    )
    mig_db.save_session_bundle(
        session={
            "zid": z_trashed, "slug": "existing-trashed", "source_language": "de",
            "target_language": "ru", "text_mode": "single", "source_raw_text": "Keep trashed.",
        },
        sentences=[{"session_zid": z_trashed, "sentence_index": 1, "sentence_source": "Keep trashed."}],
        words=[{"session_zid": z_trashed, "sentence_index": 1, "token_order": 0, "quotation": "T", "lemma": "T"}],
    )
    assert mig_db.soft_delete_session(z_trashed) is True
    snap_active = _snapshot_full_session_state(db_path, z_active)
    snap_trashed = _snapshot_full_session_state(db_path, z_trashed)

    # Write mixed directory:
    # (a) valid new session with no companion -> reconstructs from complete sentence facts
    z_valid = "20261219220703"
    (mig_res_dir / f"{z_valid}-valid.de.tsv").write_text(
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\tQuotation\tWordSource\n"
        "0\t1\tGuten Tag.\tDobryi den.\tTag\tTag\n",
        encoding="utf-8",
    )
    (mig_res_dir / f"{z_valid}-unrelated.fr.txt").write_text("NE DOIT PAS ETRE ATTACHE", encoding="utf-8")
    # (b) files matching pre-existing active & trashed IDs
    (mig_res_dir / f"{z_active}-overwrite.de.tsv").write_text(
        "Quotation\tWordSource\tSentenceSource\nX\tX\tOverwrite.\n", encoding="utf-8"
    )
    (mig_res_dir / f"{z_trashed}-revive.de.tsv").write_text(
        "Quotation\tWordSource\tSentenceSource\nY\tY\tRevive.\n", encoding="utf-8"
    )
    # (c) two conflicting historical TSVs sharing one new ZID (ambiguous group)
    z_ambig = "20261219220704"
    (mig_res_dir / f"{z_ambig}-first.de.tsv").write_text(
        "Quotation\tWordSource\tSentenceSource\nEins\tEins\tEins.\n", encoding="utf-8"
    )
    (mig_res_dir / f"{z_ambig}-second.de.tsv").write_text(
        "Quotation\tWordSource\tSentenceSource\nZwei\tZwei\tZwei.\n", encoding="utf-8"
    )
    # (d) unidentifiable TSV without ZID
    unid_tsv = mig_res_dir / "no-zid-file.de.tsv"
    unid_tsv.write_text("Quotation\tWordSource\tSentenceSource\nNo\tNo\tNo.\n", encoding="utf-8")
    # (e) invalid UTF-8 companion source text
    z_bad_utf8 = "20261219220705"
    (mig_res_dir / f"{z_bad_utf8}-broken.de.tsv").write_text(
        "Quotation\tWordSource\tSentenceSource\nKaputt\tKaputt\tKaputt.\n", encoding="utf-8"
    )
    bad_txt = mig_res_dir / f"{z_bad_utf8}-broken.de.txt"
    bad_txt.write_bytes(b"\xff\xfe\x80broken")

    cfg_ini = mig_root / "config.ini"
    cfg_ini.write_text(
        "[storage]\nbackend = sqlite\n"
        f"sqlite_db_path = {db_path}\n"
        "[settings]\ndefault_language = de\ndefault_target_language = ru\n"
        f"anki_mapping_file = {mig_paths['anki_mapping_file']}\n"
        "[project_structure]\n"
        f"generated_results_dir = {mig_res_dir}\n"
        "[environment]\n"
        f"kardenwort_workspace = {mig_root}\n",
        encoding="utf-8",
    )
    desk_script = str(Path(desk.__file__).resolve())

    # CLI JSON mode exits nonzero, commits ONLY z_valid, preserves active & trashed untouched
    proc_json = subprocess.run(
        [sys.executable, "-B", desk_script, "--config", str(cfg_ini), "migrate-tsvs-to-db", "--json"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_json.returncode == 1, (proc_json.returncode, proc_json.stdout, proc_json.stderr)
    res_json = json.loads(proc_json.stdout)
    assert res_json["ok"] is False
    assert res_json["migrated_sessions"] == 1
    assert res_json["skipped_sessions"] == 2
    assert len(res_json["errors"]) >= 3
    assert _snapshot_full_session_state(db_path, z_active) == snap_active
    assert _snapshot_full_session_state(db_path, z_trashed) == snap_trashed
    valid_sess = mig_db.get_session(z_valid)
    assert valid_sess is not None and valid_sess["source_raw_text"] == "Guten Tag."
    assert mig_db.get_session(z_ambig) is None
    assert mig_db.get_session(z_bad_utf8) is None
    assert mig_db.get_session("00000000000000") is None

    # CLI human mode also exits nonzero with clear error report
    proc_human = subprocess.run(
        [sys.executable, "-B", desk_script, "--config", str(cfg_ini), "migrate-tsvs-to-db"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_human.returncode == 1, (proc_human.returncode, proc_human.stdout, proc_human.stderr)
    assert "Error" in proc_human.stdout

    # Fix rejected inputs: remove duplicate, remove unidentifiable, fix UTF-8 companion -> retry succeeds (exit 0)
    (mig_res_dir / f"{z_ambig}-second.de.tsv").unlink()
    unid_tsv.unlink()
    bad_txt.write_text("Repaired UTF-8 text.", encoding="utf-8")

    proc_retry = subprocess.run(
        [sys.executable, "-B", desk_script, "--config", str(cfg_ini), "migrate-tsvs-to-db", "--json"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_retry.returncode == 0, (proc_retry.returncode, proc_retry.stdout, proc_retry.stderr)
    res_retry = json.loads(proc_retry.stdout)
    assert res_retry["ok"] is True
    assert res_retry["migrated_sessions"] == 2
    assert res_retry["skipped_sessions"] == 3
    assert mig_db.get_session(z_bad_utf8)["source_raw_text"] == "Repaired UTF-8 text."
    assert mig_db.get_session(z_ambig)["source_raw_text"] == "Eins."

    # Second retry is completely idempotent (0 migrated, 5 skipped, exit 0)
    proc_idem = subprocess.run(
        [sys.executable, "-B", desk_script, "--config", str(cfg_ini), "migrate-tsvs-to-db", "--json"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_idem.returncode == 0
    res_idem = json.loads(proc_idem.stdout)
    assert res_idem["ok"] is True and res_idem["migrated_sessions"] == 0 and res_idem["skipped_sessions"] == 5

    # 4. Concurrent writer claims historical ID between discovery and insert -> migration skips cleanly
    z_race = "20261219220709"
    race_tsv = mig_res_dir / f"{z_race}-race.de.tsv"
    race_tsv.write_text(
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\n"
        "0\t1\tFrom migration.\tMig\tMig\n",
        encoding="utf-8",
    )
    orig_load = desk.load_tsv_rows

    def _race_inject_load(tsv_p: Path, *a: Any, **kw: Any) -> Any:
        if Path(tsv_p).name == race_tsv.name and mig_db.get_session(z_race) is None:
            mig_db.save_session_bundle(
                session={
                    "zid": z_race, "slug": "other-writer", "source_language": "de",
                    "target_language": "ru", "text_mode": "single", "source_raw_text": "Winner writer.",
                },
                sentences=[{"session_zid": z_race, "sentence_index": 1, "sentence_source": "Winner writer."}],
                words=[
                    {"session_zid": z_race, "sentence_index": 1, "token_order": 0, "quotation": "Win", "lemma": "Win"}
                ],
            )
        return orig_load(tsv_p, *a, **kw)

    orig_fn = desk.load_tsv_rows
    desk.load_tsv_rows = _race_inject_load
    try:
        res_race = desk.migrate_tsvs_to_db(mig_res_dir, config=mig_cfg, resolved_paths=mig_paths)
    finally:
        desk.load_tsv_rows = orig_fn
    assert res_race["ok"] is True
    assert res_race["migrated_sessions"] == 0
    winner_bundle = mig_db.get_session_bundle(z_race)
    assert winner_bundle is not None and winner_bundle["session"]["source_raw_text"] == "Winner writer."
    assert winner_bundle["words"][0]["lemma"] == "Win"


def test_r5_tsv_restore_invalid_utf8_companion_and_tsv_structured_state_error(tmp_path: Path):
    """Audit 20261220000416 R5: Invalid UTF-8 companion/TSV raise StructuredError(INVALID_STATE)."""
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict({"settings": {"default_target_language": "ru"}})
    resolved_paths: dict[str, Any] = {"base_dir": tmp_path, "results_dir": results_dir}
    adapter = desk.TsvStorageAdapter(config=cfg, resolved_paths=resolved_paths)

    zid_comp = "20261220102001"
    (results_dir / f"{zid_comp}-demo.de.tsv").write_bytes(
        b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\t1\tHallo.\tHallo\n"
    )
    (results_dir / f"{zid_comp}-demo.txt").write_bytes(b"Lower ranked.")
    (results_dir / f"{zid_comp}-demo.de.txt").write_bytes(b"Bad exact \xff\xfe")
    with pytest.raises(StructuredError) as comp_err:
        adapter.restore_session(zid_comp, results_dir=results_dir)
    assert comp_err.value.error_code == ErrorCode.INVALID_STATE
    assert "byte offset" in str(comp_err.value)

    zid_tsv = "20261220102002"
    (results_dir / f"{zid_tsv}-badtsv.de.tsv").write_bytes(
        b"WordSource\tSentenceSource\nHaus\t\xff\xfe\n"
    )
    with pytest.raises(StructuredError) as tsv_err:
        adapter.restore_session(zid_tsv, results_dir=results_dir)
    assert tsv_err.value.error_code == ErrorCode.INVALID_STATE
    assert "byte offset" in str(tsv_err.value)


def test_r6_cleanup_blended_translations_narrow_exception_and_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Audit 20261220000416 R6: cleanup_blended_translations warns on malformed extra_fields and keeps going."""
    from scripts import cleanup_blended_translations as cleanup_mod

    db_file = tmp_path / "cleanup.db"
    migrations_dir = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    db = KardenwortDB(db_path=db_file, migrations_dir=migrations_dir)
    db.run_migrations()
    zid = "20261220102501"
    db.save_session_bundle(
        session={
            "zid": zid,
            "slug": "cleanup-demo",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Das Haus steht dort.",
        },
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Das Haus steht dort.",
                "sentence_destination": "Dom stoit tam.",
            }
        ],
        words=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "a, b",
                "extra_fields": {"ru": "clean"},
            },
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 1,
                "quotation": "dort",
                "lemma": "dort",
                "word_destination": "x, y",
                "extra_fields": {"trigger_bad": "1"},
            },
        ],
    )

    real_sanitize = cleanup_mod.sanitize_extra_fields

    def _guarded_sanitize(raw: Any) -> dict[str, Any]:
        if isinstance(raw, str) and "trigger_bad" in raw:
            raise ValueError("bad extra")
        return real_sanitize(raw)

    monkeypatch.setattr(cleanup_mod, "sanitize_extra_fields", _guarded_sanitize)
    affected = cleanup_mod.cleanup_blended_translations(db_file, apply_changes=False)
    captured = capsys.readouterr()
    assert "Warning: skipping word ID" in captured.err
    assert "bad extra" in captured.err
    assert len(affected) == 1
    assert affected[0]["lemma"] == "Haus"
    assert affected[0]["new_destination"] == "clean"


# =============================================================================
# 10. Step 7.15 Phase 1: Bounded Isolation, Alias Safety & DBLogger Ownership
# =============================================================================


def _create_phase1_standin_repo(root: Path) -> Path:
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "results").mkdir(parents=True, exist_ok=True)
    (root / "favorites").mkdir(parents=True, exist_ok=True)
    (root / "tmp" / "owned").mkdir(parents=True, exist_ok=True)
    (root / "config.ini").write_text(
        "[storage]\n"
        "sqlite_db_path = data/standin.db\n"
        "[project_structure]\n"
        "generated_results_dir = ./results\n"
        "[settings]\n"
        "favorites_output_dir = ./favorites\n"
        "anki_mapping_file = anki-mapping.ini\n",
        encoding="utf-8",
    )
    (root / "anki-mapping.ini").write_text("[fields]\nWordSource\n", encoding="utf-8")
    (root / "debug.log").write_text("standin-log\n", encoding="utf-8")
    seed = sqlite3.connect(str(root / "data" / "standin.db"))
    try:
        seed.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY)")
        seed.commit()
    finally:
        seed.close()
    return root


def _make_dir_alias(alias_path: Path, target_path: Path) -> None:
    import subprocess

    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias_path), str(target_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
    else:
        os.symlink(target_path, alias_path, target_is_directory=True)


def _remove_dir_alias(alias_path: Path) -> None:
    if not alias_path.exists() and not alias_path.is_symlink():
        return
    if os.name == "nt":
        os.rmdir(alias_path)
    else:
        alias_path.unlink()


def test_phase1_unsafe_temp_root_junction_and_bounded_firewall_violations(tmp_path: Path):
    """Step 7.15 Task 1.3: Junction alias enforcement, bounded violation summary, and preflight admission."""
    import subprocess
    import sys

    from tests import live_asset_firewall as fw

    fake_repo = _create_phase1_standin_repo(tmp_path / "standin_repo")
    alias_results = tmp_path / "alias_results_junction"
    external_owned = tmp_path / "external_owned_tmp"
    external_owned.mkdir(parents=True, exist_ok=True)
    _make_dir_alias(alias_results, fake_repo / "results")
    try:
        fake_policy = fw.LiveAssetPolicy.from_repo(fake_repo)
        assert hasattr(fw, "MAX_VIOLATION_SAMPLES")
        assert hasattr(fw, "consume_firewall_violation_summary")
        assert hasattr(fw, "validate_test_storage_paths")
        assert hasattr(fw, "UnsafeTestStorageError")

        with temporary_firewall_policy(fake_policy):
            # 1. Junction alias pointing into protected results/ must be blocked by audit hook
            with expect_firewall_violation():
                with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                    open(alias_results / "escape.tmp", "w", encoding="utf-8").close()
            assert not (fake_repo / "results" / "escape.tmp").exists()

            # 2. 150 swallowed violations keep exact total=150 with bounded samples
            fw.consume_firewall_violation_summary()
            for _ in range(150):
                try:
                    open(fake_policy.live_config_path, "a", encoding="utf-8").close()
                except PermissionError:
                    pass
            summary = fw.consume_firewall_violation_summary()
            assert summary.total == 150
            assert len(summary.samples) <= fw.MAX_VIOLATION_SAMPLES
            assert summary.omitted == 150 - len(summary.samples)

        # 3. Storage admission rejects direct, junction, file, and repo-root targets; allows tmp/ and external
        unsafe_cases = [
            ({"TEMP": str(fake_repo / "results")}, None),
            ({"TEMP": str(alias_results)}, None),
            ({"TMP": str(fake_repo / "favorites" / "nested")}, None),
            ({"TEMP": str(fake_repo / "data")}, None),
            ({"CHROME_LOG_FILE": str(fake_repo / "debug.log")}, None),
            ({"TEMP": str(fake_repo)}, None),
            ({}, {"basetemp": str(alias_results / "bt")}),
        ]
        for env_override, extra in unsafe_cases:
            check_env = {"TEMP": str(external_owned), "TMP": str(external_owned)}
            check_env.update(env_override)
            with pytest.raises(fw.UnsafeTestStorageError):
                fw.validate_test_storage_paths(fake_policy, env=check_env, extra_paths=extra)

        for ok_temp in (fake_repo / "tmp" / "owned", external_owned):
            fw.validate_test_storage_paths(
                fake_policy,
                env={"TEMP": str(ok_temp), "TMP": str(ok_temp)},
                extra_paths={"basetemp": str(ok_temp / "bt")},
            )

        # 4. Real child pytest and quality gate refuse unsafe stand-in junction root promptly with zero writes
        repo_root = Path(__file__).resolve().parents[2]
        child_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SSLKEYLOGFILE", "KARDENWORT_ALLOW_LIVE_E6", "PYTEST_ADDOPTS")
        }
        child_env.update(
            {
                "KARDENWORT_PROTECTED_STANDIN_ROOT": str(fake_repo),
                fw.OFFLINE_FIREWALL_LOG_ENV: str(tmp_path / "standin_child_violations.jsonl"),
                "TEMP": str(alias_results),
                "TMP": str(alias_results),
            }
        )
        t0 = time.perf_counter()
        proc_pytest = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-c",
                "pytest-canonical.ini",
                "tests/unit/test_contracts_and_config_invariants.py",
                "--basetemp",
                str(fake_repo / "results" / "bt"),
                "--collect-only",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            env=child_env,
            timeout=15,
        )
        assert (time.perf_counter() - t0) < 15.0
        assert proc_pytest.returncode != 0
        combined_pytest = proc_pytest.stdout + proc_pytest.stderr
        assert "AttributeError" not in combined_pytest, combined_pytest
        assert "protected" in combined_pytest.lower(), combined_pytest

        t1 = time.perf_counter()
        proc_gate = subprocess.run(
            [sys.executable, "scripts/run_quality_gate.py", "--tier", "E1", "--compact"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            env=child_env,
            timeout=15,
        )
        assert (time.perf_counter() - t1) < 15.0
        assert proc_gate.returncode != 0
        combined_gate = proc_gate.stdout + proc_gate.stderr
        assert "protected" in combined_gate.lower(), combined_gate
        assert list((fake_repo / "results").iterdir()) == []
    finally:
        _remove_dir_alias(alias_results)


def test_phase1_checkout_local_migration_logging_and_interleaved_db_handles(
    tmp_path: Path,
):
    """Step 7.15 Task 1.3: Checkout-local DB logs stay local; writable A/B & RO handles never cross-write."""
    import threading

    from tests import live_asset_firewall as fw

    fake_repo = _create_phase1_standin_repo(tmp_path / "checkout_standin")
    fake_policy = fw.LiveAssetPolicy.from_repo(fake_repo)
    migrations_dir = Path(__file__).resolve().parents[2] / "schemas" / "migrations"

    class _StandinKardenwortDB(KardenwortDB):
        _WORKSPACE_DIR = fake_repo

    # 1. Checkout-local migration under fake_repo/tmp/mig/ writes db.log next to itself, NOT fake_repo/results/
    with temporary_firewall_policy(fake_policy):
        consume_firewall_violations()
        mig_db_path = fake_repo / "tmp" / "mig" / "contract.db"
        mig_db = _StandinKardenwortDB(db_path=mig_db_path, migrations_dir=migrations_dir)
        mig_db.run_migrations()
        mig_db.run_migrations()
        assert consume_firewall_violations() == []
    assert not (fake_repo / "results" / "db.log").exists()
    mig_log = fake_repo / "tmp" / "mig" / "results" / "db.log"
    assert mig_log.is_file()

    # 2. Interleaved writable A/B and read-only handles maintain strict per-handle logger ownership
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_ro = tmp_path / "root_ro"
    root_a.mkdir()
    root_b.mkdir()
    root_ro.mkdir()

    ro_seed_path = root_ro / "ro.db"
    seed_conn = sqlite3.connect(str(ro_seed_path))
    try:
        seed_conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
        seed_conn.commit()
    finally:
        seed_conn.close()

    db_a = KardenwortDB(db_path=root_a / "a.db", resolved_paths={"results_dir": root_a / "results"})
    db_b = KardenwortDB(db_path=root_b / "b.db", resolved_paths={"results_dir": root_b / "results"})
    db_ro_a = KardenwortDB(db_path=root_a / "a.db", read_only=True)
    db_ro_isolated = KardenwortDB(db_path=ro_seed_path, read_only=True)

    db_a.logger.log("INFO", "A_LINE_1")
    db_b.logger.log("INFO", "B_LINE_1")
    with db_ro_isolated.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 0
    db_a.logger.log("INFO", "A_LINE_2")
    db_b.logger.log("INFO", "B_LINE_2")
    assert db_ro_a.logger.log_path is None
    assert db_ro_isolated.logger.log_path is None

    log_a = (root_a / "results" / "db.log").read_text(encoding="utf-8")
    log_b = (root_b / "results" / "db.log").read_text(encoding="utf-8")
    assert "A_LINE_1" in log_a and "A_LINE_2" in log_a
    assert "B_LINE_1" not in log_a and "B_LINE_2" not in log_a
    assert "B_LINE_1" in log_b and "B_LINE_2" in log_b
    assert "A_LINE_1" not in log_b and "A_LINE_2" not in log_b
    assert not (root_ro / "results").exists()

    # 3. Concurrent writable handles sharing one destination coordinate rotation without corrupting lines
    shared_log = root_a / "results" / "shared.log"
    db_a1 = KardenwortDB(db_path=root_a / "a.db", resolved_paths={"results_dir": root_a / "results"})
    db_a2 = KardenwortDB(db_path=root_a / "a.db", resolved_paths={"results_dir": root_a / "results"})
    db_a1.logger.set_log_path(shared_log, max_mb=0.001)
    db_a2.logger.set_log_path(shared_log, max_mb=0.001)

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _emit(tag: str, target_logger: Any) -> None:
        try:
            barrier.wait(timeout=5.0)
            for idx in range(40):
                target_logger.log("INFO", f"{tag}:{idx}")
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_emit, args=("H1", db_a1.logger))
    t2 = threading.Thread(target=_emit, args=("H2", db_a2.logger))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []
    lines = shared_log.read_text(encoding="utf-8").splitlines()
    assert lines and all("[KardenwortDB]" in ln for ln in lines)


# =============================================================================
# 11. Step 7.15 Phase 3: Sentence & Occurrence Integrity (F2, F3)
# =============================================================================


def _load_historical_db_module(tmp_path: Path, revision: str) -> Any:
    import importlib.util
    import subprocess

    src = subprocess.check_output(
        ["git", "show", f"{revision}:kardenwort_db.py"],
        text=True,
        encoding="utf-8",
    )
    mod_path = tmp_path / f"kardenwort_db_{revision}.py"
    mod_path.write_text(src, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"kardenwort_db_{revision}", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_step715_phase3_f2_direct_source_validation_and_historical_parity(tmp_path: Path):
    """Step 7.15 Task 3.1 (F2): Reject omitted, null, wrong-type source; preserve explicit blank."""
    from kardenwort_db import QuerySecurityError

    mig_dir = Path(desk.__file__).resolve().parent / "schemas" / "migrations"
    hist_mod = _load_historical_db_module(tmp_path, "2c3ecc6")

    # 1. Confirm 2c3ecc6 rejects omitted and null sentence_source in a disposable DB
    hist_db = hist_mod.KardenwortDB(
        db_path=tmp_path / "hist_2c3ecc6.db",
        migrations_dir=mig_dir,
        resolved_paths={"results_dir": tmp_path / "hist_res"},
    )
    hist_db.run_migrations()
    f2_zid = "20261220170101"
    f2_sess = {
        "zid": f2_zid,
        "slug": "das-haus",
        "source_language": "de",
        "target_language": "en",
        "text_mode": "single",
        "source_raw_text": "Das Haus.",
    }
    f2_base_sent = [{
        "session_zid": f2_zid,
        "sentence_index": 1,
        "sentence_source": "Das Haus.",
        "sentence_destination": "The house.",
        "sentence_destination2": "That is the house.",
        "sentence_source_ipa": "/das haus/",
        "sentence_source_audio": "[sound:haus.mp3]",
        "text_provenance": "live:old",
    }]
    f2_base_word = [{
        "session_zid": f2_zid,
        "sentence_index": 1,
        "token_order": 0,
        "quotation": "Haus",
        "lemma": "Haus",
        "word_destination": "house",
    }]
    hist_db.save_session_bundle(session=f2_sess, sentences=f2_base_sent, words=f2_base_word)
    with pytest.raises(KeyError):
        hist_db.save_session_bundle(
            session=f2_sess,
            sentences=[{"sentence_index": 1, "sentence_destination": "New dest."}],
            words=f2_base_word,
        )
    assert hist_db.get_sentences_by_session(f2_zid)[0]["sentence_source"] == "Das Haus."
    with pytest.raises(sqlite3.IntegrityError):
        hist_db.save_session_bundle(
            session=f2_sess,
            sentences=[{"sentence_index": 1, "sentence_source": None, "sentence_destination": "New dest."}],
            words=f2_base_word,
        )
    assert hist_db.get_sentences_by_session(f2_zid)[0]["sentence_source"] == "Das Haus."

    # 2. Seed two independent sessions with full dependent tables on current candidate
    _, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db_path = Path(resolved_paths["sqlite_db_path"])
    db = adapter.db
    proj_id = db.create_project(title="F2 Deck", slug="f2-deck")
    zid_a = "20261220170111"
    zid_b = "20261220170112"
    _seed_independent_session_with_dependents(
        adapter, zid_a, proj_id, source="Das Haus A.", dest="The house A.", word_dest="house-a"
    )
    _seed_independent_session_with_dependents(
        adapter, zid_b, proj_id, source="Das Haus.", dest="The house.", word_dest="house"
    )
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination2 = ? WHERE session_zid = ? AND sentence_index = 1;",
            ("That is the house.", zid_b),
        )
    snap_a = _snapshot_full_session_state(db_path, zid_a)
    snap_b = _snapshot_full_session_state(db_path, zid_b)

    valid_sent_1 = {
        "session_zid": zid_b,
        "sentence_index": 1,
        "sentence_source": "Das Haus.",
        "sentence_destination": "The house.",
    }
    bad_sent_cases: list[list[dict[str, Any]]] = [
        [{"sentence_index": 1, "sentence_destination": "New dest."}],
        [{"sentence_index": 1, "sentence_source": None, "sentence_destination": "New dest."}],
        [{"sentence_index": 1, "sentence_source": 123, "sentence_destination": "New dest."}],
        [{"sentence_index": 1, "sentence_source": True, "sentence_destination": "New dest."}],
        [{"sentence_index": 1, "sentence_source": ["Das Haus."], "sentence_destination": "New dest."}],
        [{"sentence_index": 1, "sentence_source": {"text": "Das Haus."}, "sentence_destination": "New dest."}],
        [valid_sent_1, {"sentence_index": 2, "sentence_destination": "late-bad"}],
        [valid_sent_1, {"sentence_index": 2, "sentence_source": None, "sentence_destination": "late-bad"}],
    ]
    sess_b_meta = {
        "zid": zid_b,
        "slug": f"sess-{zid_b}",
        "source_language": "de",
        "target_language": "ru",
        "text_mode": "single",
        "source_raw_text": "Das Haus.",
    }
    word_b = [{"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "x"}]

    for bad_sents in bad_sent_cases:
        with pytest.raises(QuerySecurityError) as db_exc:
            db.save_session_bundle(session=sess_b_meta, sentences=bad_sents, words=word_b)
        assert db_exc.value.error_code == "INVALID_STATE"
        assert _snapshot_full_session_state(db_path, zid_a) == snap_a
        assert _snapshot_full_session_state(db_path, zid_b) == snap_b

        with pytest.raises(StructuredError) as ad_exc:
            adapter.save_session(session_zid=zid_b, sentences=bad_sents, words=word_b)
        assert ad_exc.value.error_code == ErrorCode.INVALID_STATE
        assert _snapshot_full_session_state(db_path, zid_a) == snap_a
        assert _snapshot_full_session_state(db_path, zid_b) == snap_b

        with pytest.raises(QuerySecurityError) as ins_exc:
            db.insert_sentences([{"session_zid": zid_b, **s} for s in bad_sents])
        assert ins_exc.value.error_code == "INVALID_STATE"
        assert _snapshot_full_session_state(db_path, zid_a) == snap_a
        assert _snapshot_full_session_state(db_path, zid_b) == snap_b

    with pytest.raises(QuerySecurityError) as one_exc:
        db.insert_sentence({"session_zid": zid_b, "sentence_index": 1, "sentence_destination": "No src."})
    assert one_exc.value.error_code == "INVALID_STATE"
    assert _snapshot_full_session_state(db_path, zid_a) == snap_a
    assert _snapshot_full_session_state(db_path, zid_b) == snap_b

    # 3. Supported explicit blank and whitespace sources succeed cleanly and clear stale dependents
    for entry_kind in ("db", "adapter"):
        for idx, blank_src in enumerate(("", "   ")):
            blank_zid = f"2026122017012{idx + (0 if entry_kind == 'db' else 4)}"
            _seed_independent_session_with_dependents(
                adapter, blank_zid, proj_id, source="Das Haus.", dest="The house.", word_dest="house"
            )
            with db.get_connection() as conn:
                conn.execute(
                    "UPDATE sentences SET sentence_destination2 = ? WHERE session_zid = ? AND sentence_index = 1;",
                    ("That is the house.", blank_zid),
                )
            blank_sent = [{
                "session_zid": blank_zid,
                "sentence_index": 1,
                "sentence_source": blank_src,
                "sentence_destination": "Blank dest.",
            }]
            blank_word = [{
                "session_zid": blank_zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "house",
            }]
            if entry_kind == "db":
                db.save_session_bundle(
                    session={
                        "zid": blank_zid,
                        "slug": f"blank-{blank_zid}",
                        "source_language": "de",
                        "target_language": "ru",
                        "text_mode": "single",
                        "source_raw_text": "Das Haus.",
                    },
                    sentences=blank_sent,
                    words=blank_word,
                )
            else:
                adapter.save_session(session_zid=blank_zid, sentences=blank_sent, words=blank_word)

            ro = KardenwortDB(db_path=db_path, read_only=True)
            reopened = ro.get_session_bundle(blank_zid)
            assert reopened is not None
            assert reopened["session"]["source_raw_text"] == blank_src
            got = reopened["sentences"][0]
            assert got["sentence_source"] == blank_src
            assert got["sentence_destination"] == "Blank dest."
            assert got["sentence_destination2"] is None
            assert got["sentence_source_ipa"] is None
            assert got["sentence_source_audio"] is None
            assert got["text_provenance"] is None
            assert _snapshot_full_session_state(db_path, zid_a) == snap_a


def _seed_f3_two_sentence_session(adapter: SqliteStorageAdapter, zid: str) -> None:
    adapter.save_session(
        session_zid=zid,
        slug=f"f3-{zid}",
        source_language="de",
        target_language="en",
        text_mode="multi",
        source_raw_text="Das Haus.\nDer Baum.",
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Das Haus.",
                "sentence_destination": "The house.",
                "sentence_destination2": "That is the house.",
                "sentence_source_ipa": "/das haus/",
                "sentence_source_audio": "[sound:haus.mp3]",
                "text_provenance": "live:old",
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "sentence_source": "Der Baum.",
                "sentence_destination": "The tree.",
                "sentence_destination2": "That is the tree.",
                "sentence_source_ipa": "/baum/",
                "sentence_source_audio": "[sound:baum.mp3]",
                "text_provenance": "live:keep",
            },
        ],
        words=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "house",
                "ipa": "/haus/",
                "morphology": "Neut",
                "pos": "NOUN",
                "gender": "n",
                "word_provenance": "live:old",
                "extra_fields": {"Note": "house-note"},
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "token_order": 0,
                "quotation": "Baum",
                "lemma": "Baum",
                "word_destination": "tree",
                "word_provenance": "live:keep",
                "extra_fields": {"Note": "tree-note"},
            },
        ],
    )


def _assert_f3_reopened_state(
    db_path: Path,
    zid: str,
    *,
    exp_dest1: str | None,
    exp_dest2: str | None,
    exp_prov: str | None,
    exp_s2: dict[str, Any],
    exp_w2: dict[str, Any],
    check_raw_text: bool = True,
) -> None:
    ro = KardenwortDB(db_path=db_path, read_only=True)
    bundle = ro.get_session_bundle(zid, parse_json=True)
    assert bundle is not None
    if check_raw_text:
        assert bundle["session"]["source_raw_text"] == "Ein Auto.\nDer Baum."
    sents = {s["sentence_index"]: s for s in bundle["sentences"]}
    s1 = sents[1]
    assert s1["sentence_source"] == "Ein Auto."
    assert s1["sentence_destination"] == exp_dest1
    assert s1["sentence_destination2"] == exp_dest2
    assert s1["text_provenance"] == exp_prov
    assert s1["sentence_source_ipa"] is None
    assert s1["sentence_source_audio"] is None
    assert sents[2] == exp_s2

    words = {(w["sentence_index"], w["token_order"]): w for w in bundle["words"]}
    w1 = words[(1, 0)]
    assert w1["lemma"] == "Auto"
    assert w1["word_destination"] == "car"
    assert w1["ipa"] is None
    assert w1["morphology"] is None
    assert w1["pos"] is None
    assert w1["gender"] is None
    assert w1["word_provenance"] is None
    assert w1["extra_fields"] in (None, {})
    assert {k: v for k, v in words[(2, 0)].items() if k != "id"} == {
        k: v for k, v in exp_w2.items() if k != "id"
    }


def test_step715_phase3_f3_source_replacement_invalidates_dependents_and_metadata(tmp_path: Path):
    """Step 7.15 Task 3.2 (F3): Replacing Das Haus. with Ein Auto. never inherits old fields."""
    _, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db_path = Path(resolved_paths["sqlite_db_path"])
    db = adapter.db
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "SentenceDestination",
        "SentenceDestination2", "SentenceSourceIPA", "SentenceSourceAudio", "text_provenance",
        "Quotation", "WordSource", "WordDestination",
    ]
    dest_combos = [
        ("neither", None, None, None),
        ("dest1", "A car.", None, None),
        ("dest2", None, "That is a car.", None),
        ("both", "A car.", "That is a car.", "live:new"),
    ]
    case_num = 0
    for path_kind in ("adapter_direct", "db_bundle", "tabular", "hybrid", "insert_sentences"):
        for label, d1, d2, prov in dest_combos:
            case_num += 1
            zid = f"202612201702{case_num:02d}"
            _seed_f3_two_sentence_session(adapter, zid)
            before = KardenwortDB(db_path=db_path, read_only=True).get_session_bundle(zid, parse_json=True)
            assert before is not None
            exp_s2 = {s["sentence_index"]: s for s in before["sentences"]}[2]
            exp_w2 = {(w["sentence_index"], w["token_order"]): w for w in before["words"]}[(2, 0)]

            new_s1: dict[str, Any] = {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Ein Auto.",
            }
            if d1 is not None:
                new_s1["sentence_destination"] = d1
            if d2 is not None:
                new_s1["sentence_destination2"] = d2
            if prov is not None:
                new_s1["text_provenance"] = prov
            new_s2 = dict(exp_s2)
            new_w1 = {"sentence_index": 1, "token_order": 0, "quotation": "Auto", "lemma": "Auto",
                      "word_destination": "car"}
            new_w2 = {k: v for k, v in exp_w2.items() if k != "id"}

            # Step 7.16 storage-router policy: explicit replace intent required when replacing Haus with Auto.
            if path_kind == "adapter_direct":
                adapter.save_session(
                    session_zid=zid,
                    sentences=[new_s1, new_s2],
                    words=[new_w1, new_w2],
                    text_provenance=prov,
                    save_mode="replace",
                )
            elif path_kind == "db_bundle":
                db.save_session_bundle(
                    session={
                        "zid": zid, "slug": f"f3-{zid}", "source_language": "de",
                        "target_language": "en", "text_mode": "multi",
                        "source_raw_text": "Das Haus.\nDer Baum.",
                    },
                    sentences=[new_s1, new_s2],
                    words=[new_w1, new_w2],
                    save_mode="replace",
                )
            elif path_kind == "tabular":
                rows = [
                    ["0", "1", "Ein Auto.", d1 or "", d2 or "", "", "", prov or "", "Auto", "Auto", "car"],
                    ["0", "2", "Der Baum.", "", "", "", "", "", "Baum", "Baum", "tree"],
                ]
                adapter.save_session(
                    session_zid=zid, headers=headers, data_rows=rows,
                    text_provenance=prov, save_mode="replace",
                )
            elif path_kind == "hybrid":
                rows = [
                    ["0", "1", "Ein Auto.", d1 or "", d2 or "", "", "", prov or "", "Auto", "Auto", "car"],
                    ["0", "2", "Der Baum.", "", "", "", "", "", "Baum", "Baum", "tree"],
                ]
                adapter.save_session(
                    session_zid=zid,
                    sentences=[new_s1, new_s2],
                    headers=headers,
                    data_rows=rows,
                    text_provenance=prov,
                    save_mode="replace",
                )
            else:
                db.insert_sentences([new_s1, new_s2])
                db.save_session_bundle(
                    session={
                        "zid": zid, "slug": f"f3-{zid}", "source_language": "de",
                        "target_language": "en", "text_mode": "multi",
                        "source_raw_text": "Ein Auto.\nDer Baum.",
                    },
                    sentences=[new_s1, new_s2],
                    words=[new_w1, new_w2],
                    save_mode="replace",
                )
                # Re-verify insert_sentences directly on a fresh seed (without bundle overwrite)
                zid_ins = f"202612201703{case_num:02d}"
                _seed_f3_two_sentence_session(adapter, zid_ins)
                before_ins = KardenwortDB(db_path=db_path, read_only=True).get_session_bundle(zid_ins)
                assert before_ins is not None
                db.insert_sentence({**new_s1, "session_zid": zid_ins})
                got_ins = KardenwortDB(db_path=db_path, read_only=True).get_sentences_by_session(zid_ins)
                assert got_ins[0]["sentence_source"] == "Ein Auto."
                assert got_ins[0]["sentence_destination"] == d1
                assert got_ins[0]["sentence_destination2"] == d2
                assert got_ins[0]["text_provenance"] == prov
                assert got_ins[0]["sentence_source_ipa"] is None
                assert got_ins[0]["sentence_source_audio"] is None
                assert got_ins[1] == before_ins["sentences"][1]

            _assert_f3_reopened_state(
                db_path, zid,
                exp_dest1=d1, exp_dest2=d2, exp_prov=prov,
                exp_s2=exp_s2, exp_w2=exp_w2,
                check_raw_text=(path_kind != "insert_sentences"),
            )

    # Same-source rules: unattributed dest edit clears provenance; IPA edit keeps dest & provenance; clear dest
    same_zid = "20261220170401"
    _seed_f3_two_sentence_session(adapter, same_zid)
    adapter.save_session(
        session_zid=same_zid,
        sentences=[
            {"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Updated house."},
            {"sentence_index": 2, "sentence_source": "Der Baum."},
        ],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "house"},
            {"sentence_index": 2, "token_order": 0, "quotation": "Baum", "lemma": "Baum", "word_destination": "tree"},
        ],
    )
    same_sents = {
        s["sentence_index"]: s
        for s in KardenwortDB(db_path=db_path, read_only=True).get_sentences_by_session(same_zid)
    }
    assert same_sents[1]["sentence_destination"] == "Updated house."
    assert same_sents[1]["sentence_destination2"] == "That is the house."
    assert same_sents[1]["text_provenance"] is None
    assert same_sents[1]["sentence_source_ipa"] == "/das haus/"
    assert same_sents[2]["sentence_destination"] == "The tree."
    assert same_sents[2]["text_provenance"] == "live:keep"

    # Same-source IPA-only edit preserves destination and existing provenance
    adapter.save_session(
        session_zid=same_zid,
        sentences=[
            {"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_source_ipa": "/new haus/"},
            {"sentence_index": 2, "sentence_source": "Der Baum."},
        ],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "house"},
            {"sentence_index": 2, "token_order": 0, "quotation": "Baum", "lemma": "Baum", "word_destination": "tree"},
        ],
    )
    ipa_sents = {
        s["sentence_index"]: s
        for s in KardenwortDB(db_path=db_path, read_only=True).get_sentences_by_session(same_zid)
    }
    assert ipa_sents[1]["sentence_source_ipa"] == "/new haus/"
    assert ipa_sents[1]["sentence_destination"] == "Updated house."
    assert ipa_sents[2]["text_provenance"] == "live:keep"

    # Single-sentence explicit clear removes only the requested field and clears provenance when no dest remains
    clr_zid = "20261220170402"
    _seed_f3_two_sentence_session(adapter, clr_zid)
    adapter.save_session(
        session_zid=clr_zid,
        sentences=[
            {
                "sentence_index": 1,
                "sentence_source": "Das Haus.",
                "sentence_destination": "",
                "sentence_destination2": "",
            },
            {"sentence_index": 2, "sentence_source": "Der Baum."},
        ],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "house"},
            {"sentence_index": 2, "token_order": 0, "quotation": "Baum", "lemma": "Baum", "word_destination": "tree"},
        ],
    )
    clr_sents = {
        s["sentence_index"]: s
        for s in KardenwortDB(db_path=db_path, read_only=True).get_sentences_by_session(clr_zid)
    }
    assert clr_sents[1]["sentence_destination"] == ""
    assert clr_sents[1]["sentence_destination2"] == ""
    assert clr_sents[1]["text_provenance"] is None
    assert clr_sents[1]["sentence_source_ipa"] == "/das haus/"
    assert clr_sents[2]["text_provenance"] == "live:keep"

    # Single-sentence source replacement updates source_raw_text cleanly
    single_zid = "20261220170403"
    adapter.save_session(
        session_zid=single_zid,
        slug="single-f3",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text="Das Haus.",
        sentences=[{
            "sentence_index": 1, "sentence_source": "Das Haus.",
            "sentence_destination": "The house.", "sentence_destination2": "That is the house.",
            "text_provenance": "live:old",
        }],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus",
                "word_destination": "house"}],
    )
    adapter.save_session(
        session_zid=single_zid,
        headers=headers,
        data_rows=[["0", "1", "Ein Auto.", "", "", "", "", "", "Auto", "Auto", "car"]],
        save_mode="replace",
    )
    single_ro = KardenwortDB(db_path=db_path, read_only=True).get_session_bundle(single_zid)
    assert single_ro is not None
    assert single_ro["session"]["source_raw_text"] == "Ein Auto."
    assert single_ro["sentences"][0]["sentence_destination"] is None
    assert single_ro["sentences"][0]["sentence_destination2"] is None
    assert single_ro["sentences"][0]["text_provenance"] is None


def test_step715_phase3_sparse_hybrid_projection_legacy_and_concurrent_integrity(tmp_path: Path):
    """Step 7.15 Task 3.4: Sparse, partial reject, hybrid, contraction, same-text, zero-word, legacy & race."""
    import threading

    from kardenwort_bundle_contracts import (
        SAVE_MODE_PROJECTION,
        SAVE_MODE_REPLACE,
        SAVE_MODE_SPARSE,
    )
    from kardenwort_db import QuerySecurityError

    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db_path = Path(resolved_paths["sqlite_db_path"])
    db = adapter.db

    # 1. Seed session with contraction (1, 0), second word (1, 1), same-text sentence 2, zero-word sentence 3
    zid = "20261220170501"
    adapter.save_session(
        session_zid=zid,
        slug="phase3-full",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="  Im Haus.  \n  Im Haus.  \n123!",
        sentences=[
            {
                "sentence_index": 1, "sentence_source": "  Im Haus.  ",
                "sentence_destination": "V dome 1.", "sentence_destination2": "Pad 1.",
                "sentence_source_ipa": "/s1/", "sentence_source_audio": "[sound:s1.mp3]",
                "text_provenance": "live:s1",
            },
            {
                "sentence_index": 2, "sentence_source": "  Im Haus.  ",
                "sentence_destination": "V dome 2.", "sentence_destination2": "Pad 2.",
                "sentence_source_ipa": "/s2/", "sentence_source_audio": "[sound:s2.mp3]",
                "text_provenance": "live:s2",
            },
            {
                "sentence_index": 3, "sentence_source": "123!",
                "sentence_destination": "123!", "text_provenance": "live:s3",
            },
        ],
        words=[
            {
                "sentence_index": 1, "token_order": 0, "quotation": "Im", "lemma": "in",
                "word_destination": "v", "ipa": "/in/", "selected": 1,
                "word_provenance": "live:in", "extra_fields": {"Note": "in-note"},
            },
            {
                "sentence_index": 1, "token_order": 0, "quotation": "Im", "lemma": "der",
                "word_destination": "art", "ipa": "/de:a/", "selected": 0,
                "word_provenance": "live:der", "extra_fields": {"Note": "der-note"},
            },
            {
                "sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus",
                "word_destination": "dom1", "selected": 0, "word_provenance": "live:h1",
            },
            {
                "sentence_index": 2, "token_order": 0, "quotation": "Haus", "lemma": "Haus",
                "word_destination": "dom2", "selected": 0, "word_provenance": "live:h2",
            },
        ],
        save_mode=SAVE_MODE_REPLACE,
    )
    adapter.update_word_selection(zid, 1, 0, True, overview=True, target_lemma="in")
    adapter.update_word_selection(zid, 1, 0, True, overview=True, target_lemma="der")
    snap_init = _snapshot_full_session_state(db_path, zid)
    init_word_ids = {
        (w["sentence_index"], w["token_order"], w["lemma"]): w["id"]
        for w in snap_init["words"]
    }

    # 2. Unsupported ambiguous partial replacements reject before deletion
    tab_hdr = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "SentenceDestination",
        "SentenceDestination2", "text_provenance", "Quotation", "WordSource", "WordDestination",
    ]
    bad_partial_calls: list[dict[str, Any]] = [
        {"sentences": [{"sentence_index": 1, "sentence_source": "  Im Haus.  ", "sentence_destination": "X"}]},
        {"words": [{"sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus",
                    "word_destination": "y"}]},
        {"headers": tab_hdr, "data_rows": [["1", "1", "  Im Haus.  ", "", "", "", "Haus", "Haus", "y"]]},
        {"headers": tab_hdr},
        {
            "words": [{"sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus"}],
            "headers": tab_hdr,
            "data_rows": [["1", "1", "  Im Haus.  ", "", "", "", "Haus", "Haus", "y"]],
        },
        # Sparse tabular without TokenOrder rejects
        {
            "headers": ["SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "WordDestination"],
            "data_rows": [["1", "  Im Haus.  ", "Haus", "Haus", "z"]],
            "save_mode": SAVE_MODE_SPARSE,
        },
        # Sparse sentence update for unknown sentence_index without sentence_source rejects
        {
            "sentences": [{"sentence_index": 9, "sentence_destination": "New"}],
            "save_mode": SAVE_MODE_SPARSE,
        },
        # Late invalid child word (non-string quotation) rolls back earlier valid work
        {
            "sentences": [{"sentence_index": 1, "sentence_source": "Ein Auto."}],
            "words": [
                {"sentence_index": 1, "token_order": 0, "quotation": "Auto", "lemma": "Auto"},
                {"sentence_index": 1, "token_order": 1, "quotation": 999, "lemma": "bad"},
            ],
            "save_mode": SAVE_MODE_REPLACE,
        },
    ]
    for bad_kwargs in bad_partial_calls:
        with pytest.raises(StructuredError) as bad_exc:
            adapter.save_session(session_zid=zid, **bad_kwargs)
        assert bad_exc.value.error_code == ErrorCode.INVALID_STATE
        assert _snapshot_full_session_state(db_path, zid) == snap_init

    # 3. Hybrid conflicts disagreeing on dest1, dest2, or provenance reject in both row orders
    for col_val_pair in (
        ("Conflict dest1", "", ""),
        ("", "Conflict dest2", ""),
        ("", "", "live:conflict"),
    ):
        auth_sents = [dict(s) for s in snap_init["sentences"]]
        rows = [
            ["0", "1", "  Im Haus.  ", col_val_pair[0], col_val_pair[1], col_val_pair[2], "Im", "in", "v"],
            ["0", "1", "  Im Haus.  ", "", "", "", "Im", "der", "art"],
            ["1", "1", "  Im Haus.  ", "", "", "", "Haus", "Haus", "dom1"],
            ["0", "2", "  Im Haus.  ", "", "", "", "Haus", "Haus", "dom2"],
        ]
        for perm in (rows, list(reversed(rows))):
            with pytest.raises(StructuredError) as hyb_exc:
                adapter.save_session(
                    session_zid=zid, sentences=auth_sents, headers=tab_hdr,
                    data_rows=perm, save_mode=SAVE_MODE_REPLACE,
                )
            assert hyb_exc.value.error_code == ErrorCode.INVALID_STATE
            assert _snapshot_full_session_state(db_path, zid) == snap_init

    # 4. Projection-only rows leave canonical sentences, words, and raw metadata untouched
    proj_hdr = tab_hdr + ["SentenceSourceContextLeft", "SentenceDestinationContextLeft"]
    adapter.save_session(
        session_zid=zid,
        headers=proj_hdr,
        data_rows=[
            ["0", "1", "PROJECTION BANNER", "SHOULD NOT WRITE", "", "", "Im", "in", "v", "CTX_L", "DCTX_L"],
        ],
        save_mode=SAVE_MODE_PROJECTION,
    )
    assert _snapshot_full_session_state(db_path, zid) == snap_init
    with pytest.raises(StructuredError):
        adapter.save_session(
            session_zid="20261220170599",
            headers=proj_hdr,
            data_rows=[["0", "1", "X", "", "", "", "Im", "in", "v", "CTX_L", "DCTX_L"]],
            save_mode=SAVE_MODE_PROJECTION,
        )

    # 5. Sparse direct patch of one contraction constituent preserves sibling, IDs, selections & other sentences
    adapter.save_session(
        session_zid=zid,
        words=[{"sentence_index": 1, "token_order": 0, "lemma": "in", "word_destination": "vo"}],
        save_mode=SAVE_MODE_SPARSE,
    )
    after_sp = _snapshot_full_session_state(db_path, zid)
    after_words = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in after_sp["words"]}
    assert {k: v["id"] for k, v in after_words.items()} == init_word_ids
    assert after_words[(1, 0, "in")]["word_destination"] == "vo"
    assert after_words[(1, 0, "in")]["word_provenance"] is None
    assert after_words[(1, 0, "in")]["ipa"] == "/in/"
    assert after_words[(1, 0, "in")]["selected"] == 1
    assert after_words[(1, 0, "in")]["extra_fields"] == json.dumps({"Note": "in-note"}, ensure_ascii=False)
    assert after_words[(1, 0, "der")]["word_destination"] == "art"
    assert after_words[(1, 0, "der")]["word_provenance"] == "live:der"
    assert after_words[(1, 1, "Haus")]["word_destination"] == "dom1"
    assert after_words[(2, 0, "Haus")]["word_destination"] == "dom2"
    assert after_sp["sentences"] == snap_init["sentences"]
    assert after_sp["overview_selections"] == snap_init["overview_selections"]

    # Sparse sentence update omitting sentence_source inherits same sentence only; sentence 2 stays separate
    adapter.save_session(
        session_zid=zid,
        sentences=[{"sentence_index": 1, "sentence_destination": "V dome 1 updated.", "text_provenance": "live:new1"}],
        save_mode=SAVE_MODE_SPARSE,
    )
    after_s1 = {
        s["sentence_index"]: s
        for s in KardenwortDB(db_path=db_path, read_only=True).get_sentences_by_session(zid)
    }
    assert after_s1[1]["sentence_source"] == "  Im Haus.  "
    assert after_s1[1]["sentence_destination"] == "V dome 1 updated."
    assert after_s1[1]["text_provenance"] == "live:new1"
    assert after_s1[2]["sentence_destination"] == "V dome 2."
    assert after_s1[2]["text_provenance"] == "live:s2"
    assert after_s1[3]["sentence_source"] == "123!"

    # Sparse tabular 1-row patch omits DeskSelected, Note, and sibling words; preserves all untouched state
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE words SET selected = 1, extra_fields = ? "
            "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 1;",
            (json.dumps({"Note": "haus-note"}, ensure_ascii=False), zid),
        )
    adapter.save_session(
        session_zid=zid,
        headers=["TokenOrder", "SentenceSourceIndex", "Quotation", "WordSource", "WordDestination"],
        data_rows=[["1", "1", "Haus", "Haus", "dom1-tab-sparse"]],
        save_mode=SAVE_MODE_SPARSE,
    )
    after_tab_sp = KardenwortDB(db_path=db_path, read_only=True).get_session_bundle(zid, parse_json=True)
    assert after_tab_sp is not None
    tab_sp_words = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in after_tab_sp["words"]}
    assert set(tab_sp_words.keys()) == {(1, 0, "in"), (1, 0, "der"), (1, 1, "Haus"), (2, 0, "Haus")}
    assert tab_sp_words[(1, 1, "Haus")]["word_destination"] == "dom1-tab-sparse"
    assert tab_sp_words[(1, 1, "Haus")]["word_provenance"] is None
    assert tab_sp_words[(1, 1, "Haus")]["selected"] == 1
    assert tab_sp_words[(1, 1, "Haus")]["extra_fields"] == {"Note": "haus-note"}
    assert tab_sp_words[(1, 0, "in")]["word_destination"] == "vo"
    assert tab_sp_words[(1, 0, "der")]["word_destination"] == "art"
    assert tab_sp_words[(2, 0, "Haus")]["word_destination"] == "dom2"
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE words SET word_destination = 'dom1', selected = 0, extra_fields = NULL, "
            "word_provenance = 'live:h1' WHERE session_zid = ? AND sentence_index = 1 AND token_order = 1;",
            (zid,),
        )

    # Zero-word sentence survives explicit words=[] save through DB and tabular save omits it
    zw_zid = "20261220170502"
    db.save_session_bundle(
        session={
            "zid": zw_zid, "slug": "zero-word", "source_language": "de",
            "target_language": "ru", "text_mode": "single", "source_raw_text": "123!",
        },
        sentences=[{"sentence_index": 1, "sentence_source": "123!", "sentence_destination": "123!"}],
        words=[],
        save_mode=SAVE_MODE_REPLACE,
    )
    zw_ro = KardenwortDB(db_path=db_path, read_only=True).get_session_bundle(zw_zid)
    assert zw_ro is not None and zw_ro["words"] == [] and zw_ro["sentences"][0]["sentence_source"] == "123!"

    # 6. Legacy root sentence_index=0 remains readable/updatable via sparse/explicit boundary
    leg_zid = "20261220170503"
    db.save_session_bundle(
        session={
            "zid": leg_zid, "slug": "legacy-zero", "source_language": "de",
            "target_language": "ru", "text_mode": "single", "source_raw_text": "Altes.",
        },
        sentences=[{"sentence_index": 0, "sentence_source": "Altes.", "sentence_destination": "Staroe."}],
        words=[{"sentence_index": 0, "token_order": 0, "quotation": "Altes", "lemma": "alt", "word_destination": "st"}],
        save_mode=SAVE_MODE_REPLACE,
    )
    adapter.save_session(
        session_zid=leg_zid,
        words=[{"sentence_index": 0, "token_order": 0, "lemma": "alt", "word_destination": "star"}],
        save_mode=SAVE_MODE_SPARSE,
    )
    leg_ro = KardenwortDB(db_path=db_path, read_only=True).get_session_bundle(leg_zid)
    assert leg_ro is not None and leg_ro["words"][0]["word_destination"] == "star"
    with pytest.raises(QuerySecurityError):
        db.save_session_bundle(
            session={"zid": leg_zid},
            sentences=[{"sentence_index": 0, "sentence_destination": "No src"}],
            words=[],
            save_mode=SAVE_MODE_REPLACE,
        )

    # 7. Coordinated concurrent sparse writers preserve both contraction constituents & sentence edits
    barrier = threading.Barrier(2)
    race_errors: list[BaseException] = []

    def _race_worker(lemma: str, w_dest: str, sent_idx: int, s_dest: str) -> None:
        local_adapter = SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_path)
        try:
            barrier.wait(timeout=5.0)
            local_adapter.save_session(
                session_zid=zid,
                sentences=[{"sentence_index": sent_idx, "sentence_destination": s_dest}],
                words=[{"sentence_index": 1, "token_order": 0, "lemma": lemma, "word_destination": w_dest}],
                save_mode=SAVE_MODE_SPARSE,
            )
        except BaseException as exc:
            race_errors.append(exc)

    t1 = threading.Thread(target=_race_worker, args=("in", "race-in", 1, "Race S1."))
    t2 = threading.Thread(target=_race_worker, args=("der", "race-der", 2, "Race S2."))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert race_errors == []

    race_ro = KardenwortDB(db_path=db_path, read_only=True).get_session_bundle(zid)
    assert race_ro is not None
    r_words = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in race_ro["words"]}
    assert r_words[(1, 0, "in")]["word_destination"] == "race-in"
    assert r_words[(1, 0, "der")]["word_destination"] == "race-der"
    assert r_words[(1, 1, "Haus")]["word_destination"] == "dom1"
    r_sents = {s["sentence_index"]: s for s in race_ro["sentences"]}
    assert r_sents[1]["sentence_destination"] == "Race S1."
    assert r_sents[2]["sentence_destination"] == "Race S2."
    assert r_sents[3]["sentence_source"] == "123!"


# =============================================================================
# 10. Phase 5 (Task 5.6): Strict extra_fields & Mapping Failure Controls
# =============================================================================

@pytest.mark.parametrize(
    "bad_raw,secret_token",
    [
        ("{broken-secret-payload", "broken-secret-payload"),
        ("[1, 2, 3]", "[1, 2, 3]"),
        ('{"Note": "keep", "extra_fields": "{nested-secret-broken"}', "nested-secret-broken"),
        ('{"Note": "keep", "extra_fields": [9, 8]}', "[9, 8]"),
    ],
    ids=["invalid-outer-json", "non-dict-outer", "invalid-nested-json", "non-dict-nested"],
)
def test_task_5_6_malformed_extra_fields_fails_fast_without_losing_bytes(
    tmp_path: Path, bad_raw: str, secret_token: str
):
    """Task 5.6: Malformed outer/nested extra_fields fail fast without leaking content or mutating raw bytes."""
    import urllib.error
    import urllib.request
    from kardenwort_bundle_contracts import SAVE_MODE_SPARSE
    from kardenwort_controller import ControllerRequestHandler, ProcessSupervisor, SessionArbiter, _controller_runtime
    from tests.browser_test_server import create_browser_test_server

    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db = adapter.db
    zid = "20261220190910"
    adapter.save_session(
        session_zid=zid,
        slug="bad-ef",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus.",
        headers=["TokenOrder", "Quotation", "WordSource", "WordDestination", "SentenceSourceIndex", "SentenceSource"],
        data_rows=[["0", "Haus", "Haus", "dom", "1", "Haus."]],
    )
    with db.get_connection() as conn:
        word_id = conn.execute("SELECT id FROM words WHERE session_zid = ?;", (zid,)).fetchone()["id"]
        conn.execute("UPDATE words SET extra_fields = ? WHERE id = ?;", (bad_raw, word_id))

    def _raw_bytes() -> str:
        with db.get_connection(read_only=True) as conn:
            return conn.execute("SELECT extra_fields FROM words WHERE id = ?;", (word_id,)).fetchone()["extra_fields"]

    def _assert_safe_err(exc: BaseException) -> None:
        msg = str(exc)
        assert secret_token not in msg, f"Leaked raw content in error: {msg}"
        assert (f"word_id={word_id}" in msg) or ("extra_fields" in msg)

    for call in (
        lambda: db.get_words_by_session(zid, parse_json=True),
        lambda: db.get_session_bundle(zid),
        lambda: adapter.restore_session(zid),
        lambda: db.batch_update_words(zid, [{"sentence_index": 1, "token_order": 0, "updates": {"Note": "x"}}]),
        lambda: adapter.update_word(zid, 1, 0, "Note", "x"),
        lambda: db.repair_corrupted_extra_fields(),
        lambda: adapter.save_session(
            session_zid=zid,
            words=[{"sentence_index": 1, "token_order": 0, "lemma": "Haus", "word_destination": "new"}],
            save_mode=SAVE_MODE_SPARSE,
        ),
    ):
        with pytest.raises(QueryExecutionError) as exc_info:
            call()
        _assert_safe_err(exc_info.value)
        assert _raw_bytes() == bad_raw

    # Real HTTP GET /api/v1/sessions/<zid>/tsv returns HTTP 500 without leaking raw bytes.
    token = "ef-secret-token"
    if not cfg.has_section("server"):
        cfg.add_section("server")
    cfg.set("server", "api_key", token)
    with _controller_runtime(create_browser_test_server(ControllerRequestHandler)) as server:
        server.config = cfg
        server.resolved_paths = resolved_paths
        server.api_key = token
        server.goldendict = {"server_api_key": token}
        server.arbiter = SessionArbiter(cfg, resolved_paths)
        server.arbiter.storage_adapter = adapter
        server.supervisor = ProcessSupervisor(cfg, resolved_paths, enabled=False)
        server.start()
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/v1/sessions/{zid}/tsv",
            headers={"X-API-Token": token},
        )
        with pytest.raises(urllib.error.HTTPError) as http_err:
            urllib.request.urlopen(req, timeout=5)
        assert http_err.value.code == 500
        body = http_err.value.read().decode("utf-8", errors="replace")
        assert secret_token not in body
        assert _raw_bytes() == bad_raw

    # Valid optional absence and supported nested legacy JSON remain readable.
    for ok_val, expected in (
        (None, None),
        ("", ""),
        ("{}", {}),
        ('{"extra_fields": "{\\"legacy_note\\": \\"ok\\"}"}', {"legacy_note": "ok"}),
    ):
        with db.get_connection() as conn:
            conn.execute("UPDATE words SET extra_fields = ? WHERE id = ?;", (ok_val, word_id))
        w = db.get_words_by_session(zid, parse_json=True)[0]
        assert w["extra_fields"] == expected


@pytest.mark.parametrize(
    "case_kind,raw_bytes",
    [
        ("broken_ini", b"SECRET_MAPPING_LINE_XYZ = bad\n[fields]\nWordSource\n"),
        ("dup_fields", b"[fields]\nWordSource\nwordsource\n"),
        ("ambig_roles", b"[fields]\nA\nB\n\n[desk_columns]\nA=lemma\nB=lemma\n"),
        ("bad_utf8", b"[fields]\n\xff\xfe\n"),
    ],
)
def test_task_5_6_malformed_configured_mapping_fails_fast_without_defaults_or_leaks(
    tmp_path: Path, case_kind: str, raw_bytes: bytes
):
    """Task 5.6: Malformed configured anki-mapping.ini fails fast across Desk, adapter, and controller."""
    from kardenwort_controller import SessionArbiter

    bad_map = tmp_path / f"bad_{case_kind}.ini"
    bad_map.write_bytes(raw_bytes)
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    bad_paths = dict(resolved_paths, anki_mapping_file=bad_map)
    adapter.resolved_paths = bad_paths
    cfg.set("settings", "anki_mapping_file", str(bad_map))

    def _assert_no_leak(exc: BaseException) -> None:
        msg = str(exc)
        assert "SECRET_MAPPING_LINE_XYZ" not in msg
        assert bad_map.name in msg

    for fn in (
        lambda: desk.load_anki_mapping(bad_map),
        lambda: desk._load_optional_anki_mapping(bad_paths),
        lambda: desk.resolve_canonical_anki_headers(bad_paths, cfg),
        lambda: adapter._default_role_fields_from_mapping(),
    ):
        with pytest.raises(ValueError) as exc_info:
            fn()
        _assert_no_leak(exc_info.value)

    arbiter = SessionArbiter(cfg, bad_paths)
    try:
        with pytest.raises(StructuredError) as ctrl_err:
            arbiter.enrichment_queue._enrichment_role_columns()
        assert ctrl_err.value.error_code == ErrorCode.CONFIGURATION_ERROR
        _assert_no_leak(ctrl_err.value)
    finally:
        arbiter.enrichment_queue.shutdown()

    # Absent optional mapping retains documented default behavior.
    absent_paths = dict(resolved_paths, anki_mapping_file=tmp_path / "does_not_exist.ini")
    assert desk._load_optional_anki_mapping(absent_paths) is None
    assert desk.resolve_canonical_anki_headers(absent_paths, None) == list(desk.CANONICAL_ANKI_92_HEADERS)


def test_task_6_3_controller_occurrence_metadata_and_recovery_reject_malformed_extra_fields(tmp_path: Path):
    """Task 6.3: restored_occurrence_metadata and committed_recovery_snapshot fail fast on corrupt extra_fields."""
    from kardenwort_controller import SessionArbiter, committed_recovery_snapshot, restored_occurrence_metadata
    from kardenwort_db import QueryExecutionError

    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261220203001"
    headers = ["TokenOrder", "Quotation", "WordSource", "WordDestination", "SentenceSourceIndex", "SentenceSource"]
    adapter.save_session(
        session_zid=zid,
        slug="corrupt-recovery-meta",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus.",
        headers=headers,
        data_rows=[["0", "Haus", "Haus", "дом", "1", "Haus."]],
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Haus.",
                "sentence_destination": "Дом.",
            }
        ],
    )
    secret_payload = '{"SECRET_EXTRA_FIELDS_LEAK": broken'
    with adapter.db.get_connection() as conn:
        word_row = conn.execute("SELECT id FROM words WHERE session_zid = ?;", (zid,)).fetchone()
        assert word_row is not None
        word_id = int(word_row["id"])
        conn.execute("UPDATE words SET extra_fields = ? WHERE id = ?;", (secret_payload, word_id))

    with pytest.raises(QueryExecutionError) as direct_err:
        restored_occurrence_metadata({
            "words": [
                {
                    "id": word_id,
                    "sentence_index": 1,
                    "token_order": 0,
                    "lemma": "Haus",
                    "extra_fields": secret_payload,
                    "word_provenance": "",
                }
            ]
        })
    assert direct_err.value.error_code == "INVALID_STATE"
    assert f"word_id={word_id}" in str(direct_err.value)
    assert "SECRET_EXTRA_FIELDS_LEAK" not in str(direct_err.value)

    arbiter = SessionArbiter(cfg, resolved_paths)
    arbiter.storage_adapter = adapter
    try:
        with pytest.raises(QueryExecutionError) as snap_err:
            committed_recovery_snapshot(arbiter, zid)
        assert snap_err.value.error_code == "INVALID_STATE"
        assert "SECRET_EXTRA_FIELDS_LEAK" not in str(snap_err.value)
    finally:
        arbiter.enrichment_queue.shutdown()


# =============================================================================
# 12. Step 7.16 Phase 2: Transactional Mutation Policy & Trash Fence (F3, F5)
# =============================================================================


def _seed_phase2_policy_session(adapter: SqliteStorageAdapter, zid: str) -> None:
    adapter.save_session(
        session_zid=zid,
        slug=f"p2-{zid}",
        source_language="de",
        target_language="en",
        text_mode="multi",
        source_raw_text="Das Haus im Baum.\nDer Hund.",
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Das Haus im Baum.",
                "sentence_destination": "The house in the tree.",
                "sentence_source_ipa": "/das haus/",
                "sentence_source_audio": "[sound:s1.mp3]",
                "text_provenance": "live:s1",
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "sentence_source": "Der Hund.",
                "sentence_destination": "The dog.",
                "text_provenance": "live:s2",
            },
        ],
        words=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 3,
                "quotation": "im",
                "lemma": "in",
                "word_destination": "in",
                "selected": 1,
                "word_provenance": "live:in",
                "extra_fields": {"Note": "note-in", "TextSourceURL": "https://ex.test/in"},
            },
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 3,
                "quotation": "im",
                "lemma": "dem",
                "word_destination": "the",
                "selected": 0,
                "word_provenance": "live:dem",
                "extra_fields": {"Note": "note-dem", "TextSourceURL": "https://ex.test/dem"},
            },
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 8,
                "quotation": "Baum",
                "lemma": "Baum",
                "word_destination": "tree",
                "selected": 0,
                "word_provenance": "live:baum",
                "extra_fields": {"Note": "note-baum", "TextSourceURL": "https://ex.test/baum"},
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "token_order": 0,
                "quotation": "Hund",
                "lemma": "Hund",
                "word_destination": "dog",
                "selected": 0,
                "word_provenance": "live:hund",
            },
        ],
        save_mode="replace",
    )
    adapter.update_word_selection(zid, 1, 3, True, overview=True, target_lemma="in")
    adapter.update_word_selection(zid, 1, 3, True, overview=True, target_lemma="dem")
    adapter.update_word_selection(zid, 2, 0, True, overview=True)
    with adapter.db.get_connection() as conn:
        conn.execute(
            "INSERT INTO save_receipts (request_id, session_zid, digest, expires_at, outcome) "
            "VALUES (?, ?, 'dg-p2', 9999999999, '{}');",
            (f"rcpt-{zid}", zid),
        )
        conn.execute(
            "INSERT INTO client_view_state (session_zid, client_id, active_card, active_tokens, revision, touched_at) "
            "VALUES (?, 'client-p2', 1, '[]', 1, 1700000000);",
            (zid,),
        )
        conn.execute(
            "INSERT INTO session_provider_state (session_zid, field, value) "
            "VALUES (?, 'active_text_provider', 'google');",
            (zid,),
        )


def _check_rejects_and_unchanged(
    failures: list[str],
    label: str,
    fn: Any,
    expected_exc: type[BaseException],
    expected_code: Any,
    db_path: Path,
    zid: str,
    snap: dict[str, Any],
) -> None:
    try:
        fn()
        failures.append(f"{label}: expected {expected_exc.__name__}({expected_code}), succeeded")
    except expected_exc as exc:
        got_code = getattr(exc, "error_code", None)
        if expected_code is not None and got_code != expected_code:
            failures.append(f"{label}: expected code {expected_code}, got {got_code} ({exc})")
    except BaseException as exc:
        failures.append(f"{label}: unexpected {type(exc).__name__}: {exc}")
    after = _snapshot_full_session_state(db_path, zid)
    if after != snap:
        failures.append(f"{label}: DB state mutated despite rejection")


def test_step716_phase2_f3_f5_mutation_policy_controls(tmp_path: Path):
    """Step 7.16 Task 2.2 (F3, F5): Independent second-connection controls for all 10 mutation defects."""
    from kardenwort_bundle_contracts import SAVE_MODE_REPLACE, SAVE_MODE_SPARSE
    from kardenwort_db import QuerySecurityError

    _, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db_path = Path(resolved_paths["sqlite_db_path"])
    db = adapter.db
    failures: list[str] = []

    zid = "20261221100101"
    _seed_phase2_policy_session(adapter, zid)
    snap = _snapshot_full_session_state(db_path, zid)
    orig_sents = snap["sentences"]
    orig_words = snap["words"]
    s1_orig = orig_sents[0]
    s2_orig = orig_sents[1]
    w_in = [w for w in orig_words if w["sentence_index"] == 1 and w["lemma"] == "in"][0]
    w_dem = [w for w in orig_words if w["sentence_index"] == 1 and w["lemma"] == "dem"][0]
    w_baum = [w for w in orig_words if w["sentence_index"] == 1 and w["lemma"] == "Baum"][0]
    w_hund = [w for w in orig_words if w["sentence_index"] == 2 and w["lemma"] == "Hund"][0]

    # 1. Implicit same-sentence structured deletion (omits Baum at (1, 8))
    _check_rejects_and_unchanged(
        failures, "1_implicit_structured_word_delete",
        lambda: adapter.save_session(
            session_zid=zid,
            sentences=[dict(s1_orig), dict(s2_orig)],
            words=[dict(w_in), dict(w_dem), dict(w_hund)],
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )

    # 2. Implicit same-sentence tabular deletion (omits Baum at (1, 8))
    tab_hdr = ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "WordDestination"]
    _check_rejects_and_unchanged(
        failures, "2_implicit_tabular_word_delete",
        lambda: adapter.save_session(
            session_zid=zid,
            headers=tab_hdr,
            data_rows=[
                ["3", "1", "Das Haus im Baum.", "im", "in", "in"],
                ["3", "1", "Das Haus im Baum.", "im", "dem", "the"],
                ["0", "2", "Der Hund.", "Hund", "Hund", "dog"],
            ],
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )

    # 3. Implicit partial contraction deletion (omits dem at (1, 3))
    _check_rejects_and_unchanged(
        failures, "3a_implicit_structured_partial_contraction",
        lambda: adapter.save_session(
            session_zid=zid,
            sentences=[dict(s1_orig), dict(s2_orig)],
            words=[dict(w_in), dict(w_baum), dict(w_hund)],
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )
    _check_rejects_and_unchanged(
        failures, "3b_implicit_tabular_partial_contraction",
        lambda: adapter.save_session(
            session_zid=zid,
            headers=tab_hdr,
            data_rows=[
                ["3", "1", "Das Haus im Baum.", "im", "in", "in"],
                ["8", "1", "Das Haus im Baum.", "Baum", "Baum", "tree"],
                ["0", "2", "Der Hund.", "Hund", "Hund", "dog"],
            ],
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )

    # 4. Missing token_order inference on existing-session edit
    no_tok_word = {k: v for k, v in w_baum.items() if k not in ("id", "token_order")}
    _check_rejects_and_unchanged(
        failures, "4a_missing_token_order_existing_replace",
        lambda: adapter.save_session(
            session_zid=zid,
            sentences=[dict(s1_orig), dict(s2_orig)],
            words=[dict(w_in), dict(w_dem), no_tok_word, dict(w_hund)],
            save_mode=SAVE_MODE_REPLACE,
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )
    _check_rejects_and_unchanged(
        failures, "4b_missing_token_order_existing_tabular",
        lambda: adapter.save_session(
            session_zid=zid,
            headers=["SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "WordDestination"],
            data_rows=[
                ["1", "Das Haus im Baum.", "im", "in", "in"],
                ["1", "Das Haus im Baum.", "im", "dem", "the"],
                ["1", "Das Haus im Baum.", "Baum", "Baum", "tree"],
                ["2", "Der Hund.", "Hund", "Hund", "dog"],
            ],
            save_mode=SAVE_MODE_REPLACE,
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )

    # 5. Raw-only drift on creation, replacement, and sparse raw-only edit
    new_zid = "20261221100102"
    try:
        adapter.save_session(
            session_zid=new_zid,
            slug="raw-drift-new",
            source_language="de",
            target_language="en",
            text_mode="single",
            source_raw_text="Ein Auto.",
            sentences=[{"sentence_index": 1, "sentence_source": "Das Haus."}],
            words=[{"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus"}],
            save_mode=SAVE_MODE_REPLACE,
        )
        failures.append("5a_raw_drift_create: expected INVALID_STATE, succeeded")
    except StructuredError as exc:
        if exc.error_code != ErrorCode.INVALID_STATE:
            failures.append(f"5a_raw_drift_create: wrong code {exc.error_code}")
    if _snapshot_full_session_state(db_path, new_zid)["session"] is not None:
        failures.append("5a_raw_drift_create: session created despite raw drift")

    _check_rejects_and_unchanged(
        failures, "5b_raw_drift_sparse_raw_only",
        lambda: adapter.save_session(
            session_zid=zid,
            source_raw_text="Ein Auto.",
            save_mode=SAVE_MODE_SPARSE,
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )
    _check_rejects_and_unchanged(
        failures, "5c_raw_drift_replace",
        lambda: adapter.save_session(
            session_zid=zid,
            source_raw_text="Ein Auto.\nDer Hund.",
            sentences=[dict(s1_orig), dict(s2_orig)],
            words=[dict(w_in), dict(w_dem), dict(w_baum), dict(w_hund)],
            save_mode=SAVE_MODE_REPLACE,
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )

    # 6. Sparse source replacement without replacement words for changed sentence rejects
    _check_rejects_and_unchanged(
        failures, "6_sparse_source_change_stale_words",
        lambda: adapter.save_session(
            session_zid=zid,
            sentences=[{"sentence_index": 1, "sentence_source": "Ein Auto."}],
            save_mode=SAVE_MODE_SPARSE,
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )

    # 7. Sparse nested extra_fields per-key merge and named clear preserve TextSourceURL
    zid_ef = "20261221100103"
    _seed_phase2_policy_session(adapter, zid_ef)
    ef_before = _snapshot_full_session_state(db_path, zid_ef)
    ef_in_id = [w["id"] for w in ef_before["words"] if w["sentence_index"] == 1 and w["lemma"] == "in"][0]
    try:
        adapter.save_session(
            session_zid=zid_ef,
            words=[{
                "sentence_index": 1,
                "token_order": 3,
                "lemma": "in",
                "extra_fields": {"Note": "updated"},
            }],
            save_mode=SAVE_MODE_SPARSE,
        )
        ef_after = KardenwortDB(db_path=db_path, read_only=True).get_word(ef_in_id, parse_json=True)
        if ef_after is None or ef_after["extra_fields"] != {
            "Note": "updated", "TextSourceURL": "https://ex.test/in"
        }:
            failures.append(f"7a_sparse_extra_merge: got {ef_after and ef_after['extra_fields']}")
        adapter.save_session(
            session_zid=zid_ef,
            words=[{
                "sentence_index": 1,
                "token_order": 3,
                "lemma": "in",
                "extra_fields": {"Note": None},
            }],
            save_mode=SAVE_MODE_SPARSE,
        )
        ef_cleared = KardenwortDB(db_path=db_path, read_only=True).get_word(ef_in_id, parse_json=True)
        if ef_cleared is None or ef_cleared["extra_fields"] != {"TextSourceURL": "https://ex.test/in"}:
            failures.append(f"7b_sparse_extra_named_clear: got {ef_cleared and ef_cleared['extra_fields']}")
        adapter.save_session(
            session_zid=zid_ef,
            words=[{"sentence_index": 1, "token_order": 3, "lemma": "in", "extra_fields": {}}],
            save_mode=SAVE_MODE_SPARSE,
        )
        ef_whole = KardenwortDB(db_path=db_path, read_only=True).get_word(ef_in_id, parse_json=True)
        if ef_whole is None or ef_whole["extra_fields"] is not None:
            failures.append(f"7c_sparse_extra_whole_clear: got {ef_whole and ef_whole['extra_fields']}")
    except BaseException as exc:
        failures.append(f"7_sparse_extra_fields: unexpected {type(exc).__name__}: {exc}")

    # 8. Explicit empty replacement clears both child sets and overview_selections
    zid_clr = "20261221100104"
    _seed_phase2_policy_session(adapter, zid_clr)
    clr_before = _snapshot_full_session_state(db_path, zid_clr)
    _check_rejects_and_unchanged(
        failures, "8a_empty_replace_nonempty_raw",
        lambda: adapter.save_session(
            session_zid=zid_clr,
            source_raw_text="Das Haus im Baum.\nDer Hund.",
            sentences=[],
            words=[],
            save_mode=SAVE_MODE_REPLACE,
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid_clr, clr_before,
    )
    try:
        adapter.save_session(
            session_zid=zid_clr,
            source_raw_text="",
            sentences=[],
            words=[],
            save_mode=SAVE_MODE_REPLACE,
        )
        clr_after = _snapshot_full_session_state(db_path, zid_clr)
        if clr_after["sentences"] or clr_after["words"] or clr_after["overview_selections"]:
            failures.append(
                f"8b_empty_replace_clear: leftovers s={len(clr_after['sentences'])} "
                f"w={len(clr_after['words'])} ov={len(clr_after['overview_selections'])}"
            )
        if (clr_after["session"] or {}).get("source_raw_text") != "":
            failures.append("8b_empty_replace_clear: source_raw_text not empty")
    except BaseException as exc:
        failures.append(f"8b_empty_replace_clear: unexpected {type(exc).__name__}: {exc}")

    # 9. Padded foreign owner, duplicate role alias, and conflicting row id anchor
    _check_rejects_and_unchanged(
        failures, "9a_padded_foreign_owner_header",
        lambda: adapter.save_session(
            session_zid=zid,
            headers=[" SessionZid ", "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource"],
            data_rows=[
                ["99999999999999", "3", "1", "Das Haus im Baum.", "im", "in"],
                ["99999999999999", "3", "1", "Das Haus im Baum.", "im", "dem"],
                ["99999999999999", "8", "1", "Das Haus im Baum.", "Baum", "Baum"],
                ["99999999999999", "0", "2", "Der Hund.", "Hund", "Hund"],
            ],
            save_mode=SAVE_MODE_REPLACE,
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )
    _check_rejects_and_unchanged(
        failures, "9b_duplicate_role_alias_header",
        lambda: adapter.save_session(
            session_zid=zid,
            headers=["TokenOrder", "token_order", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource"],
            data_rows=[["3", "3", "1", "Das Haus im Baum.", "im", "in"]],
            save_mode=SAVE_MODE_SPARSE,
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )
    _check_rejects_and_unchanged(
        failures, "9c_conflicting_word_id_anchor",
        lambda: adapter.save_session(
            session_zid=zid,
            words=[{
                "id": w_in["id"],
                "sentence_index": 1,
                "token_order": 8,
                "lemma": "Baum",
                "word_destination": "bad",
            }],
            save_mode=SAVE_MODE_SPARSE,
        ),
        StructuredError, ErrorCode.INVALID_STATE, db_path, zid, snap,
    )

    # 10a. Trash fencing across adapter & low-level DB writers
    zid_trash = "20261221100105"
    _seed_phase2_policy_session(adapter, zid_trash)
    assert db.soft_delete_session(zid_trash) is True
    trash_snap = _snapshot_full_session_state(db_path, zid_trash)
    t_words = trash_snap["words"]
    t_word_id = t_words[0]["id"]
    trash_checks: list[tuple[str, Any, type[BaseException], Any]] = [
        (
            "10a_save_session_sparse",
            lambda: adapter.save_session(
                session_zid=zid_trash,
                words=[{"sentence_index": 1, "token_order": 8, "lemma": "Baum", "word_destination": "revived"}],
                save_mode=SAVE_MODE_SPARSE,
            ),
            StructuredError, ErrorCode.ROW_STALE,
        ),
        (
            "10a_save_session_replace",
            lambda: adapter.save_session(
                session_zid=zid_trash,
                sentences=trash_snap["sentences"],
                words=trash_snap["words"],
                save_mode=SAVE_MODE_REPLACE,
            ),
            StructuredError, ErrorCode.ROW_STALE,
        ),
        (
            "10a_db_bundle_sparse",
            lambda: db.save_session_bundle(
                session={"zid": zid_trash},
                sentences=[],
                words=[{"sentence_index": 1, "token_order": 8, "lemma": "Baum", "word_destination": "revived"}],
                save_mode=SAVE_MODE_SPARSE,
            ),
            QuerySecurityError, "ROW_STALE",
        ),
        (
            "10a_db_bundle_replace",
            lambda: db.save_session_bundle(
                session={"zid": zid_trash, "slug": "rev", "source_language": "de", "target_language": "en"},
                sentences=trash_snap["sentences"],
                words=trash_snap["words"],
                save_mode=SAVE_MODE_REPLACE,
            ),
            QuerySecurityError, "ROW_STALE",
        ),
        (
            "10a_insert_session",
            lambda: db.insert_session({"zid": zid_trash, "slug": "rev"}),
            QuerySecurityError, "ROW_STALE",
        ),
        (
            "10a_update_session",
            lambda: db.update_session(zid_trash, {"slug": "rev"}),
            QuerySecurityError, "ROW_STALE",
        ),
        (
            "10a_insert_sentences",
            lambda: db.insert_sentences([
                {"session_zid": zid_trash, "sentence_index": 1, "sentence_source": "Revived."}
            ]),
            QuerySecurityError, "ROW_STALE",
        ),
        (
            "10a_insert_words",
            lambda: db.insert_words([
                {"session_zid": zid_trash, "sentence_index": 1, "token_order": 9, "quotation": "X", "lemma": "X"}
            ]),
            QuerySecurityError, "ROW_STALE",
        ),
        (
            "10a_db_update_word",
            lambda: db.update_word(t_word_id, {"word_destination": "revived"}),
            QuerySecurityError, "ROW_STALE",
        ),
        (
            "10a_db_batch_update_words",
            lambda: db.batch_update_words(
                zid_trash,
                [{"sentence_index": 1, "token_order": 8, "updates": {"word_destination": "revived"}}],
            ),
            QuerySecurityError, "ROW_STALE",
        ),
        (
            "10a_adapter_persist_retext",
            lambda: adapter.persist_retext(zid_trash, {1: "Rev"}, {1: "Rev"}),
            StructuredError, ErrorCode.ROW_STALE,
        ),
        (
            "10a_adapter_update_sentence",
            lambda: adapter.update_sentence_translation(zid_trash, 1, "Rev"),
            StructuredError, ErrorCode.ROW_STALE,
        ),
        (
            "10a_adapter_update_selection",
            lambda: adapter.update_word_selection(zid_trash, 1, 8, True),
            StructuredError, ErrorCode.ROW_STALE,
        ),
        (
            "10a_adapter_persist_deletion",
            lambda: adapter.persist_word_deletion(zid_trash, 1, 8, True),
            StructuredError, ErrorCode.ROW_STALE,
        ),
    ]
    for label, fn, exc_cls, exp_code in trash_checks:
        _check_rejects_and_unchanged(failures, label, fn, exc_cls, exp_code, db_path, zid_trash, trash_snap)

    if db.set_worker_status(zid_trash, "running") is not False:
        failures.append("10a_set_worker_status: expected False on trashed session")
    if db.update_worker_heartbeat(zid_trash) is not False:
        failures.append("10a_update_worker_heartbeat: expected False on trashed session")
    if _snapshot_full_session_state(db_path, zid_trash) != trash_snap:
        failures.append("10a_worker_status: mutated trashed session")

    # 10b. Reused-coordinate and partial-contraction Overview selection invalidation
    zid_ov = "20261221100106"
    _seed_phase2_policy_session(adapter, zid_ov)
    ov_snap = _snapshot_full_session_state(db_path, zid_ov)
    ov_s1, ov_s2 = ov_snap["sentences"]
    ov_in = [w for w in ov_snap["words"] if w["sentence_index"] == 1 and w["lemma"] == "in"][0]
    ov_baum = [w for w in ov_snap["words"] if w["sentence_index"] == 1 and w["lemma"] == "Baum"][0]
    ov_hund = [w for w in ov_snap["words"] if w["sentence_index"] == 2 and w["lemma"] == "Hund"][0]
    adapter.save_session(
        session_zid=zid_ov,
        sentences=[dict(ov_s1), dict(ov_s2)],
        words=[
            dict(ov_in),
            {
                "session_zid": zid_ov, "sentence_index": 1, "token_order": 3,
                "quotation": "im", "lemma": "der", "word_destination": "the-new",
            },
            dict(ov_baum),
            dict(ov_hund),
        ],
        save_mode=SAVE_MODE_REPLACE,
    )
    ov_after = _snapshot_full_session_state(db_path, zid_ov)
    kept_ov = {(r["sentence_index"], r["token_order"]) for r in ov_after["overview_selections"] if r["selected"] == 1}
    if kept_ov != {(2, 0)}:
        failures.append(f"10b_partial_contraction_overview: expected {{(2, 0)}}, got {kept_ov}")

    assert not failures, "Pre-fix/policy failures:\n- " + "\n- ".join(failures)


def test_step716_phase2_late_sql_rollback_concurrency_and_arbiter_fences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Step 7.16 Task 2.6: Late SQL rollback, concurrent delete races, arbiter refusal, and positive controls."""
    import threading
    from kardenwort_bundle_contracts import SAVE_MODE_REPLACE, SAVE_MODE_SPARSE
    from kardenwort_controller import SessionArbiter
    from kardenwort_db import QuerySecurityError
    from kardenwort_save_receipts import SaveReceipt

    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db_path = Path(resolved_paths["sqlite_db_path"])
    db = adapter.db

    zid_main = "20261221102001"
    zid_sib = "20261221102002"
    _seed_phase2_policy_session(adapter, zid_main)
    _seed_phase2_policy_session(adapter, zid_sib)
    snap_main = _snapshot_full_session_state(db_path, zid_main)
    snap_sib = _snapshot_full_session_state(db_path, zid_sib)
    s1, s2 = snap_main["sentences"]
    w_in, w_dem, w_baum, w_hund = snap_main["words"]

    # 1. Late SQL failure during words INSERT rolls back completely and leaves sibling untouched
    with db.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER fail_p2_late_word BEFORE INSERT ON words "
            "WHEN NEW.quotation = 'TRIGGER_FAIL_P2' "
            "BEGIN SELECT RAISE(ABORT, 'late word failure'); END;"
        )
    try:
        with pytest.raises(sqlite3.IntegrityError):
            adapter.save_session(
                session_zid=zid_main,
                sentences=[
                    {**s1, "sentence_source": "Ein Auto."},
                    dict(s2),
                ],
                words=[
                    {
                        "session_zid": zid_main, "sentence_index": 1, "token_order": 0,
                        "quotation": "Auto", "lemma": "Auto", "word_destination": "car",
                    },
                    {
                        "session_zid": zid_main, "sentence_index": 1, "token_order": 1,
                        "quotation": "TRIGGER_FAIL_P2", "lemma": "fail",
                    },
                    dict(w_hund),
                ],
                save_mode=SAVE_MODE_REPLACE,
            )
    finally:
        with db.get_connection() as conn:
            conn.execute("DROP TRIGGER IF EXISTS fail_p2_late_word;")
    assert _snapshot_full_session_state(db_path, zid_main) == snap_main
    assert _snapshot_full_session_state(db_path, zid_sib) == snap_sib

    # 2. Late SQL failure during overview_selections DELETE rolls back sentences and words too
    with db.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER fail_p2_late_ov BEFORE DELETE ON overview_selections "
            "WHEN OLD.session_zid = '20261221102001' AND OLD.sentence_index = 1 AND OLD.token_order = 3 "
            "BEGIN SELECT RAISE(ABORT, 'late overview delete failure'); END;"
        )
    try:
        with pytest.raises(sqlite3.IntegrityError):
            adapter.save_session(
                session_zid=zid_main,
                sentences=[{**s1, "sentence_source": "Ein Auto."}, dict(s2)],
                words=[
                    {
                        "session_zid": zid_main, "sentence_index": 1, "token_order": 0,
                        "quotation": "Auto", "lemma": "Auto", "word_destination": "car",
                    },
                    dict(w_hund),
                ],
                save_mode=SAVE_MODE_REPLACE,
            )
    finally:
        with db.get_connection() as conn:
            conn.execute("DROP TRIGGER IF EXISTS fail_p2_late_ov;")
    assert _snapshot_full_session_state(db_path, zid_main) == snap_main
    assert _snapshot_full_session_state(db_path, zid_sib) == snap_sib

    # 3. Concurrent soft_delete_session vs delayed save/batch/worker never revives Trash
    race_ops = (
        ("sparse", lambda a, z, s, w: a.save_session(
            session_zid=z,
            words=[{"sentence_index": 1, "token_order": 8, "lemma": "Baum", "word_destination": "race"}],
            save_mode=SAVE_MODE_SPARSE,
        )),
        ("replace", lambda a, z, s, w: a.save_session(
            session_zid=z, sentences=s, words=w, save_mode=SAVE_MODE_REPLACE,
        )),
        ("bundle", lambda a, z, s, w: a.db.save_session_bundle(
            session={"zid": z, "slug": f"p2-{z}", "source_language": "de", "target_language": "en"},
            sentences=s, words=w, save_mode=SAVE_MODE_REPLACE,
        )),
        ("batch", lambda a, z, s, w: a.batch_update_words(
            z, [{"sentence_index": 1, "token_order": 8, "updates": {"word_destination": "race"}}],
        )),
        ("worker_status", lambda a, z, s, w: a.db.set_worker_status(z, "running")),
        ("worker_hb", lambda a, z, s, w: a.db.update_worker_heartbeat(z)),
    )
    for idx, (op_name, op_fn) in enumerate(race_ops):
        rzid = f"202612211021{idx:02d}"
        _seed_phase2_policy_session(adapter, rzid)
        r_snap = _snapshot_full_session_state(db_path, rzid)
        barrier = threading.Barrier(2)
        unexpected: list[BaseException] = []

        def _deleter() -> None:
            local_db = KardenwortDB(db_path=db_path)
            try:
                barrier.wait(timeout=5.0)
                assert local_db.soft_delete_session(rzid) is True
            except BaseException as exc:
                unexpected.append(exc)

        def _writer() -> None:
            local_adapter = SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_path)
            try:
                barrier.wait(timeout=5.0)
                op_fn(local_adapter, rzid, r_snap["sentences"], r_snap["words"])
            except (StructuredError, QuerySecurityError) as exc:
                if getattr(exc, "error_code", None) not in (ErrorCode.ROW_STALE, "ROW_STALE"):
                    unexpected.append(exc)
            except BaseException as exc:
                unexpected.append(exc)

        t_del = threading.Thread(target=_deleter)
        t_wrt = threading.Thread(target=_writer)
        t_del.start()
        t_wrt.start()
        t_del.join(timeout=10.0)
        t_wrt.join(timeout=10.0)
        assert not t_del.is_alive() and not t_wrt.is_alive(), op_name
        assert unexpected == [], (op_name, unexpected)
        end_snap = _snapshot_full_session_state(db_path, rzid)
        assert end_snap["session"] is not None and end_snap["session"]["deleted_at"] is not None, op_name

    # 4. SessionArbiter.save_session refusal leaves cache, SSE events, and save_receipts untouched
    rng = random.Random(20261221)
    epoch_now = int(time.time())
    arbiter = SessionArbiter(cfg, resolved_paths)
    arbiter.storage_adapter = adapter
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(arbiter, "emit_event", lambda _zid, payload: emitted.append(payload))
    try:
        restored_main = adapter.restore_session(zid_main)
        orig_fp = desk.canonical_sqlite_fingerprint(restored_main)
        m_headers, m_rows = desk.reword.restored_manifest_rows(restored_main)
        arbiter.sessions[zid_main] = {
            "fingerprint": orig_fp,
            "headers": list(m_headers),
            "data_rows": [list(r) for r in m_rows],
            "language": "de",
        }
        bad_delta = [{
            "row_id": 8, "sentence_idx": 1, "token_order": 8,
            "column": "_delete", "value": True,
        }]
        bad_rcpt = SaveReceipt.from_snapshot(_next_receipt_id(rng, epoch_now), zid_main, bad_delta, "wrong-fp", "de")
        with pytest.raises(StructuredError) as stale_exc:
            arbiter.save_session(zid_main, bad_delta, fingerprint="wrong-fp", language="de", receipt=bad_rcpt)
        assert stale_exc.value.error_code == ErrorCode.ROW_STALE
        assert arbiter.sessions[zid_main]["fingerprint"] == orig_fp
        assert emitted == []
        assert _snapshot_full_session_state(db_path, zid_main) == snap_main

        # Late SQL trigger failure on words DELETE also prevents cache/SSE/receipt commit
        with db.get_connection() as conn:
            conn.execute(
                "CREATE TRIGGER fail_p2_arb_del BEFORE DELETE ON words "
                "WHEN OLD.session_zid = '20261221102001' AND OLD.token_order = 8 "
                "BEGIN SELECT RAISE(ABORT, 'arbiter late delete failure'); END;"
            )
        try:
            trig_delta = [{
                "row_id": 8, "sentence_idx": 1, "token_order": 8,
                "column": "_delete", "value": True,
            }]
            trig_rcpt = SaveReceipt.from_snapshot(_next_receipt_id(rng, epoch_now), zid_main, trig_delta, orig_fp, "de")
            with pytest.raises(sqlite3.IntegrityError):
                arbiter.save_session(zid_main, trig_delta, fingerprint=orig_fp, language="de", receipt=trig_rcpt)
        finally:
            with db.get_connection() as conn:
                conn.execute("DROP TRIGGER IF EXISTS fail_p2_arb_del;")
        assert arbiter.sessions[zid_main]["fingerprint"] == orig_fp
        assert emitted == []
        assert _snapshot_full_session_state(db_path, zid_main) == snap_main
    finally:
        arbiter.enrichment_queue.shutdown()

    # 5. Positive controls: raw formatting preservation, blank zero-word sentence, explicit restore, Undo & cold reload
    zid_pos = "20261221102301"
    raw_fmt = "  Das Haus im Baum.  \n\nDer Hund."
    adapter.save_session(
        session_zid=zid_pos,
        slug="pos-fmt",
        source_language="de",
        target_language="en",
        text_mode="multi",
        source_raw_text=raw_fmt,
        sentences=[
            {"sentence_index": 1, "sentence_source": "  Das Haus im Baum.  ", "sentence_destination": "S1"},
            {"sentence_index": 2, "sentence_source": "Der Hund.", "sentence_destination": "S2"},
        ],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "house"},
            {"sentence_index": 2, "token_order": 0, "quotation": "Hund", "lemma": "Hund", "word_destination": "dog"},
        ],
        save_mode=SAVE_MODE_REPLACE,
    )
    adapter.update_word_selection(zid_pos, 1, 0, True, overview=True)
    adapter.update_word_selection(zid_pos, 2, 0, True, overview=True)
    adapter.save_session(
        session_zid=zid_pos,
        words=[{"sentence_index": 1, "token_order": 0, "lemma": "Haus", "word_destination": "home"}],
        save_mode=SAVE_MODE_SPARSE,
    )
    assert KardenwortDB(db_path=db_path, read_only=True).get_session(zid_pos)["source_raw_text"] == raw_fmt

    # Reused coordinate (1, 0) Haus -> Auto removes (1, 0) Overview slot while preserving (2, 0) across cold reload
    adapter.save_session(
        session_zid=zid_pos,
        sentences=[
            {"sentence_index": 1, "sentence_source": "  Das Haus im Baum.  ", "sentence_destination": "S1"},
            {"sentence_index": 2, "sentence_source": "Der Hund.", "sentence_destination": "S2"},
        ],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Auto", "lemma": "Auto", "word_destination": "car"},
            {"sentence_index": 2, "token_order": 0, "quotation": "Hund", "lemma": "Hund", "word_destination": "dog"},
        ],
        save_mode=SAVE_MODE_REPLACE,
    )
    fresh = SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_path)
    assert fresh.get_overview_selection_coords(zid_pos) == {(2, 0)}

    # Delete and Undo via core_edit_save with SaveReceipt on surviving word (2, 0)
    del_req_id = _next_receipt_id(rng, epoch_now)
    del_delta = [{"row_id": 0, "sentence_idx": 2, "token_order": 0, "column": "_delete", "value": True}]
    del_rcpt = SaveReceipt.from_snapshot(del_req_id, zid_pos, del_delta, None, "de")
    desk.core_edit_save(zid_pos, del_delta, cfg, resolved_paths, language="de", receipt=del_rcpt)
    assert len(fresh.db.get_words_by_session(zid_pos)) == 1
    undo_delta = [{
        "row_id": 0, "sentence_idx": 2, "token_order": 0,
        "column": "_delete", "value": False, "restore_receipt": del_req_id,
    }]
    undo_rcpt = SaveReceipt.from_snapshot(_next_receipt_id(rng, epoch_now), zid_pos, undo_delta, None, "de")
    desk.core_edit_save(zid_pos, undo_delta, cfg, resolved_paths, language="de", receipt=undo_rcpt)
    assert len(fresh.db.get_words_by_session(zid_pos)) == 2
    assert fresh.get_overview_selection_coords(zid_pos) == {(2, 0)}

    # Explicit blank zero-word sentence distinct from empty clear
    zid_blank = "20261221102302"
    adapter.save_session(
        session_zid=zid_blank,
        slug="blank-zero",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text="",
        sentences=[{"sentence_index": 1, "sentence_source": ""}],
        words=[],
        save_mode=SAVE_MODE_REPLACE,
    )
    blank_ro = KardenwortDB(db_path=db_path, read_only=True).get_session_bundle(zid_blank)
    assert blank_ro is not None and len(blank_ro["sentences"]) == 1 and blank_ro["words"] == []
    assert blank_ro["sentences"][0]["sentence_source"] == ""

    # Explicit restore revives trashed session and makes writes succeed again
    assert db.soft_delete_session(zid_blank) is True
    assert db.restore_session(zid_blank) is True
    adapter.save_session(
        session_zid=zid_blank,
        sentences=[{"sentence_index": 1, "sentence_source": "", "sentence_destination": "Restored."}],
        save_mode=SAVE_MODE_SPARSE,
    )
    assert db.get_sentences_by_session(zid_blank)[0]["sentence_destination"] == "Restored."


def test_option_a_sqlite_audit_fixes_persistence_deletion_and_unicode_search(tmp_path: Path):
    """Option A SQLite fixes: C2 tabular sparse, C-H1 delete/undo overview prune, C-H5/H8, C-M7, A-H4 Unicode/LIKE."""
    from kardenwort_bundle_contracts import SAVE_MODE_REPLACE, SAVE_MODE_SPARSE
    from kardenwort_save_receipts import SaveReceipt

    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    db = adapter.db
    zid = "20261222120001"
    adapter.save_session(
        session_zid=zid,
        slug="ubung-100%_test",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Im Haus Übung 100%.",
        sentences=[{"sentence_index": 1, "sentence_source": "Im Haus Übung 100%.", "sentence_destination": "Orig."}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "im", "lemma": "in", "word_destination": "v"},
            {"sentence_index": 1, "token_order": 0, "quotation": "im", "lemma": "dem", "word_destination": "art"},
            {"sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus", "word_destination": "dom"},
        ],
        save_mode=SAVE_MODE_REPLACE,
    )
    contraction_rows = [w for w in db.get_words_by_session(zid) if w["token_order"] == 0]
    wid0, wid1 = contraction_rows[0]["id"], contraction_rows[1]["id"]

    # 1. C2: Tabular sparse save by word_id (omitting Quotation/WordSource) preserves quotation/lemma cleanly
    adapter.save_session(
        session_zid=zid,
        headers=["WordId", "TokenOrder", "SentenceSourceIndex", "WordDestination"],
        data_rows=[
            [str(wid0), "0", "1", "v-updated"],
            [str(wid1), "0", "1", "art-updated"],
        ],
        save_mode=SAVE_MODE_SPARSE,
    )
    after_sparse = {w["id"]: w for w in db.get_words_by_session(zid)}
    assert after_sparse[wid0]["quotation"] == "im" and after_sparse[wid0]["lemma"] == "in"
    assert after_sparse[wid0]["word_destination"] == "v-updated"
    assert after_sparse[wid1]["quotation"] == "im" and after_sparse[wid1]["lemma"] == "dem"
    assert after_sparse[wid1]["word_destination"] == "art-updated"

    with pytest.raises(StructuredError) as bad_sel_exc:
        adapter.save_session(
            session_zid=zid,
            headers=["TokenOrder", "SentenceSourceIndex", "WordSource", "DeskSelected"],
            data_rows=[["1", "1", "Haus", "invalid-flag"]],
            save_mode=SAVE_MODE_SPARSE,
        )
    assert bad_sel_exc.value.error_code == ErrorCode.INVALID_STATE

    with pytest.raises(StructuredError) as bad_box_exc:
        adapter.save_session(
            session_zid=zid,
            headers=["TokenOrder", "SentenceSourceIndex", "WordSource", "LeitnerBox"],
            data_rows=[["1", "1", "Haus", "not-a-box"]],
            save_mode=SAVE_MODE_SPARSE,
        )
    assert bad_box_exc.value.error_code == ErrorCode.INVALID_STATE

    # 2. C-M7: update_word rejects blank, padded, recursive extra_fields, and forbidden keys
    for bad_key in ("", "   ", " Note ", "extra_fields", "ExtraFields", "occurrence_data"):
        with pytest.raises(StructuredError) as bad_k_exc:
            adapter.update_word(zid, 1, 1, bad_key, "val")
        assert bad_k_exc.value.error_code == ErrorCode.INVALID_PAYLOAD, bad_key

    # 3. C-H1: Deleting last word prunes orphaned overview_selections; Undo restores both word & overview slot
    assert adapter.update_word_selection(zid, 1, 1, True, overview=True) is True
    assert adapter.get_overview_selection_coords(zid) == {(1, 1)}
    rng = random.Random(20261222)
    epoch_now = int(time.time())
    del_req_id = _next_receipt_id(rng, epoch_now)
    del_delta = [{"row_id": 1, "sentence_idx": 1, "token_order": 1, "column": "_delete", "value": True}]
    desk.core_edit_save(
        zid, del_delta, cfg, resolved_paths, language="de",
        receipt=SaveReceipt.from_snapshot(del_req_id, zid, del_delta, None, "de"),
    )
    assert adapter.get_overview_selection_coords(zid) == set()
    undo_delta = [{
        "row_id": 1, "sentence_idx": 1, "token_order": 1,
        "column": "_delete", "value": False, "restore_receipt": del_req_id,
    }]
    desk.core_edit_save(
        zid, undo_delta, cfg, resolved_paths, language="de",
        receipt=SaveReceipt.from_snapshot(_next_receipt_id(rng, epoch_now), zid, undo_delta, None, "de"),
    )
    assert adapter.get_overview_selection_coords(zid) == {(1, 1)}

    # 4. C-H8: persist_retext on caller-owned autocommit connection opens BEGIN IMMEDIATE transaction
    raw_conn = sqlite3.connect(str(resolved_paths["sqlite_db_path"]), isolation_level=None)
    raw_conn.row_factory = sqlite3.Row
    try:
        assert not raw_conn.in_transaction
        adapter.persist_retext(
            zid, {1: "Updated main."}, {1: "Updated pad."}, provenance="live:google", connection=raw_conn
        )
        assert raw_conn.in_transaction
        raw_conn.commit()
    finally:
        raw_conn.close()
    assert db.get_sentences_by_session(zid)[0]["sentence_destination"] == "Updated main."

    # 5. A-H4: Unicode casefold search + literal '%'/'_' matching (no wildcard widening)
    zid_other = "20261222120002"
    adapter.save_session(
        session_zid=zid_other,
        slug="plain-session",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Der Baum.",
        sentences=[{"sentence_index": 1, "sentence_source": "Der Baum.", "sentence_destination": "Derevo."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Baum", "lemma": "Baum"}],
        save_mode=SAVE_MODE_REPLACE,
    )
    uni_hits, _ = db.search_sessions(query="übung")
    assert [s["zid"] for s in uni_hits] == [zid]
    pct_hits, _ = db.search_sessions(query="%")
    assert [s["zid"] for s in pct_hits] == [zid]
    under_hits, _ = db.search_sessions(query="_test")
    assert [s["zid"] for s in under_hits] == [zid]


def test_step717_phase1_sparse_clears_strict_study_contractions_and_tabular_quotation(tmp_path: Path):
    """Step 7.17 Phase 1: real-SQLite checks for Tasks 1.1 and 1.2 across KardenwortDB and SqliteStorageAdapter."""
    from kardenwort_bundle_contracts import SAVE_MODE_REPLACE, SAVE_MODE_SPARSE
    from kardenwort_db import QuerySecurityError

    _, _, adapter = _make_sqlite_env(tmp_path)
    db = adapter.db
    zid = "20261223092001"
    adapter.save_session(
        session_zid=zid,
        slug="step717-p1",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Im Haus ging.",
        sentences=[{"sentence_index": 1, "sentence_source": "Im Haus ging.", "sentence_destination": "Orig."}],
        words=[
            {
                "sentence_index": 1, "token_order": 0, "quotation": "im", "lemma": "in",
                "word_destination": "v", "selected": 1, "leitner_box": 4,
            },
            {
                "sentence_index": 1, "token_order": 0, "quotation": "im", "lemma": "dem",
                "word_destination": "art", "selected": 0, "leitner_box": 2,
            },
            {
                "sentence_index": 1, "token_order": 1, "quotation": "ging", "inflected_form": "ging",
                "lemma": "gehen", "word_destination": "idti", "selected": 1, "leitner_box": 3,
            },
        ],
        save_mode=SAVE_MODE_REPLACE,
    )
    by_lemma = {w["lemma"]: w for w in db.get_words_by_session(zid)}
    wid_in = by_lemma["in"]["id"]
    wid_dem = by_lemma["dem"]["id"]
    wid_gehen = by_lemma["gehen"]["id"]

    # 1. Task 1.1a: sparse changed-sentence uniqueness & shared-quotation fail fast before SQL
    with pytest.raises(QuerySecurityError) as dup_exc:
        db.save_session_bundle(
            session={"zid": zid, "source_raw_text": "Am Haus ging."},
            sentences=[{"sentence_index": 1, "sentence_source": "Am Haus ging."}],
            words=[
                {"id": wid_in, "sentence_index": 1, "token_order": 0, "quotation": "am", "lemma": "in"},
                {"sentence_index": 1, "token_order": 0, "quotation": "am", "lemma": "in"},
            ],
            save_mode=SAVE_MODE_SPARSE,
        )
    assert dup_exc.value.error_code == "INVALID_STATE"

    with pytest.raises(QuerySecurityError) as quot_exc:
        db.save_session_bundle(
            session={"zid": zid, "source_raw_text": "Am Haus ging."},
            sentences=[{"sentence_index": 1, "sentence_source": "Am Haus ging."}],
            words=[
                {"sentence_index": 1, "token_order": 0, "quotation": "q1", "lemma": "an"},
                {"sentence_index": 1, "token_order": 0, "quotation": "q2", "lemma": "dem"},
            ],
            save_mode=SAVE_MODE_SPARSE,
        )
    assert quot_exc.value.error_code == "INVALID_STATE"
    assert db.get_sentences_by_session(zid)[0]["sentence_source"] == "Im Haus ging."

    # 2. Task 1.1b: malformed non-null selected/leitner_box fail fast in sparse, replace, and tuple helpers
    for bad_patch in ({"selected": "maybe"}, {"leitner_box": "bad"}, {"leitner_box": -5}):
        with pytest.raises(QuerySecurityError) as sp_exc:
            db.save_session_bundle(
                session={"zid": zid},
                words=[{"id": wid_in, "sentence_index": 1, "token_order": 0, **bad_patch}],
                save_mode=SAVE_MODE_SPARSE,
            )
        assert sp_exc.value.error_code == "INVALID_STATE", bad_patch

        with pytest.raises(QuerySecurityError) as rep_exc:
            db.save_session_bundle(
                session={"zid": zid, "source_raw_text": "Im Haus ging."},
                sentences=[{"sentence_index": 1, "sentence_source": "Im Haus ging."}],
                words=[{
                    "sentence_index": 1, "token_order": 0, "quotation": "im", "lemma": "in", **bad_patch,
                }],
                save_mode=SAVE_MODE_REPLACE,
            )
        assert rep_exc.value.error_code == "INVALID_STATE", bad_patch

    with pytest.raises(QuerySecurityError):
        db._word_insert_tuple(zid, 1, 0, {"quotation": "im", "lemma": "in", "selected": "maybe"})
    with pytest.raises(QuerySecurityError):
        db._word_update_tuple(
            zid,
            {"id": wid_in, "sentence_index": 1, "token_order": 0, "quotation": "im", "lemma": "in", "leitner_box": -5},
        )
    after_study_err = {w["id"]: w for w in db.get_words_by_session(zid)}
    assert after_study_err[wid_in]["selected"] == 1 and after_study_err[wid_in]["leitner_box"] == 4

    # 3. Task 1.2a & 1.2b: direct-word contraction id anchor succeeds in adapter; blank-lemma after avail shrink fails
    adapter.save_session(
        session_zid=zid,
        words=[{"id": wid_dem, "sentence_index": 1, "token_order": 0, "word_destination": "art-direct"}],
        save_mode=SAVE_MODE_SPARSE,
    )
    after_direct = {w["id"]: w for w in db.get_words_by_session(zid)}
    assert after_direct[wid_dem]["word_destination"] == "art-direct"
    assert after_direct[wid_in]["word_destination"] == "v"

    with pytest.raises(StructuredError) as shrink_exc:
        adapter.save_session(
            session_zid=zid,
            words=[
                {"word_id": wid_in, "sentence_index": 1, "token_order": 0, "word_destination": "v-new"},
                {"sentence_index": 1, "token_order": 0, "word_destination": "hijack"},
            ],
            save_mode=SAVE_MODE_SPARSE,
        )
    assert shrink_exc.value.error_code == ErrorCode.INVALID_STATE
    after_shrink = {w["id"]: w for w in db.get_words_by_session(zid)}
    assert after_shrink[wid_in]["word_destination"] == "v"
    assert after_shrink[wid_dem]["word_destination"] == "art-direct"

    # 4. Task 1.2c: tabular replace without Quotation column prefers incoming inflected over stale quotation
    adapter.save_session(
        session_zid=zid,
        source_raw_text="Im Haus gehe.",
        headers=[
            "TokenOrder", "SentenceSourceIndex", "SentenceSource",
            "WordSource", "WordSourceInflectedForm", "WordDestination",
        ],
        data_rows=[
            ["0", "1", "Im Haus gehe.", "in", "im", "v"],
            ["0", "1", "Im Haus gehe.", "dem", "im", "art-direct"],
            ["1", "1", "Im Haus gehe.", "gehen", "gehe", "idti"],
        ],
        save_mode=SAVE_MODE_REPLACE,
    )
    gehen_after = next(w for w in db.get_words_by_session(zid) if w["lemma"] == "gehen")
    assert gehen_after["inflected_form"] == "gehe"
    assert gehen_after["quotation"] == "gehe"
    assert wid_gehen is not None

    # 5. Task 1.2d: suffix-repeated multi-sentence source_raw_text persists cleanly
    zid_multi = "20261223092002"
    adapter.save_session(
        session_zid=zid_multi,
        slug="suffix-repeat",
        source_language="en",
        target_language="ru",
        text_mode="multi",
        source_raw_text="He said hello.\nHello.",
        sentences=[
            {"sentence_index": 1, "sentence_source": "He said hello", "sentence_destination": "On skazal privet."},
            {"sentence_index": 2, "sentence_source": "Hello", "sentence_destination": "Privet."},
        ],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "hello", "lemma": "hello"},
            {"sentence_index": 2, "token_order": 0, "quotation": "Hello", "lemma": "hello"},
        ],
        save_mode=SAVE_MODE_REPLACE,
    )
    multi_bundle = db.get_session_bundle(zid_multi)
    assert multi_bundle is not None and multi_bundle["session"]["source_raw_text"] == "He said hello.\nHello."


def test_step719_g1_content_sensitive_protected_inventory_controls(tmp_path: Path):
    """Step 7.19 Tasks 2.1-2.2 (G1): content-sensitive bounded inventories, rotations, aliases, ACLs, unstable reads."""
    import _winapi
    import json
    import os
    import subprocess

    from tests import live_asset_firewall as fw

    fake_repo = tmp_path / "g1_fake_repo"
    (fake_repo / "data" / "backup").mkdir(parents=True)
    (fake_repo / "results" / "sub").mkdir(parents=True)
    (fake_repo / "favorites").mkdir(parents=True)
    donor_file = fake_repo / "donor_dict.txt"
    donor_file.write_text("alpha", encoding="utf-8")

    (fake_repo / "config.ini").write_text(
        "[storage]\n"
        "sqlite_db_path = data/owned.db\n"
        "[settings]\n"
        "anki_mapping_file = anki-mapping.ini\n"
        "favorites_output_dir = ./favorites\n"
        "oxford_3000_5000_path = donor_dict.txt\n"
        "[project_structure]\n"
        "generated_results_dir = ./results\n",
        encoding="utf-8",
    )
    (fake_repo / "anki-mapping.ini").write_text("[fields]\nWordSource\n", encoding="utf-8")
    (fake_repo / "debug.log").write_text("alpha\n", encoding="utf-8")
    (fake_repo / "results" / "db.log").write_text("alpha", encoding="utf-8")
    (fake_repo / "results" / "sub" / "existing.txt").write_text("alpha", encoding="utf-8")
    (fake_repo / "favorites" / "existing.txt").write_text("alpha", encoding="utf-8")
    (fake_repo / "data" / "backup" / "20261223000001-kardenwort.db").write_text("alpha", encoding="utf-8")

    owned_db = fake_repo / "data" / "owned.db"
    conn = sqlite3.connect(str(owned_db))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY);")
    conn.commit()
    conn.close()

    # Keep secret value strictly outside test inventory access
    fake_secrets = tmp_path / "private_secrets.ini"
    fake_secrets.write_text("[api]\nsecret = SUPER_SECRET_G1_SENTINEL\n", encoding="utf-8")

    base = fw.snapshot_protected_assets(fake_repo)
    assert "secrets" not in " ".join(base.keys())
    assert "SUPER_SECRET_G1_SENTINEL" not in json.dumps(base)
    assert fw.diff_protected_assets(base, fw.snapshot_protected_assets(fake_repo)) == []
    # Ordinary optional absence (db_wal, db_shm absent in both snapshots) compares clean
    assert base["db_wal"]["status"] == "missing"
    assert base["db_shm"]["status"] == "missing"

    # 1. Debug-log positive control preserved
    (fake_repo / "debug.log").write_text("bravo\n", encoding="utf-8")
    dbg_deltas = fw.diff_protected_assets(base, fw.snapshot_protected_assets(fake_repo))
    assert any(d["key"] == "debug.log" and d["class"] == "log" for d in dbg_deltas), dbg_deltas
    (fake_repo / "debug.log").write_text("alpha\n", encoding="utf-8")

    # 2. Same-size edits ("alpha" -> "bravo") detected across db.log, nested results, favorites, backup, donor
    same_size_targets = [
        ("db_log", fake_repo / "results" / "db.log", {"db_log", "results_dir"}),
        ("nested_results", fake_repo / "results" / "sub" / "existing.txt", {"results_dir"}),
        ("favorites", fake_repo / "favorites" / "existing.txt", {"favorites_dir"}),
        ("backup", fake_repo / "data" / "backup" / "20261223000001-kardenwort.db", {"db_backups"}),
        ("donor", donor_file, {"donor_assets"}),
    ]
    for label, target, expected_keys in same_size_targets:
        target.write_text("bravo", encoding="utf-8")
        deltas = fw.diff_protected_assets(base, fw.snapshot_protected_assets(fake_repo))
        found_keys = {d["key"] for d in deltas}
        assert found_keys & expected_keys, (label, deltas)
        target.write_text("alpha", encoding="utf-8")

    # 3. db.log append and rotation detected
    (fake_repo / "results" / "db.log").write_text("alpha\nappended\n", encoding="utf-8")
    app_deltas = fw.diff_protected_assets(base, fw.snapshot_protected_assets(fake_repo))
    assert any(d["key"] in ("db_log", "results_dir") for d in app_deltas), app_deltas
    (fake_repo / "results" / "db.log").write_text("alpha", encoding="utf-8")
    rot_file = fake_repo / "results" / "db.log.1"
    rot_file.write_text("rotated", encoding="utf-8")
    rot_deltas = fw.diff_protected_assets(base, fw.snapshot_protected_assets(fake_repo))
    assert any(d["key"] in ("db_log", "results_dir") for d in rot_deltas), rot_deltas
    rot_file.unlink()

    # 4. Additions, removals, and empty directory creation/removal detected
    empty_dir = fake_repo / "results" / "sub" / "empty_leaf"
    empty_dir.mkdir()
    empty_deltas = fw.diff_protected_assets(base, fw.snapshot_protected_assets(fake_repo))
    assert any(d["key"] == "results_dir" for d in empty_deltas), empty_deltas
    empty_dir.rmdir()

    added_fav = fake_repo / "favorites" / "added.tsv"
    added_fav.write_text("row\n", encoding="utf-8")
    add_deltas = fw.diff_protected_assets(base, fw.snapshot_protected_assets(fake_repo))
    assert any(d["key"] == "favorites_dir" for d in add_deltas), add_deltas
    added_fav.unlink()

    # 5. Empty inventories and missing required classes NEVER compare clean
    assert fw.diff_protected_assets({}, {}) != []
    assert fw.diff_protected_assets(base, {}) != []
    missing_db_snap = {k: v for k, v in base.items() if k != "db_main"}
    assert fw.diff_protected_assets(missing_db_snap, missing_db_snap) != []

    # 6. Aliased / reparse-point path recorded without traversing unrelated external target, redirect detected
    ext_a = tmp_path / "external_a"
    ext_b = tmp_path / "external_b"
    ext_a.mkdir()
    ext_b.mkdir()
    (ext_a / "outside_secret.txt").write_text("DO_NOT_TRAVERSE_A", encoding="utf-8")
    (ext_b / "outside_secret.txt").write_text("DO_NOT_TRAVERSE_A", encoding="utf-8")
    alias_dir = fake_repo / "results" / "alias_link"
    _winapi.CreateJunction(str(ext_a), str(alias_dir))
    try:
        snap_alias_a = fw.snapshot_protected_assets(fake_repo)
        res_a = snap_alias_a["results_dir"]
        assert "alias_link/outside_secret.txt" not in (res_a.get("entries") or {})
        assert res_a["entries"]["alias_link"]["type"] == "reparse_point"
        assert fw.diff_protected_assets(base, snap_alias_a) != []
        os.rmdir(str(alias_dir))
        _winapi.CreateJunction(str(ext_b), str(alias_dir))
        snap_alias_b = fw.snapshot_protected_assets(fake_repo)
        assert fw.diff_protected_assets(snap_alias_a, snap_alias_b) != []
    finally:
        if alias_dir.exists() or os.path.islink(str(alias_dir)):
            os.rmdir(str(alias_dir))

    # 7. Inaccessible descendant exposes incomplete scan explicitly and produces delta
    locked_dir = fake_repo / "results" / "locked_desc"
    locked_dir.mkdir()
    user = os.environ.get("USERNAME", "")
    ic = subprocess.run(["icacls", str(locked_dir), "/deny", f"{user}:(RD)"], capture_output=True, text=True)
    assert ic.returncode == 0, ic.stderr
    try:
        snap_locked = fw.snapshot_protected_assets(fake_repo)
        assert snap_locked["results_dir"]["status"] == "incomplete"
        assert snap_locked["results_dir"]["unreadable_count"] >= 1
        locked_deltas = fw.diff_protected_assets(snap_locked, snap_locked)
        assert any(d["key"] == "results_dir" for d in locked_deltas), locked_deltas
    finally:
        ic_rm = subprocess.run(["icacls", str(locked_dir), "/remove:d", user], capture_output=True, text=True)
        assert ic_rm.returncode == 0, ic_rm.stderr
        if locked_dir.exists():
            locked_dir.rmdir()

    # 8. Unstable read during bounded streaming hash is flagged as unstable and produces delta
    unstable_file = fake_repo / "favorites" / "unstable.txt"
    unstable_file.write_text("0123456789", encoding="utf-8")
    mutated_once = {"done": False}

    def _mutate_mid_read() -> None:
        if not mutated_once["done"]:
            mutated_once["done"] = True
            unstable_file.write_text("9876543210-changed-mid-read", encoding="utf-8")

    unstable_rec = fw._hash_non_secret_file(unstable_file, "live_file", _on_first_chunk=_mutate_mid_read)
    assert unstable_rec["status"] == "unstable", unstable_rec
    unstable_deltas = fw.diff_protected_assets(
        {**base, "debug.log": unstable_rec},
        {**base, "debug.log": unstable_rec},
    )
    assert any(d["key"] == "debug.log" for d in unstable_deltas), unstable_deltas
    unstable_file.unlink()

    # 9. Bounded redacted diagnostics omit raw host root path, raw user filenames/slugs, and cap sample count
    private_slug_file = fake_repo / "results" / "20261224010101-my-private-diary-slug.de.tsv"
    private_slug_file.write_text("WordSource\nHaus\n", encoding="utf-8")
    for idx in range(35):
        (fake_repo / "favorites" / f"extra_{idx:02d}.txt").write_text(f"v{idx}", encoding="utf-8")
    many_deltas = fw.diff_protected_assets(base, fw.snapshot_protected_assets(fake_repo))
    formatted = fw.format_protected_asset_deltas(many_deltas)
    assert str(fake_repo) not in formatted
    assert "my-private-diary-slug" not in formatted
    assert "entry#" in formatted
    assert "omitted" in formatted or len(formatted.splitlines()) <= fw.MAX_ASSET_DIFF_SAMPLES + 10
    private_slug_file.unlink()


def test_step719_f4_readonly_uri_wal_and_zero_dblog_writes(tmp_path: Path):
    """Step 7.19 Task 2.5 (F4 / transferred Step 9.2.2): mode=ro URI, zero read db.log writes, WAL & error semantics."""
    import os
    import stat
    import subprocess

    from kardenwort_db import KardenwortDB, QueryExecutionError, QuerySecurityError

    migrations_dir = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    root_a = tmp_path / "db_a"
    root_b = tmp_path / "db_b"
    root_a.mkdir()
    root_b.mkdir()
    db_a_path = root_a / "a.db"
    db_b_path = root_b / "b.db"
    log_a = root_a / "results" / "db.log"
    log_b = root_b / "results" / "db.log"

    rw_a = KardenwortDB(
        db_path=db_a_path,
        resolved_paths={"results_dir": root_a / "results"},
        migrations_dir=migrations_dir,
        busy_timeout_ms=3210,
        read_only=False,
    )
    rw_a.run_migrations()
    rw_a.save_session_bundle(
        session={
            "zid": "20261223200001",
            "slug": "ro-iso",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Das Haus.",
        },
        sentences=[{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Dom."}],
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "dom",
                "selected": 1,
            }
        ],
    )
    # Seed a second session with deliberately corrupted extra_fields JSON to test read-error path
    with rw_a.get_connection(read_only=False) as wconn:
        wconn.execute(
            "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text, "
            "created_at, updated_at) VALUES ('20261223200002', 'bad-ef', 'de', 'ru', 'single', 'Bad.', "
            "'2026-12-23T00:00:00+00:00', '2026-12-23T00:00:00+00:00');"
        )
        wconn.execute(
            "INSERT INTO sentences (session_zid, sentence_index, sentence_source) "
            "VALUES ('20261223200002', 1, 'Bad.');"
        )
        wconn.execute(
            "INSERT INTO words (session_zid, sentence_index, token_order, quotation, lemma, extra_fields) "
            "VALUES ('20261223200002', 1, 0, 'Bad', 'Bad', '{not-json');"
        )

    assert log_a.is_file()
    log_a.unlink()
    assert not log_a.exists()

    ro_a = KardenwortDB(
        db_path=db_a_path,
        resolved_paths={"results_dir": root_a / "results"},
        migrations_dir=migrations_dir,
        busy_timeout_ms=3210,
        read_only=True,
    )

    # 1. Both writable and dedicated read-only handles emit ZERO db.log bytes on read success & read failure
    for label, handle in (("writable_handle", rw_a), ("readonly_handle", ro_a)):
        with handle.get_connection(read_only=True) as conn:
            assert conn.execute("PRAGMA query_only;").fetchone()[0] == 1, label
            assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 3210, label
            assert conn.execute("SELECT COUNT(*) FROM sessions;").fetchone()[0] == 2, label
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO sessions (zid, slug) VALUES ('20261223200099', 'nope');")

        with handle.transaction(read_only=True) as tconn:
            assert tconn.in_transaction
            assert tconn.execute("SELECT slug FROM sessions WHERE zid='20261223200001';").fetchone()[0] == "ro-iso"

        st = handle.get_status()
        assert st["ok"] is True and st["tables"]["sessions"] == 2, (label, st)
        integ = handle.check_integrity()
        assert integ["ok"] is True, (label, integ)
        qrows = handle.query_readonly("SELECT zid FROM sessions ORDER BY zid;")
        assert [r["zid"] for r in qrows] == ["20261223200001", "20261223200002"], label
        with pytest.raises(QuerySecurityError):
            handle.query_readonly("DELETE FROM sessions;")
        with pytest.raises(QuerySecurityError):
            handle.query_readonly("SELECT 1; SELECT 2;")
        with pytest.raises(QueryExecutionError):
            handle.query_readonly("SELECT * FROM nonexistent_table_xyz;")
        with pytest.raises(QueryExecutionError):
            handle.get_session_bundle("20261223200002")

        assert not log_a.exists(), f"{label} unexpectedly created/wrote db.log during read-only operations!"

    # 2. Normal writes on distinct handles still log to independent destinations without cross-bleed
    rw_b = KardenwortDB(
        db_path=db_b_path,
        resolved_paths={"results_dir": root_b / "results"},
        migrations_dir=migrations_dir,
        read_only=False,
    )
    rw_b.run_migrations()
    with rw_a.get_connection(read_only=False, zid="20261223200001") as wconn_a:
        wconn_a.execute("UPDATE sessions SET slug='ro-iso-updated' WHERE zid='20261223200001';")
    assert log_a.is_file() and "ro-iso-updated" not in log_b.read_text(encoding="utf-8")
    assert "20261223200001" in log_a.read_text(encoding="utf-8")
    assert "20261223200001" not in log_b.read_text(encoding="utf-8")
    size_a_after_write = log_a.stat().st_size
    assert rw_a.get_session_bundle("20261223200001")["session"]["slug"] == "ro-iso-updated"
    assert log_a.stat().st_size == size_a_after_write

    # 3. True ?mode=ro opens an OS read-only non-WAL SQLite file cleanly on BOTH handle types
    os_ro_dir = tmp_path / "os_ro"
    os_ro_dir.mkdir()
    os_ro_db = os_ro_dir / "readonly_file.db"
    seed = sqlite3.connect(str(os_ro_db))
    seed.execute("PRAGMA journal_mode=DELETE;")
    seed.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT);")
    seed.execute("INSERT INTO items VALUES (1, 'immutable_file');")
    seed.commit()
    seed.close()
    os.chmod(os_ro_db, stat.S_IREAD)
    try:
        for ro_flag in (False, True):
            h_osro = KardenwortDB(
                db_path=os_ro_db,
                resolved_paths={"results_dir": os_ro_dir / "results"},
                read_only=ro_flag,
            )
            with h_osro.get_connection(read_only=True) as conn:
                assert conn.execute("SELECT label FROM items WHERE id=1;").fetchone()[0] == "immutable_file"
            assert not (os_ro_dir / "results" / "db.log").exists()
    finally:
        os.chmod(os_ro_db, stat.S_IREAD | stat.S_IWRITE)

    # 4. Missing DB fails explicitly without creating DB file or db.log
    missing_dir = tmp_path / "missing_case"
    missing_dir.mkdir()
    missing_db_path = missing_dir / "absent.db"
    for ro_flag in (False, True):
        h_miss = KardenwortDB(
            db_path=missing_db_path,
            resolved_paths={"results_dir": missing_dir / "results"},
            read_only=ro_flag,
        )
        with pytest.raises(sqlite3.OperationalError):
            h_miss.get_connection(read_only=True)
        assert not missing_db_path.exists()
        assert not (missing_dir / "results" / "db.log").exists()

    # 5. Concurrent WAL writer + mode=ro snapshot reader observes exact committed snapshot
    wal_dir = tmp_path / "wal_conc"
    wal_dir.mkdir()
    wal_db_path = wal_dir / "wal.db"
    wal_rw = KardenwortDB(
        db_path=wal_db_path,
        resolved_paths={"results_dir": wal_dir / "results"},
        migrations_dir=migrations_dir,
        read_only=False,
    )
    with wal_rw.get_connection(read_only=False) as w0:
        w0.execute("CREATE TABLE snap_t (id INTEGER PRIMARY KEY, val TEXT);")
        w0.execute("INSERT INTO snap_t VALUES (1, 'v1');")
    wal_log = wal_dir / "results" / "db.log"
    if wal_log.exists():
        wal_log.unlink()

    writer = sqlite3.connect(str(wal_db_path))
    try:
        writer.execute("BEGIN IMMEDIATE;")
        writer.execute("INSERT INTO snap_t VALUES (2, 'v2_uncommitted');")
        with wal_rw.transaction(read_only=True) as snap_conn:
            seen_before_commit = snap_conn.execute("SELECT id, val FROM snap_t ORDER BY id;").fetchall()
            writer.commit()
            seen_same_tx = snap_conn.execute("SELECT id, val FROM snap_t ORDER BY id;").fetchall()
        assert [(r[0], r[1]) for r in seen_before_commit] == [(1, "v1")]
        assert [(r[0], r[1]) for r in seen_same_tx] == [(1, "v1")]
        with wal_rw.transaction(read_only=True) as next_conn:
            seen_after = next_conn.execute("SELECT id, val FROM snap_t ORDER BY id;").fetchall()
        assert [(r[0], r[1]) for r in seen_after] == [(1, "v1"), (2, "v2_uncommitted")]
        assert not wal_log.exists()
    finally:
        writer.close()

    # 6. Inaccessible WAL file fails explicitly without stale immutable fallback or writable retry
    inacc_dir = tmp_path / "wal_inacc"
    inacc_dir.mkdir()
    inacc_db = inacc_dir / "inacc.db"
    w_hold = sqlite3.connect(str(inacc_db))
    w_hold.execute("PRAGMA journal_mode=WAL;")
    w_hold.execute("CREATE TABLE k (id INTEGER PRIMARY KEY);")
    w_hold.execute("INSERT INTO k VALUES (1);")
    w_hold.commit()
    wal_sidecar = Path(f"{inacc_db}-wal")
    assert wal_sidecar.exists()
    user = os.environ.get("USERNAME", "")
    ic = subprocess.run(["icacls", str(wal_sidecar), "/deny", f"{user}:(RD)"], capture_output=True, text=True)
    assert ic.returncode == 0, ic.stderr
    try:
        h_inacc = KardenwortDB(
            db_path=inacc_db,
            resolved_paths={"results_dir": inacc_dir / "results"},
            read_only=False,
        )
        with pytest.raises(sqlite3.OperationalError):
            with h_inacc.get_connection(read_only=True) as c_bad:
                c_bad.execute("SELECT COUNT(*) FROM k;").fetchall()
        assert not (inacc_dir / "results" / "db.log").exists()
    finally:
        subprocess.run(["icacls", str(wal_sidecar), "/remove:d", user], capture_output=True, text=True)
        w_hold.close()


# =============================================================================
# 15. Step 7.22 Phase 2 (F1, F6): Exact-Key Save, Receipts & Selector Agreement
# =============================================================================


def _step722_make_sqlite_env(tmp_path: Path):
    """Build an isolated real-SQLite Desk config & adapter with editable WordSource/WordDestination/DeskSelected."""
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "step722_p2.db"
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(
        "[fields]\n"
        "TokenOrder\nQuotation\nWordSource\nWordDestination\nSentenceSourceIndex\n"
        "SentenceSource\nSentenceDestination\nDeskSelected\n\n"
        "[desk_columns]\n"
        "Quotation=quotation\nWordSource=lemma\nWordDestination=word_translation\n"
        "SentenceSourceIndex=sentence_index\nSentenceSource=sentence_source\n"
        "SentenceDestination=sentence_destination\nDeskSelected=selected\n\n"
        "[desk_editable]\n"
        "editable_columns=WordSource,WordDestination,DeskSelected\n",
        encoding="utf-8",
    )
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict({
        "storage": {"backend": "sqlite", "sqlite_db_path": str(db_path)},
        "settings": {
            "anki_mapping_file": str(mapping_path),
            "default_language": "en",
            "default_target_language": "ru",
        },
        "project_structure": {"generated_results_dir": str(results_dir)},
    })
    paths: dict[str, Any] = {
        "base_dir": tmp_path,
        "results_dir": results_dir,
        "generated_results_dir": results_dir,
        "anki_mapping_file": mapping_path,
        "sqlite_db_path": db_path,
        "storage_backend": "sqlite",
        "kardenwort_workspace": tmp_path,
    }
    adapter = desk.SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=db_path)
    return cfg, paths, adapter, db_path


def _step722_seed_owner(adapter: Any, session_zid: str, rows: list[tuple[int, int, str, str, int]]) -> dict[str, int]:
    """Seed one real SQLite session and return {lemma: word_id} from cold read."""
    headers = [
        "TokenOrder", "Quotation", "WordSource", "WordDestination",
        "SentenceSourceIndex", "SentenceSource", "SentenceDestination", "DeskSelected",
    ]
    data_rows = [
        [str(tok), lem, lem, dest, str(sent), f"Sentence {sent}.", f"Trans {sent}.", "1" if sel else ""]
        for sent, tok, lem, dest, sel in rows
    ]
    sents = sorted({sent for sent, *_ in rows})
    adapter.save_session(
        session_zid=session_zid,
        slug=f"slug-{session_zid}",
        source_language="en",
        target_language="ru",
        text_mode="multi",
        source_raw_text="\n".join(f"Sentence {s}." for s in sents),
        headers=headers,
        data_rows=data_rows,
        comments=[],
        sentences=[
            {
                "session_zid": session_zid,
                "sentence_index": s,
                "sentence_source": f"Sentence {s}.",
                "sentence_destination": f"Trans {s}.",
            }
            for s in sents
        ],
    )
    with adapter.db.get_connection(read_only=True) as conn:
        word_rows = conn.execute(
            "SELECT id, lemma FROM words WHERE session_zid = ? ORDER BY id ASC",
            (session_zid,),
        ).fetchall()
    return {str(r["lemma"]): int(r["id"]) for r in word_rows}


def _step722_cold_words(db_path: Path, session_zid: str) -> list[dict[str, Any]]:
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, session_zid, sentence_index, token_order, lemma, word_destination, selected "
            "FROM words WHERE session_zid = ? ORDER BY id ASC",
            (session_zid,),
        ).fetchall()
        return [dict(r) for r in rows]


def test_step722_phase2_f1_f6_exact_key_save_receipts_and_selector_agreement(tmp_path: Path) -> None:
    """Step 7.22 Tasks 2.1-2.4: Exact-key SQLite Save, full-key receipts/Undo, and pre-edit selector agreement."""
    from kardenwort_save_receipts import SaveReceipt, SaveReceiptError

    cfg, paths, adapter, db_path = _step722_make_sqlite_env(tmp_path)
    base_zid = "20261225224309"
    twin_zid = "20261225224309-1"
    missing_suffix = "20261225224309-9"
    text_zid = "lesson"
    project_zid = "project_7"
    cased_zid = "Lesson_One"

    base_ids = _step722_seed_owner(
        adapter, base_zid, [(1, 1, "alpha", "base-alpha", 0), (1, 2, "beta", "base-beta", 0)]
    )
    _step722_seed_owner(
        adapter, twin_zid, [(1, 1, "alpha", "twin-alpha", 0), (1, 2, "beta", "twin-beta", 0)]
    )
    _step722_seed_owner(adapter, text_zid, [(1, 1, "gamma", "lesson-gamma", 0)])
    _step722_seed_owner(adapter, project_zid, [(1, 1, "delta", "proj-delta", 0)])
    _step722_seed_owner(adapter, cased_zid, [(1, 1, "eps", "cased-eps", 0)])

    base_before = _step722_cold_words(db_path, base_zid)

    # 1. F1: Prefix-twin save modifies ONLY 20261225224309-1; base 20261225224309 stays untouched
    res_twin = desk.core_edit_save(
        twin_zid,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "WordDestination", "value": "twin-edited"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "DeskSelected", "value": "1"},
        ],
        cfg,
        paths,
        language="en",
    )
    assert res_twin["session_zid"] == twin_zid
    assert _step722_cold_words(db_path, base_zid) == base_before
    twin_after = _step722_cold_words(db_path, twin_zid)
    assert twin_after[0]["word_destination"] == "twin-edited" and twin_after[0]["selected"] == 1
    assert twin_after[1]["word_destination"] == "twin-beta" and twin_after[1]["selected"] == 0

    # 2. F1: Missing suffix never falls back to prefix, filename, TSV, or generated ID
    with pytest.raises(StructuredError) as miss_err:
        desk.core_edit_save(
            missing_suffix,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "WordDestination", "value": "ghost"}],
            cfg,
            paths,
            language="en",
        )
    assert miss_err.value.error_code == ErrorCode.NOT_FOUND
    assert _step722_cold_words(db_path, base_zid) == base_before

    # 3. F1: Plain 14-digit, textual, project-style, and case-preserved keys save cleanly
    for owner_key, expected_val in (
        (base_zid, "base-ok"),
        (text_zid, "lesson-ok"),
        (project_zid, "proj-ok"),
        (cased_zid, "cased-ok"),
    ):
        r_ok = desk.core_edit_save(
            owner_key,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "WordDestination", "value": expected_val}],
            cfg,
            paths,
            language="en",
        )
        assert r_ok["session_zid"] == owner_key
        assert _step722_cold_words(db_path, owner_key)[0]["word_destination"] == expected_val

    # 4. Task 2.3: Full-key SaveReceipt deletion, lost-reply resolve, duplicate safety,
    # different-owner rejection, uncommitted fence, and Undo restoration for non-14-digit keys
    now_ts = int(time.time())
    for owner_key, req_suffix in ((twin_zid, "a" * 32), (text_zid, "b" * 32), (project_zid, "c" * 32)):
        req_id = f"{now_ts:010d}-{req_suffix}"
        del_deltas = [{"row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "_delete", "value": True}]
        rcpt = SaveReceipt.from_snapshot(req_id, owner_key, del_deltas, None, "en")
        del_res = desk.core_edit_save(owner_key, del_deltas, cfg, paths, language="en", receipt=rcpt)
        assert del_res["session_zid"] == owner_key
        assert len(del_res["deleted_rows"]) == 1

        # Duplicate request returns committed outcome idempotently
        dup_res = desk.core_edit_save(owner_key, del_deltas, cfg, paths, language="en", receipt=rcpt)
        assert dup_res.get("_receipt_duplicate") is True
        assert dup_res["session_zid"] == owner_key

        # Lost-reply resolution returns committed result for the exact owner
        with adapter.db.transaction() as conn:
            resolved = rcpt.resolve(conn)
        assert resolved["status"] == "committed" and resolved["result"]["session_zid"] == owner_key

        # Different owner cannot reuse the same request_id
        other_owner = base_zid if owner_key != base_zid else twin_zid
        wrong_owner_rcpt = SaveReceipt.from_snapshot(req_id, other_owner, del_deltas, None, "en")
        with pytest.raises(SaveReceiptError):
            desk.core_edit_save(other_owner, del_deltas, cfg, paths, language="en", receipt=wrong_owner_rcpt)

        # Undo via restore_receipt restores exact deleted row under full key
        undo_req_id = f"{now_ts:010d}-{req_suffix[:-1]}f"
        undo_deltas = [{
            "row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "_delete", "value": False,
            "restore_receipt": req_id,
        }]
        undo_rcpt = SaveReceipt.from_snapshot(undo_req_id, owner_key, undo_deltas, None, "en")
        undo_res = desk.core_edit_save(owner_key, undo_deltas, cfg, paths, language="en", receipt=undo_rcpt)
        assert undo_res["session_zid"] == owner_key
        assert any(r["token_order"] == 1 for r in _step722_cold_words(db_path, owner_key))

    # Uncommitted fence blocks late arrival for suffixed owner
    fence_id = f"{now_ts:010d}-{'d' * 32}"
    fence_deltas = [{"row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "_delete", "value": True}]
    fence_rcpt = SaveReceipt.from_snapshot(fence_id, twin_zid, fence_deltas, None, "en")
    with adapter.db.transaction() as conn:
        assert fence_rcpt.resolve(conn) == {"status": "uncommitted"}
    fenced_save = desk.core_edit_save(twin_zid, fence_deltas, cfg, paths, language="en", receipt=fence_rcpt)
    assert fenced_save == {"status": "uncommitted"}
    assert len(_step722_cold_words(db_path, twin_zid)) == 2

    # Invalid receipt request_id syntax and invalid session keys still fail
    with pytest.raises(SaveReceiptError):
        SaveReceipt.from_snapshot("bad-req-id", twin_zid, fence_deltas, None, "en")
    with pytest.raises(SaveReceiptError):
        SaveReceipt.from_snapshot(f"{now_ts:010d}-{'e' * 32}", "00000000000000", fence_deltas, None, "en")

    # 5. F6 (Task 2.4): Contradictory Alpha/Beta batch rejects ALL deltas atomically before any mutation
    f6_zid = "20261225224366"
    _step722_seed_owner(
        adapter,
        f6_zid,
        [
            (1, 1, "alpha", "alpha-orig", 0),
            (1, 2, "beta", "beta-orig", 0),
            (2, 1, "alpha", "alpha-s2", 0),
        ],
    )
    f6_before = _step722_cold_words(db_path, f6_zid)
    alpha_s1_id = [r["id"] for r in f6_before if r["sentence_index"] == 1 and r["lemma"] == "alpha"][0]
    beta_s1_id = [r["id"] for r in f6_before if r["sentence_index"] == 1 and r["lemma"] == "beta"][0]

    contradictory_batches = [
        # Valid earlier delta + contradictory Alpha coords with Beta word_id on _delete
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "WordDestination", "value": "SHOULD-ROLLBACK"},
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 1, "target_lemma": "alpha",
                "word_id": beta_s1_id, "column": "_delete", "value": True,
            },
        ],
        # Contradictory Alpha coords with Beta word_id on selection
        [{
            "row_id": 0, "sentence_idx": 1, "token_order": 1, "target_lemma": "alpha",
            "word_id": beta_s1_id, "column": "DeskSelected", "value": "1",
        }],
        # Contradictory Alpha coords with Beta word_id on inline edit
        [{
            "row_id": 0, "sentence_idx": 1, "token_order": 1, "target_lemma": "alpha",
            "word_id": beta_s1_id, "column": "WordDestination", "value": "corrupt",
        }],
        # Mismatched word_id vs id aliases
        [{
            "row_id": 0, "sentence_idx": 1, "token_order": 1,
            "word_id": alpha_s1_id, "id": beta_s1_id, "column": "WordDestination", "value": "corrupt",
        }],
        # Wrong owner word_id (from base_zid)
        [{
            "row_id": 0, "sentence_idx": 1, "token_order": 1,
            "word_id": base_ids["alpha"], "column": "WordDestination", "value": "corrupt",
        }],
        # Wrong sentence with valid word_id
        [{
            "row_id": 0, "sentence_idx": 2, "token_order": 1,
            "word_id": alpha_s1_id, "column": "WordDestination", "value": "corrupt",
        }],
        # Wrong token with valid word_id
        [{
            "row_id": 0, "sentence_idx": 1, "token_order": 2,
            "word_id": alpha_s1_id, "column": "WordDestination", "value": "corrupt",
        }],
        # Wrong lemma with valid word_id
        [{
            "row_id": 0, "sentence_idx": 1, "token_order": 1, "target_lemma": "beta",
            "word_id": alpha_s1_id, "column": "WordDestination", "value": "corrupt",
        }],
        # Invalid selector types: bool word_id, float word_id, zero word_id, non-string lemma
        [{
            "row_id": 0, "sentence_idx": 1, "token_order": 1,
            "word_id": True, "column": "WordDestination", "value": "x",
        }],
        [{"row_id": 0, "sentence_idx": 1, "token_order": 1, "word_id": 1.5, "column": "WordDestination", "value": "x"}],
        [{"row_id": 0, "sentence_idx": 1, "token_order": 1, "word_id": 0, "column": "WordDestination", "value": "x"}],
        [{
            "row_id": 0, "sentence_idx": 1, "token_order": 1,
            "target_lemma": 123, "column": "WordDestination", "value": "x",
        }],
        # Overview zero with contradictory target_sentence_idx vs word_id
        [{
            "row_id": 0, "sentence_idx": 0, "overview": True, "target_sentence_idx": 2,
            "token_order": 1, "word_id": alpha_s1_id, "column": "DeskSelected", "value": "1",
        }],
    ]
    for bad_batch in contradictory_batches:
        with pytest.raises(StructuredError):
            desk.core_edit_save(f6_zid, bad_batch, cfg, paths, language="en")
        assert _step722_cold_words(db_path, f6_zid) == f6_before, bad_batch

    # 6. Positive F6 siblings:
    # 6a. Overview zero (sentence_idx=0) with matching target_sentence_idx & word_id succeeds
    ov_res = desk.core_edit_save(
        f6_zid,
        [{
            "row_id": 0, "sentence_idx": 0, "overview": True, "target_sentence_idx": 1,
            "token_order": 1, "word_id": alpha_s1_id, "column": "DeskSelected", "value": "1",
        }],
        cfg,
        paths,
        language="en",
    )
    assert ov_res["session_zid"] == f6_zid
    assert (1, 1) in adapter.get_overview_selection_coords(f6_zid)
    assert _step722_cold_words(db_path, f6_zid)[0]["selected"] == 0  # Case A plane isolation preserved

    # 6b. ID-only compatibility: word_id alone (with non-matching row_id=0) resolves Beta without row_id override
    id_only_res = desk.core_edit_save(
        f6_zid,
        [
            {"row_id": 0, "word_id": beta_s1_id, "column": "DeskSelected", "value": "1"},
            {"row_id": 0, "word_id": beta_s1_id, "column": "WordDestination", "value": "beta-by-id"},
        ],
        cfg,
        paths,
        language="en",
    )
    assert id_only_res["session_zid"] == f6_zid
    after_id_only = {r["id"]: r for r in _step722_cold_words(db_path, f6_zid)}
    assert after_id_only[beta_s1_id]["selected"] == 1
    assert after_id_only[beta_s1_id]["word_destination"] == "beta-by-id"
    assert after_id_only[alpha_s1_id]["word_destination"] == "alpha-orig"

    # 6c. Valid lemma rename + edit in ONE batch preserves resolved primary key across both deltas
    rename_res = desk.core_edit_save(
        f6_zid,
        [
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 1, "target_lemma": "alpha",
                "column": "WordSource", "value": "alpha_renamed",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 1, "target_lemma": "alpha",
                "column": "WordDestination", "value": "alpha-post-rename",
            },
        ],
        cfg,
        paths,
        language="en",
    )
    assert rename_res["session_zid"] == f6_zid
    after_rename = {r["id"]: r for r in _step722_cold_words(db_path, f6_zid)}
    assert after_rename[alpha_s1_id]["lemma"] == "alpha_renamed"
    assert after_rename[alpha_s1_id]["word_destination"] == "alpha-post-rename"
    assert after_rename[beta_s1_id]["word_destination"] == "beta-by-id"

    # 6d. Grouped deletion (sentence_idx=None, token_order=1 without word_id) deletes both token_order=1 rows
    grp_del_res = desk.core_edit_save(
        f6_zid,
        [{"row_id": 0, "sentence_idx": None, "token_order": 1, "column": "_delete", "value": True}],
        cfg,
        paths,
        language="en",
    )
    assert len(grp_del_res["deleted_rows"][0]["restore"]) == 2
    assert [r["id"] for r in _step722_cold_words(db_path, f6_zid)] == [beta_s1_id]

    # 6e. All-or-nothing Undo: valid restore + invalid restore in one batch rolls back completely
    valid_restore = grp_del_res["deleted_rows"][0]["restore"]
    with pytest.raises(StructuredError):
        desk.core_edit_save(
            f6_zid,
            [
                {
                    "row_id": 0, "sentence_idx": None, "token_order": 1,
                    "column": "_delete", "value": False, "restore": valid_restore,
                },
                {
                    "row_id": 1, "sentence_idx": 1, "token_order": 2,
                    "column": "_delete", "value": False,
                    "restore": [{"session_zid": "wrong-owner", "token_order": 2}],
                },
            ],
            cfg,
            paths,
            language="en",
        )
    assert [r["id"] for r in _step722_cold_words(db_path, f6_zid)] == [beta_s1_id]

    # Clean Undo succeeds atomically
    desk.core_edit_save(
        f6_zid,
        [{
            "row_id": 0, "sentence_idx": None, "token_order": 1,
            "column": "_delete", "value": False, "restore": valid_restore,
        }],
        cfg,
        paths,
        language="en",
    )
    assert len(_step722_cold_words(db_path, f6_zid)) == 3

    # 7. Native CLI edit-save bridge emits exact session_zid for suffixed owner without prefix fallback
    import subprocess
    import sys

    cli_cfg_path = tmp_path / "cli_edit_save_config.ini"
    with open(cli_cfg_path, "w", encoding="utf-8") as cf:
        cfg.write(cf)
    cli_deltas_path = tmp_path / "cli_deltas.json"
    cli_deltas_path.write_text(
        json.dumps([{
            "row_id": 0, "sentence_idx": 1, "token_order": 1,
            "column": "WordDestination", "value": "cli-twin-ack",
        }]),
        encoding="utf-8",
    )
    base_before_cli = _step722_cold_words(db_path, base_zid)[0]["word_destination"]
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(desk.__file__).resolve()),
            "--config",
            str(cli_cfg_path),
            "edit-save",
            "--tsv",
            str(tmp_path / f"{base_zid}.en.tsv"),
            "--deltas",
            str(cli_deltas_path),
            "--zid",
            twin_zid,
            "--language",
            "en",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    cli_payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert cli_payload["status"] == "success"
    assert cli_payload["session_zid"] == twin_zid
    assert _step722_cold_words(db_path, twin_zid)[0]["word_destination"] == "cli-twin-ack"
    assert _step722_cold_words(db_path, base_zid)[0]["word_destination"] == base_before_cli


def _step723_cold_overview_and_receipts(db_path: Path, session_zid: str) -> tuple[list[tuple[int, int, int]], int]:
    with sqlite3.connect(str(db_path)) as conn:
        ov = [
            (int(r[0]), int(r[1]), int(r[2]))
            for r in conn.execute(
                "SELECT sentence_index, token_order, selected FROM overview_selections "
                "WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC",
                (session_zid,),
            ).fetchall()
        ]
        rcpt_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM save_receipts WHERE session_zid = ?",
                (session_zid,),
            ).fetchone()[0]
        )
        return ov, rcpt_cnt


def test_step723_phase2_a2_sqlite_save_direct_adapter_and_undo_invariants(tmp_path: Path) -> None:
    """Step 7.23 Phase 2 (A2/D1): Conflicting sentences, strict flags/lemmas, intra-batch & Undo invariants."""
    from kardenwort_save_receipts import SaveReceipt, SaveReceiptError

    cfg, paths, adapter, db_path = _step722_make_sqlite_env(tmp_path)
    ord_zid = "20261226024227"
    suf_zid = "20261226024227-1"
    shared_zid = "20261226024228"
    now_ts = int(time.time())

    # Seed ordinary 14-digit and suffixed owners with Cat at (1, 0) and Dog at (2, 0), both unselected
    for owner in (ord_zid, suf_zid):
        _step722_seed_owner(
            adapter,
            owner,
            [(1, 0, "Cat", "cat-orig", 0), (2, 0, "Dog", "dog-orig", 0)],
        )

    # Seed shared contraction slot Beim (bei + der) at (1, 0) plus Haus at (1, 1)
    adapter.save_session(
        session_zid=shared_zid,
        slug="beim-a2",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Beim Haus.",
        sentences=[{"session_zid": shared_zid, "sentence_index": 1, "sentence_source": "Beim Haus."}],
        words=[
            {
                "session_zid": shared_zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "lemma": "bei", "word_destination": "pri", "selected": 0,
            },
            {
                "session_zid": shared_zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "lemma": "der", "word_destination": "art", "selected": 0,
            },
            {
                "session_zid": shared_zid, "sentence_index": 1, "token_order": 1,
                "quotation": "Haus", "lemma": "Haus", "word_destination": "dom", "selected": 0,
            },
        ],
    )

    # 1. Core A2 counterexamples across ordinary 14-digit & suffixed owners:
    #    valid selection of Cat + conflicting sentence_idx=1 vs target_sentence_idx=2
    for owner_idx, owner in enumerate((ord_zid, suf_zid)):
        words_before = _step722_cold_words(db_path, owner)
        ov_before, rcpt_before = _step723_cold_overview_and_receipts(db_path, owner)
        cat_id = [w["id"] for w in words_before if w["lemma"] == "Cat"][0]
        dog_id = [w["id"] for w in words_before if w["lemma"] == "Dog"][0]
        select_cat = {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "1"}

        a2_delete_variants = [
            # overview=True / False / "false" without word_id
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": True, "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": False, "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": "false", "column": "_delete", "value": True},
            # with word_id=cat_id or dog_id and id=cat_id (including overview=False!)
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": True, "word_id": cat_id, "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": False, "word_id": cat_id, "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": False, "id": cat_id, "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": True, "word_id": dog_id, "column": "_delete", "value": True},
            # conflicting select_word, select_overview, edit_word, restore
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": False, "column": "DeskSelected", "value": "1"},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": True, "column": "DeskSelected", "value": "1"},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "overview": "false", "column": "DeskSelected", "value": "1"},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "column": "WordDestination", "value": "bad-edit"},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "word_id": cat_id, "column": "WordDestination", "value": "bad-edit-id"},
            {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
             "column": "_delete", "value": False, "restore": [{
                 "session_zid": owner, "sentence_index": 1, "token_order": 0,
                 "quotation": "Cat", "lemma": "Cat",
             }]},
            # non-boolean _delete value without receipt, blank target_lemma
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": "false"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": 1},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "   ",
             "column": "WordDestination", "value": "blank-lem"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "",
             "column": "_delete", "value": True},
        ]
        for v_idx, bad_delta in enumerate(a2_delete_variants):
            batch = [select_cat, bad_delta]
            with pytest.raises(StructuredError) as err_no_rcpt:
                desk.core_edit_save(owner, batch, cfg, paths, language="en")
            assert err_no_rcpt.value.error_code == ErrorCode.INVALID_PAYLOAD, (owner, v_idx, bad_delta)
            assert _step722_cold_words(db_path, owner) == words_before
            assert _step723_cold_overview_and_receipts(db_path, owner) == (ov_before, rcpt_before)

            if bad_delta["column"] == "_delete":
                req_id = f"{now_ts:010d}-{owner_idx:01d}{v_idx:031x}"
                rcpt = SaveReceipt.from_snapshot(req_id, owner, batch, None, "en")
                with pytest.raises(StructuredError) as err_rcpt:
                    desk.core_edit_save(owner, batch, cfg, paths, language="en", receipt=rcpt)
                assert err_rcpt.value.error_code == ErrorCode.INVALID_PAYLOAD, (owner, v_idx, "receipt")
                assert _step722_cold_words(db_path, owner) == words_before
                assert _step723_cold_overview_and_receipts(db_path, owner) == (ov_before, rcpt_before)

        # Missing target delete without word_id, single-row lemma mismatch -> NOT_FOUND
        for miss_delta in (
            {"row_id": 0, "sentence_idx": 1, "token_order": 9, "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Dog",
             "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Dog",
             "column": "WordDestination", "value": "wrong-lem"},
        ):
            with pytest.raises(StructuredError) as miss_exc:
                desk.core_edit_save(owner, [select_cat, miss_delta], cfg, paths, language="en")
            assert miss_exc.value.error_code == ErrorCode.NOT_FOUND, (owner, miss_delta)
            assert _step722_cold_words(db_path, owner) == words_before

        # sentence_idx=0 with target_sentence_idx=None and word_id=None NEVER widens into grouped deletion
        with pytest.raises(StructuredError) as ov0_del_exc:
            desk.core_edit_save(
                owner,
                [{"row_id": 0, "sentence_idx": 0, "token_order": 0, "column": "_delete", "value": True}],
                cfg, paths, language="en",
            )
        assert ov0_del_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert _step722_cold_words(db_path, owner) == words_before

        # Intra-batch conflicts: double-delete, edit/select/select_overview-after-delete -> INVALID_PAYLOAD
        del_cat = {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": True}
        for intra_batch in (
            [del_cat, dict(del_cat)],
            [del_cat, {"row_id": 0, "sentence_idx": 1, "token_order": 0, "word_id": cat_id,
                       "column": "_delete", "value": True}],
            [del_cat, {"row_id": 0, "sentence_idx": 1, "token_order": 0,
                       "column": "WordDestination", "value": "after-del"}],
            [del_cat, {"row_id": 0, "sentence_idx": 1, "token_order": 0,
                       "column": "DeskSelected", "value": "1"}],
            [del_cat, {"row_id": 0, "sentence_idx": 0, "target_sentence_idx": 1, "token_order": 0,
                       "overview": True, "column": "DeskSelected", "value": "1"}],
        ):
            with pytest.raises(StructuredError) as intra_exc:
                desk.core_edit_save(owner, intra_batch, cfg, paths, language="en")
            assert intra_exc.value.error_code == ErrorCode.INVALID_PAYLOAD, intra_batch
            assert _step722_cold_words(db_path, owner) == words_before
            assert _step723_cold_overview_and_receipts(db_path, owner) == (ov_before, rcpt_before)

        # Direct adapter calls: update_word_selection & persist_word_deletion
        for bad_ov in (False, True, "false"):
            with pytest.raises(StructuredError) as uws_exc:
                adapter.update_word_selection(owner, 1, 0, True, target_sentence_idx=2, overview=bad_ov)
            assert uws_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
            with pytest.raises(StructuredError) as pwd_exc:
                adapter.persist_word_deletion(owner, 1, 0, True, target_sentence_idx=2, overview=bad_ov)
            assert pwd_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        with pytest.raises(StructuredError) as pwd_bool_exc:
            adapter.persist_word_deletion(owner, 1, 0, "false")
        assert pwd_bool_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        with pytest.raises(StructuredError) as pwd_miss_exc:
            adapter.persist_word_deletion(owner, 1, 9, True)
        assert pwd_miss_exc.value.error_code == ErrorCode.NOT_FOUND
        assert _step722_cold_words(db_path, owner) == words_before
        assert _step723_cold_overview_and_receipts(db_path, owner) == (ov_before, rcpt_before)

    # 2. Strict overview boolean on export_favorites and core_export
    for bad_exp_ov in ("false", "true", 1):
        with pytest.raises(StructuredError) as exp_ov_exc:
            desk.core_export(ord_zid, [0], cfg, paths, language="en", overview=bad_exp_ov)
        assert exp_ov_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        with pytest.raises(StructuredError) as fav_ov_exc:
            adapter.export_favorites(ord_zid, [0], language="en", overview=bad_exp_ov)
        assert fav_ov_exc.value.error_code == ErrorCode.INVALID_PAYLOAD

    # 3. Shared slot Beim: missing lemma -> NOT_FOUND (not ambiguity!), ambiguous select_overview rejected,
    #    rename collision rejected before op 1, and _select_single_coord_target_ids missing lemma -> []
    shared_before = _step722_cold_words(db_path, shared_zid)
    with pytest.raises(StructuredError) as sh_miss:
        desk.core_edit_save(
            shared_zid,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "dog",
              "column": "WordDestination", "value": "nope"}],
            cfg, paths, language="de",
        )
    assert sh_miss.value.error_code == ErrorCode.NOT_FOUND

    with pytest.raises(StructuredError) as sh_ov_amb:
        desk.core_edit_save(
            shared_zid,
            [{"row_id": 0, "sentence_idx": 0, "target_sentence_idx": 1, "token_order": 0,
              "overview": True, "column": "DeskSelected", "value": "1"}],
            cfg, paths, language="de",
        )
    assert sh_ov_amb.value.error_code == ErrorCode.INVALID_STATE

    with pytest.raises(StructuredError) as sh_rename_col:
        desk.core_edit_save(
            shared_zid,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
              "column": "WordSource", "value": "der"}],
            cfg, paths, language="de",
        )
    assert sh_rename_col.value.error_code in (ErrorCode.INVALID_PAYLOAD, ErrorCode.INVALID_STATE)
    assert _step722_cold_words(db_path, shared_zid) == shared_before

    assert adapter.db._select_single_coord_target_ids(
        [{"id": 1, "lemma": "bei"}, {"id": 2, "lemma": "der"}], "dog", shared_zid, 1, 0
    ) == []

    # 4. Non-list / non-dict batches, empty batch on active vs missing vs trashed, DESK_FAILED on non-editable
    for bad_batch_shape in ("not-a-list", 123, ["not-a-dict"]):
        with pytest.raises(StructuredError) as shape_exc:
            desk.core_edit_save(ord_zid, bad_batch_shape, cfg, paths, language="en")
        assert shape_exc.value.error_code == ErrorCode.INVALID_PAYLOAD

    assert desk.core_edit_save(ord_zid, [], cfg, paths, language="en")["status"] == "success"
    with pytest.raises(StructuredError) as miss_empty:
        desk.core_edit_save("20261226029999", [], cfg, paths, language="en")
    assert miss_empty.value.error_code == ErrorCode.NOT_FOUND

    with pytest.raises(StructuredError) as non_edit:
        desk.core_edit_save(
            ord_zid,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "SentenceSource", "value": "nope"}],
            cfg, paths, language="en",
        )
    assert non_edit.value.error_code == ErrorCode.DESK_FAILED

    # 5. Undo validation: mixed restore+restore_receipt, restore_receipt without receipt, bool in int cols,
    #    missing parent FK, occupied ID / colliding occurrence (no raw IntegrityError!), ID-only Undo succeeds!
    ord_words = _step722_cold_words(db_path, ord_zid)
    cat_id_ord = [w["id"] for w in ord_words if w["lemma"] == "Cat"][0]
    del_req_id = f"{now_ts:010d}-{'a' * 32}"
    del_delta = [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": True}]
    del_rcpt = SaveReceipt.from_snapshot(del_req_id, ord_zid, del_delta, None, "en")
    del_out = desk.core_edit_save(ord_zid, del_delta, cfg, paths, language="en", receipt=del_rcpt)
    deleted_cat_rec = del_out["deleted_rows"][0]["restore"][0]

    # Completed receipt replay after word is gone returns identical outcome idempotently
    dup_out = desk.core_edit_save(ord_zid, del_delta, cfg, paths, language="en", receipt=del_rcpt)
    assert dup_out.get("_receipt_duplicate") is True and dup_out["deleted_rows"] == del_out["deleted_rows"]

    # Changed payload or changed owner with same request_id raises SaveReceiptError
    changed_pay_rcpt = SaveReceipt.from_snapshot(
        del_req_id, ord_zid,
        [{"row_id": 0, "sentence_idx": 2, "token_order": 0, "column": "_delete", "value": True}],
        None, "en",
    )
    with pytest.raises(SaveReceiptError):
        desk.core_edit_save(ord_zid, del_delta, cfg, paths, language="en", receipt=changed_pay_rcpt)
    changed_owner_rcpt = SaveReceipt.from_snapshot(del_req_id, suf_zid, del_delta, None, "en")
    with pytest.raises(SaveReceiptError):
        desk.core_edit_save(suf_zid, del_delta, cfg, paths, language="en", receipt=changed_owner_rcpt)

    # Mixed restore + restore_receipt -> INVALID_PAYLOAD
    mixed_undo = [{
        "row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": False,
        "restore": [deleted_cat_rec], "restore_receipt": del_req_id,
    }]
    with pytest.raises(StructuredError) as mix_exc:
        desk.core_edit_save(
            ord_zid, mixed_undo, cfg, paths, language="en",
            receipt=SaveReceipt.from_snapshot(f"{now_ts:010d}-{'b' * 32}", ord_zid, mixed_undo, None, "en"),
        )
    assert mix_exc.value.error_code == ErrorCode.INVALID_PAYLOAD

    # restore_receipt without receipt-backed Save -> INVALID_PAYLOAD
    with pytest.raises(StructuredError) as no_rcpt_undo:
        desk.core_edit_save(
            ord_zid,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": False,
              "restore_receipt": del_req_id}],
            cfg, paths, language="en",
        )
    assert no_rcpt_undo.value.error_code == ErrorCode.INVALID_PAYLOAD

    # Receipt for different constituent fails with SaveReceiptError
    wrong_lem_undo = [{
        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Dog",
        "column": "_delete", "value": False, "restore_receipt": del_req_id,
    }]
    with pytest.raises(SaveReceiptError):
        desk.core_edit_save(
            ord_zid, wrong_lem_undo, cfg, paths, language="en",
            receipt=SaveReceipt.from_snapshot(f"{now_ts:010d}-{'c' * 32}", ord_zid, wrong_lem_undo, None, "en"),
        )

    # Malformed Undo records (bool in int column, missing parent sentence FK, occupied existing Dog id)
    dog_id_ord = [w["id"] for w in ord_words if w["lemma"] == "Dog"][0]
    for bad_rec in (
        dict(deleted_cat_rec, sentence_index=True),
        dict(deleted_cat_rec, token_order=False),
        dict(deleted_cat_rec, selected=True),
        dict(deleted_cat_rec, id=True),
        dict(deleted_cat_rec, sentence_index=99),
        dict(deleted_cat_rec, id=dog_id_ord),
    ):
        with pytest.raises(StructuredError) as bad_rec_exc:
            desk.core_edit_save(
                ord_zid,
                [{"row_id": 0, "column": "_delete", "value": False, "restore": [bad_rec]}],
                cfg, paths, language="en",
            )
        assert bad_rec_exc.value.error_code in (ErrorCode.INVALID_PAYLOAD, ErrorCode.ROW_STALE), bad_rec

    # Valid ID-only Undo (word_id supplied, token_order=None, sentence_idx=None) restores Cat cleanly!
    id_only_undo = desk.core_edit_save(
        ord_zid,
        [{"row_id": 0, "word_id": cat_id_ord, "column": "_delete", "value": False, "restore": [deleted_cat_rec]}],
        cfg, paths, language="en",
    )
    assert id_only_undo["status"] == "success"
    restored_lemmas = [w["lemma"] for w in _step722_cold_words(db_path, ord_zid)]
    assert restored_lemmas == ["Cat", "Dog"]

    # Valid siblings: DeskSelected="" unselects, unambiguous update_word_selection(zid, 0, 1, True)
    desk.core_edit_save(
        ord_zid,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "1"}],
        cfg, paths, language="en",
    )
    assert _step722_cold_words(db_path, ord_zid)[0]["selected"] == 1
    desk.core_edit_save(
        ord_zid,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": ""}],
        cfg, paths, language="en",
    )
    assert _step722_cold_words(db_path, ord_zid)[0]["selected"] == 0
    assert adapter.update_word_selection(shared_zid, 0, 1, True) is True
    assert (1, 1) in adapter.get_overview_selection_coords(shared_zid)


def _step724_cold_full_words(db_path: Path, session_zid: str) -> list[dict[str, Any]]:
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, session_zid, sentence_index, token_order, quotation, lemma, "
            "word_destination, selected FROM words WHERE session_zid = ? ORDER BY id ASC",
            (session_zid,),
        ).fetchall()
        return [dict(r) for r in rows]


def _step724_cold_overview_entries(db_path: Path, session_zid: str) -> list[Any]:
    import kardenwort_overview_membership as overview_membership

    with sqlite3.connect(str(db_path)) as conn:
        return overview_membership.read_session_overview_entries(conn, session_zid)


def test_step724_phase2_r2_sqlite_renamed_deletion_inverse_and_controls(tmp_path: Path) -> None:
    """Step 7.24 Phase 2 (R2a, R2e-R2g): Reversible qualified SQLite deletion across rename & controls."""
    import copy

    cfg, paths, adapter, db_path = _step722_make_sqlite_env(tmp_path)
    ord_zid = "20261227111535"
    suf_zid = "20261227111535-1"
    beim_zid = "20261227111536"
    multi_zid = "20261227111537"
    grp_zid = "20261227111538"
    dup_haus_zid = "20261227111539"
    now_ts = int(time.time())

    # 1. R2a Core Direct SQLite (no receipt) + Identified SQLite (SaveReceipt):
    #    single Save renames Haus -> Heim, edits translation, and deletes Haus (qualified).
    for owner_idx, owner in enumerate((ord_zid, suf_zid)):
        _step722_seed_owner(
            adapter,
            owner,
            [(1, 0, "Haus", "dom", 1), (2, 0, "Baum", "derevo", 0)],
        )
        assert adapter.update_word_selection(owner, 0, 0, True, target_sentence_idx=1, overview=True) is True
        words_before = _step724_cold_full_words(db_path, owner)
        ov_before = _step724_cold_overview_entries(db_path, owner)
        assert ov_before == [(1, 0)]
        haus_row = [w for w in words_before if w["lemma"] == "Haus"][0]
        baum_row = [w for w in words_before if w["lemma"] == "Baum"][0]
        haus_id = int(haus_row["id"])

        batch = [
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordSource", "value": "Heim",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordDestination", "value": "zhilishche",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "_delete", "value": True,
            },
        ]
        batch_frozen = copy.deepcopy(batch)

        if owner_idx == 0:
            # Direct SQLite (no receipt)
            del_res = desk.core_edit_save(owner, batch, cfg, paths, language="de")
            assert batch == batch_frozen
            assert len(del_res["deleted_rows"]) == 1
            del_item = del_res["deleted_rows"][0]
            assert del_item["row_id"] == 0
            assert del_item["target_lemma"] == "Heim"
            assert len(del_item["restore"]) == 1
            rec = del_item["restore"][0]
            assert rec["id"] == haus_id
            assert rec["session_zid"] == owner
            assert rec["sentence_index"] == 1 and rec["token_order"] == 0
            assert rec["lemma"] == "Heim" and rec["quotation"] == "Haus"
            assert rec["word_destination"] == "zhilishche" and rec["selected"] == 1
            assert rec.get("_overview_selected") is True
            assert _step724_cold_full_words(db_path, owner) == [baum_row]
            assert _step724_cold_overview_entries(db_path, owner) == []

            # Adverse R2g while deleted: substituting old lemma/wrong id/sentence/token/owner fails atomically
            valid_edit_baum = {
                "row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                "column": "WordDestination", "value": "should-rollback",
            }
            for bad_undo in (
                dict(del_item, value=False, target_lemma="Haus"),
                dict(del_item, value=False, word_id=int(baum_row["id"])),
                dict(del_item, value=False, sentence_idx=2),
                dict(del_item, value=False, token_order=5),
                dict(del_item, value=False, restore=[dict(rec, session_zid=suf_zid)]),
                dict(del_item, value=False, restore=[dict(rec, id=int(baum_row["id"]))]),
            ):
                with pytest.raises(StructuredError) as bad_exc:
                    desk.core_edit_save(
                        owner, [valid_edit_baum, bad_undo], cfg, paths, language="de",
                        fingerprint=del_res["fingerprint"],
                    )
                assert bad_exc.value.error_code in (ErrorCode.INVALID_PAYLOAD, ErrorCode.ROW_STALE), bad_undo
                assert _step724_cold_full_words(db_path, owner) == [baum_row]
                assert _step724_cold_overview_entries(db_path, owner) == []

            # Direct Undo reversing ONLY the deletion flag
            undo_item = dict(del_item, value=False)
            undo_res = desk.core_edit_save(
                owner, [undo_item], cfg, paths, language="de", fingerprint=del_res["fingerprint"]
            )
            assert undo_res["status"] == "success"
        else:
            # Receipt-backed direct SQLite (SaveReceipt)
            req_id = f"{now_ts:010d}-{'1' * 32}"
            rcpt = SaveReceipt.from_snapshot(req_id, owner, batch, None, "de")
            del_res = desk.core_edit_save(owner, batch, cfg, paths, language="de", receipt=rcpt)
            assert batch == batch_frozen
            assert len(del_res["deleted_rows"]) == 1
            del_item = del_res["deleted_rows"][0]
            assert "row_id" not in del_item
            assert del_item["target_lemma"] == "Heim"
            assert del_item["restore"][0]["id"] == haus_id
            assert del_item["restore"][0]["lemma"] == "Heim"
            assert del_item["restore"][0].get("_overview_selected") is True

            # Duplicate receipt submission returns identical outcome idempotently
            dup_res = desk.core_edit_save(owner, batch, cfg, paths, language="de", receipt=rcpt)
            assert dup_res.get("_receipt_duplicate") is True
            assert dup_res["deleted_rows"] == del_res["deleted_rows"]

            # Receipt Undo with old lemma "Haus" fails closed
            bad_rcpt_undo = [{
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "_delete", "value": False, "restore_receipt": req_id,
            }]
            with pytest.raises(SaveReceiptError):
                desk.core_edit_save(
                    owner, bad_rcpt_undo, cfg, paths, language="de",
                    receipt=SaveReceipt.from_snapshot(f"{now_ts:010d}-{'2' * 32}", owner, bad_rcpt_undo, None, "de"),
                )
            assert _step724_cold_full_words(db_path, owner) == [baum_row]

            # Valid receipt Undo using deletion-time target_lemma and restore_receipt only
            undo_by_rcpt = [{
                "row_id": 0, "sentence_idx": del_item["sentence_idx"], "token_order": del_item["token_order"],
                "target_lemma": del_item["target_lemma"], "column": "_delete", "value": False,
                "restore_receipt": req_id,
            }]
            undo_rcpt = SaveReceipt.from_snapshot(
                f"{now_ts:010d}-{'3' * 32}", owner, undo_by_rcpt, del_res["fingerprint"], "de"
            )
            undo_res = desk.core_edit_save(
                owner, undo_by_rcpt, cfg, paths, language="de",
                fingerprint=del_res["fingerprint"], receipt=undo_rcpt,
            )
            assert undo_res["status"] == "success"

        words_after = _step724_cold_full_words(db_path, owner)
        assert words_after == [
            dict(haus_row, lemma="Heim", word_destination="zhilishche"),
            baum_row,
        ]
        assert _step724_cold_overview_entries(db_path, owner) == [(1, 0)]

    # 2. Duplicate same-field rename in one batch fails closed (F8/D8 breaking admission), while
    #    sequential rename + NFD/Unicode display preservation + Delete + Undo + custom mapped lemma work cleanly
    dup_chain_batch = [
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
         "column": "WordSource", "value": "Huette"},
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
         "column": "WordSource", "value": "U\u0308ber"},
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
         "column": "_delete", "value": True},
    ]
    before_dup_words = _step724_cold_full_words(db_path, ord_zid)
    with pytest.raises(StructuredError) as dup_exc:
        desk.core_edit_save(ord_zid, dup_chain_batch, cfg, paths, language="de")
    assert dup_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert _step724_cold_full_words(db_path, ord_zid) == before_dup_words

    step1_res = desk.core_edit_save(
        ord_zid,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
          "column": "WordSource", "value": "Huette"}],
        cfg, paths, language="de",
    )
    assert step1_res["status"] == "success"
    chain_batch = [
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Huette",
         "column": "WordSource", "value": "U\u0308ber"},
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Huette",
         "column": "_delete", "value": True},
    ]
    chain_res = desk.core_edit_save(ord_zid, chain_batch, cfg, paths, language="de")
    chain_del = chain_res["deleted_rows"][0]
    assert chain_del["target_lemma"] == "U\u0308ber"
    assert chain_del["restore"][0]["lemma"] == "U\u0308ber"
    chain_undo = desk.core_edit_save(
        ord_zid, [dict(chain_del, value=False)], cfg, paths, language="de", fingerprint=chain_res["fingerprint"]
    )
    assert chain_undo["status"] == "success"
    assert _step724_cold_full_words(db_path, ord_zid)[0]["lemma"] == "U\u0308ber"

    custom_map = tmp_path / "custom-lemma-mapping.ini"
    custom_map.write_text(
        "[fields]\nTokenOrder\nQuotation\nCustomLemma\nWordDestination\n"
        "SentenceSourceIndex\nSentenceSource\nSentenceDestination\nDeskSelected\n\n"
        "[desk_columns]\nQuotation=quotation\nCustomLemma=lemma\nWordDestination=word_translation\n"
        "SentenceSourceIndex=sentence_index\nSentenceSource=sentence_source\n"
        "SentenceDestination=sentence_destination\nDeskSelected=selected\n\n"
        "[desk_editable]\neditable_columns=CustomLemma,WordDestination,DeskSelected\n",
        encoding="utf-8",
    )
    custom_paths = dict(paths, anki_mapping_file=custom_map)
    custom_cfg = configparser.ConfigParser(interpolation=None)
    custom_cfg.read_dict({s: dict(cfg.items(s)) for s in cfg.sections()})
    custom_cfg.set("settings", "anki_mapping_file", str(custom_map))
    custom_del_res = desk.core_edit_save(
        ord_zid,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "U\u0308ber",
             "column": "CustomLemma", "value": "Anwesen"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "U\u0308ber",
             "column": "_delete", "value": True},
        ],
        custom_cfg,
        custom_paths,
        language="de",
    )
    assert custom_del_res["deleted_rows"][0]["target_lemma"] == "Anwesen"
    desk.core_edit_save(
        ord_zid,
        [dict(custom_del_res["deleted_rows"][0], value=False)],
        custom_cfg,
        custom_paths,
        language="de",
        fingerprint=custom_del_res["fingerprint"],
    )
    assert _step724_cold_full_words(db_path, ord_zid)[0]["lemma"] == "Anwesen"

    # 3. R2e Shared-token Beim (bei + der) with partial Overview membership (selected & unselected sibling)
    adapter.save_session(
        session_zid=beim_zid,
        slug="beim-r2e",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim.\nBaum.",
        sentences=[
            {"session_zid": beim_zid, "sentence_index": 1, "sentence_source": "Beim."},
            {"session_zid": beim_zid, "sentence_index": 2, "sentence_source": "Baum."},
        ],
        words=[
            {
                "session_zid": beim_zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "lemma": "bei", "word_destination": "pri", "selected": 1,
            },
            {
                "session_zid": beim_zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "lemma": "der", "word_destination": "art", "selected": 0,
            },
            {
                "session_zid": beim_zid, "sentence_index": 2, "token_order": 0,
                "quotation": "Baum", "lemma": "Baum", "word_destination": "derevo", "selected": 0,
            },
        ],
    )
    assert adapter.update_word_selection(
        beim_zid, 0, 0, True, target_sentence_idx=1, target_lemma="bei", overview=True
    ) is True
    beim_init = _step724_cold_full_words(db_path, beim_zid)
    bei_row = [w for w in beim_init if w["lemma"] == "bei"][0]
    der_row = [w for w in beim_init if w["lemma"] == "der"][0]
    baum_beim = [w for w in beim_init if w["lemma"] == "Baum"][0]
    assert _step724_cold_overview_entries(db_path, beim_zid) == [(1, 0, "bei")]

    # 3a. Selected constituent (bei -> an + Delete)
    bei_del_res = desk.core_edit_save(
        beim_zid,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
             "column": "WordSource", "value": "an"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
             "column": "_delete", "value": True},
        ],
        cfg, paths, language="de",
    )
    bei_item = bei_del_res["deleted_rows"][0]
    assert bei_item["target_lemma"] == "an"
    assert bei_item["restore"][0]["id"] == bei_row["id"]
    assert bei_item["restore"][0].get("_overview_selected") is True
    assert _step724_cold_full_words(db_path, beim_zid) == [der_row, baum_beim]
    assert _step724_cold_overview_entries(db_path, beim_zid) == []

    desk.core_edit_save(
        beim_zid, [dict(bei_item, value=False)], cfg, paths, language="de",
        fingerprint=bei_del_res["fingerprint"],
    )
    an_row = dict(bei_row, lemma="an")
    assert _step724_cold_full_words(db_path, beim_zid) == [an_row, der_row, baum_beim]
    assert _step724_cold_overview_entries(db_path, beim_zid) == [(1, 0, "an")]

    # 3b. Unselected sibling (der -> dem + Delete) while an remains selected
    der_del_res = desk.core_edit_save(
        beim_zid,
        [
            {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der",
             "column": "WordSource", "value": "dem"},
            {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der",
             "column": "_delete", "value": True},
        ],
        cfg, paths, language="de",
    )
    der_item = der_del_res["deleted_rows"][0]
    assert der_item["target_lemma"] == "dem"
    assert der_item["restore"][0]["id"] == der_row["id"]
    assert der_item["restore"][0].get("_overview_selected") is not True
    assert _step724_cold_full_words(db_path, beim_zid) == [an_row, baum_beim]
    assert _step724_cold_overview_entries(db_path, beim_zid) == [(1, 0)]

    desk.core_edit_save(
        beim_zid, [dict(der_item, value=False)], cfg, paths, language="de",
        fingerprint=der_del_res["fingerprint"],
    )
    dem_row = dict(der_row, lemma="dem")
    assert _step724_cold_full_words(db_path, beim_zid) == [an_row, dem_row, baum_beim]
    assert _step724_cold_overview_entries(db_path, beim_zid) == [(1, 0, "an")]

    # 4. R2f Multiple independent deletions + ordinary Delete + unqualified group Delete
    _step722_seed_owner(
        adapter,
        multi_zid,
        [(1, 0, "Haus", "dom", 1), (2, 0, "Baum", "derevo", 0), (3, 0, "Wald", "les0", 0)],
    )
    multi_before = _step724_cold_full_words(db_path, multi_zid)
    m_res = desk.core_edit_save(
        multi_zid,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
             "column": "WordSource", "value": "Heim"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
             "column": "_delete", "value": True},
            {"row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
             "column": "WordSource", "value": "Buche"},
            {"row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
             "column": "_delete", "value": True},
            {"row_id": 2, "sentence_idx": 3, "token_order": 0, "target_lemma": "Wald",
             "column": "WordDestination", "value": "les1"},
        ],
        cfg, paths, language="de",
    )
    assert [d["target_lemma"] for d in m_res["deleted_rows"]] == ["Heim", "Buche"]
    assert [d["restore"][0]["id"] for d in m_res["deleted_rows"]] == [
        multi_before[0]["id"], multi_before[1]["id"]
    ]
    desk.core_edit_save(
        multi_zid,
        [dict(d, value=False) for d in m_res["deleted_rows"]],
        cfg, paths, language="de", fingerprint=m_res["fingerprint"],
    )
    assert _step724_cold_full_words(db_path, multi_zid) == [
        dict(multi_before[0], lemma="Heim"),
        dict(multi_before[1], lemma="Buche"),
        dict(multi_before[2], word_destination="les1"),
    ]

    # Ordinary qualified delete without rename preserves caller target_lemma casing ("heim")
    ord_del = desk.core_edit_save(
        multi_zid,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "heim",
          "column": "_delete", "value": True}],
        cfg, paths, language="de",
    )
    assert ord_del["deleted_rows"][0]["target_lemma"] == "heim"
    desk.core_edit_save(
        multi_zid, [dict(ord_del["deleted_rows"][0], value=False)], cfg, paths, language="de",
        fingerprint=ord_del["fingerprint"],
    )

    # Unqualified multi-sentence group delete NEVER gains first member's lemma
    _step722_seed_owner(
        adapter, grp_zid, [(1, 0, "Haus", "dom", 0), (2, 0, "Baum", "derevo", 0)]
    )
    grp_before = _step724_cold_full_words(db_path, grp_zid)
    grp_res = desk.core_edit_save(
        grp_zid,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
             "column": "WordSource", "value": "Heim"},
            {"row_id": 0, "token_order": 0, "column": "_delete", "value": True},
        ],
        cfg, paths, language="de",
    )
    grp_item = grp_res["deleted_rows"][0]
    assert "target_lemma" not in grp_item
    assert [r["lemma"] for r in grp_item["restore"]] == ["Heim", "Baum"]
    desk.core_edit_save(
        grp_zid, [dict(grp_item, value=False)], cfg, paths, language="de",
        fingerprint=grp_res["fingerprint"],
    )
    assert _step724_cold_full_words(db_path, grp_zid) == [
        dict(grp_before[0], lemma="Heim"),
        grp_before[1],
    ]

    # 5. R2g Pre-commit rejection of unrepresentable, blank, ambiguous, or colliding qualified inverses
    # 5a. Blank post-rename qualified delete fails before commit
    for blank_val in ("", "   "):
        grp_snap = _step724_cold_full_words(db_path, grp_zid)
        with pytest.raises(StructuredError) as blank_exc:
            desk.core_edit_save(
                grp_zid,
                [
                    {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                     "column": "WordSource", "value": blank_val},
                    {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                     "column": "_delete", "value": True},
                ],
                cfg, paths, language="de",
            )
        assert blank_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert _step724_cold_full_words(db_path, grp_zid) == grp_snap

    # 5b. Qualified multi-sentence group delete with one renamed member is unrepresentable -> reject
    _step722_seed_owner(
        adapter, dup_haus_zid, [(1, 0, "Haus", "dom1", 0), (2, 0, "Haus", "dom2", 0)]
    )
    dup_snap = _step724_cold_full_words(db_path, dup_haus_zid)
    with pytest.raises(StructuredError) as mgrp_exc:
        desk.core_edit_save(
            dup_haus_zid,
            [
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "WordSource", "value": "Heim"},
                {"row_id": 0, "token_order": 0, "target_lemma": "Haus",
                 "column": "_delete", "value": True},
            ],
            cfg, paths, language="de",
        )
    assert mgrp_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert _step724_cold_full_words(db_path, dup_haus_zid) == dup_snap

    # 5c. Intra-batch colliding inverses on shared Beim slot (delete + sibling renamed to deleted lemma,
    #     and two renamed deletions producing identical (s, t, norm_lemma)) -> reject before commit
    beim_snap = _step724_cold_full_words(db_path, beim_zid)
    beim_ov_snap = _step724_cold_overview_entries(db_path, beim_zid)
    for colliding_batch in (
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "an",
             "column": "WordSource", "value": "zu"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "an",
             "column": "_delete", "value": True},
            {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "dem",
             "column": "WordSource", "value": "zu"},
        ],
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "an",
             "column": "WordSource", "value": "zu"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "an",
             "column": "_delete", "value": True},
            {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "dem",
             "column": "WordSource", "value": "zu"},
            {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "dem",
             "column": "_delete", "value": True},
        ],
    ):
        with pytest.raises(StructuredError) as col_exc:
            desk.core_edit_save(beim_zid, colliding_batch, cfg, paths, language="de")
        assert col_exc.value.error_code == ErrorCode.INVALID_PAYLOAD, colliding_batch
        assert _step724_cold_full_words(db_path, beim_zid) == beim_snap
        assert _step724_cold_overview_entries(db_path, beim_zid) == beim_ov_snap


def _step723_p5_read_tsv_lemmas(tsv_path: Path) -> list[str]:
    import csv

    with open(tsv_path, "r", encoding="utf-8", newline="") as handle:
        rows = [r for r in csv.reader(handle, delimiter="\t") if r and not r[0].startswith("#")]
    assert len(rows) >= 1, f"Missing header row in {tsv_path}"
    headers = rows[0]
    lem_idx = headers.index("WordSource")
    return [r[lem_idx] for r in rows[1:]]


def test_step723_phase5_a6_beim_exact_overview_exports_and_flag_controls(tmp_path: Path) -> None:
    """Step 7.23 Phase 5 Task 5.1 (A6): Exact Overview constituent export, cold restore, & 4-flag controls."""
    cfg, paths, adapter = _make_sqlite_env(tmp_path)
    cfg.set("settings", "save_to_favorites_on_export", "true")
    cfg.set("settings", "send_to_anki_after_export", "false")
    cfg.set("settings", "favorites_prefix", "")
    fav_dir = tmp_path / "favorites"
    fav_dir.mkdir(parents=True, exist_ok=True)
    paths["favorites_dir"] = str(fav_dir)
    db_path = Path(paths["sqlite_db_path"])

    # 1. Valid sibling control: unique token Haus at (1, 1) exports 1 card explicitly and implicitly
    valid_zid = "20261226060100"
    adapter.save_session(
        session_zid=valid_zid,
        slug="valid-haus",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        sentences=[{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Dom."}],
        words=[
            {
                "sentence_index": 1, "token_order": 0, "quotation": "Das",
                "lemma": "das", "word_destination": "the", "selected": 0,
            },
            {
                "sentence_index": 1, "token_order": 1, "quotation": "Haus",
                "lemma": "Haus", "word_destination": "dom", "selected": 0,
            },
        ],
    )
    assert adapter.update_word_selection(
        valid_zid, 0, 1, True, target_sentence_idx=1, overview=True, target_lemma="Haus"
    ) is True
    v_exp = adapter.export_favorites(
        valid_zid,
        target_coordinates=[{"sentence_idx": 1, "token_order": 1, "target_lemma": "Haus"}],
        language="de",
        overview=True,
    )
    assert _step723_p5_read_tsv_lemmas(Path(v_exp["tsv"])) == ["Haus"]
    fresh_valid = SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=db_path)
    v_imp = fresh_valid.export_favorites(valid_zid, language="de", overview=True)
    assert _step723_p5_read_tsv_lemmas(Path(v_imp["tsv"])) == ["Haus"]
    assert all(w["selected"] == 0 for w in _step722_cold_words(db_path, valid_zid))

    # 2. A6 core: real Beim (bei + der at (1, 0)), unique Haus, second sentence (2, 0), tombstone s3, 4 flags in s4
    beim_zid = "20261226060101"
    adapter.save_session(
        session_zid=beim_zid,
        slug="beim-a6",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nAm Wald.\nStille.\nVier.",
        sentences=[
            {"sentence_index": 1, "sentence_source": "Beim Haus.", "sentence_destination": "At the house."},
            {"sentence_index": 2, "sentence_source": "Am Wald.", "sentence_destination": "At the forest."},
            {"sentence_index": 3, "sentence_source": "Stille.", "sentence_destination": "Silence."},
            {"sentence_index": 4, "sentence_source": "Vier.", "sentence_destination": "Four."},
        ],
        words=[
            {
                "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                "lemma": "bei", "word_destination": "at", "selected": 0,
            },
            {
                "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                "lemma": "der", "word_destination": "the", "selected": 0,
            },
            {
                "sentence_index": 1, "token_order": 1, "quotation": "Haus",
                "lemma": "Haus", "word_destination": "house", "selected": 0,
            },
            {
                "sentence_index": 2, "token_order": 0, "quotation": "Am",
                "lemma": "an", "word_destination": "on", "selected": 0,
            },
            {
                "sentence_index": 2, "token_order": 0, "quotation": "Am",
                "lemma": "der", "word_destination": "the2", "selected": 0,
            },
            {
                "sentence_index": 4, "token_order": 0, "quotation": "Nullw",
                "lemma": "nullw", "word_destination": "zero", "selected": 0,
            },
            {
                "sentence_index": 4, "token_order": 1, "quotation": "Childw",
                "lemma": "childonly", "word_destination": "child", "selected": 1,
            },
            {
                "sentence_index": 4, "token_order": 2, "quotation": "Ovw",
                "lemma": "ovonly", "word_destination": "ov", "selected": 0,
            },
            {
                "sentence_index": 4, "token_order": 3, "quotation": "Bothw",
                "lemma": "bothflag", "word_destination": "both", "selected": 1,
            },
        ],
    )
    # Set Overview flags for (4, 2) ovonly and (4, 3) bothflag, plus ONLY der at (1, 0)
    assert adapter.update_word_selection(
        beim_zid, 0, 2, True, target_sentence_idx=4, overview=True, target_lemma="ovonly"
    ) is True
    assert adapter.update_word_selection(
        beim_zid, 0, 3, True, target_sentence_idx=4, overview=True, target_lemma="bothflag"
    ) is True
    assert adapter.update_word_selection(
        beim_zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
    ) is True

    # Explicit 1-card Overview export of der at (1, 0)
    explicit_res = adapter.export_favorites(
        beim_zid,
        target_coordinates=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "der"}],
        language="de",
        overview=True,
    )
    assert _step723_p5_read_tsv_lemmas(Path(explicit_res["tsv"])) == ["der"]

    # Fresh adapter: clear s4 flags and run IMPLICIT Overview export (no targets) -> MUST be 1 card (der), NOT 2!
    fresh_adapter = SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=db_path)
    assert fresh_adapter.update_word_selection(
        beim_zid, 0, 2, False, target_sentence_idx=4, overview=True, target_lemma="ovonly"
    ) is True
    assert fresh_adapter.update_word_selection(
        beim_zid, 0, 3, False, target_sentence_idx=4, overview=True, target_lemma="bothflag"
    ) is True
    assert fresh_adapter.update_word_selection(beim_zid, 4, 1, False, overview=False) is True
    assert fresh_adapter.update_word_selection(beim_zid, 4, 3, False, overview=False) is True

    implicit_res = fresh_adapter.export_favorites(beim_zid, language="de", overview=True)
    assert _step723_p5_read_tsv_lemmas(Path(implicit_res["tsv"])) == ["der"]

    # Re-apply 4-flag controls on s4 and verify cold restore + non-mutation of _preloaded_bundle["words"]
    assert fresh_adapter.update_word_selection(
        beim_zid, 0, 2, True, target_sentence_idx=4, overview=True, target_lemma="ovonly"
    ) is True
    assert fresh_adapter.update_word_selection(
        beim_zid, 0, 3, True, target_sentence_idx=4, overview=True, target_lemma="bothflag"
    ) is True
    assert fresh_adapter.update_word_selection(beim_zid, 4, 1, True, overview=False) is True
    assert fresh_adapter.update_word_selection(beim_zid, 4, 3, True, overview=False) is True

    preloaded = fresh_adapter.db.get_session_bundle(beim_zid)
    assert preloaded is not None
    preloaded_sel_before = [
        (w["sentence_index"], w["token_order"], w["lemma"], w["selected"]) for w in preloaded["words"]
    ]
    restored_ov = fresh_adapter.restore_session(
        beim_zid, include_overview_selections=True, _preloaded_bundle=preloaded
    )
    preloaded_sel_after = [
        (w["sentence_index"], w["token_order"], w["lemma"], w["selected"]) for w in preloaded["words"]
    ]
    assert preloaded_sel_after == preloaded_sel_before, "restore_session mutated _preloaded_bundle['words'] in place!"

    sel_by_key = {
        (int(w["sentence_index"]), int(w["token_order"]), w["lemma"]): int(w["selected"])
        for w in restored_ov["words"]
    }
    assert sel_by_key[(1, 0, "der")] == 1
    assert sel_by_key[(1, 0, "bei")] == 0, f"A6 leak: bei widened in cold restore: {sel_by_key}"
    assert sel_by_key[(1, 1, "Haus")] == 0
    assert sel_by_key[(2, 0, "an")] == 0 and sel_by_key[(2, 0, "der")] == 0
    assert sel_by_key[(4, 0, "nullw")] == 0
    assert sel_by_key[(4, 1, "childonly")] == 1
    assert sel_by_key[(4, 2, "ovonly")] == 1
    assert sel_by_key[(4, 3, "bothflag")] == 1

    # Cold SQL verification: child flags untouched (0 for bei & der), tombstone sentence 3 preserved
    cold_words = _step722_cold_words(db_path, beim_zid)
    cold_sel = {(w["sentence_index"], w["token_order"], w["lemma"]): w["selected"] for w in cold_words}
    assert cold_sel[(1, 0, "bei")] == 0 and cold_sel[(1, 0, "der")] == 0
    with sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True) as ro_c:
        s3_exists = ro_c.execute(
            "SELECT sentence_source FROM sentences WHERE session_zid = ? AND sentence_index = 3;",
            (beim_zid,),
        ).fetchone()
        s3_words = ro_c.execute(
            "SELECT COUNT(*) FROM words WHERE session_zid = ? AND sentence_index = 3;",
            (beim_zid,),
        ).fetchone()[0]
    assert s3_exists == ("Stille.",) and s3_words == 0


def _step723_p5_build_pre_upgrade_db(db_path: Path, *, repo_migrations_dir: Path) -> KardenwortDB:
    """Create a genuine 18-migration pre-upgrade disposable DB without overview_selection_members."""
    import kardenwort_overview_membership as om

    pre_dir = db_path.parent / "pre_upgrade_migrations"
    pre_dir.mkdir(parents=True, exist_ok=True)
    for sql_f in sorted(repo_migrations_dir.glob("*.sql")):
        if sql_f.name == om.OVERVIEW_MEMBERS_MIGRATION:
            continue
        (pre_dir / sql_f.name).write_text(sql_f.read_text(encoding="utf-8"), encoding="utf-8")
    pre_db = KardenwortDB(
        db_path=db_path, migrations_dir=pre_dir, resolved_paths={"results_dir": db_path.parent / "res"}
    )
    pre_db.run_migrations()
    return pre_db


def test_step723_phase5_a6_migration_integrity_damaged_store_and_legacy_ro(tmp_path: Path) -> None:
    """Step 7.23 Phase 5 Tasks 5.2-5.3 (A6): Pre-upgrade RO, atomic migration, rollback, backup, & damaged refusal."""
    import shutil
    from kardenwort_db import QuerySecurityError
    import kardenwort_overview_membership as om

    repo_migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    pre_db_path = tmp_path / "pre_upgrade_disposable.db"
    pre_db = _step723_p5_build_pre_upgrade_db(pre_db_path, repo_migrations_dir=repo_migrations)
    z_hist = "20261226060401"
    pre_db.save_session_bundle(
        session={
            "zid": z_hist, "slug": "hist-beim", "source_language": "de", "target_language": "ru",
            "text_mode": "multi", "source_raw_text": "Beim Haus.\nStille.",
        },
        sentences=[
            {"sentence_index": 1, "sentence_source": "Beim Haus.", "sentence_destination": "At the house."},
            {"sentence_index": 2, "sentence_source": "Stille.", "sentence_destination": "Silence."},
        ],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "bei", "selected": 0},
            {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "der", "selected": 0},
            {"sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus", "selected": 0},
        ],
    )
    with pre_db.get_connection() as conn:
        conn.execute(
            "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected) "
            "VALUES (?, 1, 0, 1), (?, 1, 1, 1);",
            (z_hist, z_hist),
        )
    chk_conn = sqlite3.connect(str(pre_db_path))
    try:
        chk_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        chk_conn.close()

    # 1. Genuine pre-upgrade read-only DB performs ZERO DDL and keeps whole-slot semantics
    ro_env_dir = tmp_path / "ro_env"
    ro_env_dir.mkdir(parents=True, exist_ok=True)
    cfg, paths, _ = _make_sqlite_env(ro_env_dir)
    paths["sqlite_db_path"] = str(pre_db_path)
    cfg.set("storage", "sqlite_db_path", str(pre_db_path))
    ro_adapter = SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=pre_db_path, read_only=True)
    with ro_adapter.db.get_connection(read_only=True) as ro_c:
        assert om.inspect_overview_schema_state(ro_c) == om.SCHEMA_LEGACY_WHOLE_SLOT
        migs_before = [r[0] for r in ro_c.execute("SELECT filename FROM _migrations ORDER BY filename;").fetchall()]
        assert om.OVERVIEW_MEMBERS_MIGRATION not in migs_before
    ro_restored = ro_adapter.restore_session(z_hist, include_overview_selections=True)
    ro_sel = {(w["sentence_index"], w["token_order"], w["lemma"]): w["selected"] for w in ro_restored["words"]}
    assert ro_sel == {(1, 0, "bei"): 1, (1, 0, "der"): 1, (1, 1, "Haus"): 1}
    with ro_adapter.db.get_connection(read_only=True) as ro_c:
        tbls_after_ro = {
            r[0] for r in ro_c.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        }
        assert "overview_selection_members" not in tbls_after_ro

    # 2. Failed forward migration rolls back atomically leaving pre-upgrade DB usable
    fail_copy = tmp_path / "failed_mig_copy.db"
    shutil.copy2(pre_db_path, fail_copy)
    fault_mig_dir = tmp_path / "fault_migs"
    fault_mig_dir.mkdir()
    for sql_f in sorted(repo_migrations.glob("*.sql")):
        content = sql_f.read_text(encoding="utf-8")
        if sql_f.name == om.OVERVIEW_MEMBERS_MIGRATION:
            content += "\nSELECT * FROM nonexistent_table_forcing_atomic_rollback;\n"
        (fault_mig_dir / sql_f.name).write_text(content, encoding="utf-8")
    fail_db = KardenwortDB(
        db_path=fail_copy, migrations_dir=fault_mig_dir, resolved_paths={"results_dir": tmp_path / "fres"}
    )
    with pytest.raises(QueryExecutionError) as mig_err:
        fail_db.run_migrations()
    assert mig_err.value.error_code == "MIGRATION_FAILED"
    with sqlite3.connect(f"{fail_copy.resolve().as_uri()}?mode=ro", uri=True) as chk_c:
        assert om.inspect_overview_schema_state(chk_c) == om.SCHEMA_LEGACY_WHOLE_SLOT
        assert chk_c.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert chk_c.execute("SELECT COUNT(*) FROM words WHERE session_zid = ?;", (z_hist,)).fetchone()[0] == 3

    # 3. Clean atomic & repeatable upgrade + restart + backup snapshot/restore
    up_copy = tmp_path / "upgraded_copy.db"
    shutil.copy2(pre_db_path, up_copy)
    up_db = KardenwortDB(
        db_path=up_copy, migrations_dir=repo_migrations, resolved_paths={"results_dir": tmp_path / "ures"}
    )
    first_mig = up_db.run_migrations()
    assert om.OVERVIEW_MEMBERS_MIGRATION in first_mig["applied"]
    second_mig = up_db.run_migrations()
    assert second_mig["applied"] == []
    with up_db.get_connection(read_only=True) as up_ro:
        assert om.inspect_overview_schema_state(up_ro) == om.SCHEMA_UPGRADED
        assert up_ro.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert up_ro.execute("PRAGMA foreign_key_check;").fetchall() == []
        # Historical whole-slot rows preserved with member_count=0
        hist_rows = up_ro.execute(
            "SELECT sentence_index, token_order, selected, member_count FROM overview_selections "
            "WHERE session_zid = ? ORDER BY sentence_index, token_order;",
            (z_hist,),
        ).fetchall()
        assert [(r[0], r[1], r[2], r[3]) for r in hist_rows] == [(1, 0, 1, 0), (1, 1, 1, 0)]

    # Switch (1, 0) to partial der-only, restart fresh adapter, backup & verify backup copy
    up_paths = {**paths, "sqlite_db_path": str(up_copy)}
    up_cfg = configparser.ConfigParser(interpolation=None)
    up_cfg.read_dict({s: dict(cfg.items(s)) for s in cfg.sections()})
    up_cfg.set("storage", "sqlite_db_path", str(up_copy))
    up_adapter = SqliteStorageAdapter(config=up_cfg, resolved_paths=up_paths, db_path=up_copy)
    assert up_adapter.update_word_selection(
        z_hist, 0, 0, False, target_sentence_idx=1, overview=True, target_lemma="bei"
    ) is True
    snap_path = up_db.backup_snapshot(backup_dir=tmp_path / "backups", zid="20261226060499")
    snap_adapter = SqliteStorageAdapter(
        config=up_cfg,
        resolved_paths={**up_paths, "sqlite_db_path": str(snap_path)},
        db_path=snap_path,
        read_only=True,
    )
    snap_restored = snap_adapter.restore_session(z_hist, include_overview_selections=True)
    snap_sel = {(w["sentence_index"], w["token_order"], w["lemma"]): w["selected"] for w in snap_restored["words"]}
    assert snap_sel == {(1, 0, "bei"): 0, (1, 0, "der"): 1, (1, 1, "Haus"): 1}

    # 4. Older-writer stale-deselect: toggle ONLY selected=0 on partial parent -> reads empty, next write repairs!
    stale_copy = tmp_path / "stale_deselect.db"
    shutil.copy2(snap_path, stale_copy)
    with sqlite3.connect(str(stale_copy)) as raw_s:
        raw_s.execute(
            "UPDATE overview_selections SET selected = 0 "
            "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0;",
            (z_hist,),
        )
        raw_s.commit()
    stale_adapter = SqliteStorageAdapter(
        config=up_cfg, resolved_paths={**up_paths, "sqlite_db_path": str(stale_copy)}, db_path=stale_copy
    )
    stale_restored = stale_adapter.restore_session(z_hist, include_overview_selections=True)
    stale_sel = {(w["sentence_index"], w["token_order"], w["lemma"]): w["selected"] for w in stale_restored["words"]}
    assert stale_sel[(1, 0, "bei")] == 0 and stale_sel[(1, 0, "der")] == 0
    assert (1, 0) not in stale_adapter.get_overview_selection_coords(z_hist)
    # Next write to (1, 0) repairs member_count and removes stale detail row
    assert stale_adapter.update_word_selection(
        z_hist, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei"
    ) is True
    with stale_adapter.db.get_connection(read_only=True) as sr_c:
        p_row = sr_c.execute(
            "SELECT selected, member_count FROM overview_selections "
            "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0;",
            (z_hist,),
        ).fetchone()
        d_rows = sr_c.execute(
            "SELECT target_lemma FROM overview_selection_members "
            "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0;",
            (z_hist,),
        ).fetchall()
    assert (p_row[0], p_row[1]) == (1, 1) and [r[0] for r in d_rows] == ["bei"]

    # 5. Session purge (DELETE FROM sessions) cascades cleanly leaving ZERO orphan rows in overview_selection_members
    assert stale_adapter.db.delete_session(z_hist) is True
    with stale_adapter.db.get_connection(read_only=True) as sr_c:
        assert sr_c.execute(
            "SELECT COUNT(*) FROM overview_selections WHERE session_zid = ?;", (z_hist,)
        ).fetchone()[0] == 0
        assert sr_c.execute(
            "SELECT COUNT(*) FROM overview_selection_members WHERE session_zid = ?;", (z_hist,)
        ).fetchone()[0] == 0

    # 6. Damaged upgraded DB refusal matrix (INVALID_STATE without widening across all 9 corruption classes)
    z_tri = "20261226060402"
    tri_env_dir = tmp_path / "tri_env"
    tri_env_dir.mkdir(parents=True, exist_ok=True)
    tri_cfg, tri_paths, tri_ad = _make_sqlite_env(tri_env_dir)
    tri_base = Path(tri_paths["sqlite_db_path"])
    tri_ad.save_session(
        session_zid=z_tri,
        slug="tri-slot",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Tri.",
        sentences=[{"sentence_index": 1, "sentence_source": "Tri.", "sentence_destination": "Three."}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Tri", "lemma": "alpha", "selected": 0},
            {"sentence_index": 1, "token_order": 0, "quotation": "Tri", "lemma": "beta", "selected": 0},
            {"sentence_index": 1, "token_order": 0, "quotation": "Tri", "lemma": "gamma", "selected": 0},
            {"sentence_index": 1, "token_order": 1, "quotation": "Solo", "lemma": "solo", "selected": 0},
        ],
    )
    assert tri_ad.update_word_selection(z_tri, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="alpha")
    assert tri_ad.update_word_selection(z_tri, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="beta")
    assert tri_ad.update_word_selection(z_tri, 0, 1, True, target_sentence_idx=1, overview=True, target_lemma="solo")
    tri_chk = sqlite3.connect(str(tri_base))
    try:
        tri_chk.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        tri_chk.close()

    corruption_cases = (
        (
            "drop_one_of_two_details",
            lambda c: c.execute(
                "DELETE FROM overview_selection_members WHERE session_zid = ? AND target_lemma = 'beta';",
                (z_tri,),
            ),
        ),
        (
            "drop_all_details_on_partial",
            lambda c: c.execute(
                "DELETE FROM overview_selection_members WHERE session_zid = ?;",
                (z_tri,),
            ),
        ),
        (
            "extra_detail_on_whole_slot",
            lambda c: c.execute(
                "INSERT INTO overview_selection_members (session_zid, sentence_index, token_order, target_lemma) "
                "VALUES (?, 1, 1, 'solo');",
                (z_tri,),
            ),
        ),
        (
            "member_count_ge_len_w",
            lambda c: (
                c.execute(
                    "UPDATE overview_selections SET member_count = 3 "
                    "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0;",
                    (z_tri,),
                ),
                c.execute(
                    "INSERT INTO overview_selection_members (session_zid, sentence_index, token_order, target_lemma) "
                    "VALUES (?, 1, 0, 'gamma');",
                    (z_tri,),
                ),
            ),
        ),
        (
            "unnormalized_detail_lemma",
            lambda c: c.execute(
                "UPDATE overview_selection_members SET target_lemma = 'Alpha' "
                "WHERE session_zid = ? AND target_lemma = 'alpha';",
                (z_tri,),
            ),
        ),
        (
            "orphan_detail_without_parent",
            lambda c: (
                c.execute("PRAGMA foreign_keys = OFF;"),
                c.execute(
                    "INSERT INTO overview_selection_members (session_zid, sentence_index, token_order, target_lemma) "
                    "VALUES (?, 9, 9, 'ghost');",
                    (z_tri,),
                ),
            ),
        ),
        (
            "missing_members_table",
            lambda c: c.execute("DROP TABLE overview_selection_members;"),
        ),
        (
            "missing_parent_table",
            lambda c: (
                c.execute("PRAGMA foreign_keys = OFF;"),
                c.execute("DROP TABLE overview_selections;"),
            ),
        ),
        (
            "mismatched_migration_record",
            lambda c: c.execute(
                "DELETE FROM _migrations WHERE filename = ?;",
                (om.OVERVIEW_MEMBERS_MIGRATION,),
            ),
        ),
    )
    for label, corrupt_fn in corruption_cases:
        dmg_path = tmp_path / f"dmg_{label}.db"
        shutil.copy2(tri_base, dmg_path)
        with sqlite3.connect(str(dmg_path)) as raw_c:
            corrupt_fn(raw_c)
            raw_c.commit()
        dmg_ad = SqliteStorageAdapter(
            config=tri_cfg,
            resolved_paths={**tri_paths, "sqlite_db_path": str(dmg_path)},
            db_path=dmg_path,
            read_only=True,
        )
        with pytest.raises(StructuredError) as exc_info:
            dmg_ad.restore_session(z_tri, include_overview_selections=True)
        assert exc_info.value.error_code == ErrorCode.INVALID_STATE, (label, exc_info.value)
        with pytest.raises(StructuredError) as coords_exc:
            dmg_ad.get_overview_selection_coords(z_tri)
        assert coords_exc.value.error_code == ErrorCode.INVALID_STATE, (label, coords_exc.value)
        with pytest.raises(QuerySecurityError):
            dmg_w_db = KardenwortDB(db_path=dmg_path, resolved_paths={"results_dir": tmp_path / f"res_{label}"})
            dmg_w_db.save_session_bundle(
                session={"zid": z_tri, "slug": "tri-slot", "source_language": "de", "source_raw_text": "Tri."},
                words=[{"sentence_index": 1, "token_order": 0, "lemma": "alpha", "word_destination": "a"}],
                save_mode="sparse",
            )


def test_step723_phase5_a6_all_writers_undo_zero_index_and_normalization(tmp_path: Path) -> None:
    """Step 7.23 Phase 5 Tasks 5.3-5.4 (A6): All D4 word writers, Undo, sparse, 0->1, NFC/sigma, & bounded queries."""
    from kardenwort_bundle_contracts import SAVE_MODE_REPLACE, SAVE_MODE_SPARSE
    from kardenwort_db import QuerySecurityError
    import kardenwort_overview_membership as om

    cfg, paths, adapter = _make_sqlite_env(tmp_path)
    db = adapter.db
    db_path = Path(paths["sqlite_db_path"])
    zid = "20261226060501"

    def _slot_raw(s_idx: int, t_ord: int, target_zid: str = zid) -> tuple[Any, list[str]]:
        with db.get_connection(read_only=True) as ro_c:
            p = ro_c.execute(
                "SELECT selected, member_count FROM overview_selections "
                "WHERE session_zid = ? AND sentence_index = ? AND token_order = ?;",
                (target_zid, s_idx, t_ord),
            ).fetchone()
            ds = [
                r[0]
                for r in ro_c.execute(
                    "SELECT target_lemma FROM overview_selection_members "
                    "WHERE session_zid = ? AND sentence_index = ? AND token_order = ? ORDER BY target_lemma ASC;",
                    (target_zid, s_idx, t_ord),
                ).fetchall()
            ]
        return ((p[0], p[1]) if p is not None else None), ds

    adapter.save_session(
        session_zid=zid,
        slug="writers-beim",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nIm Wald.",
        sentences=[
            {"sentence_index": 1, "sentence_source": "Beim Haus.", "sentence_destination": "S1"},
            {"sentence_index": 2, "sentence_source": "Im Wald.", "sentence_destination": "S2"},
        ],
        words=[
            {
                "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                "lemma": "bei", "word_destination": "at", "selected": 0,
            },
            {
                "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                "lemma": "der", "word_destination": "the", "selected": 0,
            },
            {
                "sentence_index": 1, "token_order": 1, "quotation": "Haus",
                "lemma": "Haus", "word_destination": "house", "selected": 0,
            },
            {
                "sentence_index": 2, "token_order": 0, "quotation": "Im",
                "lemma": "in", "word_destination": "in", "selected": 0,
            },
            {
                "sentence_index": 2, "token_order": 0, "quotation": "Im",
                "lemma": "dem", "word_destination": "the2", "selected": 0,
            },
        ],
    )

    # 1. Exact toggle cycle on (1, 0): empty -> der -> whole (bei+der) -> partial bei -> empty
    assert adapter.update_word_selection(zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der")
    assert _slot_raw(1, 0) == ((1, 1), ["der"])
    assert adapter.update_word_selection(zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei")
    assert _slot_raw(1, 0) == ((1, 0), [])
    assert adapter.update_word_selection(zid, 0, 0, False, target_sentence_idx=1, overview=True, target_lemma="der")
    assert _slot_raw(1, 0) == ((1, 1), ["bei"])
    assert adapter.update_word_selection(zid, 0, 0, False, target_sentence_idx=1, overview=True, target_lemma="bei")
    assert _slot_raw(1, 0) == ((0, 0), [])

    # 2. Delete selected der -> surviving bei stays unselected -> Undo der restores ONLY der
    assert adapter.update_word_selection(zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der")
    del_der = desk.core_edit_save(
        zid,
        [{"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der", "column": "_delete", "value": True}],
        cfg, paths, language="de",
    )
    assert _slot_raw(1, 0) == ((0, 0), [])
    assert del_der["deleted_rows"][0]["restore"][0].get("_overview_selected") is True
    desk.core_edit_save(
        zid,
        [{"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der", "column": "_delete", "value": False,
          "restore": del_der["deleted_rows"][0]["restore"]}],
        cfg, paths, language="de",
    )
    assert _slot_raw(1, 0) == ((1, 1), ["der"])

    # 3. Delete UNSELECTED bei while der is selected -> Undo bei MUST NOT widen bei into Overview!
    del_bei = desk.core_edit_save(
        zid,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "column": "_delete", "value": True}],
        cfg, paths, language="de",
    )
    assert _slot_raw(1, 0) == ((1, 0), [])  # der is sole survivor -> whole slot (member_count=0)
    assert not del_bei["deleted_rows"][0]["restore"][0].get("_overview_selected")
    desk.core_edit_save(
        zid,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "column": "_delete", "value": False,
          "restore": del_bei["deleted_rows"][0]["restore"]}],
        cfg, paths, language="de",
    )
    assert _slot_raw(1, 0) == ((1, 1), ["der"])

    # 4. Direct delete_word & insert_word/insert_words & SAVE_MODE_SPARSE never widen sole selected survivor!
    bei_id = [w["id"] for w in db.get_words_by_session(zid) if w["sentence_index"] == 1 and w["lemma"] == "bei"][0]
    assert db.delete_word(bei_id) is True
    assert _slot_raw(1, 0) == ((1, 0), [])
    # Direct insert_word adds unselected sibling -> der stays selected, new sibling stays unselected
    new_bei_id = db.insert_word({
        "session_zid": zid, "sentence_index": 1, "token_order": 0,
        "quotation": "Beim", "lemma": "bei", "word_destination": "at", "selected": 0,
    })
    assert new_bei_id > 0 and _slot_raw(1, 0) == ((1, 1), ["der"])
    # Colliding normalized insert rejected BEFORE effects
    with pytest.raises(QuerySecurityError) as ins_col:
        db.insert_word({
            "session_zid": zid, "sentence_index": 1, "token_order": 0,
            "quotation": "Beim", "lemma": "DER", "word_destination": "dup", "selected": 0,
        })
    assert ins_col.value.error_code == "INVALID_STATE"
    # Direct delete_word + SAVE_MODE_SPARSE sibling insert -> zero widening
    assert db.delete_word(new_bei_id) is True
    assert _slot_raw(1, 0) == ((1, 0), [])
    db.save_session_bundle(
        session={"zid": zid, "slug": "writers-beim", "source_language": "de"},
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "bei", "word_destination": "at"}],
        save_mode=SAVE_MODE_SPARSE,
    )
    assert _slot_raw(1, 0) == ((1, 1), ["der"])

    # 5. Direct update_word (rename AND cross-slot move) + batch_update_words + Save rename+select
    der_id = [w["id"] for w in db.get_words_by_session(zid) if w["sentence_index"] == 1 and w["lemma"] == "der"][0]
    assert db.update_word(der_id, {"lemma": "das"}) is True
    assert _slot_raw(1, 0) == ((1, 1), ["das"])
    # Rename back via batch_update_words
    assert db.batch_update_words(zid, [{"id": der_id, "updates": {"lemma": "der"}}]) == 1
    assert _slot_raw(1, 0) == ((1, 1), ["der"])
    # Colliding rename rejected before effects
    with pytest.raises(QuerySecurityError) as ren_col:
        db.update_word(der_id, {"lemma": "BEI"})
    assert ren_col.value.error_code == "INVALID_STATE"
    assert _slot_raw(1, 0) == ((1, 1), ["der"])

    # Move selected der from (1, 0) into occupied (2, 0) where neither (in, dem) is selected -> carries der!
    assert db.update_word(der_id, {"sentence_index": 2, "token_order": 0}) is True
    assert _slot_raw(1, 0) == ((0, 0), [])
    assert _slot_raw(2, 0) == ((1, 1), ["der"])

    # Save batch: inline rename + select_overview on same word in one batch carries updated lemma
    haus_id = [w["id"] for w in db.get_words_by_session(zid) if w["sentence_index"] == 1 and w["lemma"] == "Haus"][0]
    desk.core_edit_save(
        zid,
        [
            {
                "row_id": 0, "word_id": haus_id, "sentence_idx": 1,
                "token_order": 1, "column": "WordSource", "value": "Hause",
            },
            {
                "row_id": 0, "word_id": haus_id, "sentence_idx": 1,
                "token_order": 1, "overview": True, "column": "DeskSelected", "value": "1",
            },
        ],
        cfg, paths, language="de",
    )
    assert _slot_raw(1, 1) == ((1, 0), [])

    # Move UNSELECTED bei from (1, 0) into sole-selected (1, 1) Hause -> Hause stays selected, bei stays unselected!
    bei_id2 = [w["id"] for w in db.get_words_by_session(zid) if w["sentence_index"] == 1 and w["lemma"] == "bei"][0]
    assert db.update_word(bei_id2, {"sentence_index": 1, "token_order": 1}) is True
    assert _slot_raw(1, 0) == (None, [])  # empty slot pruned
    assert _slot_raw(1, 1) == ((1, 1), ["hause"])

    # Direct delete_sentence removes sentence 2 and cascades overview_selection_members
    assert db.delete_sentence(zid, 2) is True
    assert _slot_raw(2, 0) == (None, [])

    # SAVE_MODE_REPLACE exact slot preservation vs explicit empty clear
    assert db.update_word(bei_id2, {"quotation": "Haus"}) is True
    cur_bundle = db.get_session_bundle(zid)
    assert cur_bundle is not None
    db.save_session_bundle(
        session=cur_bundle["session"],
        sentences=cur_bundle["sentences"],
        words=cur_bundle["words"],
        save_mode=SAVE_MODE_REPLACE,
    )
    assert _slot_raw(1, 1) == ((1, 1), ["hause"])
    db.save_session_bundle(
        session={**cur_bundle["session"], "source_raw_text": ""},
        sentences=[],
        words=[],
        save_mode=SAVE_MODE_REPLACE,
    )
    assert _slot_raw(1, 1) == (None, [])

    # 6. Legacy zero-to-one promotion preserves exact partial details (parent 0->1, details 0->1, delete parent 0 last)
    z_zero = "20261226060502"
    db.save_session_bundle(
        session={"zid": z_zero, "slug": "zero-beim", "source_language": "de", "source_raw_text": "Beim."},
        sentences=[{"sentence_index": 0, "sentence_source": "Beim."}],
        words=[
            {"sentence_index": 0, "token_order": 0, "quotation": "Beim", "lemma": "bei", "selected": 0},
            {"sentence_index": 0, "token_order": 0, "quotation": "Beim", "lemma": "der", "selected": 0},
        ],
    )
    with db.get_connection() as conn:
        om.toggle_overview_member(conn, z_zero, 0, 0, "der", True)
    assert _slot_raw(0, 0, target_zid=z_zero) == ((1, 1), ["der"])
    adapt_res = adapter.adapt_legacy_zero_index_session(z_zero)
    assert adapt_res["adapted"] is True and adapt_res["mode"] == "promote"
    assert _slot_raw(0, 0, target_zid=z_zero) == (None, [])
    assert _slot_raw(1, 0, target_zid=z_zero) == ((1, 1), ["der"])

    # Conflicting destination at sentence_index=1 in overview_selections rejects atomically without partial writes
    z_zero_conf = "20261226060503"
    db.save_session_bundle(
        session={"zid": z_zero_conf, "slug": "zero-conf", "source_language": "de", "source_raw_text": "Beim."},
        sentences=[
            {"sentence_index": 0, "sentence_source": "Beim."},
            {"sentence_index": 1, "sentence_source": "Beim."},
        ],
        words=[
            {"sentence_index": 0, "token_order": 0, "quotation": "Beim", "lemma": "bei", "selected": 0},
            {"sentence_index": 0, "token_order": 0, "quotation": "Beim", "lemma": "der", "selected": 0},
        ],
    )
    with db.get_connection() as conn:
        om.toggle_overview_member(conn, z_zero_conf, 0, 0, "der", True)
        om.insert_overview_selections(conn, z_zero_conf, [(1, 0)], require_table=True)
    with pytest.raises(StructuredError) as conf_exc:
        adapter.adapt_legacy_zero_index_session(z_zero_conf)
    assert conf_exc.value.error_code == ErrorCode.INVALID_STATE
    assert _slot_raw(0, 0, target_zid=z_zero_conf) == ((1, 1), ["der"])

    # 7. Legacy NFC+NFD colliding slot stays readable as whole slot; targeted write rejected; Greek final sigma works
    z_norm = "20261226060504"
    nfc_u = "\u00fcber"
    nfd_u = "u\u0308ber"
    greek_sigma = "\u03bb\u03cc\u03b3\u03bf\u03c2"
    db.save_session_bundle(
        session={"zid": z_norm, "slug": "norm-slot", "source_language": "de", "source_raw_text": "Über logos."},
        sentences=[{"sentence_index": 1, "sentence_source": "Über logos."}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Über", "lemma": nfc_u, "selected": 0},
            {"sentence_index": 1, "token_order": 1, "quotation": "logos", "lemma": greek_sigma, "selected": 0},
            {"sentence_index": 1, "token_order": 1, "quotation": "logos", "lemma": "extra", "selected": 0},
        ],
    )
    # Seed legacy colliding NFD sibling directly into words + whole-slot overview_selections (member_count=0)
    with sqlite3.connect(str(db_path)) as raw_c:
        raw_c.execute(
            "INSERT INTO words (session_zid, sentence_index, token_order, quotation, lemma, selected) "
            "VALUES (?, 1, 0, 'Über', ?, 0);",
            (z_norm, nfd_u),
        )
        raw_c.execute(
            "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected, member_count) "
            "VALUES (?, 1, 0, 1, 0);",
            (z_norm,),
        )
        raw_c.commit()
    norm_restored = adapter.restore_session(z_norm, include_overview_selections=True)
    slot0_sels = [w["selected"] for w in norm_restored["words"] if w["token_order"] == 0]
    assert slot0_sels == [1, 1]  # readable as whole slot!
    with pytest.raises(StructuredError) as targ_col:
        adapter.update_word_selection(z_norm, 0, 0, False, target_sentence_idx=1, overview=True, target_lemma=nfc_u)
    assert targ_col.value.error_code == ErrorCode.INVALID_STATE
    # Greek final sigma partial selection round-trips cleanly via canonical key
    assert adapter.update_word_selection(
        z_norm, 0, 1, True, target_sentence_idx=1, overview=True, target_lemma=greek_sigma
    ) is True
    assert _slot_raw(1, 1, target_zid=z_norm) == ((1, 1), [greek_sigma])

    # 8. Bounded O(1) query count for batched reads over 25 partial shared slots + pair-summary coords check
    z_batch = "20261226060505"
    batch_words = []
    for t_i in range(25):
        batch_words.append({
            "sentence_index": 1, "token_order": t_i, "quotation": f"T{t_i}", "lemma": f"a{t_i}", "selected": 0,
        })
        batch_words.append({
            "sentence_index": 1, "token_order": t_i, "quotation": f"T{t_i}", "lemma": f"b{t_i}", "selected": 0,
        })
    db.save_session_bundle(
        session={"zid": z_batch, "slug": "batch-25", "source_language": "de", "source_raw_text": "Batch."},
        sentences=[{"sentence_index": 1, "sentence_source": "Batch."}],
        words=batch_words,
    )
    with db.get_connection() as conn:
        for t_i in range(25):
            om.toggle_overview_member(conn, z_batch, 1, t_i, f"b{t_i}", True)
    traced_sql: list[str] = []
    with db.get_connection(read_only=True) as ro_c:
        ro_c.set_trace_callback(traced_sql.append)
        batched_map = om.read_session_overview_membership(ro_c, z_batch)
        ro_c.set_trace_callback(None)
    assert len(batched_map) == 25 and all(batched_map[(1, t_i)] == frozenset({f"b{t_i}"}) for t_i in range(25))
    assert len(traced_sql) <= 6, f"Expected O(1) <= 6 queries, executed {len(traced_sql)}: {traced_sql}"
    coords_summary = adapter.get_overview_selection_coords(z_batch)
    assert coords_summary == {(1, t_i) for t_i in range(25)}
    assert all(isinstance(c, tuple) and len(c) == 2 for c in coords_summary)


def test_step723_phase8a_spec_w1_code3_code4_overview_direct_adapter_and_router_download(
    tmp_path: Path,
) -> None:
    """Step 7.23 Phase 8A (SPEC-W1/CODE-3, CODE-4): Direct update_word_selection parity & StorageRouter download."""
    from kardenwort_controller import ControllerRequestHandler
    from kardenwort_desk import ErrorCode, StorageRouter, StructuredError

    cfg, paths, adapter = _make_sqlite_env(tmp_path)
    db = adapter.db
    beim_zid = "20261226210401"
    adapter.save_session(
        session_zid=beim_zid,
        slug="beim-w1-c4",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nKatze.",
        sentences=[
            {"sentence_index": 1, "sentence_source": "Beim Haus.", "sentence_destination": "U doma."},
            {"sentence_index": 2, "sentence_source": "Katze.", "sentence_destination": "Koshka."},
        ],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "bei", "word_destination": "u"},
            {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "der", "word_destination": "etot"},
            {"sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus", "word_destination": "dom"},
            {"sentence_index": 2, "token_order": 0, "quotation": "Katze", "lemma": "Katze", "word_destination": "kot"},
        ],
    )
    der_id = [w["id"] for w in db.get_words_by_session(beim_zid) if w["lemma"] == "der"][0]

    # 1. SPEC-W1 / CODE-3: Direct update_word_selection on ambiguous shared slot MUST fail closed without widening
    with pytest.raises(StructuredError) as amb_exc:
        adapter.update_word_selection(beim_zid, 1, 0, True, overview=True)
    assert amb_exc.value.error_code == ErrorCode.INVALID_STATE
    assert adapter.get_overview_selection_coords(beim_zid) == set()
    assert adapter.get_overview_selection_entries(beim_zid) == []

    # Targeted calls on shared slot succeed precisely by target_lemma or word_id
    assert adapter.update_word_selection(beim_zid, 1, 0, True, overview=True, target_lemma="der") is True
    assert adapter.get_overview_selection_entries(beim_zid) == [(1, 0, "der")]
    assert adapter.update_word_selection(beim_zid, 1, 0, False, overview=True, word_id=der_id) is True
    assert adapter.get_overview_selection_entries(beim_zid) == []

    # Valid unambiguous unique-slot siblings stay preserved
    assert adapter.update_word_selection(beim_zid, 0, 1, True) is True
    assert adapter.update_word_selection(beim_zid, 2, 0, True, overview=True) is True
    assert adapter.update_word_selection(beim_zid, 1, 0, True, overview=True, target_lemma="der") is True
    expected_entries = [(1, 0, "der"), (1, 1), (2, 0)]
    assert adapter.get_overview_selection_entries(beim_zid) == expected_entries

    # 2. CODE-4: StorageRouter forwards build_download_transfer_snapshot preserving exact partial v4 entries
    router = StorageRouter(config=cfg, resolved_paths=paths)
    router_snap = router.build_download_transfer_snapshot(beim_zid)
    assert router_snap["overview_selection_coords"] == expected_entries
    meta_comment = ControllerRequestHandler._build_download_meta_line(
        router, router_snap, router_snap["headers"], router_snap["data_rows"]
    )
    assert '"version":4' in meta_comment and '"target_lemmas":["der"]' in meta_comment

    # Fallback _read_sqlite_download_snapshot (without build_download_transfer_snapshot) uses entries, not coords
    class _EntriesOnlyAdapter:
        def __init__(self, inner):
            self._inner = inner
            self.db = inner.db

        def restore_session(self, *args, **kwargs):
            return self._inner.restore_session(*args, **kwargs)

        def get_overview_selection_entries(self, *args, **kwargs):
            return self._inner.get_overview_selection_entries(*args, **kwargs)

        def get_overview_selection_coords(self, *args, **kwargs):
            return self._inner.get_overview_selection_coords(*args, **kwargs)

    wrapper = _EntriesOnlyAdapter(adapter)
    with db.get_connection(read_only=True) as conn:
        fb_snap = ControllerRequestHandler._read_sqlite_download_snapshot(db, wrapper, beim_zid, conn)
    assert fb_snap["overview_selection_coords"] == expected_entries


def _save_admission_seed_haus_baum_sqlite(tmp_path: Path, zid: str = "20261228100101"):
    cfg, paths, adapter, db_path = _step722_make_sqlite_env(tmp_path)
    _step722_seed_owner(
        adapter,
        zid,
        [(1, 0, "Haus", "dom", 1), (2, 0, "Baum", "derevo", 0)],
    )
    assert adapter.update_word_selection(zid, 0, 0, True, target_sentence_idx=1, overview=True) is True
    return cfg, paths, adapter, db_path, zid


def test_save_admission_f1_sqlite_blank_and_whitespace_lemma_rejected(tmp_path: Path) -> None:
    """F1 SQLite: Clearing or whitespace-only lemma without Delete fails atomically with INVALID_PAYLOAD."""
    for idx, bad_val in enumerate(("", "   ", "\ufeff", "\u0085", "\u00a0")):
        sub = tmp_path / f"f1_{idx}"
        sub.mkdir()
        cfg, paths, _adapter, db_path, zid = _save_admission_seed_haus_baum_sqlite(sub, f"202612281001{idx:02d}")
        before_words = _step724_cold_full_words(db_path, zid)
        before_ov = _step724_cold_overview_entries(db_path, zid)

        batch = [
            {
                "row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                "column": "WordDestination", "value": "should-rollback",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordSource", "value": bad_val,
            },
        ]
        with pytest.raises(StructuredError) as exc_info:
            desk.core_edit_save(zid, batch, cfg, paths, language="de")
        assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD, (bad_val, exc_info.value.error_code)
        assert _step724_cold_full_words(db_path, zid) == before_words
        assert _step724_cold_overview_entries(db_path, zid) == before_ov


def test_save_admission_f2_sqlite_invalid_selection_preserves_selected(tmp_path: Path) -> None:
    """F2 SQLite: Unknown text, unsupported numbers, whitespace, and non-scalar selection writes fail closed."""
    invalid_values: list[Any] = ["oops", 2, -1, 1.0, "   ", [], {}, None]
    for idx, bad_val in enumerate(invalid_values):
        sub = tmp_path / f"f2_{idx}"
        sub.mkdir()
        cfg, paths, _adapter, db_path, zid = _save_admission_seed_haus_baum_sqlite(sub, f"202612281002{idx:02d}")
        before_words = _step724_cold_full_words(db_path, zid)
        before_ov = _step724_cold_overview_entries(db_path, zid)
        assert before_words[0]["selected"] == 1 and before_words[1]["selected"] == 0

        delta = {
            "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
            "column": "DeskSelected", "value": bad_val,
        }
        with pytest.raises(StructuredError) as exc_info:
            desk.core_edit_save(zid, [delta], cfg, paths, language="de")
        assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD, (bad_val, exc_info.value.error_code)
        after_words = _step724_cold_full_words(db_path, zid)
        assert after_words == before_words
        assert after_words[0]["selected"] == 1
        assert _step724_cold_overview_entries(db_path, zid) == before_ov


def test_save_admission_f1_f2_sqlite_valid_controls(tmp_path: Path) -> None:
    """F1/F2 SQLite positive controls: valid selection domain, empty translation clear, and valid rename."""
    cfg, paths, _adapter, db_path, zid = _save_admission_seed_haus_baum_sqlite(tmp_path, "20261228100300")
    for clear_val in ("", 0, False, "0", "false", " FALSE "):
        desk.core_edit_save(
            zid,
            [{
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "DeskSelected", "value": clear_val,
            }],
            cfg,
            paths,
            language="de",
        )
        words = _step724_cold_full_words(db_path, zid)
        assert words[0]["selected"] == 0 and words[1]["selected"] == 0
        desk.core_edit_save(
            zid,
            [{
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "DeskSelected", "value": "1",
            }],
            cfg,
            paths,
            language="de",
        )
        assert _step724_cold_full_words(db_path, zid)[0]["selected"] == 1

    for set_val in (1, True, "1", "true", " TRUE "):
        desk.core_edit_save(
            zid,
            [{
                "row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                "column": "DeskSelected", "value": set_val,
            }],
            cfg,
            paths,
            language="de",
        )
        assert _step724_cold_full_words(db_path, zid)[1]["selected"] == 1

    desk.core_edit_save(
        zid,
        [
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordSource", "value": "Heim",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordDestination", "value": "",
            },
        ],
        cfg,
        paths,
        language="de",
    )
    final_words = _step724_cold_full_words(db_path, zid)
    assert [(w["lemma"], w["word_destination"]) for w in final_words] == [("Heim", ""), ("Baum", "derevo")]


def test_save_admission_f7_sqlite_unicode_boundary_consecutive_rename(tmp_path: Path) -> None:
    """F7 SQLite: Leading U+FEFF and U+0085 normalize identically on write and subsequent target lookup."""
    for idx, padded in enumerate(("\ufeffHeim", "\u0085Heim", " Heim ")):
        sub = tmp_path / f"f7_{idx}"
        sub.mkdir()
        cfg, paths, _adapter, db_path, zid = _save_admission_seed_haus_baum_sqlite(sub, f"202612281007{idx:02d}")
        res1 = desk.core_edit_save(
            zid,
            [{
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordSource", "value": padded,
            }],
            cfg,
            paths,
            language="de",
        )
        assert res1["status"] == "success"
        after_first = _step724_cold_full_words(db_path, zid)
        assert after_first[0]["lemma"] == "Heim", (ascii(padded), ascii(after_first[0]["lemma"]))
        assert after_first[1]["lemma"] == "Baum"

        res2 = desk.core_edit_save(
            zid,
            [{
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                "column": "WordSource", "value": "Villa",
            }],
            cfg,
            paths,
            language="de",
        )
        assert res2["status"] == "success"
        after_second = _step724_cold_full_words(db_path, zid)
        assert [w["lemma"] for w in after_second] == ["Villa", "Baum"]


def test_save_admission_f8_sqlite_duplicate_ordinary_assignment_rejected(tmp_path: Path) -> None:
    """F8 SQLite: Repeated assignments to one resolved ordinary text cell fail atomically with INVALID_PAYLOAD."""
    cases = [
        ("differing", "WordSource", "Heim", "WordSource", "Hof"),
        ("equal", "WordSource", "Heim", "WordSource", "Heim"),
        ("alias", "WordSource", "Heim", "lemma", "Hof"),
    ]
    for idx, (label, col1, val1, col2, val2) in enumerate(cases):
        sub = tmp_path / f"f8_{idx}"
        sub.mkdir()
        cfg, paths, _adapter, db_path, zid = _save_admission_seed_haus_baum_sqlite(sub, f"202612281008{idx:02d}")
        before_words = _step724_cold_full_words(db_path, zid)
        batch = [
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": col1, "value": val1,
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": col2, "value": val2,
            },
        ]
        with pytest.raises(StructuredError) as exc_info:
            desk.core_edit_save(zid, batch, cfg, paths, language="de")
        assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD, (label, exc_info.value.error_code)
        assert _step724_cold_full_words(db_path, zid) == before_words


def test_save_admission_f9_sqlite_non_string_text_types_rejected(tmp_path: Path) -> None:
    """F9 SQLite: Non-string lemma and translation values return INVALID_PAYLOAD without coercion or driver error."""
    bad_cases: list[tuple[str, Any, bool]] = [
        ("WordSource", False, False),
        ("WordSource", False, True),
        ("WordSource", {}, False),
        ("WordSource", 123, False),
        ("WordSource", None, False),
        ("WordDestination", {}, False),
        ("WordDestination", False, False),
        ("WordDestination", ["a"], False),
    ]
    for idx, (col, bad_val, with_overview) in enumerate(bad_cases):
        sub = tmp_path / f"f9_{idx}"
        sub.mkdir()
        cfg, paths, adapter, db_path = _step722_make_sqlite_env(sub)
        zid = f"202612281009{idx:02d}"
        _step722_seed_owner(adapter, zid, [(1, 0, "Haus", "dom", 1), (2, 0, "Baum", "derevo", 0)])
        if with_overview:
            assert adapter.update_word_selection(zid, 0, 0, True, target_sentence_idx=1, overview=True) is True
        before_words = _step724_cold_full_words(db_path, zid)
        batch = [
            {
                "row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                "column": "WordDestination", "value": "must-not-commit",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": col, "value": bad_val,
            },
        ]
        with pytest.raises(StructuredError) as exc_info:
            desk.core_edit_save(zid, batch, cfg, paths, language="de")
        assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD, (col, bad_val, exc_info.value.error_code)
        assert _step724_cold_full_words(db_path, zid) == before_words


def _save_admission_seed_beim_sqlite(tmp_path: Path, zid: str = "20261228101001"):
    cfg, paths, adapter, db_path = _step722_make_sqlite_env(tmp_path)
    adapter.save_session(
        session_zid=zid,
        slug=f"beim-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nDer Baum.",
        sentences=[
            {
                "session_zid": zid, "sentence_index": 1,
                "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
            },
            {
                "session_zid": zid, "sentence_index": 2,
                "sentence_source": "Der Baum.", "sentence_destination": "Derevo.",
            },
        ],
        words=[
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "bei",
                "word_destination": "u", "selected": 1,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "der",
                "word_destination": "etot", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 2, "token_order": 0,
                "quotation": "Baum", "inflected_form": "Baum", "lemma": "Baum",
                "word_destination": "derevo", "selected": 0,
            },
        ],
    )
    return cfg, paths, adapter, db_path, zid


def test_save_admission_f10_sqlite_word_id_contradiction_and_undo_restore_collision(tmp_path: Path) -> None:
    """F10 SQLite: Stale word_id fails closed on name reuse; Undo-restore colliding with reassigned sibling is 409."""
    # Part A: Stale word_id contradiction on Edit, Delete, Child Selection, and Overview Selection
    sub_a = tmp_path / "f10_id"
    sub_a.mkdir()
    cfg_a, paths_a, adapter_a, db_a, zid_a = _save_admission_seed_beim_sqlite(sub_a, "20261228101010")
    assert adapter_a.update_word_selection(zid_a, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der")
    words_0 = _step724_cold_full_words(db_a, zid_a)
    id_bei, id_der = words_0[0]["id"], words_0[1]["id"]

    # Window A renames bei (word 1) -> neben, then der (word 2) -> bei
    desk.core_edit_save(
        zid_a,
        [{
            "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "WordSource", "value": "neben",
        }],
        cfg_a,
        paths_a,
        language="de",
    )
    desk.core_edit_save(
        zid_a,
        [{
            "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "der", "column": "WordSource", "value": "bei",
        }],
        cfg_a,
        paths_a,
        language="de",
    )
    snapshot_words = _step724_cold_full_words(db_a, zid_a)
    snapshot_ov = _step724_cold_overview_entries(db_a, zid_a)
    assert [(w["id"], w["lemma"]) for w in snapshot_words[:2]] == [(id_bei, "neben"), (id_der, "bei")]
    assert snapshot_ov == [(1, 0, "bei")]

    stale_deltas = [
        {
            "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "WordDestination", "value": "wrong-edit",
        },
        {
            "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "_delete", "value": True,
        },
        {
            "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "DeskSelected", "value": "",
        },
        {
            "row_id": 0, "word_id": id_bei, "sentence_idx": 0, "target_sentence_idx": 1,
            "token_order": 0, "overview": True, "target_lemma": "bei",
            "column": "DeskSelected", "value": "",
        },
    ]
    for stale_delta in stale_deltas:
        with pytest.raises(StructuredError) as exc_info:
            desk.core_edit_save(zid_a, [stale_delta], cfg_a, paths_a, language="de")
        assert exc_info.value.error_code in (ErrorCode.ROW_STALE, ErrorCode.INVALID_PAYLOAD), (
            stale_delta, exc_info.value.error_code
        )
        assert _step724_cold_full_words(db_a, zid_a) == snapshot_words
        assert _step724_cold_overview_entries(db_a, zid_a) == snapshot_ov

    # Fresh correctly targeted control mutates ONLY word 2 (id_der, now 'bei')
    desk.core_edit_save(
        zid_a,
        [{
            "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "WordDestination", "value": "fresh-etot",
        }],
        cfg_a,
        paths_a,
        language="de",
    )
    after_ctrl = _step724_cold_full_words(db_a, zid_a)
    assert [(w["id"], w["lemma"], w["word_destination"]) for w in after_ctrl[:2]] == [
        (id_bei, "neben", "u"),
        (id_der, "bei", "fresh-etot"),
    ]

    # Part B: Undo-restore of deleted bei after sibling der was renamed to bei MUST raise ROW_STALE (409)
    sub_b = tmp_path / "f10_undo_collision"
    sub_b.mkdir()
    cfg_b, paths_b, adapter_b, db_b, zid_b = _save_admission_seed_beim_sqlite(sub_b, "20261228101011")
    assert adapter_b.update_word_selection(zid_b, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der")
    words_b0 = _step724_cold_full_words(db_b, zid_b)
    b_id_bei, b_id_der = words_b0[0]["id"], words_b0[1]["id"]

    del_res = desk.core_edit_save(
        zid_b,
        [{
            "row_id": 0, "word_id": b_id_bei, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "_delete", "value": True,
        }],
        cfg_b,
        paths_b,
        language="de",
    )
    restore_payload = del_res["deleted_rows"][0]["restore"]
    assert restore_payload and restore_payload[0]["id"] == b_id_bei

    desk.core_edit_save(
        zid_b,
        [{
            "row_id": 0, "word_id": b_id_der, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "der", "column": "WordSource", "value": "bei",
        }],
        cfg_b,
        paths_b,
        language="de",
    )
    before_collision = _step724_cold_full_words(db_b, zid_b)
    before_collision_ov = _step724_cold_overview_entries(db_b, zid_b)
    assert [(w["id"], w["lemma"]) for w in before_collision] == [(b_id_der, "bei"), (words_b0[2]["id"], "Baum")]
    assert before_collision_ov == [(1, 0)]

    with pytest.raises(StructuredError) as undo_exc:
        desk.core_edit_save(
            zid_b,
            [{
                "row_id": 0, "word_id": b_id_bei, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "bei", "column": "_delete", "value": False, "restore": restore_payload,
            }],
            cfg_b,
            paths_b,
            language="de",
        )
    assert undo_exc.value.error_code == ErrorCode.ROW_STALE, undo_exc.value.error_code
    assert _step724_cold_full_words(db_b, zid_b) == before_collision
    assert _step724_cold_overview_entries(db_b, zid_b) == before_collision_ov

    # Positive control: when sibling der moves to non-colliding 'das', Undo-restore of bei succeeds cleanly
    desk.core_edit_save(
        zid_b,
        [{
            "row_id": 0, "word_id": b_id_der, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "WordSource", "value": "das",
        }],
        cfg_b,
        paths_b,
        language="de",
    )
    restore_ok = desk.core_edit_save(
        zid_b,
        [{
            "row_id": 0, "word_id": b_id_bei, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "_delete", "value": False, "restore": restore_payload,
        }],
        cfg_b,
        paths_b,
        language="de",
    )
    assert restore_ok["status"] == "success"
    restored_words = _step724_cold_full_words(db_b, zid_b)
    assert [(w["id"], w["lemma"], w["word_destination"]) for w in restored_words[:2]] == [
        (b_id_bei, "bei", "u"),
        (b_id_der, "das", "etot"),
    ]
    assert _step724_cold_overview_entries(db_b, zid_b) == [(1, 0, "das")]


def test_save_admission_f13_sqlite_rename_chain_both_orders_and_cycle_handling(tmp_path: Path) -> None:
    """F13 SQLite: Acyclic rename chains succeed in both orders preserving IDs/Overview; swap never raises 500."""
    # Order 1 (releasing-second) & Order 2 (releasing-first) must yield identical durable state
    for order_name, reverse_input in (("releasing_second", False), ("releasing_first", True)):
        sub = tmp_path / f"f13_{order_name}"
        sub.mkdir()
        cfg, paths, adapter, db_path, zid = _save_admission_seed_beim_sqlite(
            sub, f"202612281013{0 if not reverse_input else 1:02d}"
        )
        assert adapter.update_word_selection(zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei")
        w0 = _step724_cold_full_words(db_path, zid)
        id_bei, id_der, id_baum = w0[0]["id"], w0[1]["id"], w0[2]["id"]

        d_bei = {
            "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "WordSource", "value": "der",
        }
        d_der = {
            "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "der", "column": "WordSource", "value": "das",
        }
        batch = [d_der, d_bei] if reverse_input else [d_bei, d_der]
        res = desk.core_edit_save(zid, batch, cfg, paths, language="de")
        assert res["status"] == "success", (order_name, res)
        after = _step724_cold_full_words(db_path, zid)
        assert [(w["id"], w["lemma"], w["word_destination"], w["selected"]) for w in after] == [
            (id_bei, "der", "u", 1),
            (id_der, "das", "etot", 0),
            (id_baum, "Baum", "derevo", 0),
        ]
        assert _step724_cold_overview_entries(db_path, zid) == [(1, 0, "der")]

        # Reverse chain (also releasing-second) restores original lemmas and Overview binding
        rev_batch = [
            {
                "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "das", "column": "WordSource", "value": "der",
            },
            {
                "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "der", "column": "WordSource", "value": "bei",
            },
        ]
        res_rev = desk.core_edit_save(zid, rev_batch, cfg, paths, language="de")
        assert res_rev["status"] == "success"
        restored = _step724_cold_full_words(db_path, zid)
        assert [(w["id"], w["lemma"], w["word_destination"], w["selected"]) for w in restored] == [
            (id_bei, "bei", "u", 1),
            (id_der, "der", "etot", 0),
            (id_baum, "Baum", "derevo", 0),
        ]
        assert _step724_cold_overview_entries(db_path, zid) == [(1, 0, "bei")]

    # Two-way swap [bei -> der, der -> bei]: MUST either swap atomically OR fail with client INVALID_PAYLOAD (never 500)
    sub_swap = tmp_path / "f13_swap"
    sub_swap.mkdir()
    cfg_s, paths_s, adapter_s, db_s, zid_s = _save_admission_seed_beim_sqlite(sub_swap, "20261228101302")
    assert adapter_s.update_word_selection(zid_s, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei")
    ws0 = _step724_cold_full_words(db_s, zid_s)
    ov_s0 = _step724_cold_overview_entries(db_s, zid_s)
    swap_batch = [
        {
            "row_id": 0, "word_id": ws0[0]["id"], "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "WordSource", "value": "der",
        },
        {
            "row_id": 1, "word_id": ws0[1]["id"], "sentence_idx": 1, "token_order": 0,
            "target_lemma": "der", "column": "WordSource", "value": "bei",
        },
    ]
    try:
        res_swap = desk.core_edit_save(zid_s, swap_batch, cfg_s, paths_s, language="de")
    except StructuredError as swap_err:
        assert swap_err.error_code == ErrorCode.INVALID_PAYLOAD, (
            f"Swap must not raise server error 500/INVALID_STATE: {swap_err.error_code}"
        )
        assert _step724_cold_full_words(db_s, zid_s) == ws0
        assert _step724_cold_overview_entries(db_s, zid_s) == ov_s0
    else:
        assert res_swap["status"] == "success"
        ws_after = _step724_cold_full_words(db_s, zid_s)
        assert [(w["id"], w["lemma"], w["word_destination"], w["selected"]) for w in ws_after[:2]] == [
            (ws0[0]["id"], "der", "u", 1),
            (ws0[1]["id"], "bei", "etot", 0),
        ]
        assert _step724_cold_overview_entries(db_s, zid_s) == [(1, 0, "der")]

    # Real final collision [bei -> same, der -> same] MUST always reject with INVALID_PAYLOAD and unchanged DB
    sub_col = tmp_path / "f13_collision"
    sub_col.mkdir()
    cfg_c, paths_c, _adapter_c, db_c, zid_c = _save_admission_seed_beim_sqlite(sub_col, "20261228101303")
    wc0 = _step724_cold_full_words(db_c, zid_c)
    with pytest.raises(StructuredError) as col_err:
        desk.core_edit_save(
            zid_c,
            [
                {
                    "row_id": 0, "word_id": wc0[0]["id"], "sentence_idx": 1, "token_order": 0,
                    "target_lemma": "bei", "column": "WordSource", "value": "same",
                },
                {
                    "row_id": 1, "word_id": wc0[1]["id"], "sentence_idx": 1, "token_order": 0,
                    "target_lemma": "der", "column": "WordSource", "value": "same",
                },
            ],
            cfg_c,
            paths_c,
            language="de",
        )
    assert col_err.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert _step724_cold_full_words(db_c, zid_c) == wc0
