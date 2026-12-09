"""Phase 2 Red-first reproduction tests for HIGH defects H1-H8.

OpenSpec change: 20261208095806-fix-backend-sqlite-enrichment-lookup-and-tokenizer-defects
Covers:
  - H1: Stored 429/[FAILED] exclusion, exact non-empty target_language matching, and multi-sentence
        lookup collapse prevention in find_sentence_by_strategy & run_lookup_flow.
  - H2: Shared-coordinate target_lemma propagation across kardenwort_unresolved_work,
        _progressive_worker_stage_enrichment (plus strict ASCII coordinate fail-fast),
        project_shared_selection, _apply_sqlite_wordfill_provenances,
        _resolve_cli_progressive_occurrence_keys, and _seed_cli_occurrence_provenances.
  - H3: _apply_legacy_zero_index_sql promoting overview_selections 0 -> 1 cleanly plus
        forward-only migration cleanup for already-orphaned sentence_index = 0 overview rows.
  - H4: Pinpoint SQLite updates in _progressive_worker_stage_translation_impl, cmd_retext_worker,
        and cross_pollinate_from_siblings preserving words.id PKs and concurrent user edits.
  - H5: _authoritative_source_sentences honoring [translation] translation_wrap_max_chars (fallback 90).
  - H6: synthesize_project_materials header union/column remap, custom role_fields, legacy 0-index
        offset shift; project delete/purge lifecycle cleanup for synthesized_project_id sessions;
        and synthesized_project_id IS NULL filtering across wordfill, lookup, telemetry, cross-pollination.
  - H7: _record_row_provenance multi-sentence TokenOrder=0 preservation via row_idx & _token_aliases_safe.
  - H8: translate_lemmas_fast_path / _handle_tier_exception + reword.fast_provider_results preserving
        structured TranslationException envelopes (ERR_GOOGLE_RATE_LIMIT, ERR_DEEPL_QUOTA,
        ERR_PROVIDER_COOLDOWN, ERR_NETWORK_UNREACHABLE).
"""
from __future__ import annotations

import configparser
import logging
import sqlite3
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import kardenwort_desk as desk
import kardenwort_progressive_completion as progressive
import kardenwort_reword as reword
from kardenwort_db import KardenwortDB
from kardenwort_desk import (
    SEC_PIPELINE,
    SEC_SETTINGS,
    SEC_STORAGE,
    SEC_TRANSLATION,
    SEC_TRIGGERS,
    SqliteStorageAdapter,
    TranslationException,
)
from kardenwort_unresolved_work import project_sqlite_work


def _write_mapping(path: Path, *, lemma="WordSource", deck="Deck", sent_idx="SentenceSourceIndex"):
    path.write_text(
        f"[fields]\n"
        f"TokenOrder=\n"
        f"Quotation=\n"
        f"{lemma}=\n"
        f"WordSourceInflectedForm=\n"
        f"WordDestination=\n"
        f"WordSourceIPA=\n"
        f"WordSourceMorphologyAI=\n"
        f"{sent_idx}=\n"
        f"SentenceSource=\n"
        f"SentenceDestination=\n"
        f"SentenceDestination2=\n"
        f"{deck}=\n"
        f"DeskSelected=\n"
        f"\n[desk_columns]\n"
        f"{lemma}=lemma\n"
        f"WordSourceInflectedForm=inflected\n"
        f"WordDestination=word_translation\n"
        f"WordSourceIPA=ipa\n"
        f"WordSourceMorphologyAI=morphology\n"
        f"{sent_idx}=sentence_index\n"
        f"SentenceSource=sentence\n"
        f"SentenceDestination=sentence_destination\n"
        f"SentenceDestination2=sentence_destination2\n"
        f"{deck}=deck\n"
        f"DeskSelected=selected\n"
        f"\n[roles]\n"
        f"lemma={lemma}\n"
        f"inflected=WordSourceInflectedForm\n"
        f"word_translation=WordDestination\n"
        f"ipa=WordSourceIPA\n"
        f"morphology=WordSourceMorphologyAI\n"
        f"sentence_index={sent_idx}\n"
        f"sentence=SentenceSource\n"
        f"sentence_source=SentenceSource\n"
        f"sentence_destination=SentenceDestination\n"
        f"sentence_destination2=SentenceDestination2\n"
        f"deck={deck}\n"
        f"selected=DeskSelected\n"
        f"token_order=TokenOrder\n",
        encoding="utf-8",
    )


def _make_sqlite_env(
    tmp_path: Path,
    db_name: str = "phase2.db",
    *,
    lemma_col: str = "WordSource",
    deck_col: str = "Deck",
    sent_idx_col: str = "SentenceSourceIndex",
):
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / db_name
    mapping_path = tmp_path / f"mapping_{db_name}.ini"
    _write_mapping(mapping_path, lemma=lemma_col, deck=deck_col, sent_idx=sent_idx_col)

    config = configparser.ConfigParser()
    config.read_dict(
        {
            SEC_STORAGE: {
                "backend": "sqlite",
                "sqlite_db_path": str(db_path),
                "fallback_to_tsv": "false",
            },
            SEC_SETTINGS: {
                "results_dir": str(results_dir),
                "default_language": "de",
                "default_target_language": "ru",
                "anki_mapping_file": str(mapping_path),
            },
            SEC_PIPELINE: {
                "text_base_provider": "google",
                "lemma_base_provider": "google",
                "text_reprocess_provider": "google",
                "translation_provider": "none",
            },
            SEC_TRANSLATION: {
                "translation_wrap_max_chars": "90",
            },
            SEC_TRIGGERS: {
                "run_text_translation": "auto",
                "run_lemma_base_translation": "manual",
                "run_lemma_enrichment": "manual",
            },
            "lookup": {
                "sentence_match_strategy": "normalized",
                "allow_checksum_fallback": "true",
            },
            "languages": {
                "de_prompt": "de_prompt",
                "en_prompt": "en_prompt",
            },
        }
    )
    resolved_paths = {
        "sqlite_db_path": db_path,
        "results_dir": results_dir,
        "kardenwort_workspace": tmp_path,
        "base_dir": tmp_path,
        "anki_mapping_file": mapping_path,
        "storage_backend": "sqlite",
        "storage_fallback_to_tsv": False,
    }
    adapter = SqliteStorageAdapter(config=config, resolved_paths=resolved_paths, db_path=db_path)
    return config, resolved_paths, adapter, adapter.db


def _seed_pre_phase2_db(db_path: Path) -> None:
    """Create a SQLite DB migrated strictly through 20261202210501_sessions_synthesized_project_id.sql."""
    migrations_dir = Path(KardenwortDB._DEFAULT_MIGRATIONS_DIR)
    early_files = sorted(
        p for p in migrations_dir.glob("*.sql")
        if p.name <= "20261202210501_sessions_synthesized_project_id.sql"
    )
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(
            "CREATE TABLE _migrations (filename TEXT PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
        )
        for sql_file in early_files:
            conn.executescript(sql_file.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO _migrations (filename) VALUES (?);", (sql_file.name,))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# H1: Stored failure reuse, blank target_language leak, multi-sentence collapse
# ---------------------------------------------------------------------------


def test_h1_find_sentence_and_lookup_exclude_failures_blank_target_and_multi_sentence_collapse(
    tmp_path, monkeypatch
):
    config, paths, adapter, db = _make_sqlite_env(tmp_path, "h1.db")

    # 1. Seed older valid translation + newer HTTP 429 failure for the same source
    db.save_session_bundle(
        {
            "zid": "20261209130001",
            "slug": "older-valid",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "The fox jumps.",
            "created_at": "2026-12-01T10:00:00+00:00",
            "updated_at": "2026-12-01T10:00:00+00:00",
        },
        [
            {
                "session_zid": "20261209130001",
                "sentence_index": 1,
                "sentence_source": "The fox jumps.",
                "sentence_destination": "Лиса прыгает.",
                "text_provenance": "live:google",
            }
        ],
        [],
    )
    db.save_session_bundle(
        {
            "zid": "20261209130002",
            "slug": "newer-429",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "The fox jumps.",
            "created_at": "2026-12-02T10:00:00+00:00",
            "updated_at": "2026-12-02T10:00:00+00:00",
        },
        [
            {
                "session_zid": "20261209130002",
                "sentence_index": 1,
                "sentence_source": "The fox jumps.",
                "sentence_destination": "Error calling Google Translate: HTTP 429 Too Many Requests",
            }
        ],
        [],
    )
    # Only failed translation exists for another sentence
    db.save_session_bundle(
        {
            "zid": "20261209130003",
            "slug": "only-failed",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Only failed sentence.",
        },
        [
            {
                "session_zid": "20261209130003",
                "sentence_index": 1,
                "sentence_source": "Only failed sentence.",
                "sentence_destination": "[FAILED]",
            }
        ],
        [],
    )
    # Blank target_language session (must never leak into target_language="ru" or "")
    db.save_session_bundle(
        {
            "zid": "20261209130004",
            "slug": "blank-target",
            "source_language": "en",
            "target_language": "",
            "text_mode": "single",
            "source_raw_text": "Blank target sentence.",
        },
        [
            {
                "session_zid": "20261209130004",
                "sentence_index": 1,
                "sentence_source": "Blank target sentence.",
                "sentence_destination": "Wrong target leak.",
            }
        ],
        [],
    )
    # Single-sentence record for contextual multi-sentence collapse test
    db.save_session_bundle(
        {
            "zid": "20261209130005",
            "slug": "first-only",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "First sentence.",
        },
        [
            {
                "session_zid": "20261209130005",
                "sentence_index": 1,
                "sentence_source": "First sentence.",
                "sentence_destination": "Первое предложение.",
            }
        ],
        [],
    )

    # (a) Newer 429 row must be skipped in favor of older valid match (even with limit=1)
    hits = db.find_sentence_by_strategy(
        "The fox jumps.", language="en", target_language="ru", strategy="checksum", limit=1
    )
    assert len(hits) == 1
    assert hits[0]["sentence_destination"] == "Лиса прыгает."

    # (b) Only-[FAILED] row returns []
    assert (
        db.find_sentence_by_strategy(
            "Only failed sentence.", language="en", target_language="ru", strategy="checksum"
        )
        == []
    )
    assert (
        db.find_sentence_by_strategy(
            "Only failed sentence.", language="en", target_language="ru", strategy="normalized"
        )
        == []
    )

    # (c) Blank target_language never matches target_language="ru" or blank ""
    assert (
        db.find_sentence_by_strategy(
            "Blank target sentence.", language="en", target_language="ru", strategy="normalized"
        )
        == []
    )
    assert (
        db.find_sentence_by_strategy(
            "Blank target sentence.", language="en", target_language="", strategy="normalized"
        )
        == []
    )

    # (d) run_lookup_flow multi-sentence lookup must NOT collapse to single contextual match
    translate_calls = []

    def fake_translate_source(text, lang, tgt, mode, cfg, rpaths, prov, **kw):
        translate_calls.append((text, mode))
        return desk.ProvenanceDict(
            {0: "Первое.", 1: "Второе.", "FULL_TEXT": "Первое.\nВторое."},
            provenance="live:google",
        )

    monkeypatch.setattr(desk, "translate_source_text", fake_translate_source)

    def fake_prepare_lookup_tsv(text, lang, tgt, cfg, rpaths, zid, **kw):
        db.save_session_bundle(
            {
                "zid": zid,
                "slug": "multi-lookup",
                "source_language": lang,
                "target_language": tgt,
                "text_mode": "multi",
                "source_raw_text": text,
            },
            [
                {"session_zid": zid, "sentence_index": 1, "sentence_source": "First sentence.", "sentence_destination": ""},
                {"session_zid": zid, "sentence_index": 2, "sentence_source": "Second sentence.", "sentence_destination": ""},
            ],
            [],
        )
        return str(zid)

    monkeypatch.setattr(desk, "prepare_lookup_tsv", fake_prepare_lookup_tsv)

    res = desk.run_lookup_flow(
        text="First sentence.\nSecond sentence.",
        language="en",
        target_lang="ru",
        fmt="html",
        config=config,
        resolved_paths=paths,
        goldendict={"lookup_ttl_seconds": 0, "sentence_match_strategy": "contextual"},
        zid="20261209130006",
        text_mode="multi",
        sentence_match_strategy="contextual",
    )
    assert len(translate_calls) == 1, "Multi-sentence lookup collapsed to single-sentence contextual hit"
    persisted_sents = db.get_sentences_by_session("20261209130006")
    assert [s["sentence_destination"] for s in persisted_sents] == ["Первое.", "Второе."]
    assert res[3] == "Первое."


# ---------------------------------------------------------------------------
# H2: Shared-coordinate target_lemma propagation across 5 sites
# ---------------------------------------------------------------------------


def test_h2_unresolved_work_emits_target_lemma_for_shared_coordinates():
    bundle = {
        "session": {"worker_status": "finished"},
        "sentences": [
            {"sentence_index": 1, "sentence_destination": "Открой дверь.", "text_provenance": "live:google"}
        ],
        "words": [
            {"sentence_index": 1, "token_order": 0, "lemma": "auf", "word_destination": None, "word_provenance": ""},
            {"sentence_index": 1, "token_order": 0, "lemma": "machen", "word_destination": "[FAILED]", "word_provenance": ""},
        ],
    }
    work = project_sqlite_work(bundle)
    assert work["lemmas"] == [
        {"sentence_idx": 1, "token_order": 0, "state": "missing", "target_lemma": "auf"},
        {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "machen"},
    ]

    # Passing emitted targets into reword disambiguation must succeed without Ambiguous error
    headers = ["TokenOrder", "Quotation", "WordSource", "SentenceSourceIndex"]
    rows = [
        ["0", "aufmachen", "auf", "1"],
        ["0", "aufmachen", "machen", "1"],
    ]
    keys = reword.row_keys(rows, headers, "SentenceSourceIndex", lemma_field="WordSource")
    assert reword.occurrence_indices(reword.descriptors(work["lemmas"]), keys) == (0, 1)


def test_h2_progressive_stage_enrichment_passes_target_lemma_and_rejects_bad_coords(
    tmp_path, monkeypatch
):
    config, paths, adapter, db = _make_sqlite_env(tmp_path, "h2_enrich.db")
    zid = "20261209130010"
    headers = [
        "TokenOrder",
        "Quotation",
        "WordSource",
        "WordDestination",
        "WordSourceIPA",
        "WordSourceMorphologyAI",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
    ]
    rows = [
        ["0", "aufmachen", "auf", "вверх", "/aʊf/", "Part.", "1", "aufmachen.", "открывать."],
        ["0", "aufmachen", "machen", "", "", "", "1", "aufmachen.", "открывать."],
    ]
    adapter.save_session(
        session_zid=zid,
        slug="shared-enrich",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="aufmachen.",
        headers=headers,
        data_rows=rows,
        sentences=[{"sentence_index": 1, "sentence_source": "aufmachen.", "sentence_destination": "открывать."}],
        zid=zid,
    )
    role_fields = desk.get_role_fields(desk.load_anki_mapping(paths["anki_mapping_file"]), headers)

    captured_coords = []

    def fake_enrich(self, session_zid, prompt_name, target_coordinates=None, **kw):
        captured_coords.extend(target_coordinates or [])
        return True

    monkeypatch.setattr(SqliteStorageAdapter, "enrich_session_intellifiller", fake_enrich)
    args = Namespace(zid=zid, language="de", prompt="de_prompt", trace_id=f"{zid}:h2")
    tsv_stub = paths["results_dir"] / f"{zid}-shared-enrich.de.tsv"
    res = desk._progressive_worker_stage_enrichment(
        tsv_stub, args, config, paths, [list(r) for r in rows], list(headers), role_fields
    )
    assert res.error is None
    assert captured_coords == [
        {"session_zid": zid, "sentence_idx": 1, "token_order": 0, "target_lemma": "machen"}
    ]

    # Invalid non-ASCII / blank coordinate must fail fast (never fall back to 1 or r_i)
    captured_coords.clear()
    bad_rows = [
        ["", "aufmachen", "machen", "", "", "", "²", "aufmachen.", "открывать."],
    ]
    bad_res = desk._progressive_worker_stage_enrichment(
        tsv_stub, args, config, paths, bad_rows, list(headers), role_fields
    )
    assert bad_res.error is not None
    assert captured_coords == []


def test_h2_project_shared_selection_disambiguates_shared_coordinates():
    words = [
        {"sentence_index": 1, "token_order": 0, "lemma": "auf", "pos": "part", "selected": 1},
        {"sentence_index": 1, "token_order": 0, "lemma": "machen", "pos": "verb", "selected": 0},
        {"sentence_index": 1, "token_order": 1, "lemma": "Haus", "pos": "noun", "selected": 1},
    ]
    projected = desk.project_shared_selection(words)
    occs = projected["occurrences"]

    assert "1:0:auf" in occs and occs["1:0:auf"]["selected"] is True
    assert occs["1:0:auf"]["target_lemma"] == "auf"
    assert "1:0:machen" in occs and occs["1:0:machen"]["selected"] is False
    assert occs["1:0:machen"]["target_lemma"] == "machen"
    # Unique coordinates retain backward-compatible 2-part key
    assert "1:1" in occs and occs["1:1"]["selected"] is True


def test_h2_sqlite_wordfill_and_cli_provenance_keys_isolate_shared_coordinates(caplog):
    # (a) _apply_sqlite_wordfill_provenances must not bleed provenance onto untranslated sibling
    occurrence_keys = [(1, 0, "auf"), (1, 0, "machen")]
    updates = [
        {
            "sentence_index": 1,
            "token_order": 0,
            "target_lemma": "auf",
            "updates": {"word_destination": "на", "word_provenance": "corpus:wordfill"},
        }
    ]
    sess_row_provs = {}
    occ_provs = {}
    progressive._apply_sqlite_wordfill_provenances(
        updates, {}, occurrence_keys, sess_row_provs, occ_provs
    )
    assert sess_row_provs.get(0) == "corpus:wordfill"
    assert 1 not in sess_row_provs, f"Provenance bled onto untranslated sibling: {sess_row_provs}"
    assert ("1", "0") not in occ_provs

    # (b) _resolve_cli_progressive_occurrence_keys passes role_fields['lemma']
    headers = ["TokenOrder", "Quotation", "CustomLemma", "SentenceSourceIndex"]
    rows = [
        ["0", "aufmachen", "auf", "1"],
        ["0", "aufmachen", "machen", "1"],
    ]
    keys = desk._resolve_cli_progressive_occurrence_keys(
        rows, headers, {"lemma": "CustomLemma", "sentence_index": "SentenceSourceIndex"}, is_sqlite=True
    )
    assert keys == [(1, 0, "auf"), (1, 0, "machen")]

    # (c) _seed_cli_occurrence_provenances logs and propagates SQLite read failures
    broken_adapter = MagicMock()
    broken_adapter.db.get_words_by_session.side_effect = sqlite3.OperationalError("database disk image is malformed")
    with caplog.at_level(logging.WARNING, logger="kardenwort_desk"):
        with pytest.raises(sqlite3.OperationalError, match="malformed"):
            desk._seed_cli_occurrence_provenances(broken_adapter, "20261209130011", is_sqlite=True)
    assert "20261209130011" in caplog.text


# ---------------------------------------------------------------------------
# H3: Legacy zero-index adaptation promotes overview_selections + migration cleanup
# ---------------------------------------------------------------------------


def test_h3_legacy_zero_index_promotes_overview_selections_and_migration_cleans_orphans(tmp_path):
    config, paths, adapter, db = _make_sqlite_env(tmp_path, "h3_runtime.db")
    zid = "20261209130020"
    db.insert_session(
        {
            "zid": zid,
            "slug": "legacy-zero-ov",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Der Hund.",
        }
    )
    db.insert_sentences(
        [{"session_zid": zid, "sentence_index": 0, "sentence_source": "Der Hund.", "sentence_destination": "Собака."}]
    )
    db.insert_words(
        [
            {"session_zid": zid, "sentence_index": 0, "token_order": 0, "quotation": "Der", "lemma": "der"},
            {"session_zid": zid, "sentence_index": 0, "token_order": 1, "quotation": "Hund", "lemma": "Hund"},
        ]
    )
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected) VALUES (?, 0, 0, 1);",
            (zid,),
        )
        # Also create conflict pair for token_order=1: (1, selected=0) vs legacy (0, selected=1) -> must merge to 1
        conn.execute(
            "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected) VALUES (?, 1, 1, 0);",
            (zid,),
        )
        conn.execute(
            "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected) VALUES (?, 0, 1, 1);",
            (zid,),
        )

    res = adapter.adapt_legacy_zero_index_session(zid)
    assert res["adapted"] is True

    with db.get_connection(read_only=True) as conn:
        ov_rows = [
            (r["sentence_index"], r["token_order"], r["selected"])
            for r in conn.execute(
                "SELECT sentence_index, token_order, selected FROM overview_selections "
                "WHERE session_zid = ? ORDER BY sentence_index, token_order;",
                (zid,),
            ).fetchall()
        ]
    assert ov_rows == [(1, 0, 1), (1, 1, 1)]

    restored = adapter.restore_session(zid, include_overview_selections=True)
    assert restored["overview_selections"] == {(1, 0), (1, 1)}

    # Forward-only migration cleans already-adapted sessions with orphaned sentence_index=0 overview rows
    mig_db_path = tmp_path / "h3_migration.db"
    _seed_pre_phase2_db(mig_db_path)
    adapted_zid = "20261209130021"
    unadapted_zid = "20261209130022"
    raw = sqlite3.connect(str(mig_db_path))
    try:
        raw.execute("PRAGMA foreign_keys = ON;")
        raw.execute(
            "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text) "
            "VALUES (?, 'adapted', 'de', 'ru', 'single', 'Haus.');",
            (adapted_zid,),
        )
        raw.execute(
            "INSERT INTO sentences (session_zid, sentence_index, sentence_source) VALUES (?, 1, 'Haus.');",
            (adapted_zid,),
        )
        raw.execute(
            "INSERT INTO words (session_zid, sentence_index, token_order, quotation, lemma) VALUES (?, 1, 0, 'Haus', 'Haus');",
            (adapted_zid,),
        )
        raw.execute(
            "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected) VALUES (?, 0, 0, 1);",
            (adapted_zid,),
        )
        # Unadapted legacy session must stay untouched
        raw.execute(
            "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text) "
            "VALUES (?, 'legacy', 'de', 'ru', 'single', 'Baum.');",
            (unadapted_zid,),
        )
        raw.execute(
            "INSERT INTO sentences (session_zid, sentence_index, sentence_source) VALUES (?, 0, 'Baum.');",
            (unadapted_zid,),
        )
        raw.execute(
            "INSERT INTO words (session_zid, sentence_index, token_order, quotation, lemma) VALUES (?, 0, 0, 'Baum', 'Baum');",
            (unadapted_zid,),
        )
        raw.execute(
            "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected) VALUES (?, 0, 0, 1);",
            (unadapted_zid,),
        )
        raw.commit()
    finally:
        raw.close()

    mig_db = KardenwortDB(db_path=mig_db_path)
    mig_res = mig_db.run_migrations()
    assert mig_res["ok"] is True

    with mig_db.get_connection(read_only=True) as conn:
        adapted_ov = [
            (r["sentence_index"], r["token_order"], r["selected"])
            for r in conn.execute(
                "SELECT sentence_index, token_order, selected FROM overview_selections WHERE session_zid = ?;",
                (adapted_zid,),
            ).fetchall()
        ]
        legacy_ov = [
            (r["sentence_index"], r["token_order"], r["selected"])
            for r in conn.execute(
                "SELECT sentence_index, token_order, selected FROM overview_selections WHERE session_zid = ?;",
                (unadapted_zid,),
            ).fetchall()
        ]
    assert adapted_ov == [(1, 0, 1)]
    assert legacy_ov == [(0, 0, 1)]


# ---------------------------------------------------------------------------
# H4: Pinpoint SQLite updates in CLI workers (preserve words.id PKs & concurrent edits)
# ---------------------------------------------------------------------------


def test_h4_cli_workers_use_pinpoint_sqlite_updates_preserving_word_ids_and_edits(
    tmp_path, monkeypatch
):
    config, paths, adapter, db = _make_sqlite_env(tmp_path, "h4.db")
    headers = [
        "TokenOrder",
        "Quotation",
        "WordSource",
        "WordDestination",
        "WordSourceMorphologyAI",
        "WordSourceIPA",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "SentenceDestination2",
        "DeskSelected",
    ]
    role_fields = desk.get_role_fields(desk.load_anki_mapping(paths["anki_mapping_file"]), headers)

    # (a) _progressive_worker_stage_translation_impl
    zid_stage = "20261209130030"
    stage_rows = [
        ["0", "Haus", "Haus", "", "", "", "1", "Haus Baum.", "", "", "0"],
        ["1", "Baum", "Baum", "", "", "", "1", "Haus Baum.", "", "", "0"],
    ]
    adapter.save_session(
        session_zid=zid_stage,
        slug="stage-pinpoint",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus Baum.",
        headers=headers,
        data_rows=stage_rows,
        sentences=[{"sentence_index": 1, "sentence_source": "Haus Baum.", "sentence_destination": ""}],
        zid=zid_stage,
    )
    initial_stage_ids = [w["id"] for w in db.get_words_by_session(zid_stage)]

    def fake_stage_translate(*a, **kw):
        # Simulate concurrent user edit while sentence translation is in flight
        adapter.update_word(zid_stage, sentence_idx=1, token_order=0, field="WordDestination", value="user_edit")
        adapter.update_word(zid_stage, sentence_idx=1, token_order=0, field="DeskSelected", value="1")
        return desk.ProvenanceDict({0: "Дом дерево."}, provenance="live:google")

    monkeypatch.setattr(desk, "translate_source_text", fake_stage_translate)
    monkeypatch.setattr(desk, "safe_write_update_js", lambda *a, **kw: None)

    args_stage = Namespace(zid=zid_stage, language="de", target_lang="ru", text_mode="single", trace_id=f"{zid_stage}:t")
    tsv_stage = paths["results_dir"] / f"{zid_stage}-stage-pinpoint.de.tsv"
    desk._progressive_worker_stage_translation_impl(
        tsv_stage, args_stage, config, paths, [list(r) for r in stage_rows], list(headers), role_fields, zid_stage
    )
    after_stage_words = db.get_words_by_session(zid_stage)
    assert [w["id"] for w in after_stage_words] == initial_stage_ids
    assert after_stage_words[0]["word_destination"] == "user_edit"
    assert after_stage_words[0]["selected"] == 1
    assert db.get_sentences_by_session(zid_stage)[0]["sentence_destination"] == "Дом дерево."

    # (b) cmd_retext_worker
    zid_retext = "20261209130031"
    retext_rows = [
        ["0", "Haus", "Haus", "дом", "", "", "1", "Haus.", "Старый дом.", "Старый дом.", "0"],
    ]
    adapter.save_session(
        session_zid=zid_retext,
        slug="retext-pinpoint",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus.",
        headers=headers,
        data_rows=retext_rows,
        sentences=[
            {
                "session_zid": zid_retext,
                "sentence_index": 1,
                "sentence_source": "Haus.",
                "sentence_destination": "Старый дом.",
                "sentence_destination2": "Старый дом.",
            }
        ],
        zid=zid_retext,
    )
    initial_retext_ids = [w["id"] for w in db.get_words_by_session(zid_retext)]

    def fake_retext_translate(*a, **kw):
        adapter.update_word(zid_retext, sentence_idx=1, token_order=0, field="DeskSelected", value="1")
        adapter.update_word(zid_retext, sentence_idx=1, token_order=0, field="WordDestination", value="домик")
        return desk.ProvenanceDict({0: "Новый дом."}, provenance="live:deepl")

    monkeypatch.setattr(desk, "load_config", lambda *_a, **_kw: (config, paths, {}, {"enabled": False}))
    monkeypatch.setattr(desk, "translate_source_text", fake_retext_translate)

    desk.cmd_retext_worker(
        Namespace(
            config=None,
            tsv=str(paths["results_dir"] / f"{zid_retext}-retext-pinpoint.de.tsv"),
            language="de",
            text_mode="single",
            zid=zid_retext,
            trace_id=f"{zid_retext}:r",
        )
    )
    after_retext_words = db.get_words_by_session(zid_retext)
    assert [w["id"] for w in after_retext_words] == initial_retext_ids
    assert after_retext_words[0]["selected"] == 1
    assert after_retext_words[0]["word_destination"] == "домик"
    retext_sent = db.get_sentences_by_session(zid_retext)[0]
    assert retext_sent["sentence_destination"] == "Новый дом."
    assert retext_sent["sentence_destination2"] == "Новый дом."

    # (c) cross_pollinate_from_siblings
    sib_zid = "20261209130040"
    cur_zid = "20261209130045"
    adapter.save_session(
        session_zid=sib_zid,
        slug="sib",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Buch.",
        sentences=[{"sentence_index": 1, "sentence_source": "Buch.", "sentence_destination": "Книга."}],
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Buch",
                "lemma": "Buch",
                "word_destination": "книга",
                "ipa": "/buːx/",
                "morphology": "Subst.",
            }
        ],
        zid=sib_zid,
    )
    adapter.save_session(
        session_zid=cur_zid,
        slug="cur",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Buch.",
        sentences=[{"sentence_index": 1, "sentence_source": "Buch.", "sentence_destination": ""}],
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Buch",
                "lemma": "Buch",
                "word_destination": "",
                "selected": 1,
            }
        ],
        zid=cur_zid,
    )
    initial_cur_ids = [w["id"] for w in db.get_words_by_session(cur_zid)]
    _, cur_headers, cur_rows = adapter.load_tsv_rows(cur_zid)
    cur_roles = desk.get_role_fields(desk.load_anki_mapping(paths["anki_mapping_file"]), cur_headers)
    # Simulate stale DeskSelected=0 in worker's in-memory snapshot while DB has selected=1
    sel_col = cur_headers.index("DeskSelected")
    cur_rows[0][sel_col] = "0"

    desk.cross_pollinate_from_siblings(
        paths["results_dir"] / f"{cur_zid}-cur.de.tsv",
        cur_rows,
        cur_headers,
        cur_roles,
        storage_adapter=adapter,
        is_sqlite=True,
    )
    after_cur_words = db.get_words_by_session(cur_zid)
    assert [w["id"] for w in after_cur_words] == initial_cur_ids
    assert after_cur_words[0]["word_destination"] == "книга"
    assert after_cur_words[0]["ipa"] == "/buːx/"
    assert after_cur_words[0]["selected"] == 1


# ---------------------------------------------------------------------------
# H5: _authoritative_source_sentences honors [translation] translation_wrap_max_chars
# ---------------------------------------------------------------------------


def test_h5_authoritative_source_sentences_honors_translation_wrap_max_chars():
    long_text = (
        "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon"
    )
    assert len(long_text) > 90
    cfg = configparser.ConfigParser()
    cfg.read_dict({"translation": {"translation_wrap_max_chars": "90"}})

    auth_sents = desk._authoritative_source_sentences(long_text, "single", cfg)
    expected = desk.split_single_mode_text(
        long_text,
        90,
        abbrevs=desk.SentenceBoundaryConfig.from_config(cfg).abbrev_set,
        terminators=desk.SentenceBoundaryConfig.from_config(cfg).terminators,
        punctuation_marks=desk.SentenceBoundaryConfig.from_config(cfg).punctuation_marks,
    )
    assert len(auth_sents) > 1
    assert auth_sents == expected

    # Fallback when config=None must also be 90 (not 0)
    assert desk._authoritative_source_sentences(long_text, "single", None) == expected


# ---------------------------------------------------------------------------
# H6: Project synthesis column alignment, roles, legacy 0-index & synthesized lifecycle
# ---------------------------------------------------------------------------


def test_h6_synthesize_project_materials_unions_headers_honors_roles_and_shifts_legacy_zero(tmp_path):
    config, paths, adapter, db = _make_sqlite_env(
        tmp_path,
        "h6_synth.db",
        lemma_col="CustomLemma",
        deck_col="CustomDeck",
        sent_idx_col="CustomSentIdx",
    )
    pid = db.create_project(title="Chapter One")

    # Session 1: legacy sentence_index=0 + ExtraA
    z1 = "20261209130050"
    db.insert_session(
        {
            "zid": z1,
            "slug": "s1",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Haus.",
        }
    )
    db.insert_sentences([{"session_zid": z1, "sentence_index": 0, "sentence_source": "Haus.", "sentence_destination": "Дом."}])
    db.insert_words(
        [
            {
                "session_zid": z1,
                "sentence_index": 0,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "дом",
                "extra_fields": {"ExtraA": "valA"},
            }
        ]
    )
    db.link_session_to_project(pid, z1)

    # Session 2: canonical sentence_index=1 + ExtraB
    z2 = "20261209130051"
    db.insert_session(
        {
            "zid": z2,
            "slug": "s2",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Baum.",
        }
    )
    db.insert_sentences([{"session_zid": z2, "sentence_index": 1, "sentence_source": "Baum.", "sentence_destination": "Дерево."}])
    db.insert_words(
        [
            {
                "session_zid": z2,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Baum",
                "lemma": "Baum",
                "word_destination": "дерево",
                "extra_fields": {"ExtraB": "valB"},
            },
            {
                "session_zid": z2,
                "sentence_index": 1,
                "token_order": 1,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "дом",
                "extra_fields": {"ExtraB": "valB2"},
            },
        ]
    )
    db.link_session_to_project(pid, z2)

    synth = desk.synthesize_project_materials(
        project_id=pid, db=db, config=config, resolved_paths=paths, language="de", enrich_headings=False
    )
    headers = synth["headers"]
    rows = synth["data_rows"]
    sents = synth["sentences"]

    # (a) Unioned headers without column shift
    assert "ExtraA" in headers and "ExtraB" in headers
    idx_lemma = headers.index("CustomLemma")
    idx_extra_a = headers.index("ExtraA")
    idx_extra_b = headers.index("ExtraB")
    idx_deck = headers.index("CustomDeck")
    idx_sent = headers.index("CustomSentIdx")

    row_by_lemma_sent = {(r[idx_lemma], r[idx_sent]): r for r in rows}
    assert row_by_lemma_sent[("Haus", "2")][idx_extra_a] == "valA"
    assert row_by_lemma_sent[("Haus", "2")][idx_extra_b] == ""
    assert row_by_lemma_sent[("Baum", "3")][idx_extra_b] == "valB"
    assert row_by_lemma_sent[("Baum", "3")][idx_extra_a] == ""

    # (b) Custom role columns honored (3 rows across 2 unique CustomLemma values: Haus, Baum)
    assert row_by_lemma_sent[("Haus", "2")][idx_deck] != ""
    assert row_by_lemma_sent[("Baum", "3")][idx_deck] != ""
    assert len(rows) == 3
    assert synth["total_words"] == 2

    # (c) Legacy sentence_index=0 shifted cleanly past heading_sent_idx=1
    sent_indices = [s["sentence_index"] for s in sents]
    assert sent_indices == [1, 2, 3]


def test_h6_project_delete_purge_and_queries_exclude_synthesized_sessions(tmp_path):
    config, paths, adapter, db = _make_sqlite_env(tmp_path, "h6_lifecycle.db")

    # Seed one normal session so telemetry has baseline = 1
    normal_zid = "20261209130060"
    db.save_session_bundle(
        {
            "zid": normal_zid,
            "slug": "normal",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Normal.",
        },
        [{"session_zid": normal_zid, "sentence_index": 1, "sentence_source": "Normal.", "sentence_destination": "Нормально."}],
        [{"session_zid": normal_zid, "sentence_index": 1, "token_order": 0, "quotation": "Normal", "lemma": "Normal", "word_destination": ""}],
    )

    p1 = db.create_project("ProjSoft")
    p2 = db.create_project("ProjHard")
    p3 = db.create_project("ProjPurge")

    for pid, szid, lemma, sent in (
        (p1, "20261209130061", "Normal", "Synth sentence one."),
        (p2, "20261209130062", "SynthTwo", "Synth sentence two."),
        (p3, "20261209130063", "SynthThree", "Synth sentence three."),
    ):
        db.save_session_bundle(
            {
                "zid": szid,
                "slug": f"synth-{pid}",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "multi",
                "source_raw_text": sent,
                "synthesized_project_id": pid,
            },
            [{"session_zid": szid, "sentence_index": 1, "sentence_source": sent, "sentence_destination": "Синт."}],
            [
                {
                    "session_zid": szid,
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": lemma,
                    "lemma": lemma,
                    "word_destination": "синт_перевод",
                }
            ],
        )

    # (a) Queries must exclude synthesized_project_id IS NOT NULL sessions
    assert db.find_wordfill_candidates("SynthTwo", language="de", target_language="ru") == []
    assert db.find_sentence_by_strategy("Synth sentence two.", language="de", target_language="ru") == []

    tel = db.get_telemetry()
    assert tel["active_sessions"] == 1
    assert tel["total_sentences"] == 1
    assert tel["total_words"] == 1

    # cross_pollinate_from_siblings must ignore synthesized sibling within 120s
    _, cur_headers, cur_rows = adapter.load_tsv_rows(normal_zid)
    cur_roles = desk.get_role_fields(desk.load_anki_mapping(paths["anki_mapping_file"]), cur_headers)
    out = desk.cross_pollinate_from_siblings(
        paths["results_dir"] / f"{normal_zid}-normal.de.tsv",
        cur_rows,
        cur_headers,
        cur_roles,
        storage_adapter=adapter,
        is_sqlite=True,
    )
    assert out[0][cur_headers.index("WordDestination")] == ""

    # (b) soft_delete_project soft-deletes synthesized session
    assert db.soft_delete_project(p1) is True
    with db.get_connection(read_only=True) as conn:
        s1_del = conn.execute("SELECT deleted_at FROM sessions WHERE zid = ?;", ("20261209130061",)).fetchone()["deleted_at"]
    assert s1_del is not None

    # (c) delete_project hard-deletes synthesized session
    assert db.delete_project(p2) is True
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT zid FROM sessions WHERE zid = ?;", ("20261209130062",)).fetchone() is None

    # (d) purge_deleted_projects hard-deletes synthesized session
    assert db.soft_delete_project(p3) is True
    assert db.purge_deleted_projects() >= 1
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT zid FROM sessions WHERE zid = ?;", ("20261209130063",)).fetchone() is None

    # (e) Forward-only migration cleans pre-existing orphan & soft-deleted project synthesized sessions
    mig_path = tmp_path / "h6_mig.db"
    _seed_pre_phase2_db(mig_path)
    raw = sqlite3.connect(str(mig_path))
    try:
        raw.execute("PRAGMA foreign_keys = ON;")
        raw.execute(
            "INSERT INTO projects (id, title, slug, deleted_at) VALUES (10, 'SoftDelProj', 'soft', '2026-12-01T00:00:00+00:00');"
        )
        raw.execute(
            "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text, synthesized_project_id) "
            "VALUES ('20261209130070', 'orphan-synth', 'de', 'ru', 'multi', 'Orphan.', 999999);"
        )
        raw.execute(
            "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text, synthesized_project_id) "
            "VALUES ('20261209130071', 'soft-synth', 'de', 'ru', 'multi', 'Soft.', 10);"
        )
        raw.commit()
    finally:
        raw.close()

    mig_db = KardenwortDB(db_path=mig_path)
    assert mig_db.run_migrations()["ok"] is True
    with mig_db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT zid FROM sessions WHERE zid = '20261209130070';").fetchone() is None
        soft_row = conn.execute("SELECT deleted_at FROM sessions WHERE zid = '20261209130071';").fetchone()
        assert soft_row is not None and soft_row["deleted_at"] is not None


# ---------------------------------------------------------------------------
# H7: _record_row_provenance multi-sentence TokenOrder=0 overwrite
# ---------------------------------------------------------------------------


def test_h7_record_row_provenance_preserves_multi_sentence_token_order_zero():
    # Two sentences both having TokenOrder = "0"
    data_rows = [
        ["0", "Haus", "Haus", "", "1"],
        ["0", "Baum", "Baum", "", "2"],
    ]

    # (a) Via apply_committed_chunk_patches (Sentence 1 then Sentence 2)
    sess_row_provs = {}
    occ_provs = {}
    progressive.apply_committed_chunk_patches(
        data_rows,
        [(0, "дом", (1, 0))],
        col_word_dest=3,
        col_token_order=0,
        chunk_prov="live:deepl",
        sess_row_provs=sess_row_provs,
        occurrence_provs=occ_provs,
    )
    progressive.apply_committed_chunk_patches(
        data_rows,
        [(1, "дерево", (2, 0))],
        col_word_dest=3,
        col_token_order=0,
        chunk_prov="live:google",
        sess_row_provs=sess_row_provs,
        occurrence_provs=occ_provs,
    )
    assert sess_row_provs[0] == "live:deepl"
    assert sess_row_provs["0"] == "live:deepl"
    assert sess_row_provs[1] == "live:google"
    assert sess_row_provs["1"] == "live:google"
    assert occ_provs[("1", "0")] == "live:deepl"
    assert occ_provs[("2", "0")] == "live:google"

    # (b) Direct _record_row_provenance call for Row 0 then Row 1 sharing TokenOrder="0"
    direct_provs = {}
    direct_occ = {}
    progressive._record_row_provenance(
        data_rows[0], 0, 0, "live:deepl", direct_provs, key=(1, 0), occurrence_provs=direct_occ
    )
    progressive._record_row_provenance(
        data_rows[1], 1, 0, "live:google", direct_provs, key=(2, 0), occurrence_provs=direct_occ
    )
    assert direct_provs[0] == "live:deepl"
    assert direct_provs["0"] == "live:deepl"
    assert direct_provs[1] == "live:google"
    assert direct_provs["1"] == "live:google"
    assert direct_occ[("1", "0")] == "live:deepl"
    assert direct_occ[("2", "0")] == "live:google"


# ---------------------------------------------------------------------------
# H8: translate_lemmas_fast_path preserves structured TranslationException envelopes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error_code",
    [
        "ERR_GOOGLE_RATE_LIMIT",
        "ERR_DEEPL_QUOTA",
        "ERR_PROVIDER_COOLDOWN",
        "ERR_NETWORK_UNREACHABLE",
    ],
)
def test_h8_translate_lemmas_fast_path_preserves_structured_translation_exception_envelopes(
    tmp_path, monkeypatch, error_code
):
    desk.clear_provider_cooldowns()
    cfg = configparser.ConfigParser()
    cfg.read_dict(
        {
            SEC_PIPELINE: {
                "lemma_provider_chain": "google",
                "failover_strategy": "strict",
            }
        }
    )
    paths = {"results_dir": tmp_path, "base_dir": tmp_path}
    expected_env = {
        "code": error_code,
        "message": f"Structured error {error_code}",
        "provider": "google",
        "retryable": True,
    }

    def failing_translate_text(*a, **kw):
        raise TranslationException(f"Structured error {error_code}", envelope=expected_env)

    monkeypatch.setattr(desk, "translate_text", failing_translate_text)
    try:
        res = desk.translate_lemmas_fast_path(["Haus"], "de", "ru", cfg, paths, provider="google")
        # Dict semantics remain intact for existing callers
        assert dict(res) == {"Haus": ""}
        # Structured envelope and exception are preserved on the result
        assert isinstance(res.error, TranslationException)
        assert res.envelope is not None and res.envelope["code"] == error_code

        # Downstream fast_provider_results propagates structured TranslationException instead of generic InvalidRewordTarget
        with pytest.raises(TranslationException) as exc_info:
            reword.fast_provider_results(["Haus"], res)
        assert exc_info.value.envelope["code"] == error_code
        assert progressive.lemma_stage_error(exc_info.value, provider="google", failed_lemmas=["Haus"])["code"] == error_code
        assert desk._translation_stage_error(exc_info.value, failed_lemmas=["Haus"])["code"] == error_code
    finally:
        desk.clear_provider_cooldowns()
