"""Phase 1 Red-first reproduction tests for CRITICAL defects C1-C4.

OpenSpec change: 20261208095806-fix-backend-sqlite-enrichment-lookup-and-tokenizer-defects
Covers:
  - C1: SqliteStorageAdapter._persist_retext_context updating extra_fields by primary key id
        without clobbering sibling constituent words at shared (session_zid, sentence_index, token_order).
  - C2: Normalized key "worddestinationinflected" mapping to direct column word_destination_inflected
        in KardenwortDB.batch_update_words and SqliteStorageAdapter.update_word, plus normalized-key
        invariant across both field mapping tables.
  - C3: text_tokenizer.py Cyrillic Yo/yo and German capital Eszett preservation and collision-free
        sub-token logical_idx across long punctuation/whitespace runs (> 9 tokens).
  - C4: _run_headless_intellifiller_impl redacting --api-key secret values before logging CLI commands.
"""
from __future__ import annotations

import configparser
import json
import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import kardenwort_desk as desk
import text_tokenizer as tok
from kardenwort_db import KardenwortDB
from kardenwort_desk import SqliteStorageAdapter, _run_headless_intellifiller_impl


def _make_sqlite_env(tmp_path: Path, db_name: str = "phase1.db"):
    db_path = tmp_path / db_name
    db = KardenwortDB(db_path)
    db.run_migrations()

    config = configparser.ConfigParser()
    config.read_dict(
        {
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(db_path),
                "fallback_to_tsv": "false",
            },
            "settings": {
                "results_dir": str(tmp_path),
                "default_language": "de",
                "default_target_language": "ru",
            },
        }
    )
    resolved_paths = {
        "sqlite_db_path": str(db_path),
        "results_dir": str(tmp_path),
        "base_dir": str(tmp_path),
        "storage_backend": "sqlite",
        "storage_fallback_to_tsv": False,
    }
    adapter = SqliteStorageAdapter(config=config, resolved_paths=resolved_paths, db_path=db_path)
    return db, adapter


def test_c1_persist_retext_context_preserves_sibling_extra_fields_on_shared_coordinates(tmp_path):
    """C1: _persist_retext_context must update words.extra_fields strictly by primary key id."""
    db, adapter = _make_sqlite_env(tmp_path, "c1.db")
    session_zid = "20261209120001"
    db.insert_session(
        {
            "zid": session_zid,
            "slug": "retext-shared-coords",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "aufmachen abgeben nur",
        }
    )
    db.insert_sentences(
        [
            {
                "session_zid": session_zid,
                "sentence_index": 1,
                "sentence_source": "aufmachen abgeben nur",
                "sentence_destination": "old translation",
            }
        ]
    )
    word_ids = db.insert_words(
        [
            {"session_zid": session_zid, "sentence_index": 1, "token_order": 0, "quotation": "aufmachen", "lemma": "auf"},
            {"session_zid": session_zid, "sentence_index": 1, "token_order": 0, "quotation": "aufmachen", "lemma": "machen"},
            {"session_zid": session_zid, "sentence_index": 1, "token_order": 1, "quotation": "abgeben", "lemma": "ab"},
            {"session_zid": session_zid, "sentence_index": 1, "token_order": 1, "quotation": "abgeben", "lemma": "geben"},
            {"session_zid": session_zid, "sentence_index": 1, "token_order": 2, "quotation": "nur", "lemma": "nur"},
        ]
    )

    raw_payloads = [
        {"SentenceDestination": "stale A", "CustomA": "keep-A"},
        {"CustomB": "keep-B"},
        {"SentenceDestination": "stale C", "KeyC": "val-C"},
        {"SentenceDestination2": "stale D", "KeyD": "val-D"},
        {"SentenceDestination": "only-stale"},
    ]
    with db.get_connection() as conn:
        for wid, payload in zip(word_ids, raw_payloads):
            conn.execute(
                "UPDATE words SET extra_fields = ? WHERE id = ?;",
                (json.dumps(payload, ensure_ascii=False), wid),
            )

    adapter.persist_retext(session_zid, {1: "New translation."}, {}, provenance="live:test")

    with db.get_connection(read_only=True) as conn:
        rows = {
            row["lemma"]: row["extra_fields"]
            for row in conn.execute(
                "SELECT lemma, extra_fields FROM words WHERE session_zid = ?;",
                (session_zid,),
            ).fetchall()
        }

    assert json.loads(rows["auf"]) == {"CustomA": "keep-A"}
    assert json.loads(rows["machen"]) == {"CustomB": "keep-B"}
    assert json.loads(rows["ab"]) == {"KeyC": "val-C"}
    assert json.loads(rows["geben"]) == {"KeyD": "val-D"}
    assert rows["nur"] is None


def test_c2_batch_update_words_writes_word_destination_inflected_direct_column(tmp_path):
    """C2: KardenwortDB.batch_update_words must persist word_destination_inflected in its direct column."""
    db, _ = _make_sqlite_env(tmp_path, "c2_batch.db")
    session_zid = "20261209120002"
    db.insert_session(
        {
            "zid": session_zid,
            "slug": "c2-batch",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Haus",
        }
    )
    db.insert_sentences(
        [{"session_zid": session_zid, "sentence_index": 1, "sentence_source": "Haus"}]
    )
    db.insert_words(
        [{"session_zid": session_zid, "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus"}]
    )

    updated = db.batch_update_words(
        session_zid,
        [{"sentence_index": 1, "token_order": 0, "updates": {"word_destination_inflected": "дома"}}],
    )
    assert updated == 1

    with db.get_connection(read_only=True) as conn:
        row = conn.execute(
            "SELECT word_destination_inflected, extra_fields FROM words WHERE session_zid = ? AND token_order = 0;",
            (session_zid,),
        ).fetchone()

    assert row["word_destination_inflected"] == "дома"
    assert row["extra_fields"] is None


def test_c2_adapter_update_word_writes_word_destination_inflected_direct_column(tmp_path):
    """C2: SqliteStorageAdapter.update_word must persist word_destination_inflected in its direct column."""
    db, adapter = _make_sqlite_env(tmp_path, "c2_adapter.db")
    session_zid = "20261209120003"
    db.insert_session(
        {
            "zid": session_zid,
            "slug": "c2-adapter",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Haus",
        }
    )
    db.insert_sentences(
        [{"session_zid": session_zid, "sentence_index": 1, "sentence_source": "Haus"}]
    )
    db.insert_words(
        [{"session_zid": session_zid, "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus"}]
    )

    ok = adapter.update_word(
        session_zid,
        sentence_idx=1,
        token_order=0,
        field="word_destination_inflected",
        value="дома",
    )
    assert ok is True

    with db.get_connection(read_only=True) as conn:
        row = conn.execute(
            "SELECT word_destination_inflected, extra_fields FROM words WHERE session_zid = ? AND token_order = 0;",
            (session_zid,),
        ).fetchone()

    assert row["word_destination_inflected"] == "дома"
    assert row["extra_fields"] is None

    ok_alias = adapter.update_word(
        session_zid,
        sentence_idx=1,
        token_order=0,
        field="WordDestinationInflectedForm",
        value="дому",
    )
    assert ok_alias is True

    with db.get_connection(read_only=True) as conn:
        row_alias = conn.execute(
            "SELECT word_destination_inflected, extra_fields FROM words WHERE session_zid = ? AND token_order = 0;",
            (session_zid,),
        ).fetchone()

    assert row_alias["word_destination_inflected"] == "дому"
    assert row_alias["extra_fields"] is None


def test_c2_word_field_mappings_have_only_normalized_keys():
    """C2 invariant: every key in normalized word field-mapping tables must be pre-normalized."""
    batch_map = KardenwortDB.BATCH_WORD_FIELD_MAPPING
    update_map = SqliteStorageAdapter.UPDATE_WORD_FIELD_MAPPING

    assert batch_map["worddestinationinflected"] == "word_destination_inflected"
    assert update_map["worddestinationinflected"] == "word_destination_inflected"

    for name, mapping in (
        ("KardenwortDB.BATCH_WORD_FIELD_MAPPING", batch_map),
        ("SqliteStorageAdapter.UPDATE_WORD_FIELD_MAPPING", update_map),
    ):
        unnormalized = [k for k in mapping if k != k.strip().lower().replace("_", "")]
        assert unnormalized == [], f"Unnormalized keys in {name}: {unnormalized}"


@pytest.mark.parametrize(
    "word",
    ["самолёт", "ребёнок", "вперёд", "Всё", "Ёлка", "GROẞE"],
)
def test_c3_cyrillic_yo_and_german_capital_eszett_tokenize_intact(word):
    """C3: Cyrillic Yo/yo and German capital Eszett must stay intact across all tokenizer entry points."""
    assert tok.split_camel_case(word) == [word]
    assert tok.build_word_list(word) == [word]
    assert tok.decompose_identifier(word) == [word]
    assert tok.extract_identifier_subtokens(word) == [word]


def test_c3_cyrillic_yo_and_eszett_sentence_and_camel_case():
    """C3: Mixed sentences and CamelCase identifiers containing Yo/yo/Eszett tokenize accurately."""
    sentence = "Всё ещё летит самолёт, ребёнок смотрит вперёд на Ёлка и GROẞE!"
    assert tok.build_word_list(sentence) == [
        "Всё",
        "ещё",
        "летит",
        "самолёт",
        "ребёнок",
        "смотрит",
        "вперёд",
        "на",
        "Ёлка",
        "и",
        "GROẞE",
    ]
    assert tok.split_camel_case("ЁжикВТумане") == ["Ёжик", "В", "Тумане"]
    assert tok.split_camel_case("GROẞEStadt") == ["GROẞE", "Stadt"]
    assert tok.split_camel_case("самолётПолетел") == ["самолёт", "Полетел"]


@pytest.mark.parametrize(
    "text,keep_spaces",
    [
        ("Alpha............Beta", False),
        ("Alpha" + ", " * 15 + "Beta", True),
        ("...............Alpha", False),
    ],
)
def test_c3_long_punctuation_run_sub_index_never_collides_with_next_logical_idx(text, keep_spaces):
    """C3: Long punctuation/whitespace runs (> 9 tokens) must never collide with or overtake word logical_idx."""
    tokens = tok.build_word_list_internal(text, keep_spaces=keep_spaces)
    indices = [t["logical_idx"] for t in tokens if t["logical_idx"] is not None]

    assert len(indices) == len(set(indices)), f"Duplicate logical_idx detected: {indices}"
    for prev, curr in zip(indices, indices[1:]):
        assert prev < curr, f"Non-monotonic logical_idx sequence: {prev} >= {curr} in {indices}"

    word_tokens = [t for t in tokens if t["is_word"]]
    assert [t["logical_idx"] for t in word_tokens] == list(range(1, len(word_tokens) + 1))

    if text.startswith("Alpha"):
        between = [t["logical_idx"] for t in tokens if not t["is_word"] and t["logical_idx"] is not None]
        assert len(between) >= 12
        assert all(1 < idx < 2 for idx in between), f"Sub-index escaped (1, 2): {between}"
    else:
        leading = [t["logical_idx"] for t in tokens if not t["is_word"] and t["logical_idx"] is not None]
        assert len(leading) >= 15
        assert all(0 < idx < 1 for idx in leading), f"Leading sub-index escaped (0, 1): {leading}"


def test_c4_headless_intellifiller_subprocess_log_redacts_api_key(tmp_path, monkeypatch, caplog):
    """C4: _run_headless_intellifiller_impl must redact --api-key when logging the subprocess command."""
    tsv_path = tmp_path / "c4.tsv"
    tsv_path.write_text("# language=de\nWordSource\tWordDestination\nHund\t\n", encoding="utf-8")

    config = configparser.ConfigParser()
    config.read_dict(
        {
            "intellifiller": {
                "model": "gpt-4o-mini",
                "api_key": "sk-secret-123",
            },
            "timeouts": {
                "intellifiller_timeout": "15",
            },
        }
    )
    resolved_paths = {
        "kardenwort_python": sys.executable,
        "intellifiller_headless": str(tmp_path / "fake_headless.py"),
        "anki_mapping_file": None,
    }

    captured_cmd = []

    def fake_run(cmd, *args, **kwargs):
        captured_cmd.extend(cmd)
        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stdout = ""
        mock_res.stderr = ""
        return mock_res

    monkeypatch.setattr(subprocess, "run", fake_run)

    with caplog.at_level(logging.INFO, logger="kardenwort_desk"):
        ok = _run_headless_intellifiller_impl(
            tsv_path=tsv_path,
            prompt_name="morphology_and_ipa",
            config=config,
            resolved_paths=resolved_paths,
            reprocess=True,
        )

    assert ok is True
    assert "--api-key" in captured_cmd
    api_key_idx = captured_cmd.index("--api-key")
    assert captured_cmd[api_key_idx + 1] == "sk-secret-123"

    assert "Running headless IntelliFiller command:" in caplog.text
    assert "--api-key [redacted]" in caplog.text
    assert "sk-secret-123" not in caplog.text


def test_c4_redact_cli_secret_args_masks_both_flag_forms():
    """C4: _redact_cli_secret_args masks both '--api-key VALUE' and '--api-key=VALUE' without mutating input."""
    original_split = ["py", "s.py", "--api-key", "sk-secret-123", "--model", "gpt-4"]
    masked_split = desk._redact_cli_secret_args(original_split)
    assert masked_split == ["py", "s.py", "--api-key", "[redacted]", "--model", "gpt-4"]
    assert original_split == ["py", "s.py", "--api-key", "sk-secret-123", "--model", "gpt-4"]

    original_eq = ["py", "s.py", "--api-key=sk-secret-123", "--model=gpt-4"]
    masked_eq = desk._redact_cli_secret_args(original_eq)
    assert masked_eq == ["py", "s.py", "--api-key=[redacted]", "--model=gpt-4"]
    assert original_eq == ["py", "s.py", "--api-key=sk-secret-123", "--model=gpt-4"]
